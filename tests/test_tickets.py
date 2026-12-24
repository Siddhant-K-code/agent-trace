"""Tests for ticket IDs read at session start."""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

try:
    from _no_telemetry import without_telemetry
except ImportError:  # pragma: no cover - run as a package module
    from tests._no_telemetry import without_telemetry

import agent_trace
from agent_trace.cli import main
from agent_trace.hooks import handle_session_start, handle_user_prompt
from agent_trace.models import SessionMeta
from agent_trace.replay import list_sessions
from agent_trace.store import TraceStore
from agent_trace.tickets import MAX_TICKET_CHARS, MAX_TICKETS, env_tickets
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
        self.assertEqual(listed.call_args.kwargs, {"tenant_id": None, "ticket": "PAY-1432"})

    def test_lists_every_session_without_the_flag(self):
        out, names = self.listed()
        self.assertEqual(len(names), 6)
        self.assertNotIn("Ticket: ", out)


if __name__ == "__main__":
    unittest.main()
