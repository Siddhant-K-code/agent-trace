"""Tests for trace anonymization (issue #95)."""

import io
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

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


# ---------------------------------------------------------------------------
# _build_builtin_rules — hostname and home must match on a boundary (issue #977)
# ---------------------------------------------------------------------------

class TestBuiltinHostAndHomeBoundaries(unittest.TestCase):
    """The exporting machine's hostname and home-directory rules must match on
    a word / path boundary, the way #973's recorded-identity rules do, instead
    of matching inside a longer word or a longer path.
    """

    def _apply(self, text: str, *, hostname: str = "", home: str = "/no/such/home") -> str:
        # Username off so only the rule under test runs; home set to something
        # that never appears in the text unless a home case is being checked.
        with patch("agent_trace.anonymize._get_hostname", return_value=hostname), \
                patch("agent_trace.anonymize._get_home_dir", return_value=home), \
                patch("agent_trace.anonymize._get_username", return_value=""):
            rules = _build_builtin_rules()
        return _apply_rules_to_string(text, rules, AnonymizationResult())

    # --- hostname -----------------------------------------------------------

    def test_hostname_not_matched_inside_a_longer_word(self):
        # host "mail" must not turn "the mailbox" into "the <hostname>box".
        self.assertEqual(self._apply("the mailbox", hostname="mail"), "the mailbox")

    def test_hostname_only_whole_runs_replaced(self):
        # host "db1" matches "db1" alone but not "db10" or "mydb1x".
        self.assertEqual(
            self._apply("db1 and db10 and mydb1x", hostname="db1"),
            "<hostname> and db10 and mydb1x",
        )

    def test_hostname_still_replaced_on_its_own_and_next_to_punctuation(self):
        self.assertEqual(self._apply("mail", hostname="mail"), "<hostname>")
        self.assertEqual(self._apply("(mail)", hostname="mail"), "(<hostname>)")
        self.assertEqual(self._apply("mail:", hostname="mail"), "<hostname>:")
        # Hostnames are case-insensitive, like #973's recorded hostname rule.
        self.assertEqual(self._apply("MAIL", hostname="mail"), "<hostname>")

    # --- home directory -----------------------------------------------------

    def test_home_not_matched_inside_a_longer_path(self):
        # home "/Users/alice" must not turn ".../alice2/..." into "~2/...".
        self.assertEqual(
            self._apply("open /Users/alice2/notes.txt", home="/Users/alice"),
            "open /Users/alice2/notes.txt",
        )

    def test_home_still_replaced_at_its_boundaries(self):
        self.assertEqual(self._apply("/Users/alice", home="/Users/alice"), "~")
        self.assertEqual(self._apply("/Users/alice/x", home="/Users/alice"), "~/x")
        self.assertEqual(self._apply('"/Users/alice"', home="/Users/alice"), '"~"')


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


if __name__ == "__main__":
    unittest.main()
