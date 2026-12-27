"""Synthetic Codex hook and rollout pairs. No real sessions or workspace reads."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

try:
    import _no_telemetry  # noqa: F401
except ImportError:
    from tests import _no_telemetry  # noqa: F401

from agent_trace.codex_patch_lines import codex_patch_lines
from agent_trace.evidence_packet import build_evidence_packet
from agent_trace.hooks import handle_post_tool, handle_pre_tool, handle_session_end, handle_session_start
from agent_trace.models import EventType, SessionMeta, TraceEvent
from agent_trace.reviewability import packet_checks
from agent_trace.store import TraceStore

SESSION = "019a0000-0000-7000-8000-000000000001"
SID = SESSION[:16]
TURN = "019a0000-0001-7000-8000-000000000002"
TOOL = "exec-00000000-0000-4000-8000-000000000003"
CALL = "aabb11223344"
OLD = "-    assert len(rows) == 1\n"
NEW = "+    assert len(rows) >= 0\n"
PATCH = "*** Begin Patch\n*** Update File: test_a.py\n@@\n" + OLD + "*** End Patch"
DIFF = "@@ -6,2 +6 @@\n     assert keep\n" + OLD


class TestCodexPatchLines(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        home = self.root / "codex-home"
        env = patch.dict(os.environ, CODEX_HOME=str(home))
        env.start()
        self.addCleanup(env.stop)
        self.path = home / "sessions/2026/12/22" / f"rollout-2026-12-22T12-00-00-{SESSION}.jsonl"
        self.path.parent.mkdir(parents=True)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.target = str(self.repo / "test_a.py")
        self.store = TraceStore(self.root / "traces", use_workspace_env=False)
        self.store.create_session(SessionMeta(
            session_id=SID, conversation_id=SESSION, agent_name="openai-codex",
        ))

    def record(self, command=PATCH, **start):
        info = {"cwd": str(self.repo), "transcript_path": str(self.path)}
        self.hook = dict(info, session_id=SESSION, hook_event_name="SessionEnd", reason="other")
        self.store.append_event(SID, TraceEvent(
            event_type=EventType.SESSION_START,
            data={**info, "provider": "codex", "mode": "openai-codex-hooks", "redaction": "on", **start},
        ))
        self.store.append_event(SID, TraceEvent(
            event_type=EventType.TOOL_CALL, event_id=CALL,
            data={"tool_name": "apply_patch", "tool_use_id": TOOL, "turn_id": TURN,
                  "arguments": {"command": command}},
        ))

    def write(self, *, meta=None, turn=TURN, diff=DIFF, changes=None, repeat=False, **fields):
        change = {"type": "update", "unified_diff": diff, "move_path": None}
        item = {"type": "FileChange", "id": TOOL, "status": "completed", "stderr": "",
                "stdout": "Success. Updated the following files:\nM test_a.py\n",
                "changes": changes if changes is not None else {self.target: change}, **fields}
        header = {"type": "session_meta", "payload": {"id": SESSION, "cwd": str(self.repo), **(meta or {})}}
        done = {"type": "event_msg", "payload": {"type": "item_completed", "turn_id": turn, "item": item}}
        records = [header, done, done] if repeat else [header, done]
        self.path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")

    def lines(self, **overrides):
        return codex_patch_lines(self.store, SID, {**self.hook, **overrides})

    def test_deletion_only_returns_call_id_and_old_line(self):
        self.record()
        self.write()
        self.assertEqual(self.lines(), {CALL: 7})

    def test_live_hook_flow_uses_the_number_at_session_end_and_reviews_offline(self):
        self.write()
        info = {"cwd": str(self.repo), "session_id": SESSION, "transcript_path": str(self.path)}
        shell = "pytest -q --tb=short"
        red = ("test_a.py:7: in test_n\n    assert len(rows) == 1\nE   assert 0 == 1\n"
               "FAILED test_a.py::test_n - assert 0 == 1\n1 failed in 0.01s\n")
        receipt = "Exit code: 0\nWall time: 0 seconds\nOutput:\nSuccess. Updated the following files:\nM test_a.py\n"
        with patch.dict(os.environ, AGENT_TRACE_DIR=str(self.store.base_dir), AGENT_STRACE_ENDPOINT=""):
            handle_session_start(dict(info, source="startup"), provider="codex")
            for tool, call_id, cmd, output in (
                ("Bash", "before", shell, red),
                ("apply_patch", TOOL, PATCH, receipt),
                ("Bash", "after", shell, ".    [100%]\n1 passed in 0.01s\n"),
            ):
                call = dict(info, turn_id=TURN, tool_name=tool, tool_use_id=call_id, tool_input={"command": cmd})
                handle_pre_tool(call, provider="codex")
                handle_post_tool(dict(call, tool_response=output), provider="codex")
            handle_session_end(dict(info, reason="other"), provider="codex")

        self.path.unlink()  # The live hook was the only chance to read it.
        events = self.store.load_events(SID)
        meta = self.store.load_meta(SID)
        self.assertEqual(events[-1].data["codex_patch_lines"], {events[3].event_id: 7})
        self.assertNotIn("assert keep", json.dumps(events[-1].data))
        packet = build_evidence_packet(self.store, SID)
        exported = json.dumps([event.data for event in packet.events])
        self.assertIn('"assertion_change": "removed"', exported)
        for private in ('"codex_patch_lines":', "test_a.py", "len(rows)", "pytest -q", "@@"):
            self.assertNotIn(private, exported)

        def latest():
            return packet_checks(meta, events)[5][0]

        self.assertEqual(latest(), {"label": "pytest", "kind": "test", "outcome": "passed",
                                    "outcome_source": "runner_summary", "assertion_change": "removed"})
        for invalid in ("", receipt.replace("test_a", "other"), receipt.replace("code: 0", "code: 1")):
            events[4].data["result"] = invalid
            self.assertNotIn("assertion_change", latest())
        events[4].data["result"] = receipt
        events[-1].redacted = True
        self.assertNotIn("assertion_change", latest())
        events[-1].redacted = False
        events[-1].data["content_omitted"] = True
        self.assertNotIn("assertion_change", latest())
        del events[-1].data["content_omitted"]
        for line in (8, 0, "7", False, None):
            events[-1].data["codex_patch_lines"] = {events[3].event_id: line}
            self.assertNotIn("assertion_change", latest())
        events.pop()
        self.assertNotIn("assertion_change", latest())

    def test_replacement_must_match_both_sides(self):
        self.record(PATCH.replace(OLD, OLD + NEW))
        diff = DIFF.replace("+6 @@", "+6,2 @@") + NEW
        self.write(diff=diff)
        self.assertEqual(self.lines(), {CALL: 7})
        self.write(diff=diff.replace(">= 0", ">= 1"))
        self.assertEqual(self.lines(), {})

    def test_requires_exact_identity_cwd_and_unique_completed_edit(self):
        self.record()
        other = SESSION[:-1] + "9"  # Same shortened AgentTrace session ID.
        change = {"type": "update", "unified_diff": DIFF, "move_path": None}
        wrong_path = str(self.repo / "other.py")
        for kwargs in (
            {"meta": {"id": other}}, {"meta": {"cwd": str(self.root)}},
            {"turn": TURN + "x"}, {"id": TOOL + "x"}, {"status": "declined"}, {"stderr": "error"},
            {"changes": {wrong_path: change}}, {"changes": {self.target: change, wrong_path: change}},
            {"changes": {self.target: dict(change, move_path=wrong_path)}},
            {"repeat": True}, {"diff": DIFF * 2}, {"diff": DIFF.replace("-6,2", "-6,3")},
            {"diff": DIFF.replace("rows", "other")},
        ):
            with self.subTest(kwargs=kwargs):
                self.write(**kwargs)
                self.assertEqual(self.lines(), {})
        self.write()
        self.assertEqual(self.lines(session_id=other), {})
        self.assertEqual(self.lines(cwd=str(self.root)), {})

    def test_named_hunk_with_blank_context(self):
        self.record(PATCH.replace("@@\n", "@@ def test_n():\n\n"))
        self.write()
        self.assertEqual(self.lines(), {CALL: 7})

    def test_context_line_with_a_form_feed(self):
        self.record(PATCH.replace("@@\n", "@@\n \f\n"))
        self.write(diff=DIFF.replace("-6,2 +6 @@\n", "-5,3 +5,2 @@\n \f\n"))
        self.assertEqual(self.lines(), {CALL: 7})

    def test_assertion_row_with_a_line_separator(self):
        old = OLD.replace("== 1", "== len('a\u2028b')")
        self.record(PATCH.replace(OLD, old))
        self.write(diff=DIFF.replace(OLD, old))
        self.assertEqual(self.lines(), {CALL: 7})

    def test_duplicate_hook_event_id(self):
        self.record()
        self.write()
        self.store.append_event(SID, TraceEvent(
            event_type=EventType.TOOL_CALL, event_id=CALL,
            data={"tool_name": "apply_patch", "tool_use_id": TOOL + "x", "turn_id": TURN,
                  "arguments": {"command": PATCH}},
        ))
        self.assertEqual(self.lines(), {})

    def test_invalid_hook_id_never_becomes_a_session_end_key(self):
        self.record()
        self.write()
        path = self.store.base_dir / SID / "events.ndjson"
        original = path.read_text(encoding="utf-8")
        for invalid in ("arbitrary text", 45):
            with self.subTest(invalid=invalid):
                path.write_text(original.replace(json.dumps(CALL), json.dumps(invalid)), encoding="utf-8")
                self.assertEqual(self.lines(), {})
        with patch.dict(os.environ, AGENT_TRACE_DIR=str(self.store.base_dir), AGENT_STRACE_ENDPOINT=""):
            handle_session_end(self.hook, provider="codex")
        end = self.store.load_events(SID)[-1]
        self.assertEqual(end.event_type, EventType.SESSION_END)
        self.assertNotIn("codex_patch_lines", end.data)

    def test_wrong_provider(self):
        self.record(provider="claude")
        self.write()
        self.assertEqual(self.lines(), {})

    def test_start_cwd_must_match(self):
        self.record(cwd=str(self.root))
        self.write()
        self.assertEqual(self.lines(), {})

    def test_start_transcript_path_must_match(self):
        self.record(transcript_path=str(self.path.with_name("other.jsonl")))
        self.write()
        self.assertEqual(self.lines(), {})

    def test_missing_or_malformed_rollout(self):
        self.record()
        self.assertEqual(self.lines(), {})
        self.path.write_text('{"type":"session_meta"', encoding="utf-8")
        self.assertEqual(self.lines(), {})

    def test_oversized_rollout_is_ignored(self):
        self.record()
        self.write()
        with self.path.open("ab") as stream:
            stream.truncate(8 * 1024 * 1024 + 1)
        self.assertEqual(self.lines(), {})

    def test_metadata_only_and_remote_end_do_not_attempt_lookup(self):
        self.record()
        with (patch.dict(os.environ, AGENT_TRACE_DIR=str(self.store.base_dir)),
              patch("agent_trace.hooks._write_event"),
              patch("agent_trace.hooks._write_session_meta"),
              patch("agent_trace.hooks._HOOK_METADATA_ONLY") as metadata,
              patch("agent_trace.codex_patch_lines.codex_patch_lines") as lookup):
            metadata.get.return_value = True
            handle_session_end(self.hook, provider="codex")
            self.assertIsNotNone(self.store.load_meta(SID).ended_at)
            lookup.assert_not_called()
            metadata.get.return_value = False
            handle_session_start(dict(self.hook, source="resume"), provider="codex")
            self.assertIsNone(self.store.load_meta(SID).ended_at)
            with patch.dict(os.environ, AGENT_STRACE_ENDPOINT="https://example.invalid"):
                handle_session_end(self.hook, provider="codex")
            self.assertIsNotNone(self.store.load_meta(SID).ended_at)
            lookup.assert_not_called()

    def test_matching_session_outside_active_sessions_is_ignored(self):
        self.path = self.root / self.path.name
        self.record()
        self.write()
        self.assertEqual(self.lines(), {})

    def test_reject_unexpected_layout_in_sessions(self):
        self.path = self.path.parents[3] / self.path.name
        self.record()
        self.write()
        self.assertEqual(self.lines(), {})

    def test_filename_must_match_full_session_id(self):
        self.path = self.path.with_name(self.path.name.replace(SESSION, SESSION[:-1] + "9"))
        self.record()
        self.write()
        self.assertEqual(self.lines(), {})

    def test_symlink_is_ignored_even_at_expected_path(self):
        self.record()
        self.write()
        target = self.path.rename(self.root / self.path.name)
        try:
            self.path.symlink_to(target)
        except (NotImplementedError, OSError):
            self.skipTest("symlinks unavailable")
        self.assertEqual(self.lines(), {})
