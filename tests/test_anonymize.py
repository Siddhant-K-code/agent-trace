"""Tests for trace anonymization (issue #95)."""

import io
import json
import os
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote, unquote

from agent_trace.anonymize import (
    AnonymizationResult,
    AnonymizationRule,
    _apply_rules_to_string,
    _anonymize_value,
    _build_builtin_rules,
    _load_custom_rules,
    _parse_custom_rules,
    anonymize_event,
    anonymize_meta,
    anonymize_session,
    cmd_anonymize_export,
)
from agent_trace.models import EventType, SessionMeta, TraceEvent
from agent_trace.store import TraceStore
import re

try:  # keeps product telemetry off in this process and its children
    import _no_telemetry  # noqa: F401
except ImportError:  # pragma: no cover - run as a package module
    from tests import _no_telemetry  # noqa: F401


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_store() -> tuple[TraceStore, str]:
    tmpdir = tempfile.mkdtemp()
    return TraceStore(tmpdir), tmpdir


def _add_session(store: TraceStore, events_data: list[dict] | None = None) -> SessionMeta:
    meta = SessionMeta()
    store.create_session(meta)
    for d in (events_data or []):
        ev = TraceEvent(
            event_type=EventType.TOOL_CALL,
            session_id=meta.session_id,
            data=d,
        )
        store.append_event(meta.session_id, ev)
    return meta


def _make_rule(pattern: str, replacement: str, desc: str = "test") -> AnonymizationRule:
    return AnonymizationRule(
        pattern=re.compile(pattern),
        replacement=replacement,
        description=desc,
    )


# ---------------------------------------------------------------------------
# AnonymizationResult
# ---------------------------------------------------------------------------

class TestAnonymizationResult(unittest.TestCase):
    def test_total_replacements_zero_initially(self):
        r = AnonymizationResult()
        self.assertEqual(r.total_replacements, 0)

    def test_record_increments_count(self):
        r = AnonymizationResult()
        r.record("emails", 3)
        r.record("emails", 2)
        self.assertEqual(r.rules_applied["emails"], 5)
        self.assertEqual(r.total_replacements, 5)

    def test_multiple_categories(self):
        r = AnonymizationResult()
        r.record("emails", 2)
        r.record("paths", 5)
        self.assertEqual(r.total_replacements, 7)


# ---------------------------------------------------------------------------
# _apply_rules_to_string
# ---------------------------------------------------------------------------

class TestApplyRulesToString(unittest.TestCase):
    def test_replaces_match(self):
        rule = _make_rule(r"\bfoo\b", "<FOO>")
        result = AnonymizationResult()
        out = _apply_rules_to_string("foo bar foo", [rule], result)
        self.assertEqual(out, "<FOO> bar <FOO>")
        self.assertEqual(result.rules_applied["test"], 2)

    def test_no_match_unchanged(self):
        rule = _make_rule(r"xyz", "<XYZ>")
        result = AnonymizationResult()
        out = _apply_rules_to_string("hello world", [rule], result)
        self.assertEqual(out, "hello world")
        self.assertEqual(result.total_replacements, 0)

    def test_multiple_rules_applied_in_order(self):
        rules = [
            _make_rule(r"foo", "<FOO>", "foo"),
            _make_rule(r"bar", "<BAR>", "bar"),
        ]
        result = AnonymizationResult()
        out = _apply_rules_to_string("foo bar", rules, result)
        self.assertEqual(out, "<FOO> <BAR>")


# ---------------------------------------------------------------------------
# _anonymize_value
# ---------------------------------------------------------------------------

class TestAnonymizeValue(unittest.TestCase):
    def test_string_value(self):
        rule = _make_rule(r"secret@example\.com", "<email>")
        result = AnonymizationResult()
        out = _anonymize_value("contact secret@example.com", [rule], result)
        self.assertEqual(out, "contact <email>")

    def test_nested_dict(self):
        rule = _make_rule(r"alice", "<user>")
        result = AnonymizationResult()
        data = {"user": "alice", "nested": {"owner": "alice"}}
        out = _anonymize_value(data, [rule], result)
        self.assertEqual(out["user"], "<user>")
        self.assertEqual(out["nested"]["owner"], "<user>")

    def test_list_of_strings(self):
        rule = _make_rule(r"alice", "<user>")
        result = AnonymizationResult()
        out = _anonymize_value(["alice", "bob", "alice"], [rule], result)
        self.assertEqual(out, ["<user>", "bob", "<user>"])

    def test_non_string_scalar_unchanged(self):
        rule = _make_rule(r"42", "<num>")
        result = AnonymizationResult()
        out = _anonymize_value(42, [rule], result)
        self.assertEqual(out, 42)  # int, not string — unchanged


# ---------------------------------------------------------------------------
# _build_builtin_rules — email detection
# ---------------------------------------------------------------------------

class TestBuiltinRules(unittest.TestCase):
    def test_email_rule_present(self):
        rules = _build_builtin_rules()
        descriptions = [r.description for r in rules]
        self.assertIn("email addresses", descriptions)

    def test_email_replaced(self):
        rules = _build_builtin_rules()
        result = AnonymizationResult()
        out = _apply_rules_to_string("contact user@example.com for help", rules, result)
        self.assertNotIn("user@example.com", out)
        self.assertIn("<email>", out)

    def test_home_dir_replaced(self):
        home = str(Path.home())
        if home == "/" or not home:
            self.skipTest("home dir is root, skip")
        rules = _build_builtin_rules()
        result = AnonymizationResult()
        path = f"{home}/projects/myapp/config.py"
        out = _apply_rules_to_string(path, rules, result)
        self.assertNotIn(home, out)
        self.assertIn("~/", out)

    def _rules_for(self, host, home):
        with patch("agent_trace.anonymize._get_hostname", return_value=host), \
                patch("agent_trace.anonymize._get_home_dir", return_value=home), \
                patch("agent_trace.anonymize._get_username", return_value="zz"):
            return _build_builtin_rules()

    def _anon(self, rules, text):
        return _apply_rules_to_string(text, rules, AnonymizationResult())

    def test_hostname_is_matched_as_a_whole_word(self):
        rules = self._rules_for("mail", "/home/zz")
        self.assertEqual(self._anon(rules, "the mailbox"), "the mailbox")
        rules = self._rules_for("db1", "/home/zz")
        self.assertEqual(
            self._anon(rules, "db1 and db10 and mydb1x"),
            "<hostname> and db10 and mydb1x",
        )

    def test_hostname_next_to_punctuation_is_replaced(self):
        rules = self._rules_for("mail", "/home/zz")
        self.assertEqual(self._anon(rules, "(mail)"), "(<hostname>)")
        self.assertEqual(self._anon(rules, "mail: up"), "<hostname>: up")

    def test_home_dir_stops_at_the_end_of_the_last_name(self):
        rules = self._rules_for("box", "/Users/alice")
        self.assertEqual(
            self._anon(rules, "open /Users/alice2/notes.txt"),
            "open /Users/alice2/notes.txt",
        )
        self.assertEqual(self._anon(rules, "/Users/alice"), "~")
        self.assertEqual(self._anon(rules, "/Users/alice/x"), "~/x")
        self.assertEqual(self._anon(rules, 'path "/Users/alice"'), 'path "~"')

    def test_home_dir_before_a_sentence_end_is_replaced(self):
        rules = self._rules_for("box", "/Users/al")
        self.assertEqual(self._anon(rules, "see /Users/al."), "see ~.")
        self.assertEqual(self._anon(rules, "see /Users/al..."), "see ~...")
        self.assertEqual(self._anon(rules, "/Users/al.bak"), "/Users/al.bak")
        self.assertEqual(self._anon(rules, "/Users/al-old"), "/Users/al-old")
        rules = self._rules_for("box", "C:\\Users\\al")
        self.assertEqual(self._anon(rules, "see C:\\Users\\al."), "see ~.")

    def test_hostname_joined_by_underscore_is_replaced(self):
        rules = self._rules_for("mybox", "/home/zz")
        self.assertEqual(
            self._anon(rules, "mybox_backup and build_on_mybox"),
            "<hostname>_backup and build_on_<hostname>",
        )

    def test_hostname_is_case_insensitive_and_keeps_email_marker(self):
        rules = self._rules_for("mail", "/home/zz")
        self.assertEqual(self._anon(rules, "MAIL: up"), "<hostname>: up")
        self.assertEqual(
            self._anon(rules, "email me at bob@example.com"),
            "email me at <email>",
        )
    def test_email_that_holds_username_or_hostname_replaced(self):
        with patch("agent_trace.anonymize._get_username", return_value="alice"), \
                patch("agent_trace.anonymize._get_hostname", return_value="acme"):
            rules = _build_builtin_rules()
        for email in ("alice@corp.com", "alice.w@corp.com", "bob@acme.com"):
            with self.subTest(email=email):
                result = AnonymizationResult()
                out = _apply_rules_to_string(f"mail {email} now", rules, result)
                self.assertEqual(out, "mail <email> now")
                self.assertEqual(result.rules_applied, {"email addresses": 1})
        # The username and hostname are still replaced outside an address.
        out = _apply_rules_to_string("alice on acme", rules, AnonymizationResult())
        self.assertEqual(out, "<user> on <hostname>")

    def _rules_with(self, host="box", home="/home/zz", user="zz"):
        with patch("agent_trace.anonymize._get_hostname", return_value=host), \
                patch("agent_trace.anonymize._get_home_dir", return_value=home), \
                patch("agent_trace.anonymize._get_username", return_value=user):
            return _build_builtin_rules()

    def assertAnonymized(self, rules, cases):
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(self._anon(rules, text), expected)

    def test_names_after_a_terminal_escape_sequence_are_replaced(self):
        rules = self._rules_with(host="mybox", user="alice")
        self.assertAnonymized(rules, [
            ("\x1b[32mmybox\x1b[0m", "\x1b[32m<hostname>\x1b[0m"),
            ("\x1b[01;32malice@mybox\x1b[00m:", "\x1b[01;32m<user>@<hostname>\x1b[00m:"),
            ("\x1b(Bmybox and \x1b7alice", "\x1b(B<hostname> and \x1b7<user>"),
            ("\x1b[Kmybox \x1b[2Jalice \x1b[2 qmybox", "\x1b[K<hostname> \x1b[2J<user> \x1b[2 q<hostname>"),
            # Private and ":" parameters, and a final byte that is no letter.
            ("\x1b[?25hmybox \x1b[38:2:1:2:3malice \x1b[2@alice", "\x1b[?25h<hostname> \x1b[38:2:1:2:3m<user> \x1b[2@<user>"),
            # SS3, as a cursor or function key sends it.
            ("\x1bOAalice \x1bOPmybox \x1bO5alice", "\x1bOA<user> \x1bOP<hostname> \x1bO5<user>"),
            # Each sequence is kept once, between two names and after another.
            ("mybox\x1b[0mmybox", "<hostname>\x1b[0m<hostname>"),
            ("\x1b[32m\x1b[1malice", "\x1b[32m\x1b[1m<user>"),
            # The "m" ends the sequence, so a terminal shows "ybox".
            ("\x1b[32mybox", "\x1b[32mybox"),
        ])

    def test_names_after_an_escape_written_as_text_are_replaced(self):
        rules = self._rules_with(host="mybox", user="alice")
        self.assertAnonymized(rules, [
            ("line1\\nmybox", "line1\\n<hostname>"),
            ("line\\r\\nalice", "line\\r\\n<user>"),
            ("\\u001b[32mmybox\\u001b[0m", "\\u001b[32m<hostname>\\u001b[0m"),
            ("\\x1b[32mmybox \\033[32malice", "\\x1b[32m<hostname> \\033[32m<user>"),
            ("\\33[1mmybox \\e[1malice \\e7mybox", "\\33[1m<hostname> \\e[1m<user> \\e7<hostname>"),
            ("\\u003calice\\u003e", "\\u003c<user>\\u003e"),
            ("\\x00alice \\302\\240mybox", "\\x00<user> \\302\\240<hostname>"),
            ("%20mybox %40alice %2Fmybox", "%20<hostname> %40<user> %2F<hostname>"),
            # Upper case hex digits and lower case URL-encoded bytes. User
            # names match in their case only, so these test the escapes.
            ("\\u001B[32malice \\x1B[1malice", "\\u001B[32m<user> \\x1B[1m<user>"),
            ("%2falice", "%2f<user>"),
        ])
        for letter in "abefnrtvE":
            self.assertAnonymized(rules, [
                (f"x\\{letter}mybox", f"x\\{letter}<hostname>"),
                (f"x\\{letter}alice", f"x\\{letter}<user>"),
            ])

    def test_names_after_other_spellings_of_an_escape_are_replaced(self):
        rules = self._rules_with(host="mybox", user="alice")
        self.assertAnonymized(rules, [
            # Caret notation, as "cat -v" and "less" show ESC.
            ("^[[32malice^[[0m and ^[[1mmybox", "^[[32m<user>^[[0m and ^[[1m<hostname>"),
            ("% ^M ^Malice@mybox ^Gmybox x^Halice", "% ^M ^M<user>@<hostname> ^G<hostname> x^H<user>"),
            # Rust and JavaScript, terminfo, and Python's long form.
            ("\\u{1b}[32malice \\u{001B}[1mmybox \\u{1B}[0malice", "\\u{1b}[32m<user> \\u{001B}[1m<hostname> \\u{1B}[0m<user>"),
            ("\\E[1;32malice \\E7alice", "\\E[1;32m<user> \\E7<user>"),
            ("\\U0000001b[32malice \\U0000001B[1mmybox", "\\U0000001b[32m<user> \\U0000001B[1m<hostname>"),
            ("\\U0000001B[1malice", "\\U0000001B[1m<user>"),
            ("\\U0001f600alice", "\\U0001f600<user>"),
            # URL-encoded: ESC, the whole sequence, and a backslash.
            ("%1B[32malice %1b[1mmybox", "%1B[32m<user> %1b[1m<hostname>"),
            ("%1b%5B32malice %1B%5b1%3B32mmybox %1b%5b0malice", "%1b%5B32m<user> %1B%5b1%3B32m<hostname> %1b%5b0m<user>"),
            ("%1b%5B%3F25halice", "%1b%5B%3F25h<user>"),
            ("%1b%5B2%20qalice %1B%5B2+qmybox", "%1b%5B2%20q<user> %1B%5B2+q<hostname>"),
            ("%5Cnalice %5ctmybox %5C%5Cnalice %5cnalice", "%5Cn<user> %5ct<hostname> %5C%5Cn<user> %5cn<user>"),
            ("%5Cu001b%5B32malice", "%5Cu001b%5B32m<user>"),
            # HTML character references.
            ("&#27;[32malice &#x1b;[1mmybox", "&#27;[32m<user> &#x1b;[1m<hostname>"),
            ("&#X1B;[1malice &#027;[0malice", "&#X1B;[1m<user> &#027;[0m<user>"),
            ("&#x001b;[1malice", "&#x001b;[1m<user>"),
        ])

    def test_names_after_escapes_written_more_than_once_are_replaced(self):
        rules = self._rules_with(host="mybox", user="alice")
        self.assertAnonymized(rules, [
            ("line1\\\\nmybox and \\\\nalice", "line1\\\\n<hostname> and \\\\n<user>"),
            ("\\\\\\nalice and \\\\\\\\nalice", "\\\\\\n<user> and \\\\\\\\n<user>"),
            (
                "\\\\u001b[32mmybox \\\\x1b[1malice \\\\033[0mmybox",
                "\\\\u001b[32m<hostname> \\\\x1b[1m<user> \\\\033[0m<hostname>",
            ),
            ("\\\\talice \\\\\\\\\\\\\\\\tmybox", "\\\\t<user> \\\\\\\\\\\\\\\\t<hostname>"),
            ("C:\\\\alice", "C:\\\\<user>"),
        ])
        # Text escaped again and again, as JSON inside JSON is.
        text = "line1\nmybox\talice \x1b[32mmybox\x1b[0m: alice"
        expected = "line1\n<hostname>\t<user> \x1b[32m<hostname>\x1b[0m: <user>"
        for depth in range(1, 5):
            text, expected = json.dumps(text), json.dumps(expected)
            with self.subTest(depth=depth):
                self.assertEqual(self._anon(rules, text), expected)
        # A word after a backslash and an escape letter is read the same way.
        self.assertAnonymized(self._rules_with(user="ick"), [("C:\\\\nick", "C:\\\\n<user>")])

    def test_escapes_are_kept_once_and_each_name_is_counted(self):
        rules = self._rules_with(host="mybox", user="alice")
        result = AnonymizationResult()
        out = _apply_rules_to_string("mybox\\nmybox\\nalice\\talice", rules, result)
        self.assertEqual(out, "<hostname>\\n<hostname>\\n<user>\\t<user>")
        self.assertEqual(result.rules_applied, {"hostname": 2, "username": 2})

    def test_user_name_joined_by_underscore_is_kept(self):
        rules = self._rules_with(user="alice")
        self.assertAnonymized(rules, [("alice_x and x_alice", "alice_x and x_alice")])

    def test_user_name_that_does_not_end_in_a_letter_is_replaced(self):
        for user in ("Jose\u0301", "John (Work)"):
            with self.subTest(user=user):
                rules = self._rules_with(user=user)
                self.assertEqual(self._anon(rules, f"{user} wrote it"), "<user> wrote it")
                self.assertEqual(self._anon(rules, f"x{user}"), f"x{user}")

    def test_every_home_in_a_list_is_replaced(self):
        rules = self._rules_with(home="/home/al")
        result = AnonymizationResult()
        out = _apply_rules_to_string("PATH=/home/al/bin:/home/al:/usr/bin", rules, result)
        self.assertEqual(out, "PATH=~/bin:~:/usr/bin")
        self.assertEqual(result.rules_applied, {"home directory paths": 2})
        self.assertAnonymized(rules, [
            ("/home/al/a,/home/al/b,/home/al", "~/a,~/b,~"),
            ("/home/al/x y", "~/x y"),
        ])

    def test_home_matches_in_any_case_and_with_any_separator(self):
        rules = self._rules_with(home="/Users/al")
        self.assertAnonymized(rules, [
            ("/USERS/AL/x and /users/al", "~/x and ~"),
            ("\\/Users\\/al\\/x", "~\\/x"),
            ("%2FUsers%2Fal%2Fx and %5CUsers%5Cal", "~%2Fx and ~"),
            ("file:///Users/al/x", "file://~/x"),
            ("/Users/AL2/x", "/Users/AL2/x"),
        ])
        rules = self._rules_with(home="C:\\Users\\al")
        self.assertAnonymized(rules, [
            ("c:\\users\\al\\x", "~\\x"),
            ("C:/Users/al/x", "~/x"),
            ("C:\\\\Users\\\\al\\\\x", "~\\\\x"),
            ("/c/Users/al/x", "~/x"),
            ("PATH=/usr/bin:/Users/al/bin", "PATH=/usr/bin:~/bin"),
            ("line1\\nC:\\Users\\al\\x", "line1\\n~\\x"),
            ("file:///C:/Users/al/x and file:///c%3A/Users/al/x", "file:///~/x and file:///~/x"),
            ("D:\\Users\\al.bak", "D:\\Users\\al.bak"),
        ])

    def test_home_in_text_escaped_more_than_once_stays_decodable(self):
        for home, raw in (
            ("C:\\Users\\al", "C:\\Users\\al\\x"),
            ("C:\\Users\\al", "/c/Users/al/x"),
            ("/home/al", "/home/al/x"),
        ):
            rules = self._rules_with(home=home)
            for depth in range(1, 4):
                for slash in ("/", "\\/"):
                    text = raw
                    for _ in range(depth):
                        text = json.dumps(text).replace("/", slash)
                    with self.subTest(home=home, depth=depth, slash=slash):
                        out = self._anon(rules, text)
                        for _ in range(depth):
                            out = json.loads(out)
                        # "\x" or "/x": the separator after the home is kept.
                        self.assertEqual(out, "~" + raw[-2:])

    def test_home_in_url_encoded_json_stays_decodable(self):
        # JSON in a URL, as a query string carries it, with "/" encoded or
        # kept, and JSON around that again.
        for home, raw in (
            ("C:\\Users\\al", "C:\\Users\\al\\x"),
            ("C:\\Users\\al", "/c/Users/al/x"),
            ("/home/al", "/home/al/x"),
        ):
            rules = self._rules_with(home=home)
            for layers in ("jq", "js", "pq", "ps", "jjq", "pps", "jqj", "psp"):
                text = raw
                for layer in layers:
                    if layer in "jp":
                        text = json.dumps(text)
                        if layer == "p":
                            text = text.replace("/", "\\/")
                    else:
                        text = quote(text, safe="/" if layer == "s" else "")
                with self.subTest(home=home, raw=raw, layers=layers):
                    out = self._anon(rules, text)
                    for layer in reversed(layers):
                        out = json.loads(out) if layer in "jp" else unquote(out)
                    self.assertTrue(out.endswith("~" + raw[-2:]), out)
                    self.assertNotIn("al", out)

    def test_home_written_with_a_tilde_is_replaced(self):
        rules = self._rules_with(home="/home/al", user="al")
        self.assertAnonymized(rules, [
            ("cd ~al/x and ~AL.", "cd ~/x and ~."),
            ("http://example.edu/%7Eal/ and %7eal", "http://example.edu/~/ and ~"),
            ("~al2 and ~alice and ~al.bak", "~al2 and ~alice and ~al.bak"),
        ])

    def test_home_at_a_root_is_left_alone(self):
        for home in ("/", "C:\\", "C:", ""):
            with self.subTest(home=home):
                rules = self._rules_with(home=home)
                self.assertNotIn("home directory paths", [rule.description for rule in rules])

    def test_short_host_name_of_a_full_host_name_is_replaced(self):
        rules = self._rules_with(host="Alices-MacBook-Pro.local")
        self.assertAnonymized(rules, [
            ("zz@Alices-MacBook-Pro ~ % ls", "zz@<hostname> ~ % ls"),
            ("ALICES-MACBOOK-PRO.LOCAL and alices-macbook-pro_2", "<hostname> and <hostname>_2"),
            ("Alices-MacBook-Pro.lan", "<hostname>.lan"),
        ])
        self.assertAnonymized(self._rules_with(host="ws1.corp.example"), [("ssh ws1", "ssh <hostname>")])
        # A longer user name that starts with the short host name stays whole,
        # and a user name equal to it becomes the host name, as before.
        self.assertAnonymized(self._rules_with(host="john.corp.example", user="john.smith"), [
            ("john.smith on john", "<user> on <hostname>"),
        ])
        self.assertAnonymized(self._rules_with(host="john.corp.example", user="John.Smith"), [
            ("John.Smith on JOHN", "<user> on <hostname>"),
        ])
        # "_" does not join a host name, so "john" is a word of "john_smith".
        self.assertAnonymized(self._rules_with(host="john.corp.example", user="john_smith"), [
            ("john_smith on john", "<user> on <hostname>"),
        ])
        self.assertAnonymized(self._rules_with(host="alice.local", user="alice"), [
            ("alice on alice.local", "<hostname> on <hostname>"),
        ])
        for host, kept in (
            ("localhost.localdomain", "http://localhost:3000"),
            ("192.168.1.5", "192.168.1.6"),
            ("db.corp.example", "db is up"),
        ):
            with self.subTest(host=host):
                self.assertAnonymized(self._rules_with(host=host), [(kept, kept)])


class TestRecordedRules(unittest.TestCase):
    """The rules from the identity a session recorded, on another machine."""

    def _rules(self, **attribution):
        with patch("agent_trace.anonymize._get_hostname", return_value="ci-host"), \
                patch("agent_trace.anonymize._get_home_dir", return_value="/home/runner"), \
                patch("agent_trace.anonymize._get_username", return_value="runner"):
            return _build_builtin_rules(attribution)

    def assertAnonymized(self, rules, cases):
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(
                    _apply_rules_to_string(text, rules, AnonymizationResult()), expected
                )

    def test_host_joined_by_underscore_is_replaced(self):
        rules = self._rules(os_user="alice", hostname="mybox")
        self.assertAnonymized(rules, [
            ("mybox_backup and build_on_mybox", "<hostname>_backup and build_on_<hostname>"),
            # A user name still joins the next word with "_".
            ("alice_x and alice-x", "alice_x and <user>-x"),
        ])

    def test_names_after_escapes_are_replaced(self):
        rules = self._rules(os_user="alice", hostname="mybox")
        self.assertAnonymized(rules, [
            ("\x1b[32mmybox and \x1b[1malice\x1b[0m", "\x1b[32m<hostname> and \x1b[1m<user>\x1b[0m"),
            ("line1\\nmybox and a\\talice", "line1\\n<hostname> and a\\t<user>"),
            ("%20mybox and %40alice", "%20<hostname> and %40<user>"),
            ("\\\\nalice and \\\\\\\\tmybox", "\\\\n<user> and \\\\\\\\t<hostname>"),
        ])
        # Text escaped again and again, as JSON inside JSON is.
        text = "\x1b[1mmybox\x1b[0m\nalice"
        expected = "\x1b[1m<hostname>\x1b[0m\n<user>"
        for depth in range(1, 5):
            text, expected = json.dumps(text), json.dumps(expected)
            with self.subTest(depth=depth):
                self.assertAnonymized(rules, [(text, expected)])

    def test_home_before_a_sentence_end_is_replaced(self):
        rules = self._rules(os_user="al")
        self.assertAnonymized(rules, [
            ("see /home/al.", "see ~."),
            ("see /Users/al...", "see ~..."),
            ("/home/al.bak /home/al-old /home/al2", "/home/al.bak /home/al-old /home/al2"),
        ])

    def test_home_matches_in_any_case_and_anywhere_in_a_path(self):
        rules = self._rules(os_user="al")
        self.assertAnonymized(rules, [
            ("/HOME/AL/x and /Users/AL", "~/x and ~"),
            ("/var/home/al/x and /Volumes/Backup/Users/al", "/var~/x and /Volumes/Backup~"),
            ("PATH=/Users/al/bin:/Users/al:/usr/bin", "PATH=~/bin:~:/usr/bin"),
            ("cd ~al/x and http://example.edu/%7Eal/", "cd ~/x and http://example.edu/~/"),
            ("~al2 and ~alice", "~al2 and ~alice"),
            ("C:\\Users\\al\\x and c:/users/al", "~\\x and ~"),
            ("C:\\\\Users\\\\al\\\\x", "~\\\\x"),
            ("/c/Users/al/x and file:///c%3A/Users/al", "~/x and file:///~"),
            ("\\/home\\/al\\/x", "~\\/x"),
            ("\\n/home/al and %22/home/al%22", "\\n~ and %22~%22"),
            ("\x1b[1m/home/al", "\x1b[1m~"),
        ])

    def test_short_host_name_is_replaced(self):
        rules = self._rules(os_user="alice", hostname="Alices-MacBook-Pro.local")
        self.assertAnonymized(rules, [
            ("alice@Alices-MacBook-Pro ~ %", "<user>@<hostname> ~ %"),
            ("ALICES-MACBOOK-PRO.LOCAL", "<hostname>"),
        ])
        # A user name as long as the short host name stays a user.
        rules = self._rules(os_user="alice", hostname="alice.local")
        self.assertAnonymized(rules, [("alice on alice.local", "<user> on <hostname>")])
        # The user name of the machine that runs the export, equal to the
        # recorded short host name, becomes the host name, as with the local
        # short host name.
        rules = self._rules_on("zzqhost", "mybox", hostname="mybox.lan")
        self.assertAnonymized(rules, [("mybox ran it", "<hostname> ran it")])

    def _rules_on(self, host, user, **attribution):
        with patch("agent_trace.anonymize._get_hostname", return_value=host), \
                patch("agent_trace.anonymize._get_home_dir", return_value="/home/runner"), \
                patch("agent_trace.anonymize._get_username", return_value=user):
            return _build_builtin_rules(attribution)

    def test_short_host_name_leaves_longer_local_names_whole(self):
        # A longer user name of the machine that runs the export.
        rules = self._rules_on("ci-host", "john.smith", hostname="john.corp.example")
        self.assertAnonymized(rules, [("john.smith on john", "<user> on <hostname>")])
        # A longer host name of that machine, such as the same machine on
        # another network.
        rules = self._rules_on("mybox.corp.example", "runner", hostname="mybox.local", os_user="alice")
        self.assertAnonymized(rules, [
            ("mybox.corp.example and mybox", "<hostname> and <hostname>"),
            ("MYBOX.CORP.EXAMPLE and alice", "<hostname> and <user>"),
        ])
        rules = self._rules_on("john-smith-mbp.local", "runner", hostname="john.corp.example")
        self.assertAnonymized(rules, [
            ("john-smith-mbp.local and john-smith-mbp", "<hostname> and <hostname>"),
            ("ssh john.corp.example", "ssh <hostname>"),
            ("john ran it", "<hostname> ran it"),
        ])
        # The same machine: the host name still comes before the user name.
        rules = self._rules_on(
            "alice-mbp.local", "alice", hostname="alice-mbp.local", os_user="alice",
        )
        self.assertAnonymized(rules, [("alice@alice-mbp ~ %", "<user>@<hostname> ~ %")])


# ---------------------------------------------------------------------------
# _parse_custom_rules
# ---------------------------------------------------------------------------

class TestParseCustomRules(unittest.TestCase):
    def test_parses_pattern_and_replacement(self):
        yaml = "rules:\n  - pattern: 'ACME Corp'\n    replacement: '<company>'\n"
        rules = _parse_custom_rules(yaml)
        self.assertEqual(len(rules), 1)
        self.assertEqual(rules[0].replacement, "<company>")

    def test_invalid_regex_skipped(self):
        yaml = "rules:\n  - pattern: '[invalid'\n    replacement: '<x>'\n"
        rules = _parse_custom_rules(yaml)
        self.assertEqual(len(rules), 0)

    def test_empty_yaml_returns_empty(self):
        rules = _parse_custom_rules("")
        self.assertEqual(rules, [])

    def test_multiple_rules(self):
        yaml = (
            "rules:\n"
            "  - pattern: 'foo'\n    replacement: '<foo>'\n"
            "  - pattern: 'bar'\n    replacement: '<bar>'\n"
        )
        rules = _parse_custom_rules(yaml)
        self.assertEqual(len(rules), 2)

    def test_later_section_does_not_overwrite_last_rule(self):
        yaml = (
            "rules:\n"
            '  - pattern: "acme-[0-9]+"\n'
            '    replacement: "<CUSTOMER>"\n'
            "settings:\n"
            "  replacement: keep\n"
            '  pattern: "x"\n'
        )
        rules = _parse_custom_rules(yaml)
        self.assertEqual(
            [(r.pattern.pattern, r.replacement) for r in rules],
            [("acme-[0-9]+", "<CUSTOMER>")],
        )

    def test_rules_after_other_section_and_second_rules_section(self):
        yaml = (
            "settings:\n"
            "  pattern: ignored\n"
            "rules:\n"
            "  - pattern: 'foo'\n    replacement: '<foo>'\n"
            "other:\n"
            "  pattern: ignored\n"
            "rules:\n"
            "- pattern: 'bar'\n  replacement: '<bar>'\n"
        )
        rules = _parse_custom_rules(yaml)
        self.assertEqual(
            [(r.pattern.pattern, r.replacement) for r in rules],
            [("foo", "<foo>"), ("bar", "<bar>")],
        )

    def test_line_break_yaml_does_not_have_keeps_the_later_rules(self):
        # str.splitlines() ended the line at each of these, so "end:" became a
        # top-level key that ended the rules list and the secret rule was lost.
        for code in (0x0B, 0x0C, 0x1C, 0x1D, 0x1E, 0x85, 0x2028, 0x2029):
            with self.subTest(character=f"U+{code:04X}"):
                yaml = (
                    "rules:\n"
                    "  - pattern: 'acme-[0-9]+'\n"
                    f"    description: customer IDs{chr(code)}end:\n"
                    "  - pattern: 'secret-[a-z]+'\n"
                    "    replacement: '<SECRET>'\n"
                )
                rules = _parse_custom_rules(yaml)
                self.assertEqual(
                    [(r.pattern.pattern, r.replacement) for r in rules],
                    [("acme-[0-9]+", "<REDACTED>"), ("secret-[a-z]+", "<SECRET>")],
                )

    def test_byte_order_mark_before_rules_keeps_them(self):
        # The mark made "rules:" read as another top-level key, so every
        # custom rule was dropped.
        yaml = chr(0xFEFF) + "rules:\r\n  - pattern: 'acme-[0-9]+'\r\n    replacement: '<ACME>'\r\n"
        self.assertEqual(
            [(r.pattern.pattern, r.replacement) for r in _parse_custom_rules(yaml)],
            [("acme-[0-9]+", "<ACME>")],
        )

    def test_crlf_cr_and_lf_each_end_a_line(self):
        for end in ("\r\n", "\r", "\n"):
            with self.subTest(end=repr(end)):
                yaml = end.join(("rules:", "  - pattern: 'foo'", "    replacement: '<foo>'",
                                 "settings:", "  pattern: ignored", ""))
                self.assertEqual(
                    [(r.pattern.pattern, r.replacement) for r in _parse_custom_rules(yaml)],
                    [("foo", "<foo>")],
                )

    def rule(self, value: str, key: str = "pattern") -> AnonymizationRule:
        """Return the one rule of a file whose *key* is *value*, as written."""
        text = f"rules:\n  - pattern: {value}\n" if key == "pattern" else (
            f"rules:\n  - pattern: 'x'\n    {key}: {value}\n"
        )
        [rule] = _parse_custom_rules(text)
        return rule

    def test_every_pattern_that_matched_before_matches_the_same(self):
        # main read a value as v.strip().strip('"').strip("'"). Each of these
        # matched with it; each replaces the same text now. The double-quoted
        # ones with \\ are the case a YAML decode would change: a file that
        # matches a backslash writes it as \\ inside double quotes.
        cases = (
            (r'"192\.168\.\d+\.\d+"', ["ip 192.168.1.5", "192x168"]),
            (r"'192\.168\.\d+\.\d+'", ["ip 192.168.1.5"]),
            (r"192\.168\.\d+\.\d+", ["ip 192.168.1.5"]),
            (r'"\bacme\b"', ["acme acmes"]),
            (r"'\bacme\b'", ["acme acmes"]),
            ('"ACME Corp"', ["ACME Corp staging"]),
            ("'ACME Corp'", ["ACME Corp staging"]),
            ("ACME Corp", ["ACME Corp staging"]),
            (r'"tab\tsep"', ["tab\tsep"]),
            (r'"caf\u00e9"', ["caf\u00e9 bar"]),
            (r'"C:\\Users\\[^\\]+"', ["C:\\Users\\alice\\app"]),
            (r'"\\\\server\\share"', ["\\\\server\\share"]),
            (r'"D:\\temp"', ["D:\\temp", "D:\temp"]),
            (r"'C:\\Users'", ["C:\\Users"]),
            (r'"192\\.168"', ["192\\.168", "192.168"]),
            (r'"a\"b"', ['say a"b', "a\\b"]),
            (r'"a\\\"b"', ['a\\"b']),
            ("\"it's\"", ["it's"]),
            ("'it's'", ["it's"]),
            ("\"'quoted'\"", ["'quoted' and quoted"]),
            ("'\"quoted\"'", ['"quoted"']),
            ("''x''", ["x"]),
            ("'''x'''", ["x"]),
            # Not one quoted string, so read as before: an unescaped quote
            # inside double quotes, and a lone quote inside single quotes.
            ('""x""', ["x", '"x"']),
            ("'a''b'c'", ["a''b'c", "a'b'c"]),
            ('"acme" # note', ['acme" # note']),
            ('"x" "y"', ['x" "y']),
        )
        for value, texts in cases:
            with self.subTest(value=value):
                before = re.compile(value.strip().strip('"').strip("'"))
                now = self.rule(value).pattern
                self.assertTrue(any(before.search(text) for text in texts))
                for text in texts:
                    self.assertEqual(now.sub("<X>", text), before.sub("<X>", text))

    def test_quoted_values_read_as_yaml_reads_them(self):
        # main kept \" and '' as written: a pattern that ends with \" was not
        # a valid regular expression, and '' matched two quotes.
        self.assertEqual(self.rule(r'"\"quoted\""').pattern.pattern, '"quoted"')
        self.assertEqual(self.rule(r'"a\"b"').pattern.pattern, 'a"b')
        self.assertEqual(self.rule("'O''Brien'").pattern.pattern, "O'Brien")
        self.assertEqual(self.rule(r'"<a \"b\">"', "replacement").replacement, '<a "b">')
        self.assertEqual(self.rule("'<O''Brien>'", "replacement").replacement, "<O'Brien>")
        self.assertEqual(self.rule(r'"say \"hi\""', "description").description, 'say "hi"')

    def test_backslashes_in_double_quotes_are_read_as_written(self):
        # YAML reads "\\" as one backslash. Files that work today write a
        # regular expression verbatim, so \\ stays two backslashes: single
        # quotes, as the docs recommend, are read the same by YAML and here.
        self.assertEqual(self.rule(r'"192\\.168\\.\d+"').pattern.pattern, r"192\\.168\\.\d+")
        self.assertEqual(self.rule(r'"\\"').pattern.pattern, r"\\")
        self.assertEqual(self.rule(r"'192\.168\.\d+\.\d+'").pattern.pattern, r"192\.168\.\d+\.\d+")
        self.assertEqual(self.rule(r'"\\g<0>"', "replacement").replacement, r"\\g<0>")

    def test_rules_only_file_parses_all_fields(self):
        yaml = (
            "# custom rules\n"
            "rules:\n"
            "  - pattern: 'foo'\n"
            "    replacement: '<foo>'\n"
            "    description: foo names\n"
            "\n"
            "  - pattern: 'bar'\n"
            "- pattern: 'baz'\n"
            "  replacement: '<baz>'\n"
        )
        rules = _parse_custom_rules(yaml)
        self.assertEqual(
            [(r.pattern.pattern, r.replacement, r.description) for r in rules],
            [
                ("foo", "<foo>", "foo names"),
                ("bar", "<REDACTED>", "custom: bar"),
                ("baz", "<baz>", "custom: baz"),
            ],
        )


# ---------------------------------------------------------------------------
# anonymize_event
# ---------------------------------------------------------------------------

class TestAnonymizeEvent(unittest.TestCase):
    def test_original_event_unchanged(self):
        ev = TraceEvent(
            event_type=EventType.TOOL_CALL,
            data={"tool_name": "Bash", "arguments": {"command": "echo user@example.com"}},
        )
        rule = _make_rule(r"user@example\.com", "<email>")
        result = AnonymizationResult()
        new_ev = anonymize_event(ev, [rule], result)
        # Original unchanged
        self.assertIn("user@example.com", ev.data["arguments"]["command"])
        # New event anonymized
        self.assertIn("<email>", new_ev.data["arguments"]["command"])

    def test_event_id_preserved(self):
        ev = TraceEvent(event_type=EventType.TOOL_CALL, data={"x": "y"})
        result = AnonymizationResult()
        new_ev = anonymize_event(ev, [], result)
        self.assertEqual(new_ev.event_id, ev.event_id)


# ---------------------------------------------------------------------------
# anonymize_session
# ---------------------------------------------------------------------------

class TestAnonymizeSession(unittest.TestCase):
    def test_anonymizes_email_in_events(self):
        store, _ = _make_store()
        meta = _add_session(store, [
            {"tool_name": "Bash", "arguments": {"command": "git config user.email alice@corp.com"}},
        ])
        events, result = anonymize_session(store, meta.session_id)
        cmd = events[0].data["arguments"]["command"]
        self.assertNotIn("alice@corp.com", cmd)
        self.assertIn("<email>", cmd)

    def test_result_records_replacements(self):
        store, _ = _make_store()
        meta = _add_session(store, [
            {"tool_name": "Bash", "arguments": {"command": "echo bob@example.com"}},
        ])
        _, result = anonymize_session(store, meta.session_id)
        self.assertGreater(result.total_replacements, 0)

    def test_empty_session_no_crash(self):
        store, _ = _make_store()
        meta = _add_session(store, [])
        events, result = anonymize_session(store, meta.session_id)
        self.assertEqual(events, [])
        self.assertEqual(result.total_replacements, 0)


# ---------------------------------------------------------------------------
# cmd_anonymize_export
# ---------------------------------------------------------------------------

class TestCmdAnonymizeExport(unittest.TestCase):
    def _make_args(self, store: TraceStore, session_id: str,
                   output: str = "", dry_run: bool = False) -> object:
        import argparse
        args = argparse.Namespace()
        args.trace_dir = str(store.base_dir)
        args.session_id = session_id
        args.anonymize_config = None
        args.output = output
        args.dry_run = dry_run
        return args

    def test_writes_output_file(self):
        store, tmpdir = _make_store()
        meta = _add_session(store, [{"tool_name": "Bash", "arguments": {"command": "echo hi"}}])
        output = os.path.join(tmpdir, "anon.json")
        args = self._make_args(store, meta.session_id, output=output)
        out = io.StringIO()
        rc = cmd_anonymize_export(args, out=out)
        self.assertEqual(rc, 0)
        self.assertTrue(Path(output).exists())
        data = json.loads(Path(output).read_text())
        self.assertEqual(data["session_id"], meta.session_id)
        self.assertTrue(data["anonymized"])

    def test_dry_run_does_not_write(self):
        store, tmpdir = _make_store()
        meta = _add_session(store, [{"tool_name": "Bash", "arguments": {"command": "echo hi"}}])
        output = os.path.join(tmpdir, "anon.json")
        args = self._make_args(store, meta.session_id, output=output, dry_run=True)
        out = io.StringIO()
        rc = cmd_anonymize_export(args, out=out)
        self.assertEqual(rc, 0)
        self.assertFalse(Path(output).exists())

    def _add_attributed_session(self, store: TraceStore) -> SessionMeta:
        meta = SessionMeta(
            command="run --config /home/alice/agent.toml",
            attribution={
                "os_user": "alice",
                "hostname": "alice-laptop",
                "agent_provider": "claude-code",
                "git_branch": "main",
                "working_dir": "/home/alice/project",
            },
        )
        store.create_session(meta)
        return meta

    def test_anonymizes_session_metadata(self):
        store, tmpdir = _make_store()
        meta = self._add_attributed_session(store)
        output = os.path.join(tmpdir, "anon.json")
        args = self._make_args(store, meta.session_id, output=output)
        with patch("agent_trace.anonymize._get_home_dir", return_value="/home/alice"), \
                patch("agent_trace.anonymize._get_username", return_value="bob"), \
                patch("agent_trace.anonymize._get_hostname", return_value="bob-desktop"):
            self.assertEqual(cmd_anonymize_export(args, out=io.StringIO()), 0)

        text = Path(output).read_text()
        self.assertNotIn("alice", text)
        exported = json.loads(text)["meta"]
        self.assertEqual(exported["session_id"], meta.session_id)
        self.assertEqual(exported["command"], "run --config ~/agent.toml")
        self.assertEqual(exported["attribution"], {
            "os_user": "<user>",
            "hostname": "<hostname>",
            "agent_provider": "claude-code",
            "git_branch": "main",
            "working_dir": "~/project",
        })
        # The stored session keeps its metadata.
        self.assertEqual(
            store.load_meta(meta.session_id).attribution["os_user"], "alice"
        )

    def test_anonymizes_recorded_identity_fields_on_another_machine(self):
        store, tmpdir = _make_store()
        original = {
            "actor_id": "octocat-actor",
            "engineer_id": "eng-jdoe",
            "user_id": "uid-jdoe",
            "git_author": "Jane Doe",
            "git_author_email": "jane.doe@corp.example",
            "os_user": "jdoe-login",
            "hostname": "jdoe-laptop",
            "agent_provider": "codex",
        }
        meta = SessionMeta(attribution=original)
        store.create_session(meta)
        store.append_event(meta.session_id, TraceEvent(
            event_type=EventType.USER_PROMPT,
            session_id=meta.session_id,
            data={"prompt": " ".join(
                value for key, value in original.items() if key != "agent_provider"
            )},
        ))
        output = os.path.join(tmpdir, "anon.json")
        args = self._make_args(store, meta.session_id, output=output)
        with patch("agent_trace.anonymize._get_username", return_value="local-user"), \
                patch("agent_trace.anonymize._get_hostname", return_value="local-host"):
            self.assertEqual(cmd_anonymize_export(args, out=io.StringIO()), 0)
            args.dry_run = True
            summary = io.StringIO()
            self.assertEqual(cmd_anonymize_export(args, out=summary), 0)

        text = Path(output).read_text()
        for key, value in original.items():
            if key != "agent_provider":
                self.assertNotIn(value, text)
        exported = json.loads(text)["meta"]["attribution"]
        self.assertEqual(list(exported), list(original))
        self.assertEqual(exported, {
            "actor_id": "<user>",
            "engineer_id": "<user>",
            "user_id": "<user>",
            "git_author": "<user>",
            "git_author_email": "<email>",
            "os_user": "<user>",
            "hostname": "<hostname>",
            "agent_provider": "codex",
        })
        self.assertIn("10 username", summary.getvalue())
        self.assertIn("2 email addresses", summary.getvalue())
        self.assertIn("2 hostname", summary.getvalue())
        self.assertEqual(store.load_meta(meta.session_id).attribution, original)

    def _export_alice(self, prompt: str, *, local: tuple[str, str, str], **identity) -> tuple[str, dict]:
        """Export a session of alice on a machine with *local* home, user and host."""
        store, tmpdir = _make_store()
        attribution = {
            "git_author": "Alice Example",
            "git_author_email": "alice@corp.example",
            "os_user": "alice",
            "hostname": "alice-mbp",
            "working_dir": "/Users/alice/work/app",
            **identity,
        }
        meta = SessionMeta(attribution=attribution, command="claude --cwd /Users/alice/work/app")
        store.create_session(meta)
        for event_type, data in (
            (EventType.SESSION_START, {"cwd": "/Users/alice/work/app"}),
            (EventType.USER_PROMPT, {"prompt": prompt}),
            (EventType.TOOL_RESULT, {
                "result": "alice\nALICE-MBP\nAlice Example <alice@corp.example>\nexit_code: 0",
            }),
        ):
            store.append_event(meta.session_id, TraceEvent(
                event_type=event_type, session_id=meta.session_id, data=data,
            ))
        output = os.path.join(tmpdir, "anon.json")
        home, user, host = local
        with patch("agent_trace.anonymize._get_home_dir", return_value=home), \
                patch("agent_trace.anonymize._get_username", return_value=user), \
                patch("agent_trace.anonymize._get_hostname", return_value=host):
            args = self._make_args(store, meta.session_id, output=output)
            self.summary = io.StringIO()
            self.assertEqual(cmd_anonymize_export(args, out=self.summary), 0)
        text = Path(output).read_text()
        return text, json.loads(text)

    def test_recorded_identity_is_replaced_in_event_text_on_any_machine(self):
        for local in (
            ("/home/runner", "runner", "ci-host"),
            ("/Users/alice", "alice", "alice-mbp"),
            ("/home/alice", "alice", "alice-desktop"),
        ):
            with self.subTest(local=local):
                text, exported = self._export_alice(
                    "I'm Alice Example (alice) on alice-mbp; fix /Users/alice/work/app/x.py"
                    " and /home/alice/y.py",
                    local=local,
                )
                self.assertNotIn("alice", text.lower())
                self.assertNotIn("mbp", text.lower())
                events = [event["data"] for event in exported["events"]]
                self.assertEqual(events[0]["cwd"], "~/work/app")
                self.assertEqual(
                    events[1]["prompt"],
                    "I'm <user> (<user>) on <hostname>; fix ~/work/app/x.py and ~/y.py",
                )
                self.assertEqual(
                    events[2]["result"], "<user>\n<hostname>\n<user> <<email>>\nexit_code: 0"
                )
                self.assertEqual(exported["meta"]["attribution"]["working_dir"], "~/work/app")
                self.assertEqual(exported["meta"]["command"], "claude --cwd ~/work/app")
                self.assertIn("  5 home directory paths\n", self.summary.getvalue())

    def test_recorded_identity_after_escapes_is_replaced_in_the_export(self):
        twice = json.dumps(json.dumps("\x1b[32malice-mbp\x1b[0m\nalice"))
        text, exported = self._export_alice(
            "\x1b[32malice-mbp\x1b[0m: line1\\nalice in /HOME/ALICE. " + twice,
            local=("/home/runner", "runner", "ci-host"),
        )
        self.assertNotIn("alice", text.lower())
        self.assertEqual(
            exported["events"][1]["data"]["prompt"],
            "\x1b[32m<hostname>\x1b[0m: line1\\n<user> in ~. "
            + json.dumps(json.dumps("\x1b[32m<hostname>\x1b[0m\n<user>")),
        )

    def test_recorded_identity_leaves_other_words_alone(self):
        prompt = "malice alice_x Alicent; al is short; /home/alice2/x"
        _, exported = self._export_alice(
            prompt, local=("/home/runner", "runner", "ci-host"), user_id="al",
        )
        self.assertEqual(exported["events"][1]["data"]["prompt"], prompt)

    def test_recorded_identity_does_not_match_inside_a_marker(self):
        _, exported = self._export_alice(
            "Alice Example (user) on alice-mbp, alice@corp.example",
            local=("/home/runner", "runner", "ci-host"),
            os_user="user", user_id="email", actor_id="hostname",
        )
        self.assertEqual(
            exported["events"][1]["data"]["prompt"], "<user> (<user>) on <hostname>, <email>"
        )

    def test_local_rules_do_not_match_inside_a_recorded_marker(self):
        for local in (("/home/user", "user", "box"), ("/home/x", "xyz", "hostname")):
            with self.subTest(local=local):
                _, exported = self._export_alice(
                    "I'm Alice Example (alice) on alice-mbp", local=local,
                )
                self.assertEqual(
                    exported["events"][1]["data"]["prompt"], "I'm <user> (<user>) on <hostname>"
                )

    def test_recorded_identity_edge_values(self):
        _, exported = self._export_alice(
            "ALICE wrote it; bob and bobby; Alice (QA) and Alice QA;   .",
            local=("/home/runner", "runner", "ci-host"),
            user_id="bob", git_author="Alice (QA)", actor_id="   ",
        )
        self.assertEqual(
            exported["events"][1]["data"]["prompt"],
            "ALICE wrote it; <user> and bobby; <user> and Alice QA;   .",
        )

    def test_empty_recorded_identity_fields_are_preserved(self):
        store, _ = _make_store()
        original = {"actor_id": None, "engineer_id": "", "git_author_email": None}
        meta = SessionMeta(attribution=original)
        store.create_session(meta)
        result = AnonymizationResult()
        exported = anonymize_meta(store, meta.session_id, result)
        self.assertEqual(exported["attribution"], original)
        self.assertEqual(result.total_replacements, 0)

    def test_dry_run_counts_session_metadata(self):
        store, _ = _make_store()
        meta = self._add_attributed_session(store)
        args = self._make_args(store, meta.session_id, dry_run=True)
        out = io.StringIO()
        with patch("agent_trace.anonymize._get_home_dir", return_value="/home/alice"), \
                patch("agent_trace.anonymize._get_username", return_value="bob"), \
                patch("agent_trace.anonymize._get_hostname", return_value="bob-desktop"):
            self.assertEqual(cmd_anonymize_export(args, out=out), 0)
        self.assertIn("  2 home directory paths", out.getvalue())
        self.assertIn("  1 username", out.getvalue())
        self.assertIn("  1 hostname", out.getvalue())

    def test_metadata_markers_are_not_anonymized_again(self):
        store, tmpdir = _make_store()
        meta = self._add_attributed_session(store)
        output = os.path.join(tmpdir, "anon.json")
        args = self._make_args(store, meta.session_id, output=output)
        out = io.StringIO()
        with patch("agent_trace.anonymize._get_home_dir", return_value="/home/alice"), \
                patch("agent_trace.anonymize._get_username", return_value="user"), \
                patch("agent_trace.anonymize._get_hostname", return_value="hostname"):
            self.assertEqual(cmd_anonymize_export(args, out=out), 0)
        attribution = json.loads(Path(output).read_text())["meta"]["attribution"]
        self.assertEqual(attribution["os_user"], "<user>")
        self.assertEqual(attribution["hostname"], "<hostname>")
        self.assertIn("  1 username", out.getvalue())
        self.assertIn("  1 hostname", out.getvalue())

    def test_missing_session_returns_error(self):
        store, _ = _make_store()
        import argparse
        args = argparse.Namespace()
        args.trace_dir = str(store.base_dir)
        args.session_id = "nonexistent"
        args.anonymize_config = None
        args.output = ""
        args.dry_run = False
        out = io.StringIO()
        rc = cmd_anonymize_export(args, out=out)
        self.assertEqual(rc, 1)


# ---------------------------------------------------------------------------
# CLI: --anonymize flag registered on export
# ---------------------------------------------------------------------------

class TestAnonymizeCLIFlag(unittest.TestCase):
    def test_anonymize_flag_in_export_help(self):
        import sys
        from agent_trace.cli import main
        old_argv = sys.argv
        old_stdout = sys.stdout
        old_stderr = sys.stderr
        try:
            sys.argv = ["agent-strace", "export", "--help"]
            sys.stdout = io.StringIO()
            sys.stderr = io.StringIO()
            try:
                main()
            except SystemExit:
                pass
            output = sys.stdout.getvalue() + sys.stderr.getvalue()
        finally:
            sys.argv = old_argv
            sys.stdout = old_stdout
            sys.stderr = old_stderr
        self.assertIn("--anonymize", output)


# ---------------------------------------------------------------------------
# Rules files: a named file must be read, and the project file may be absent
# ---------------------------------------------------------------------------

_PROJECT_RULES = Path(".agent-strace/anonymize.yaml")
_E_ACUTE = chr(0xE9)


class TestRulesFiles(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from agent_trace import cli
        cls.cli = cli
        cls.parser = cli.build_parser()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(tmp.name)
        self.store = TraceStore(Path(tmp.name) / "store", redact=False)
        self.meta = _add_session(self.store, [
            {"tool_name": "Bash", "arguments": {"command": f"echo ACME Corp caf{_E_ACUTE}"}},
        ])

    def export(self, *flags):
        """Run export --anonymize and return its exit code, stdout and stderr."""
        args = self.parser.parse_args([
            "--trace-dir", str(self.store.base_dir), "export", self.meta.session_id,
            "--anonymize", *flags,
        ])
        out, err = io.StringIO(), io.StringIO()
        # The anonymizer's default output stream is bound at import time.
        with redirect_stdout(out), redirect_stderr(err), patch.object(
            self.cli, "cmd_anonymize_export", lambda args: cmd_anonymize_export(args, out),
        ):
            code = self.cli.cmd_export(args)
        return code, out.getvalue(), err.getvalue()

    def write_project_rules(self, data: bytes) -> None:
        _PROJECT_RULES.parent.mkdir(exist_ok=True)
        _PROJECT_RULES.write_bytes(data)

    def test_missing_named_file_is_refused_in_every_format(self):
        # Before, export used the project file or the built-in rules alone
        # and exited 0, without a word.
        self.write_project_rules(b"rules:\n  - pattern: 'ACME Corp'\n    replacement: '<company>'\n")
        refusal = "Error: cannot read --anonymize-config file missing.yaml: it does not exist\n"
        for flags in (("--dry-run",), (), ("--format", "ocsf"), ("--format", "atif")):
            with self.subTest(flags=flags):
                output = Path("anon.out")
                code, out, err = self.export(
                    "--anonymize-config", "missing.yaml", "--output", str(output), *flags,
                )
                self.assertEqual((code, out, err), (1, "", refusal))
                self.assertFalse(output.exists())

    def test_named_file_that_is_not_utf8_is_refused(self):
        Path("latin1.yaml").write_bytes(b"rules:\n  - pattern: 'caf\xe9'\n")
        self.assertEqual(self.export("--anonymize-config", "latin1.yaml", "--dry-run"), (
            1, "", "Error: cannot read --anonymize-config file latin1.yaml: it is not UTF-8 text\n",
        ))

    def test_named_file_without_a_usable_rule_is_refused(self):
        # Before, a typo such as "rule:", or only invalid patterns, exported
        # with the built-in rules alone.
        for name, text in (
            ("typo.yaml", "rule:\n  - pattern: 'ACME Corp'\n"),
            ("invalid.yaml", "rules:\n  - pattern: 'ACME[ Corp'\n"),
        ):
            with self.subTest(name=name):
                Path(name).write_text(text, encoding="utf-8")
                self.assertEqual(self.export("--anonymize-config", name, "--output", "anon.out"), (
                    1, "", f"Error: cannot use --anonymize-config file {name}: "
                    "it holds no rule with a valid pattern\n",
                ))
                self.assertFalse(Path("anon.out").exists())

    def test_named_file_without_anonymize_is_refused(self):
        # Before, export wrote the session as recorded, not anonymized.
        Path("rules.yaml").write_text("rules:\n  - pattern: 'ACME Corp'\n", encoding="utf-8")
        args = self.parser.parse_args([
            "--trace-dir", str(self.store.base_dir), "export", self.meta.session_id,
            "--anonymize-config", "rules.yaml", "--output", "out.json",
        ])
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = self.cli.cmd_export(args)
        self.assertEqual(
            (code, out.getvalue(), err.getvalue()),
            (1, "", "--anonymize-config requires --anonymize\n"),
        )
        self.assertFalse(Path("out.json").exists())

    def test_project_file_that_is_not_utf8_warns_once(self):
        # Before, the project rules were dropped without a message.
        self.write_project_rules(b"rules:\n  - pattern: 'caf\xe9'\n    replacement: '<cafe>'\n")
        warning = (
            f"Warning: cannot read {_PROJECT_RULES}: it is not UTF-8 text; "
            "its custom rules were not applied\n"
        )
        for flags in (("--dry-run",), ("--format", "ocsf", "--output", "anon.ocsf")):
            with self.subTest(flags=flags):
                code, out, err = self.export(*flags)
                self.assertEqual(code, 0)
                # Once, though the events and the metadata are anonymized apart.
                self.assertTrue(err.startswith(warning), err)
                self.assertEqual(err.count("Warning:"), 1)
                self.assertNotIn("custom:", out)

    def test_absent_project_file_does_not_warn(self):
        code, out, err = self.export("--dry-run")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("Anonymizing session", out)

    def test_rules_are_utf8_with_or_without_a_bom_whatever_the_locale(self):
        # read_text() used the locale's encoding, the ANSI code page on
        # Windows before Python 3.15, and kept a byte order mark.
        rules = f"rules:\n  - pattern: 'caf{_E_ACUTE}'\n    replacement: '<cafe>'\n"
        locale = patch("io.text_encoding", lambda encoding, *args: encoding or "cp1252")
        for encoding in ("utf-8", "utf-8-sig"):
            with self.subTest(encoding=encoding):
                Path("rules.yaml").write_bytes(rules.encode(encoding))
                with locale:
                    code, out, err = self.export("--anonymize-config", "rules.yaml", "--dry-run")
                self.assertEqual((code, err), (0, ""))
                self.assertIn(f"  1 custom: caf{_E_ACUTE}\n", out)

    def test_named_file_is_read_before_the_project_file(self):
        self.write_project_rules(b"rules:\n  - pattern: 'ACME Corp'\n    replacement: '<company>'\n")
        Path("rules.yaml").write_text("rules:\n  - pattern: 'echo'\n", encoding="utf-8")
        code, out, err = self.export("--anonymize-config", "rules.yaml", "--dry-run")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("  1 custom: echo\n", out)
        self.assertNotIn("ACME", out)


if __name__ == "__main__":
    unittest.main()
