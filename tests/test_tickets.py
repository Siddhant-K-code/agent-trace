"""Tests for ticket IDs read at session start."""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

try:
    from _no_telemetry import without_telemetry
except ImportError:  # pragma: no cover - run as a package module
    from tests._no_telemetry import without_telemetry

import agent_trace
from agent_trace.cli import main
from agent_trace.hooks import handle_session_start, handle_user_prompt, hook_main
from agent_trace.models import SessionMeta
from agent_trace.replay import list_sessions
from agent_trace.store import TraceStore
from agent_trace.ticket_match import find_ids
from agent_trace.tickets import (
    MAX_PATTERN_CHARS,
    MAX_PATTERNS,
    MAX_TICKET_CHARS,
    MAX_TICKETS,
    env_tickets,
    find_tickets,
    load_patterns,
)
from agent_trace.validation import validate_trace_directory

SRC_ROOT = Path(agent_trace.__file__).resolve().parent.parent
NATIVE_ID = "3f2a9c1e-5b7d-4e8f-9a0b-1c2d3e4f5a6b"


def _env(*ids):
    return [{"id": i, "source": "env"} for i in ids]


class TicketCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        env = patch.dict(os.environ, {"AGENT_TRACE_DIR": tmp.name})
        env.start()
        self.addCleanup(env.stop)
        for name in ("AGENT_STRACE_TICKET", "AGENT_TRACE_REDACT"):
            os.environ.pop(name, None)
        self.store = TraceStore(tmp.name)

    def start(self, tickets, source="startup"):
        if tickets is None:
            os.environ.pop("AGENT_STRACE_TICKET", None)
        else:
            os.environ["AGENT_STRACE_TICKET"] = tickets
        handle_session_start({"session_id": NATIVE_ID, "source": source})
        return self.meta()

    def meta(self):
        return self.store.load_meta(NATIVE_ID[:16])

    def run_cli(self, *argv):
        out = io.StringIO()
        with patch.object(sys, "argv", ["agent-strace", "--trace-dir", str(self.dir), *argv]), \
                contextlib.redirect_stdout(out):
            try:
                code = main()
            except SystemExit as exc:
                code = exc.code
        self.assertFalse(code)
        return out.getvalue()


class TestEnvTickets(TicketCase):
    def read(self, value):
        os.environ["AGENT_STRACE_TICKET"] = value
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            return env_tickets(), err.getvalue()

    def test_splits_trims_and_keeps_each_id_once(self):
        for value, ids in {
            "PAY-1432": ["PAY-1432"],
            " PAY-1432 , org/repo#12,, REQ 7 ": ["PAY-1432", "org/repo#12", "REQ 7"],
            "PAY-1,pay-1,PAY-1": ["PAY-1"],
            "": [],
            " , ": [],
        }.items():
            with self.subTest(value):
                self.assertEqual(self.read(value), (_env(*ids), ""))

    def test_skips_ids_that_cannot_be_used(self):
        long = "X" * (MAX_TICKET_CHARS + 1)
        for bad in (long, "PAY\n1", "PAY-\udcff"):
            with self.subTest(bad[:8]), patch.object(os, "environ", {"AGENT_STRACE_TICKET": f"{bad},PAY-2"}):
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    self.assertEqual(env_tickets(), _env("PAY-2"))
                self.assertIn("AGENT_STRACE_TICKET: skipped 1 ID(s)", err.getvalue())
                self.assertNotIn(bad, err.getvalue())

    def test_keeps_the_first_ids(self):
        ids = [f"PAY-{n}" for n in range(MAX_TICKETS + 3)]
        tickets, err = self.read(",".join(ids))
        self.assertEqual(tickets, _env(*ids[:MAX_TICKETS]))
        self.assertIn(f"kept the first {MAX_TICKETS} of {MAX_TICKETS + 3} IDs", err)


class TestSessionTickets(TicketCase):
    def test_session_start_stores_them(self):
        self.assertEqual(self.start("PAY-1,PAY-2").tickets, _env("PAY-1", "PAY-2"))
        handle_user_prompt({"session_id": NATIVE_ID, "prompt": "hi"})
        report = validate_trace_directory(self.dir / NATIVE_ID[:16])
        self.assertEqual([f.code for f in report.findings if "schema" in f.code], [])

    def test_a_session_whose_first_hook_is_a_prompt_stores_them(self):
        os.environ["AGENT_STRACE_TICKET"] = "PAY-1"
        handle_user_prompt({"session_id": NATIVE_ID, "prompt": "hi"})
        self.assertEqual(self.meta().tickets, _env("PAY-1"))

    def test_resume_keeps_them_and_adds_new_ones(self):
        self.start("PAY-1")
        self.assertEqual(self.start(None, "resume").tickets, _env("PAY-1"))
        self.assertEqual(self.start("pay-1,PAY-2", "resume").tickets, _env("PAY-1", "PAY-2"))
        self.assertEqual(self.start("PAY-3", "compact").tickets, _env("PAY-1", "PAY-2", "PAY-3"))

    def test_a_resume_keeps_the_first_ids(self):
        first = [f"PAY-{n}" for n in range(MAX_TICKETS - 1)]
        self.start(",".join(first))
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            tickets = self.start("REQ-1,REQ-2,REQ-3", "resume").tickets
        self.assertEqual(tickets, _env(*first, "REQ-1"))
        self.assertIn(f"kept the first {MAX_TICKETS} of {MAX_TICKETS + 2} IDs", err.getvalue())

    def test_a_resume_does_not_add_a_redacted_id_again(self):
        secret = "ghp_" + "a1B2" * 9
        self.start("PAY-1")
        for _ in range(3):
            meta = self.start(f"PAY-1,{secret}", "resume")
        self.assertEqual(meta.tickets, _env("PAY-1", "[REDACTED:github-token]"))
        self.assertTrue(meta.redacted)

    def test_a_resume_compares_raw_ids_without_redaction(self):
        os.environ["AGENT_STRACE_NO_REDACT"] = "1"
        self.addCleanup(os.environ.pop, "AGENT_STRACE_NO_REDACT", None)
        ids = ["ghp_" + "a1B2" * 9, "ghp_" + "c3D4" * 9]
        self.start(ids[0])
        self.assertEqual(self.start(",".join(ids), "resume").tickets, _env(*ids))

    def test_a_meta_whose_tickets_are_empty_can_be_changed(self):
        self.start(None)
        path = self.dir / NATIVE_ID[:16] / "meta.json"
        for value in (None, 0, "", False, []):
            with self.subTest(value):
                path.write_text(json.dumps({**json.loads(path.read_text()), "tickets": value}))
                self.assertNotIn("tickets", json.loads(self.meta().to_json()))
                self.assertEqual(self.start("PAY-1", "resume").tickets, _env("PAY-1"))

    def test_a_session_without_tickets_is_written_as_before(self):
        # Evidence digests cover the text of meta.json.
        self.start(None)
        self.assertNotIn("tickets", json.loads((self.dir / NATIVE_ID[:16] / "meta.json").read_text()))

    def test_a_secret_is_redacted(self):
        self.store.redact = True
        self.store.create_session(SessionMeta(session_id="s1", tickets=_env("ghp_" + "a1B2" * 9)))
        text = (self.dir / "s1" / "meta.json").read_text()
        self.assertNotIn("ghp_", text)

    def test_record_stores_them(self):
        result = subprocess.run(
            [sys.executable, "-m", "agent_trace.cli", "--trace-dir", str(self.dir),
             "record", "--quiet", "--", sys.executable, "-c", "pass"],
            input=b"", capture_output=True, timeout=60,
            env=without_telemetry({
                **os.environ, "AGENT_STRACE_TICKET": "PAY-1", "PYTHONPATH": str(SRC_ROOT),
            }),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([m.tickets for m in self.store.list_sessions()], [_env("PAY-1")])


def _quiet(call, *args, **kwargs):
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        return call(*args, **kwargs), err.getvalue()


class TestLoadPatterns(TicketCase):
    def load(self, text, name=".agent-strace.yaml"):
        (self.dir / name).write_text(text, encoding="utf-8")
        return _quiet(load_patterns, self.dir)

    def test_yaml_forms(self):
        both = [r"PAY-\d+", r"REQ \d+"]
        for text, patterns in {
            "tickets:\n  patterns:\n    - 'PAY-\\d+'\n    - 'REQ \\d+'\n": both,
            # The items may have the indent of the key.
            "tickets:\n  patterns:\n  - 'PAY-\\d+'\n  - 'REQ \\d+'\nreview:\n  fail_on: x\n": both,
            "tickets:\n  patterns: ['PAY-\\d+', \"REQ \\\\d+\"]  # two\n": both,
            "tickets:\n  patterns: [ PAY-\\d+ , 'REQ \\d+', ]\n": both,
            'tickets:\n  patterns:\n    - "PAY-\\d+"\n    - "REQ \\\\d+"\n': both,
            "capture:\n  tool_error_chars: 300\n\"tickets\":\r\n  'patterns': PAY-\\d+  # one\r\n": both[:1],
            "tickets:\n  # which\n  patterns:\n\n    # Jira\n    - PAY-[0-9]+  # all\n": ["PAY-[0-9]+"],
            "tickets:\n  patterns: '[A-Z][A-Z0-9]+-\\d+'\n": [r"[A-Z][A-Z0-9]+-\d+"],
            "tickets:\n  patterns:\n    - 'issue #\\d+'\n    - 'it''s'\n": [r"issue #\d+", "it's"],
            "tickets:\n  patterns: 'issue #\\d+' # one\n": [r"issue #\d+"],
            "tickets:\n  other:\n    - 'X'\n  patterns:\n    - 'Y'\n": ["Y"],
            "tickets:\n  patterns:\n    - 'Y'\n  other:\n    - 'X'\n": ["Y"],
            "tickets:\n  patterns: []\n": [],
            "tickets:\n  patterns:\n": [],
            "tickets:\n  other: x\n": [],
            "review:\n  patterns: 'X'\n": [],
            "patterns: 'X'\n": [],
            "": [],
        }.items():
            with self.subTest(text):
                self.assertEqual(self.load(text), (patterns, ""))

    def test_a_form_that_is_not_read_is_reported(self):
        for value in (
            # YAML reads these as a list, a comment and a mapping.
            " [A-Z][A-Z0-9]+-\\d+", "\n    - [A-Z]+-\\d+", "\n    - #\\d+", "\n    - PAY: x",
            " ['PAY-\\d+'", " ['A'] x", " 'PAY", "\n    - 'A' x", " &a 'PAY'", " |\n    PAY", "\n    a: b", " 'A'\n    - 'B'",
        ):
            with self.subTest(value):
                patterns, err = self.load(f"tickets:\n  patterns:{value}\n")
                self.assertEqual(patterns, [])
                self.assertEqual(err, (
                    "agent-strace: tickets.patterns in .agent-strace.yaml must be a list of patterns,"
                    " each in single quotes\n"
                ))

    def test_a_long_line_is_read_quickly(self):
        spaces = " " * 200_000
        start = time.monotonic()
        for value in (
            f"A{spaces}B", f"A{spaces}# x", f"[A{spaces}B]", f"[A{spaces}", f"['A'{spaces}B]",
            f"'A'{spaces}B", f"[{spaces}", f"[]{spaces}B", "'" * 200_001, "[" + "A," * 100_000,
        ):
            self.load(f"tickets:\n  patterns: {value}\n")
        # Took minutes when each space was tried as the end of the value.
        self.assertLess(time.monotonic() - start, 10)

    def test_json(self):
        for text, patterns in {
            r'{"tickets": {"patterns": ["PAY-\\d+", "X"]}}': [r"PAY-\d+", "X"],
            r'{"tickets": {"patterns": "PAY-\\d+"}}': [r"PAY-\d+"],
            '{"tickets": {"patterns": null}}': [],
            '{"tickets": []}': [],
            "{": [],
        }.items():
            with self.subTest(text):
                self.assertEqual(self.load(text, ".agent-strace.json"), (patterns, ""))
        for value in ("5", "[5]", "{}"):
            with self.subTest(value):
                patterns, err = self.load(f'{{"tickets": {{"patterns": {value}}}}}', ".agent-strace.json")
                self.assertEqual(patterns, [])
                self.assertIn("must be a list of patterns", err)

    def test_limits(self):
        long = "X" * (MAX_PATTERN_CHARS + 1)
        patterns, err = self.load(json.dumps({"tickets": {"patterns": ["", long, "A"]}}), ".agent-strace.json")
        self.assertEqual(patterns, ["A"])
        self.assertIn("skipped 2 pattern(s)", err)
        many = [f"A{n}" for n in range(MAX_PATTERNS + 2)]
        patterns, err = self.load(json.dumps({"tickets": {"patterns": many}}), ".agent-strace.json")
        self.assertEqual(patterns, many[:MAX_PATTERNS])
        self.assertIn(f"used the first {MAX_PATTERNS} of {MAX_PATTERNS + 2} patterns", err)

    def test_the_example_in_the_docs(self):
        docs = (SRC_ROOT.parent / "docs" / "commands.md").read_text(encoding="utf-8")
        example = docs[docs.index("```yaml\ntickets:") + len("```yaml\n"):]
        self.assertEqual(self.load(example[:example.index("```")]), ([r"PAY-\d+", r"REQ-\d{4}"], ""))


class TestFindTickets(unittest.TestCase):
    def test_finds_ids_in_the_order_of_the_text(self):
        for patterns, text, ids in (
            ([r"PAY-\d+"], "feature/PAY-1432-refunds", ["PAY-1432"]),
            ([r"REQ-\d+", r"PAY-\d+"], "PAY-2, REQ-7 and PAY-2 (see PAY-1).", ["PAY-2", "REQ-7", "PAY-1"]),
            ([r"PAY-\d+", r"[A-Z]+-\d+"], "PAY-2_x", ["PAY-2"]),
            ([r"(?i)pay-\d+"], "fix/pay-14", ["pay-14"]),
            ([r"#(\d+)"], "closes #12", ["#12"]),
            # Part of a longer word or number.
            ([r"PAY-\d{4}"], "PAY-14320 XPAY-1432 PAY-1432b", []),
            ([r"\d*"], "none", []),
        ):
            with self.subTest(text):
                self.assertEqual(find_ids(patterns, text), (ids, []))

    def test_a_pattern_that_is_not_valid_leaves_the_others(self):
        tickets, err = _quiet(find_tickets, ["(", r"PAY-\d+"], "PAY-1 \u00e9\ud800", "prompt")
        self.assertEqual(tickets, [{"id": "PAY-1", "source": "prompt"}])
        self.assertIn("tickets.patterns: pattern 1 is not a valid regular expression: ", err)

    def test_skips_ids_that_cannot_be_used(self):
        tickets, err = _quiet(find_tickets, [r"X+", r"A\sB"], "X" * (MAX_TICKET_CHARS + 1) + " A\nB X", "branch")
        self.assertEqual(tickets, [{"id": "X", "source": "branch"}])
        self.assertIn("tickets.patterns: branch: skipped 2 ID(s) longer than", err)

    def test_a_pattern_that_takes_too_long_is_stopped(self):
        with patch("agent_trace.tickets.MATCH_TIMEOUT", 0.5):
            tickets, err = _quiet(find_tickets, [r"(\w+)+-\d"], "a" * 60, "prompt")
        self.assertEqual(tickets, [])
        self.assertEqual(err, "agent-strace: tickets.patterns: stopped looking in the prompt after 0.5 seconds\n")

    def test_no_python_to_run(self):
        for executable in ("", None, "/missing/python"):
            with self.subTest(executable), patch.object(sys, "executable", executable):
                tickets, err = _quiet(find_tickets, ["PAY"], "PAY", "branch")
                self.assertEqual(tickets, [])
                self.assertEqual(err, "agent-strace: tickets.patterns: could not look in the branch\n")


class TestPatternTickets(TicketCase):
    """Sessions of an agent that works in a repository with patterns."""

    def setUp(self):
        super().setUp()
        repo = tempfile.TemporaryDirectory()
        self.addCleanup(repo.cleanup)
        self.repo = Path(repo.name).resolve()
        (self.repo / ".agent-strace.yaml").write_text("tickets:\n  patterns:\n    - '(PAY|REQ)-\\d+'\n")
        self.git("init", "-q")
        self.git("-c", "user.name=t", "-c", "user.email=t@example.com",
                 "commit", "-q", "--allow-empty", "-m", "x")
        self.git("checkout", "-q", "-b", "fix/PAY-1432-refunds")
        for name in ("AGENT_STRACE_ENDPOINT", "AGENT_STRACE_NO_REDACT"):
            os.environ.pop(name, None)

    def git(self, *argv):
        # The user's own git settings, such as signing or hooks, must not matter.
        env = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
        subprocess.run(["git", *argv], cwd=self.repo, check=True, capture_output=True, env=env)

    def begin(self, source="startup"):
        handle_session_start({"session_id": NATIVE_ID, "source": source, "cwd": str(self.repo)})
        return self.pairs()

    def prompt(self, text):
        handle_user_prompt({"session_id": NATIVE_ID, "prompt": text, "cwd": str(self.repo)})
        return self.pairs()

    def pairs(self):
        return [(ticket["id"], ticket["source"]) for ticket in self.meta().tickets]

    def test_the_branch_and_the_first_prompt_add_tickets(self):
        os.environ["AGENT_STRACE_TICKET"] = "OPS-9"
        start = [("OPS-9", "env"), ("PAY-1432", "branch")]
        self.assertEqual(self.begin(), start)
        first = [*start, ("REQ-7", "prompt")]
        self.assertEqual(self.prompt("Do REQ-7 for pay-1432 and PAY-1432"), first)
        self.assertEqual(self.prompt("Now REQ-8"), first)
        report = validate_trace_directory(self.dir / NATIVE_ID[:16])
        self.assertEqual([f.code for f in report.findings if "schema" in f.code], [])

    def test_a_ticket_keeps_its_first_source(self):
        os.environ["AGENT_STRACE_TICKET"] = "pay-1432"
        self.begin()
        self.assertEqual(self.prompt("PAY-1432"), [("pay-1432", "env")])

    def test_a_session_whose_first_hook_is_a_prompt(self):
        self.assertEqual(self.prompt("REQ-7"), [("PAY-1432", "branch"), ("REQ-7", "prompt")])

    def test_a_resume_reads_the_branch_again_but_no_other_prompt(self):
        self.begin()
        self.prompt("hi")
        self.git("checkout", "-q", "-b", "REQ-2")
        resumed = [("PAY-1432", "branch"), ("REQ-2", "branch")]
        self.assertEqual(self.begin("resume"), resumed)
        self.assertEqual(self.prompt("REQ-7"), resumed)

    def test_a_prompt_that_the_app_wrote_is_not_the_first(self):
        self.begin()
        self.prompt("This is an app-generated request for a suggested next user message. REQ-6")
        self.assertEqual(self.prompt("REQ-7"), [("PAY-1432", "branch"), ("REQ-7", "prompt")])

    def test_no_branch(self):
        self.git("checkout", "-q", "--detach")
        (self.repo / ".agent-strace.yaml").write_text("tickets:\n  patterns: '[A-Z]+'\n")
        self.assertEqual(self.begin(), [])

    def test_a_secret_is_not_searched(self):
        self.begin()
        self.assertEqual(
            self.prompt("Bearer a1b2-REQ-55-c3d4 for REQ-7"), [("PAY-1432", "branch"), ("REQ-7", "prompt")],
        )

    def test_without_patterns_nothing_is_searched(self):
        (self.repo / ".agent-strace.yaml").write_text("capture:\n  tool_error_chars: 300\n")
        with patch("agent_trace.tickets.find_tickets") as find:
            self.begin()
            self.assertEqual(self.prompt("REQ-7"), [])
        find.assert_not_called()

    def test_a_remote_collector_gets_no_prompt_tickets(self):
        os.environ["AGENT_STRACE_ENDPOINT"] = "http://127.0.0.1:9"
        with patch("agent_trace.server.send_event_to_endpoint"), \
                patch("agent_trace.server.send_session_meta_to_endpoint") as sent:
            self.begin()
            self.assertEqual(self.prompt("REQ-7"), [("PAY-1432", "branch")])
        self.assertEqual(sent.call_args.args[0].tickets, [{"id": "PAY-1432", "source": "branch"}])

    def test_metadata_only_capture_takes_nothing_from_the_prompt(self):
        for event in ("session-start", "user-prompt"):
            payload = json.dumps({"session_id": NATIVE_ID, "cwd": str(self.repo), "prompt": "REQ-7"})
            with patch("sys.stdin", io.StringIO(payload)), contextlib.redirect_stdout(io.StringIO()):
                _quiet(hook_main, ["--metadata-only", event])
        self.assertEqual(self.pairs(), [("PAY-1432", "branch")])

    def test_record_reads_the_branch(self):
        result = subprocess.run(
            [sys.executable, "-m", "agent_trace.cli", "--trace-dir", str(self.dir),
             "record", "--quiet", "--", sys.executable, "-c", "pass"],
            input=b"", capture_output=True, timeout=60, cwd=self.repo,
            env=without_telemetry({**os.environ, "PYTHONPATH": str(SRC_ROOT)}),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            [m.tickets for m in self.store.list_sessions()], [[{"id": "PAY-1432", "source": "branch"}]],
        )


class TestListTicket(TicketCase):
    def setUp(self):
        super().setUp()
        for session_id, tickets in {
            "one": _env("PAY-1432"),
            "both": _env("PAY-7", "pay-1432"),
            "longer": _env("PAY-14320"),
            "none": [],
            "odd": "PAY-1432",
            "odder": [None, "PAY-1432", {"id": 5}, {"source": "env"}],
        }.items():
            self.store.create_session(SessionMeta(session_id=session_id, tickets=tickets))

    def listed(self, ticket=None):
        buffer = io.StringIO()
        list_sessions(self.store, out=buffer, ticket=ticket)
        out = buffer.getvalue()
        return out, {name for name in ("one", "both", "longer", "none", "odd", "odder")
                     if any(line.split()[:1] == [name] for line in out.splitlines())}

    def test_lists_the_sessions_of_a_ticket(self):
        for ticket in ("PAY-1432", "pay-1432", " PAY-1432 "):
            with self.subTest(ticket):
                out, names = self.listed(ticket)
                self.assertEqual(names, {"one", "both"})
                self.assertIn("2 session(s)", out)
                self.assertIn("Ticket: ", out)

    def test_lists_nothing_for_an_unknown_ticket(self):
        for ticket in ("PAY-1", "", "env"):
            with self.subTest(ticket):
                self.assertEqual(self.listed(ticket)[0], "No traces found.\n")

    def test_the_flag_sets_the_ticket(self):
        with patch("agent_trace.cli.list_sessions") as listed:
            self.run_cli("list", "--ticket", "PAY-1432")
        self.assertEqual(listed.call_args.kwargs, {"tenant_id": None, "ticket": "PAY-1432", "loaded": None})

    def test_lists_every_session_without_the_flag(self):
        out, names = self.listed()
        self.assertEqual(len(names), 6)
        self.assertNotIn("Ticket: ", out)


if __name__ == "__main__":
    unittest.main()
