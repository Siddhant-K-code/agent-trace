"""Pure fixture checks for OpenCode background completions. No jobs run."""

from __future__ import annotations

from dataclasses import replace
import unittest

try:
    import _no_telemetry  # noqa: F401
except ImportError:  # pragma: no cover
    from tests import _no_telemetry  # noqa: F401

from agent_trace.models import EventType, TraceEvent
from agent_trace.opencode_shell import completion_data, shell_evidence, shell_ref


class TestShellEvidence(unittest.TestCase):
    def setUp(self):
        self.payload = {"session_id": "ses_example", "shell_id": "sh_001"}
        self.call = TraceEvent(EventType.TOOL_CALL, timestamp=1, data={"tool_name": "shell"})
        self.ack = TraceEvent(EventType.TOOL_RESULT, timestamp=2, parent_id=self.call.event_id, data={
            "provider": "opencode", "tool_name": "shell", "background_shell": True,
            "opencode_shell_ref": shell_ref(self.payload), "result": "Exit code 0",
        })

    def receipt(self, **overrides):
        data = completion_data({
            **self.payload, "state": "completed", "exit_code": 0, "completed_ms": 3000,
            "output": "ignored", **overrides,
        })
        return TraceEvent(EventType.SHELL_COMPLETION, timestamp=4, parent_id=self.call.event_id, data=data)

    def evidence(self, *receipts, before=None):
        return shell_evidence([self.call, self.ack, *receipts], before=before)[0]

    def test_wrong_session_signal_and_cutoff(self):
        done = self.receipt()
        self.assertNotIn("output", done.data)
        self.assertEqual(self.evidence(done, done, before=3.1).outcome, ("passed", 0, ""))
        for cutoff in (2.5, 3.0, float("nan")):
            self.assertEqual(self.evidence(done, before=cutoff).outcome[0], "unknown")
        for invalid in (
            replace(done, session_id="other"), replace(done, parent_id="other"),
            self.receipt(session_id="other"), self.receipt(shell_id="other"),
            self.receipt(exit_code=False), self.receipt(completed_ms=1),
            self.receipt(state="cancelled"), self.receipt(exit_code=None),
        ):
            with self.subTest(data=invalid.data):
                self.assertEqual(self.evidence(invalid).outcome[0], "unknown")
        self.assertEqual(self.evidence(self.receipt(interrupted=True, exit_code=None)).outcome[0], "failed")
        self.assertEqual(self.evidence(self.receipt(state="error", exit_code=None)).outcome[0], "failed")

    def test_conflicting_receipts_and_ambiguous_launches(self):
        done = self.receipt()
        self.assertEqual(self.evidence(done, self.receipt(exit_code=2)).outcome[0], "unknown")
        second = replace(self.call, event_id="a" * 12)
        events = [self.call, self.ack, second, replace(self.ack, parent_id=second.event_id), done]
        self.assertEqual([job.outcome[0] for job in shell_evidence(events).values()], ["unknown", "unknown"])
        self.assertEqual(shell_evidence([self.call, self.ack, self.ack, done]), {})
        self.assertEqual(shell_evidence([self.call, replace(self.ack, data={"tool_name": "shell"}), done]), {})

    def test_two_sessions_sharing_a_trace_prefix_get_distinct_references(self):
        first = shell_ref({**self.payload, "session_id": "ses_123456789012a"})
        second = shell_ref({**self.payload, "session_id": "ses_123456789012b"})
        self.assertNotEqual(first, second)
        for invalid in ("", [], "unsafe data", "a" * 129):
            self.assertEqual(shell_ref({**self.payload, "shell_id": invalid}), "")
