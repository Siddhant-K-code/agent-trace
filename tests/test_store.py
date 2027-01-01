"""Tests for trace storage."""

import concurrent.futures
import hashlib
import io
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import agent_trace
from agent_trace.fileutil import lock_descriptor, unlock_descriptor
from agent_trace.models import MAX_EVENT_DEPTH, EventType, SessionMeta, TraceEvent, extra_fields
from agent_trace.store import (
    MAX_SEQ,
    AmbiguousSessionPrefixError,
    CorruptSessionMetaError,
    EventIndex,
    InvalidSessionIDError,
    SessionMismatchError,
    TraceStore,
    UnreadableEventLineError,
    _SeqRuns,
    ensure_trace_dir_gitignore,
    stored_seq,
    unreadable_lines_reason,
)

try:
    from _concurrency import run_concurrently
    from _no_telemetry import without_telemetry
    from test_fileutil import RAW_SEPARATORS
except ImportError:
    from tests._concurrency import run_concurrently
    from tests._no_telemetry import without_telemetry
    from tests.test_fileutil import RAW_SEPARATORS

SRC_ROOT = Path(agent_trace.__file__).resolve().parent.parent


def raw_separator_session(store: TraceStore, separator: str) -> tuple[str, list[str]]:
    """Write a session whose middle event holds separator raw inside a string.

    Our writers escape the character, but JS JSON.stringify and serde_json
    leave it raw. Returns the session ID and the lines as written, chained.
    """
    meta = SessionMeta(started_at=1.0)
    store.create_session(meta)
    events = [
        TraceEvent(EventType.USER_PROMPT, timestamp=1.0, data={"prompt": "hi"}),
        TraceEvent(EventType.TOOL_CALL, timestamp=2.0, data={
            "tool_name": "Bash", "arguments": {"command": f"echo a{separator}b"},
        }),
        TraceEvent(EventType.TOOL_RESULT, timestamp=3.0,
                   data={"tool_name": "Bash", "result": "ok"}),
    ]
    lines: list[str] = []
    for event in events:
        event.session_id = meta.session_id
        event.tenant_id = ""
        event.prev_hash = hashlib.sha256(lines[-1].encode("utf-8")).hexdigest() if lines else ""
        lines.append(event.to_json().replace(json.dumps(separator)[1:-1], separator))
    assert separator in lines[1]
    path = store.base_dir / meta.session_id / "events.ndjson"
    path.write_bytes("".join(line + "\n" for line in lines).encode("utf-8"))
    return meta.session_id, lines


# States that leave run1 in the trace directory, but not as a session that
# find_session counts.
NOT_A_SESSION_STATES = (
    "meta.json moved out",
    "meta.json a symlink",
    "run1 a symlinked directory",
    "run1 a dangling symlink",
    "meta.json mode 000",
)


def make_run1_not_a_session(base_dir: Path, outside: Path, state: str) -> None:
    """Put the session run1 in base_dir into one of NOT_A_SESSION_STATES.

    outside is a directory outside the store. Raises unittest.SkipTest when
    this account cannot make the state.
    """
    run1 = Path(base_dir) / "run1"
    meta = run1 / "meta.json"
    try:
        if state == "meta.json moved out":
            meta.rename(outside / "meta.json")
        elif state == "meta.json a symlink":
            meta.rename(outside / "meta.json")
            meta.symlink_to(outside / "meta.json")
        elif state == "run1 a symlinked directory":
            run1.rename(outside / "run1")
            run1.symlink_to(outside / "run1", target_is_directory=True)
        elif state == "run1 a dangling symlink":
            shutil.rmtree(run1)
            run1.symlink_to(outside / "missing", target_is_directory=True)
        elif state == "meta.json mode 000":
            meta.chmod(0)
        else:
            raise ValueError(f"unknown state: {state}")
    except OSError as exc:
        raise unittest.SkipTest(f"cannot make {state}: {exc}")
    if state == "meta.json mode 000":
        try:
            meta.read_bytes()
        except PermissionError:
            return
        meta.chmod(0o600)
        raise unittest.SkipTest("this account can read a file with mode 000")


class TestTraceStore(unittest.TestCase):
    def setUp(self):
        os.environ.pop("AGENT_TRACE_NO_REDACT", None)
        self.tmpdir = tempfile.mkdtemp()
        self.store = TraceStore(self.tmpdir)

    def tearDown(self):
        os.environ.pop("AGENT_TRACE_NO_REDACT", None)

    def test_create_and_load_session(self):
        meta = SessionMeta(agent_name="test-agent")
        self.store.create_session(meta)

        loaded = self.store.load_meta(meta.session_id)
        self.assertEqual(loaded.agent_name, "test-agent")
        self.assertEqual(loaded.session_id, meta.session_id)

    def test_append_and_load_events(self):
        meta = SessionMeta()
        self.store.create_session(meta)

        e1 = TraceEvent(
            event_type=EventType.TOOL_CALL,
            session_id=meta.session_id,
            data={"tool_name": "read_file"},
        )
        e2 = TraceEvent(
            event_type=EventType.TOOL_RESULT,
            session_id=meta.session_id,
            parent_id=e1.event_id,
            duration_ms=42.5,
            data={"content_preview": "hello world"},
        )

        self.store.append_event(meta.session_id, e1)
        self.store.append_event(meta.session_id, e2)

        events = self.store.load_events(meta.session_id)
        self.assertEqual(len(events), 2)
        self.assertEqual(events[0].event_type, EventType.TOOL_CALL)
        self.assertEqual(events[1].parent_id, e1.event_id)
        self.assertAlmostEqual(events[1].duration_ms, 42.5)

    def test_list_sessions(self):
        m1 = SessionMeta(agent_name="first")
        m2 = SessionMeta(agent_name="second")
        self.store.create_session(m1)
        self.store.create_session(m2)

        sessions = self.store.list_sessions()
        self.assertEqual(len(sessions), 2)

    def test_list_sessions_sorted_newest_first_by_started_at(self):
        old = SessionMeta(session_id="zz-old", started_at=1.0)
        new = SessionMeta(session_id="aa-new", started_at=2.0)
        self.store.create_session(old)
        self.store.create_session(new)

        sessions = self.store.list_sessions()
        self.assertEqual(
            [(m.session_id, m.started_at) for m in sessions],
            [("aa-new", 2.0), ("zz-old", 1.0)],
        )

    def test_list_sessions_uses_session_id_tiebreaker(self):
        lower = SessionMeta(session_id="aa-same", started_at=1.0)
        higher = SessionMeta(session_id="zz-same", started_at=1.0)
        self.store.create_session(lower)
        self.store.create_session(higher)

        sessions = self.store.list_sessions()
        self.assertEqual([m.session_id for m in sessions], ["zz-same", "aa-same"])

    def test_list_sessions_skips_malformed_metadata(self):
        valid = SessionMeta(session_id="valid", started_at=1.0)
        self.store.create_session(valid)

        malformed_dir = os.path.join(self.tmpdir, "malformed")
        os.makedirs(malformed_dir)
        with open(os.path.join(malformed_dir, "meta.json"), "w") as f:
            f.write("{not json")
        with open(os.path.join(self.tmpdir, "loose-file"), "w") as f:
            f.write("ignored")

        sessions = self.store.list_sessions()
        self.assertEqual([m.session_id for m in sessions], ["valid"])

    def _tenant_sessions(self) -> tuple[str, str, str]:
        """Create sessions p, c and b of tenant t1, each with one event."""
        ids = ("p" * 16, "c" * 16, "b" * 16)
        for session_id in ids:
            self.store.create_session(SessionMeta(
                session_id=session_id, started_at=1_780_000_000.0, tenant_id="t1",
            ))
            self.store.append_event(session_id, TraceEvent(
                event_type=EventType.USER_PROMPT, session_id=session_id,
                timestamp=1_780_000_000.0, data={"prompt": "hi"},
            ))
        return ids

    def _set_started_at(self, session_id: str, value: object) -> None:
        """Write a value no current writer stores, as an older collector could."""
        path = self.store._session_dir(session_id) / "meta.json"
        meta = json.loads(path.read_text(encoding="utf-8"))
        meta["started_at"] = value
        path.write_text(json.dumps(meta), encoding="utf-8")

    def test_unusable_started_at_lists_last_and_fails_strict_listing(self):
        p, c, b = self._tenant_sessions()
        for label, value in (
            ("text", "x"), ("bool", True), ("NaN", float("nan")),
            ("infinity", float("inf")), ("400 digits", 10**400),
            ("past year 9999", 1e12), ("past the platform limit", 1e17),
            ("negative", -5),
        ):
            with self.subTest(label):
                self._set_started_at(b, value)
                self.assertEqual([m.session_id for m in self.store.list_sessions()], [p, c, b])
                with self.assertRaisesRegex(
                    ValueError, f"^corrupt session in tenant store: {b}$"
                ):
                    self.store.list_sessions_strict()

    def test_link_parent_redepths_children_past_an_unusable_started_at(self):
        p, c, b = self._tenant_sessions()
        grandchild = "g" * 16
        self.store.create_session(SessionMeta(
            session_id=grandchild, started_at=1_780_000_000.0, tenant_id="t1",
        ))
        self.store.link_parent(grandchild, c)
        self._set_started_at(b, "x")

        linked = self.store.link_parent(c, p)

        self.assertEqual((linked.parent_session_id, linked.depth), (p, 1))
        self.assertEqual(self.store.load_meta(c).parent_session_id, p)
        self.assertEqual(self.store.load_meta(grandchild).depth, 2)

    def test_get_latest_session_returns_newest_meta(self):
        old = SessionMeta(session_id="zz-old", started_at=1.0)
        new = SessionMeta(session_id="aa-new", started_at=2.0)
        self.store.create_session(old)
        self.store.create_session(new)

        latest = self.store.get_latest_session()
        self.assertIsNotNone(latest)
        self.assertEqual(latest.session_id, "aa-new")
        self.assertEqual(latest.started_at, 2.0)

    def test_get_latest_session_id_uses_started_at_not_session_id(self):
        old = SessionMeta(session_id="zz-old", started_at=1.0)
        new = SessionMeta(session_id="aa-new", started_at=2.0)
        self.store.create_session(old)
        self.store.create_session(new)

        self.assertEqual(self.store.get_latest_session_id(), "aa-new")

    def test_find_session_by_prefix(self):
        meta = SessionMeta()
        self.store.create_session(meta)

        prefix = meta.session_id[:6]
        found = self.store.find_session(prefix)
        self.assertEqual(found, meta.session_id)

    def test_find_session_not_found(self):
        found = self.store.find_session("nonexistent")
        self.assertIsNone(found)

    def _add_session_with_meta(self, session_id, meta_text=None, tenant_id=""):
        """Create a session, then replace its meta.json with ``meta_text`` if given."""
        self.store.create_session(
            SessionMeta(session_id=session_id, tenant_id=tenant_id, started_at=1.0)
        )
        if meta_text is not None:
            meta_file = self.store.base_dir / session_id / "meta.json"
            meta_file.write_text(meta_text, encoding="utf-8")

    def _scan_order(self, reverse):
        """Make the directory scan list entries sorted, or sorted in reverse."""
        real_iterdir = Path.iterdir
        return patch.object(
            type(self.store.base_dir), "iterdir",
            lambda path: iter(sorted(real_iterdir(path), reverse=reverse)),
        )

    def test_find_session_names_a_corrupt_match_by_full_id_or_prefix(self):
        self._add_session_with_meta("aaaa1111")
        self._add_session_with_meta("bbbb2222", "{")
        with self.assertRaises(CorruptSessionMetaError) as loaded:
            self.store.load_meta("bbbb2222")
        for typed in ("bbbb2222", "bbbb"):
            with self.subTest(typed=typed):
                with self.assertRaises(CorruptSessionMetaError) as raised:
                    self.store.find_session(typed)
                self.assertEqual(raised.exception.session_id, "bbbb2222")
                self.assertEqual(str(raised.exception), str(loaded.exception))
        self.assertEqual(self.store.find_session("aaaa"), "aaaa1111")
        self.assertIsNone(self.store.find_session("cccc"))

    def _assert_ambiguous(self, prefix, matches, message, tenant_id=None):
        with self.assertRaises(AmbiguousSessionPrefixError) as raised:
            self.store.find_session(prefix, tenant_id=tenant_id)
        self.assertEqual(raised.exception.prefix, prefix)
        self.assertEqual(raised.exception.matches, matches)
        self.assertEqual(str(raised.exception), message)

    def test_find_session_prefers_an_exact_id_in_either_scan_order(self):
        self._add_session_with_meta("run1")
        self._add_session_with_meta("run10")
        self._add_session_with_meta("bbbb", "{")
        self._add_session_with_meta("bbbb1111")
        for reverse in (False, True):
            with self.subTest(reverse=reverse), self._scan_order(reverse):
                self.assertEqual(self.store.find_session("run1"), "run1")
                self.assertEqual(self.store.find_session("run10"), "run10")
                # An exact ID with a corrupt meta.json raises its own error.
                with self.assertRaises(CorruptSessionMetaError) as raised:
                    self.store.find_session("bbbb")
                self.assertEqual(raised.exception.session_id, "bbbb")
                self.assertEqual(self.store.find_session("bbbb1"), "bbbb1111")

    def test_find_session_refuses_two_readable_matches_in_either_scan_order(self):
        self._add_session_with_meta("aaaa111100000001")
        self._add_session_with_meta("aaaa222200000002")
        for reverse in (False, True):
            with self.subTest(reverse=reverse), self._scan_order(reverse):
                self._assert_ambiguous(
                    "aaaa", ["aaaa111100000001", "aaaa222200000002"],
                    "session ID prefix aaaa matches 2 sessions: "
                    "aaaa111100000001, aaaa222200000002",
                )
                self.assertEqual(self.store.find_session("aaaa2"), "aaaa222200000002")

    def test_find_session_refuses_a_readable_and_a_corrupt_match_in_either_scan_order(self):
        # Before, the readable match won.
        self._add_session_with_meta("bbbb1111")
        self._add_session_with_meta("bbbb2222", "{")
        for reverse in (False, True):
            with self.subTest(reverse=reverse), self._scan_order(reverse):
                self._assert_ambiguous(
                    "bbbb", ["bbbb1111", "bbbb2222"],
                    "session ID prefix bbbb matches 2 sessions: bbbb1111, bbbb2222",
                )
                with self.assertRaises(CorruptSessionMetaError):
                    self.store.find_session("bbbb2")

    def test_find_session_refuses_two_corrupt_matches_in_either_scan_order(self):
        # Before, the error named the corrupt match with the lowest ID.
        self._add_session_with_meta("bbbb1111", "[]")
        self._add_session_with_meta("bbbb2222", "{")
        for reverse in (False, True):
            with self.subTest(reverse=reverse), self._scan_order(reverse):
                self._assert_ambiguous(
                    "bbbb", ["bbbb1111", "bbbb2222"],
                    "session ID prefix bbbb matches 2 sessions: bbbb1111, bbbb2222",
                )

    def test_find_session_names_five_matches_and_counts_the_rest(self):
        for number in range(1, 8):
            self._add_session_with_meta(f"cccc000{number}", "{" if number == 7 else None)
        for reverse in (False, True):
            with self.subTest(reverse=reverse), self._scan_order(reverse):
                self._assert_ambiguous(
                    "cccc", [f"cccc000{number}" for number in range(1, 8)],
                    "session ID prefix cccc matches 7 sessions: cccc0001, cccc0002, "
                    "cccc0003, cccc0004, cccc0005 and 2 more",
                )

    def test_find_session_for_a_tenant_counts_only_its_own_sessions(self):
        self._add_session_with_meta("aaaa1111", tenant_id="acme")
        self._add_session_with_meta("aaaa2222", tenant_id="other")
        self._add_session_with_meta("aaaa3333", "{")
        self._add_session_with_meta("bbbb1111", tenant_id="acme")
        self._add_session_with_meta("bbbb2222", tenant_id="other")
        self._add_session_with_meta("bbbb3333", tenant_id="acme")
        for reverse in (False, True):
            with self.subTest(reverse=reverse), self._scan_order(reverse):
                self.assertEqual(self.store.find_session("aaaa", tenant_id="acme"), "aaaa1111")
                self.assertEqual(self.store.find_session("aaaa", tenant_id="other"), "aaaa2222")
                self._assert_ambiguous(
                    "bbbb", ["bbbb1111", "bbbb3333"],
                    "session ID prefix bbbb matches 2 sessions: bbbb1111, bbbb3333",
                    tenant_id="acme",
                )
                self.assertEqual(self.store.find_session("bbbb", tenant_id="other"), "bbbb2222")

    def test_find_session_does_not_let_a_longer_id_stand_in_for_an_exact_entry(self):
        # run1 is in the trace directory but is not a session. Before, run10 was used.
        for state in NOT_A_SESSION_STATES:
            with self.subTest(state=state):
                tmp = tempfile.TemporaryDirectory()
                self.addCleanup(tmp.cleanup)
                store = TraceStore(os.path.join(tmp.name, "traces"))
                for session_id in ("run1", "run10"):
                    store.create_session(
                        SessionMeta(session_id=session_id, tenant_id="acme", started_at=1.0)
                    )
                make_run1_not_a_session(store.base_dir, Path(tmp.name), state)
                for reverse in (False, True):
                    with self.subTest(reverse=reverse), self._scan_order(reverse):
                        self.assertIsNone(store.find_session("run1"))
                        self.assertEqual(store.find_session("run10"), "run10")
                        # A lookup with a tenant skips this check, as before.
                        self.assertEqual(store.find_session("run1", tenant_id="acme"), "run10")

    def test_find_session_for_a_tenant_skips_a_corrupt_match(self):
        # The tenant of a corrupt session cannot be read, so the lookup must not reveal it.
        self._add_session_with_meta("bbbb1111", tenant_id="acme")
        self._add_session_with_meta("bbbb2222", "{")
        self._add_session_with_meta("cccc2222", "{")
        for reverse in (False, True):
            with self.subTest(reverse=reverse), self._scan_order(reverse):
                self.assertEqual(self.store.find_session("bbbb", tenant_id="acme"), "bbbb1111")
                self.assertIsNone(self.store.find_session("bbbb", tenant_id="other"))
                self.assertIsNone(self.store.find_session("cccc", tenant_id="acme"))
                with self.assertRaises(CorruptSessionMetaError):
                    self.store.find_session("cccc")

    def test_find_session_still_skips_what_it_skipped_before(self):
        base = self.store.base_dir
        self._add_session_with_meta("bbbb2222", "{")
        (base / "bbbb0000").mkdir()
        (base / "bbbb0001" / "meta.json").mkdir(parents=True)
        self._add_session_with_meta("bbbb0002")
        try:
            (base / "bbbb0003").symlink_to(base / "bbbb2222", target_is_directory=True)
            (base / "bbbb0004").mkdir()
            (base / "bbbb0004" / "meta.json").symlink_to(base / "bbbb2222" / "meta.json")
        except OSError:
            pass  # This account cannot create symlinks.
        try:
            (base / "bbbb\x01").mkdir()
            (base / "bbbb\x01" / "meta.json").write_text("{", encoding="utf-8")
        except OSError:
            pass  # Windows refuses a control character in a file name.
        real_load_meta = TraceStore.load_meta

        def load_meta(store, session_id):
            if session_id == "bbbb0002":
                raise PermissionError(13, "Permission denied")
            return real_load_meta(store, session_id)

        for reverse in (False, True):
            with self.subTest(reverse=reverse), self._scan_order(reverse), patch.object(
                TraceStore, "load_meta", load_meta
            ):
                with self.assertRaises(CorruptSessionMetaError) as raised:
                    self.store.find_session("bbbb")
                self.assertEqual(raised.exception.session_id, "bbbb2222")
                self.assertIsNone(self.store.find_session("bbbb0"))

    def test_find_session_names_a_meta_json_that_names_another_session(self):
        self._add_session_with_meta("bbbb2222")
        name_other_session_in_meta(self.store, "bbbb2222")
        for typed in ("bbbb2222", "bbbb"):
            with self.subTest(typed=typed):
                with self.assertRaises(CorruptSessionMetaError) as raised:
                    self.store.find_session(typed)
                self.assertEqual(
                    str(raised.exception),
                    "session bbbb2222 has a corrupt meta.json: "
                    "metadata session ID does not match its directory",
                )
        self.assertIsNone(self.store.find_session(OTHER_SESSION))

    def test_session_exists(self):
        meta = SessionMeta()
        self.store.create_session(meta)

        self.assertTrue(self.store.session_exists(meta.session_id))
        self.assertFalse(self.store.session_exists("fake"))

    def test_update_meta(self):
        meta = SessionMeta(agent_name="test")
        self.store.create_session(meta)

        meta.tool_calls = 10
        meta.errors = 2
        self.store.update_meta(meta)

        loaded = self.store.load_meta(meta.session_id)
        self.assertEqual(loaded.tool_calls, 10)
        self.assertEqual(loaded.errors, 2)

    def test_mutate_meta_applies_change_and_returns_written_meta(self):
        meta = SessionMeta(agent_name="test")
        self.store.create_session(meta)

        def bump(current):
            current.tool_calls += 2
            current.total_tokens += 5

        written = self.store.mutate_meta(meta.session_id, bump)
        loaded = self.store.load_meta(meta.session_id)
        self.assertEqual((written.tool_calls, written.total_tokens), (2, 5))
        self.assertEqual(loaded.to_json(), written.to_json())

    def test_mutate_meta_missing_session_raises(self):
        with self.assertRaises(FileNotFoundError):
            self.store.mutate_meta("0123456789abcdef", lambda m: None)

    def test_mutate_meta_keeps_update_meta_checks(self):
        meta = SessionMeta(agent_name="test")
        self.store.create_session(meta)

        def retag(current):
            current.tenant_id = "tenant-a"

        with self.assertRaisesRegex(ValueError, "tag_session"):
            self.store.mutate_meta(meta.session_id, retag)
        self.assertEqual(self.store.load_meta(meta.session_id).tenant_id, "")

    @unittest.skipIf(sys.platform == "win32", "store lock needs fcntl.flock")
    def test_mutate_meta_does_not_lose_concurrent_increments(self):
        meta = SessionMeta(agent_name="test")
        self.store.create_session(meta)
        script = (
            "from agent_trace.store import TraceStore\n"
            "store = TraceStore(sys.argv[2])\n"
            "def bump(meta):\n"
            "    meta.tool_calls += 1\n"
            "wait_for_start()\n"
            "for _ in range(25):\n"
            "    store.mutate_meta(sys.argv[3], bump)\n"
        )
        run_concurrently(script, [[self.tmpdir, meta.session_id]] * 8)
        self.assertEqual(self.store.load_meta(meta.session_id).tool_calls, 200)

    def test_empty_events(self):
        meta = SessionMeta()
        self.store.create_session(meta)

        events = self.store.load_events(meta.session_id)
        self.assertEqual(events, [])

    def test_append_event_redacts_secrets_by_default(self):
        meta = SessionMeta()
        self.store.create_session(meta)

        event = TraceEvent(
            event_type=EventType.TOOL_CALL,
            session_id=meta.session_id,
            data={
                "tool_name": "http_request",
                "arguments": {
                    "headers": {
                        "Authorization": "Bearer sk-abc123def456ghi789jkl012mno345pqr678",
                    },
                },
            },
        )

        self.store.append_event(meta.session_id, event)

        events = self.store.load_events(meta.session_id)
        self.assertTrue(events[0].redacted)
        self.assertNotIn("sk-abc123", str(events[0].data))
        self.assertIn("[REDACTED:", str(events[0].data))

    def test_append_event_allows_redaction_opt_out(self):
        store = TraceStore(self.tmpdir, redact=False)
        meta = SessionMeta()
        store.create_session(meta)

        event = TraceEvent(
            event_type=EventType.USER_PROMPT,
            session_id=meta.session_id,
            data={"prompt": "use sk-abc123def456ghi789jkl012mno345pqr678"},
        )
        store.append_event(meta.session_id, event)

        events = store.load_events(meta.session_id)
        self.assertFalse(events[0].redacted)
        self.assertIn("sk-abc123", str(events[0].data))

    def test_append_event_respects_no_redact_env(self):
        os.environ["AGENT_TRACE_NO_REDACT"] = "1"
        store = TraceStore(self.tmpdir)
        meta = SessionMeta()
        store.create_session(meta)

        event = TraceEvent(
            event_type=EventType.USER_PROMPT,
            session_id=meta.session_id,
            data={"prompt": "use sk-abc123def456ghi789jkl012mno345pqr678"},
        )
        store.append_event(meta.session_id, event)

        events = store.load_events(meta.session_id)
        self.assertFalse(events[0].redacted)
        self.assertIn("sk-abc123", str(events[0].data))

    def test_create_session_redacts_metadata_by_default(self):
        meta = SessionMeta(
            agent_name="test-agent",
            command="run --api-key sk-abc123def456ghi789jkl012mno345pqr678",
        )
        self.store.create_session(meta)

        loaded = self.store.load_meta(meta.session_id)
        self.assertTrue(loaded.redacted)
        self.assertNotIn("sk-abc123", loaded.command)

    def test_append_events_matches_append_event(self):
        secret = "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijkl"
        streams = []
        for batched in (False, True):
            store_dir = tempfile.mkdtemp()
            store = TraceStore(store_dir)
            self.addCleanup(shutil.rmtree, store_dir, True)
            meta = SessionMeta()
            meta.session_id = "batch0001"
            store.create_session(meta)
            store.append_event(meta.session_id, TraceEvent(event_type=EventType.SESSION_START,
                                                           event_id="e-start", timestamp=0.5))
            events = [
                TraceEvent(event_type=EventType.TOOL_CALL, event_id=f"e{i}", timestamp=1.0 + i,
                           data={"tool_name": "bash", "arguments": {"command": f"echo {secret} {i}"}})
                for i in range(3)
            ]
            if batched:
                store.append_events(meta.session_id, events)
            else:
                for event in events:
                    store.append_event(meta.session_id, event)
            streams.append([json.loads(event.to_json()) for event in store.load_events(meta.session_id)])

        self.assertEqual(streams[0], streams[1])
        self.assertTrue(all(event["prev_hash"] for event in streams[1][1:]))
        self.assertNotIn(secret, json.dumps(streams[1]))

    def test_publish_session_matches_create_session_and_append_events(self):
        secret = "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijkl"
        stored = []
        for publish in (False, True):
            store_dir = tempfile.mkdtemp()
            self.addCleanup(shutil.rmtree, store_dir, True)
            store = TraceStore(store_dir, workspace_id="ws1")
            meta = SessionMeta(session_id="pub0001", started_at=1.0, command=f"run {secret}")
            events = [
                TraceEvent(event_type=EventType.TOOL_CALL, event_id=f"e{i}", timestamp=1.0 + i,
                           data={"tool_name": "bash", "arguments": {"command": f"echo {secret}"}})
                for i in range(3)
            ]
            with patch.dict(os.environ, {"AGENT_STRACE_TENANT_ID": "acme"}):
                if publish:
                    self.assertIsNotNone(store.publish_session(meta, events))
                else:
                    store.create_session(meta)
                    store.append_events(meta.session_id, events)
            session_dir = store.base_dir / meta.session_id
            stored.append(tuple(
                (session_dir / name).read_text(encoding="utf-8") for name in ("meta.json", "events.ndjson")
            ))
        self.assertEqual(stored[0], stored[1])
        self.assertNotIn(secret, "".join(stored[1]))
        self.assertIn('"tenant_id":"acme"', stored[1][1])

    def test_publish_session_writes_nothing_for_a_stored_session_or_a_refused_event(self):
        self.store.create_session(SessionMeta(session_id="full-agent-id", started_at=1.0))
        meta = SessionMeta(session_id="short-id", started_at=1.0)
        event = TraceEvent(event_type=EventType.USER_PROMPT, data={"prompt": "hi"})
        self.assertIsNone(self.store.publish_session(meta, [event], aliases=["full-agent-id"]))
        self.assertFalse((Path(self.tmpdir) / "short-id").exists())
        self.store.append_event("hook-only", TraceEvent(event_type=EventType.USER_PROMPT, data={"prompt": "x"}))
        stream = Path(self.tmpdir) / "hook-only" / "events.ndjson"
        before = stream.read_text(encoding="utf-8")
        hook_meta = SessionMeta(session_id="hook-only", started_at=1.0)
        self.assertIsNone(self.store.publish_session(hook_meta, [event]))
        self.assertEqual(stream.read_text(encoding="utf-8"), before)
        self.assertFalse((Path(self.tmpdir) / "hook-only" / "meta.json").exists())
        event.tenant_id = "other"
        with self.assertRaisesRegex(ValueError, "does not match session tenant"):
            self.store.publish_session(meta, [event])
        self.assertFalse((Path(self.tmpdir) / "short-id").exists())

    def publish_killed(self, store_dir: str, *, after_metadata: bool = False) -> None:
        """Run publish_session in a child killed as it writes meta.json, or just after."""
        script = (
            "import os, sys\n"
            "from pathlib import Path\n"
            "from agent_trace import store\n"
            "from agent_trace.models import EventType, SessionMeta, TraceEvent\n"
            "write = store._write_atomic\n"
            "def killed(path, text, **kwargs):\n"
            "    if Path(path).name == 'meta.json':\n"
            f"        if {after_metadata!r}:\n"
            "            write(path, text, **kwargs)\n"
            "        os._exit(9)\n"
            "    write(path, text, **kwargs)\n"
            "store._write_atomic = killed\n"
            "events = [TraceEvent(event_type=EventType.USER_PROMPT, timestamp=1.0 + i,\n"
            "                     data={'prompt': f'p{i}'}) for i in range(3)]\n"
            "store.TraceStore(sys.argv[1], use_workspace_env=False).publish_session(\n"
            "    SessionMeta(session_id='killed01', started_at=1.0), events)\n"
        )
        env = without_telemetry({k: v for k, v in os.environ.items() if not k.startswith("AGENT_STRACE_")})
        env["PYTHONPATH"] = str(SRC_ROOT)
        result = subprocess.run([sys.executable, "-c", script, store_dir], env=env,
                                capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 9, result.stderr)

    def test_publish_session_killed_before_its_metadata_is_written_on_the_next_call(self):
        store_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, store_dir, True)
        session_dir = Path(store_dir) / "killed01"
        self.publish_killed(store_dir)
        self.assertFalse((session_dir / "meta.json").exists())
        self.assertTrue((session_dir / "events.ndjson").stat().st_size)
        store = TraceStore(store_dir, use_workspace_env=False)
        events = [TraceEvent(event_type=EventType.USER_PROMPT, timestamp=1.0, data={"prompt": "again"})]
        self.assertEqual(store.publish_session(SessionMeta(session_id="killed01", started_at=1.0), events),
                         session_dir)
        self.assertEqual([e.data["prompt"] for e in store.load_events("killed01")], ["again"])
        self.assertEqual(sorted(os.listdir(session_dir)), ["events.ndjson", "meta.json"])

    def test_publish_session_killed_keeps_what_others_wrote(self):
        for after_metadata in (False, True):
            with self.subTest(after_metadata=after_metadata):
                store_dir = tempfile.mkdtemp()
                self.addCleanup(shutil.rmtree, store_dir, True)
                session_dir = Path(store_dir) / "killed01"
                self.publish_killed(store_dir, after_metadata=after_metadata)
                store = TraceStore(store_dir, use_workspace_env=False)
                # A hook appends to the session after the kill.
                store.append_event("killed01", TraceEvent(event_type=EventType.TOOL_CALL, data={"tool_name": "Bash"}))
                before = {name: (session_dir / name).read_bytes() for name in os.listdir(session_dir)
                          if name != ".publish.json"}
                event = TraceEvent(event_type=EventType.USER_PROMPT, timestamp=1.0, data={"prompt": "again"})
                self.assertIsNone(store.publish_session(SessionMeta(session_id="killed01", started_at=1.0),
                                                        [event]))
                after = {name: (session_dir / name).read_bytes() for name in os.listdir(session_dir)
                         if name != ".publish.json"}
                self.assertEqual(after, before)
                self.assertEqual(len(after["events.ndjson"].splitlines()), 4)

    def test_load_events_keeps_a_raw_line_separator_inside_a_value(self):
        for separator in RAW_SEPARATORS:
            with self.subTest(separator=hex(ord(separator))):
                session_id, _ = raw_separator_session(self.store, separator)
                events = self.store.load_events(session_id)
                self.assertEqual(
                    [event.event_type for event in events],
                    [EventType.USER_PROMPT, EventType.TOOL_CALL, EventType.TOOL_RESULT],
                )
                self.assertEqual(events[1].data["arguments"]["command"], f"echo a{separator}b")

    def test_appended_line_separators_are_escaped_and_load_back(self):
        meta = SessionMeta()
        self.store.create_session(meta)
        commands = [f"echo a{separator}b" for separator in RAW_SEPARATORS]
        for command in commands:
            self.store.append_event(meta.session_id, TraceEvent(
                event_type=EventType.TOOL_CALL,
                data={"tool_name": "Bash", "arguments": {"command": command}},
            ))
        raw = (self.store.base_dir / meta.session_id / "events.ndjson").read_bytes()
        for separator in RAW_SEPARATORS:
            self.assertNotIn(separator.encode("utf-8"), raw)
        self.assertEqual(
            [event.data["arguments"]["command"]
             for event in self.store.load_events(meta.session_id)],
            commands,
        )

    def untagged_session_with_one_event(self) -> str:
        meta = SessionMeta(started_at=1.0, tenant_id="")
        self.store.create_session(meta)
        self.store.append_event(meta.session_id, TraceEvent(
            event_type=EventType.SESSION_START, timestamp=1.0, tenant_id="",
        ))
        return meta.session_id

    def test_append_event_refuses_a_non_finite_timestamp_and_writes_nothing(self):
        class Real(float):
            """A float subclass, as numpy's float64 is."""

        session_id = self.untagged_session_with_one_event()
        before = tree_snapshot(self.store.base_dir)
        for timestamp in (float("nan"), float("inf"), float("-inf"), Real("nan")):
            # With a tenant, append_event would first tag the untagged session.
            for tenant in ("", "acme"):
                with self.subTest(timestamp=timestamp, tenant=tenant):
                    event = TraceEvent(event_type=EventType.DECISION, timestamp=timestamp,
                                       data={"choice": "a"}, tenant_id=tenant)
                    with self.assertRaisesRegex(
                        ValueError, "^event timestamp must be a finite number$"
                    ):
                        self.store.append_event(session_id, event)
                    self.assertEqual(tree_snapshot(self.store.base_dir), before)

    def test_append_events_refuses_the_whole_batch_for_one_non_finite_timestamp(self):
        # With a tenant, append_events hands each event to append_event.
        for tenant in ("", "acme"):
            with self.subTest(tenant=tenant):
                session_id = self.untagged_session_with_one_event()
                before = tree_snapshot(self.store.base_dir)
                batch = [
                    TraceEvent(event_type=EventType.TOOL_CALL, timestamp=2.0, tenant_id=tenant,
                               data={"tool_name": "Bash"}),
                    TraceEvent(event_type=EventType.DECISION, timestamp=float("nan"),
                               tenant_id=tenant),
                    TraceEvent(event_type=EventType.TOOL_RESULT, timestamp=3.0, tenant_id=tenant),
                ]
                with self.assertRaisesRegex(
                    ValueError, "^event timestamp must be a finite number$"
                ):
                    self.store.append_events(session_id, batch)
                self.assertEqual(tree_snapshot(self.store.base_dir), before)

_GITIGNORE_BYTES = (
    b"# Created by agent-strace: traces may contain prompts and tool output.\n"
    b"*\n"
)


class TestTraceDirGitignore(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.trace_dir = self.root / "traces"
        self._saved_env = {
            key: os.environ.pop(key, None)
            for key in ("AGENT_STRACE_WORKSPACE", "AGENT_TRACE_DIR",
                        "AGENT_TRACE_CLAUDE_SESSION_ID")
        }

    def tearDown(self):
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self._tmp.cleanup()

    def _new_session(self, store):
        meta = SessionMeta(agent_name="test-agent")
        store.create_session(meta)
        store.append_event(meta.session_id, TraceEvent(
            event_type=EventType.TOOL_CALL,
            session_id=meta.session_id,
            data={"tool_name": "read_file"},
        ))
        return meta.session_id

    def test_new_directory_gets_gitignore_without_premature_creation(self):
        store = TraceStore(self.trace_dir)
        self.assertFalse(self.trace_dir.exists())

        self._new_session(store)

        gitignore = self.trace_dir / ".gitignore"
        self.assertEqual(gitignore.read_bytes(), _GITIGNORE_BYTES)
        self.assertIn("*", gitignore.read_text().splitlines())

    def test_existing_directory_without_gitignore_gets_one(self):
        self.trace_dir.mkdir()
        TraceStore(self.trace_dir)
        self.assertEqual(
            (self.trace_dir / ".gitignore").read_bytes(), _GITIGNORE_BYTES
        )

    def test_helper_never_creates_missing_directory(self):
        ensure_trace_dir_gitignore(self.trace_dir)
        self.assertFalse(self.trace_dir.exists())

    def test_existing_gitignore_is_left_byte_for_byte_unchanged(self):
        self.trace_dir.mkdir()
        original = b"# mine\r\n!keep-me.ndjson\nno-trailing-newline"
        (self.trace_dir / ".gitignore").write_bytes(original)

        store = TraceStore(self.trace_dir)
        self._new_session(store)

        self.assertEqual((self.trace_dir / ".gitignore").read_bytes(), original)

    def test_symlinked_gitignore_is_not_followed_or_replaced(self):
        self.trace_dir.mkdir()
        outside = self.root / "outside.txt"
        outside.write_text("untouched")
        (self.trace_dir / ".gitignore").symlink_to(outside)

        self._new_session(TraceStore(self.trace_dir))

        self.assertTrue((self.trace_dir / ".gitignore").is_symlink())
        self.assertEqual(outside.read_text(), "untouched")

    def test_open_failure_does_not_raise(self):
        self.trace_dir.mkdir()
        with patch("agent_trace.store.os.open", side_effect=PermissionError("ro")):
            store = TraceStore(self.trace_dir)
        self.assertFalse((self.trace_dir / ".gitignore").exists())
        self.assertEqual(store.list_sessions(), [])

    def test_write_failure_does_not_raise_or_leave_empty_file(self):
        self.trace_dir.mkdir()
        with patch("agent_trace.store.os.fdopen", side_effect=OSError("disk full")):
            TraceStore(self.trace_dir)
        self.assertFalse((self.trace_dir / ".gitignore").exists())

    @unittest.skipIf(
        os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
        "directory permissions are not enforced for this user/platform",
    )
    def test_read_only_store_does_not_raise(self):
        self.trace_dir.mkdir()
        os.chmod(self.trace_dir, 0o555)
        try:
            store = TraceStore(self.trace_dir)
            self.assertEqual(store.list_sessions(), [])
            self.assertFalse((self.trace_dir / ".gitignore").exists())
        finally:
            os.chmod(self.trace_dir, 0o755)

    def test_session_listing_ignores_gitignore(self):
        store = TraceStore(self.trace_dir)
        first = self._new_session(store)
        second = self._new_session(store)
        self.assertTrue((self.trace_dir / ".gitignore").is_file())

        listed = {meta.session_id for meta in store.list_sessions()}
        strict = {meta.session_id for meta in store.list_sessions_strict()}
        self.assertEqual(listed, {first, second})
        self.assertEqual(strict, {first, second})
        self.assertIn(store.get_latest_session_id(), {first, second})
        self.assertEqual(store.find_session(first[:8]), first)

    def test_workspace_store_ignores_from_storage_root(self):
        from agent_trace.workspace import create_workspace, list_workspaces

        store = TraceStore(self.trace_dir, workspace_id="team-a")
        session_id = self._new_session(store)

        self.assertTrue((self.trace_dir / ".gitignore").is_file())
        self.assertFalse((store.base_dir / ".gitignore").exists())
        self.assertEqual(
            [meta.session_id for meta in store.list_sessions()], [session_id]
        )

        other_root = self.root / "other-traces"
        create_workspace("team-b", str(other_root))
        self.assertTrue((other_root / ".gitignore").is_file())
        self.assertEqual(list_workspaces(str(other_root)), ["team-b"])

    def test_repository_root_or_working_directory_is_never_ignored(self):
        repo_like = self.root / "repo"
        (repo_like / ".git").mkdir(parents=True)
        TraceStore(repo_like)
        self.assertFalse((repo_like / ".gitignore").exists())

        working = self.root / "work"
        (working / "nested").mkdir(parents=True)
        original_cwd = os.getcwd()
        os.chdir(working / "nested")
        try:
            TraceStore(working)
            TraceStore(working / "nested")
        finally:
            os.chdir(original_cwd)
        self.assertFalse((working / ".gitignore").exists())
        self.assertFalse((working / "nested" / ".gitignore").exists())

    def test_hook_capture_path_writes_gitignore(self):
        from agent_trace.hooks import hook_main

        project = self.root / "project"
        project.mkdir()
        payload = {"session_id": "hook-gitignore-01", "cwd": str(project),
                   "source": "startup"}
        with patch.object(sys, "stdin", io.StringIO(json.dumps(payload))):
            hook_main(["session-start"])

        trace_dir = project / ".agent-traces"
        self.assertEqual((trace_dir / ".gitignore").read_bytes(), _GITIGNORE_BYTES)
        self.assertEqual(
            [meta.session_id for meta in TraceStore(trace_dir).list_sessions()],
            ["hook-gitignore-0"],
        )

    @unittest.skipUnless(shutil.which("git"), "git binary not available")
    def test_git_check_ignore_confirms_trace_files_are_ignored(self):
        repo = self.root / "repo"
        repo.mkdir()
        env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")

        def git(*args):
            return subprocess.run(
                ["git", "-C", str(repo), *args],
                env=env, capture_output=True, text=True,
            )

        self.assertEqual(git("init", "-q").returncode, 0)
        (repo / "notes.txt").write_text("tracked")
        session_id = self._new_session(TraceStore(repo / ".agent-traces"))
        trace_file = f".agent-traces/{session_id}/events.ndjson"

        self.assertEqual(git("check-ignore", "-q", trace_file).returncode, 0)
        self.assertEqual(git("check-ignore", "-q", "notes.txt").returncode, 1)
        status = git("status", "--porcelain", "--untracked-files=all").stdout
        self.assertEqual(status.splitlines(), ["?? notes.txt"])
        self.assertEqual(git("add", "-f", trace_file).returncode, 0)
        staged = git("diff", "--cached", "--name-only").stdout.splitlines()
        self.assertEqual(staged, [trace_file])


_APPEND_SCRIPT = """
from agent_trace.models import EventType, TraceEvent
from agent_trace.store import TraceStore
store = TraceStore(sys.argv[2])
session_id = sys.argv[3]
wait_for_start()
for index in range(int(sys.argv[4])):
    store.append_event(
        session_id,
        TraceEvent(event_type=EventType.TOOL_CALL, data={"n": index}),
    )
"""


class TestStoreWriteLock(unittest.TestCase):
    def setUp(self):
        os.environ.pop("AGENT_TRACE_NO_REDACT", None)
        self.tmp = tempfile.TemporaryDirectory()
        self.store = TraceStore(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_write_lock_excludes_other_descriptors(self):
        lock_path = Path(self.tmp.name) / ".store.lock"
        with self.store.write_lock():
            fd = os.open(lock_path, os.O_RDWR)
            try:
                with self.assertRaises(TimeoutError):
                    lock_descriptor(fd, timeout=0.1)
            finally:
                os.close(fd)
        fd = os.open(lock_path, os.O_RDWR)
        try:
            lock_descriptor(fd, timeout=1.0)
            unlock_descriptor(fd)
        finally:
            os.close(fd)
        self.assertEqual(lock_path.stat().st_size, 0)

    def test_concurrent_appends_keep_hash_chain(self):
        meta = SessionMeta(agent_name="race")
        self.store.create_session(meta)
        workers, rounds = 4, 20
        run_concurrently(
            _APPEND_SCRIPT,
            [[self.tmp.name, meta.session_id, str(rounds)] for _ in range(workers)],
        )
        events_file = Path(self.tmp.name) / meta.session_id / "events.ndjson"
        lines = events_file.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), workers * rounds)
        self.assertEqual(json.loads(lines[0]).get("prev_hash", ""), "")
        for previous, line in zip(lines, lines[1:]):
            expected = hashlib.sha256(previous.encode()).hexdigest()
            self.assertEqual(json.loads(line)["prev_hash"], expected)


class TestRawLineSeparatorCommands(unittest.TestCase):
    """The read commands on a session whose line holds a raw line separator."""

    def test_replay_stats_export_and_inspect_exit_zero(self):
        root = Path(tempfile.mkdtemp(prefix="raw-separator-"))
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        (root / "home").mkdir()
        trace_dir = root / "traces"
        store = TraceStore(str(trace_dir), use_workspace_env=False)
        sessions = {
            separator: raw_separator_session(store, separator)[0]
            for separator in RAW_SEPARATORS
        }
        env = without_telemetry({
            key: value
            for key, value in os.environ.items()
            if not key.startswith("AGENT_STRACE_") and key != "AGENT_TRACE_DIR"
        })
        env["PYTHONPATH"] = str(SRC_ROOT)
        env["HOME"] = env["USERPROFILE"] = str(root / "home")
        env["PYTHONIOENCODING"] = "utf-8"
        jobs = [
            (separator, command)
            for separator in RAW_SEPARATORS
            for command in ("replay", "stats", "export", "inspect")
        ]

        def run(job):
            separator, command = job
            extra = ["--format", "json"] if command == "export" else []
            return subprocess.run(
                [sys.executable, "-m", "agent_trace.entry", "--trace-dir", str(trace_dir),
                 command, sessions[separator], *extra],
                capture_output=True, text=True, encoding="utf-8",
                env=env, cwd=root, timeout=120,
            )

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(run, jobs))
        for (separator, command), result in zip(jobs, results):
            with self.subTest(separator=hex(ord(separator)), command=command):
                self.assertEqual(result.returncode, 0, result.stderr)
                if command == "export":
                    events = json.loads(result.stdout)
                    self.assertEqual(len(events), 3)
                    self.assertEqual(
                        events[1]["data"]["arguments"]["command"], f"echo a{separator}b"
                    )


# json.loads raises RecursionError on text nested this deep on every CI
# Python. 3.14 limits nesting by stack size, so 100,000 levels still parses.
TOO_DEEP_FOR_JSON = 1_000_000
# json.loads parses this on 3.12 and later, but dataclasses.asdict ran out of
# stack on it, so inspect crashed.
TOO_DEEP_TO_COPY = 3_000


def nested(levels: int) -> str:
    """Return JSON text that nests ``levels`` objects around a string."""
    return '{"a":' * levels + '"x"' + "}" * levels


def deep_meta(levels: int) -> str:
    """Return meta.json text for bbbb2222 whose agent_name nests ``levels`` objects."""
    return '{"session_id":"bbbb2222","agent_name":' + nested(levels) + "}"


def store_with_corrupt_meta(root: Path, meta_text: str) -> TraceStore:
    """Return a store holding good session aaaa1111 and bbbb2222 with ``meta_text``."""
    store = TraceStore(str(root), use_workspace_env=False)
    store.create_session(SessionMeta(session_id="aaaa1111", tenant_id="acme", started_at=1.0))
    store.create_session(SessionMeta(session_id="bbbb2222", started_at=2.0))
    (root / "bbbb2222" / "meta.json").write_text(meta_text, encoding="utf-8")
    return store


class TestCorruptSessionMeta(unittest.TestCase):
    """A meta.json that is too deep or not an object is corrupt, like broken JSON."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="corrupt-meta-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)

    def test_listing_skips_it_and_session_reads_refuse_it(self):
        cases = [
            ("too deep for json.loads", deep_meta(TOO_DEEP_FOR_JSON),
             "metadata nests more than 128 levels"),
            ("too deep to copy", deep_meta(TOO_DEEP_TO_COPY),
             "metadata nests more than 128 levels"),
            ("array", "[]", "metadata is not a JSON object"),
            ("null", "null", "metadata is not a JSON object"),
        ]
        for index, (label, text, reason) in enumerate(cases):
            with self.subTest(label):
                store = store_with_corrupt_meta(self.root / str(index), text)
                self.assertEqual([m.session_id for m in store.list_sessions()], ["aaaa1111"])
                message = f"^session bbbb2222 has a corrupt meta.json: {reason}$"
                with self.assertRaisesRegex(CorruptSessionMetaError, message):
                    store.find_session("bbbb")
                with self.assertRaisesRegex(CorruptSessionMetaError, message):
                    store.load_meta("bbbb2222")
                with self.assertRaisesRegex(CorruptSessionMetaError, message):
                    store.update_meta(SessionMeta(session_id="bbbb2222", started_at=2.0))
                with self.assertRaisesRegex(
                    ValueError, "^corrupt session in tenant store: bbbb2222$"
                ):
                    store.list_sessions_strict()

    def test_attribution_nested_up_to_the_limit_loads(self):
        store = store_with_corrupt_meta(
            self.root, '{"session_id":"bbbb2222","attribution":' + nested(127) + "}"
        )
        meta = store.load_meta("bbbb2222")
        self.assertEqual(SessionMeta.from_json(meta.to_json()).attribution, meta.attribution)
        self.assertEqual(len(store.list_sessions()), 2)

        (self.root / "bbbb2222" / "meta.json").write_text(
            '{"session_id":"bbbb2222","attribution":' + nested(128) + "}", encoding="utf-8"
        )
        with self.assertRaisesRegex(CorruptSessionMetaError, "nests more than 128 levels$"):
            store.load_meta("bbbb2222")
        self.assertEqual(len(store.list_sessions()), 1)

    def test_create_session_refuses_metadata_it_could_not_read_back(self):
        store = TraceStore(str(self.root), use_workspace_env=False)
        meta = SessionMeta(session_id="cccc3333", attribution=json.loads(nested(128)))
        with self.assertRaisesRegex(ValueError, "^metadata nests more than 128 levels$"):
            store.create_session(meta)
        self.assertFalse((self.root / "cccc3333").exists())


class TestCorruptSessionMetaCommands(unittest.TestCase):
    """The commands on a store where one meta.json is corrupt."""

    def test_commands_skip_the_session_or_refuse_it_in_one_line(self):
        root = Path(tempfile.mkdtemp(prefix="corrupt-meta-"))
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        (root / "home").mkdir()
        too_deep = "metadata nests more than 128 levels"
        reasons = {}
        for name, meta_text, reason in (
            ("too-deep-for-json", deep_meta(TOO_DEEP_FOR_JSON), too_deep),
            ("too-deep-to-copy", deep_meta(TOO_DEEP_TO_COPY), too_deep),
            ("bad-parent-id", '{"session_id":"bbbb2222","parent_session_id":"../evil"}',
             "invalid stored parent session ID"),
        ):
            store_with_corrupt_meta(root / name, meta_text)
            reasons[name] = reason
        env = without_telemetry({
            key: value
            for key, value in os.environ.items()
            if not key.startswith("AGENT_STRACE_") and key != "AGENT_TRACE_DIR"
        })
        env["PYTHONPATH"] = str(SRC_ROOT)
        env["HOME"] = env["USERPROFILE"] = str(root / "home")
        env["PYTHONIOENCODING"] = "utf-8"

        def run(job):
            name, command = job
            return subprocess.run(
                [sys.executable, "-m", "agent_trace.entry", "--trace-dir",
                 str(root / name), *command],
                capture_output=True, text=True, encoding="utf-8",
                env=env, cwd=root, timeout=120,
            )

        readers = [(cmd, "bbbb2222") for cmd in ("inspect", "replay", "export", "stats", "health")]
        strict = "corrupt session in tenant store: bbbb2222\n"
        expected = {
            ("tenant", "report"): (1, "", "Error: " + strict),
            ("tenant", "export", "acme"): (1, "", "Export failed: " + strict),
            ("cognitive-debt",): (1, "", "Error: trace input could not be read safely\n"),
        }
        listing = [("list",), ("stats",), ("health", "--format", "json")]
        jobs = [(name, command) for name in reasons for command in [*listing, *readers, *expected]]
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(run, jobs))
        # Run last: it would delete aaaa1111 if it ignored the corrupt session.
        deletes = [run((name, ("tenant", "delete", "acme", "--confirm"))) for name in reasons]

        for (name, command), result in zip(jobs, results):
            with self.subTest(store=name, command=command):
                self.assertNotIn("Traceback", result.stderr)
                if command in readers:
                    refused = f"Error: session bbbb2222 has a corrupt meta.json: {reasons[name]}\n"
                    self.assertEqual(
                        (result.returncode, result.stdout, result.stderr), (1, "", refused)
                    )
                elif command in expected:
                    self.assertEqual(
                        (result.returncode, result.stdout, result.stderr), expected[command]
                    )
                elif command[0] == "health":
                    self.assertEqual(json.loads(result.stdout)["session_id"], "aaaa1111")
                else:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn("aaaa1111", result.stdout)
                    self.assertNotIn("bbbb2222", result.stdout)
        for name, result in zip(reasons, deletes):
            with self.subTest(store=name, command="tenant delete"):
                self.assertEqual(
                    (result.returncode, result.stderr), (1, "Deletion failed: " + strict)
                )
                self.assertTrue((root / name / "aaaa1111" / "meta.json").exists())


class TestCorruptSessionMetaLookupCommands(unittest.TestCase):
    """Commands given the ID or a prefix of a session with a corrupt meta.json name it."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="corrupt-lookup-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        (self.root / "home").mkdir()
        self.env = without_telemetry({
            key: value
            for key, value in os.environ.items()
            if not key.startswith("AGENT_STRACE_") and key != "AGENT_TRACE_DIR"
        })
        self.env["PYTHONPATH"] = str(SRC_ROOT)
        self.env["HOME"] = self.env["USERPROFILE"] = str(self.root / "home")
        self.env["PYTHONIOENCODING"] = "utf-8"
        from agent_trace.freeze import freeze_session

        good = TraceStore(str(self.root / "good"), use_workspace_env=False)
        good.create_session(SessionMeta(session_id="aaaa1111", started_at=1.0))
        self.fixture = self.root / "fixture.json"
        self.fixture.write_text(
            freeze_session(good, "aaaa1111").to_json() + "\n", encoding="utf-8"
        )

    def _store(self, name: str, *, readable: bool = True) -> Path:
        """Return a trace dir where bbbb2222 has one event and meta.json "{".

        With ``readable``, it also holds aaaa1111 of tenant acme.
        """
        trace_dir = self.root / name
        store = TraceStore(str(trace_dir), use_workspace_env=False)
        if readable:
            store.create_session(
                SessionMeta(session_id="aaaa1111", tenant_id="acme", started_at=1.0)
            )
        store.create_session(SessionMeta(session_id="bbbb2222", started_at=2.0))
        store.append_event(
            "bbbb2222", TraceEvent(EventType.USER_PROMPT, timestamp=2.0, data={"prompt": "hi"})
        )
        (trace_dir / "bbbb2222" / "meta.json").write_text("{", encoding="utf-8")
        with self.assertRaises(CorruptSessionMetaError) as loaded:
            store.load_meta("bbbb2222")
        self.corrupt = str(loaded.exception)
        return trace_dir

    def _check(self, trace_dir: Path, expected: dict) -> None:
        """Run each command in ``expected`` and compare (exit code, stdout, stderr)."""
        def run(command):
            return subprocess.run(
                [sys.executable, "-m", "agent_trace.entry", "--trace-dir", str(trace_dir),
                 *command],
                capture_output=True, text=True, encoding="utf-8",
                env=self.env, cwd=self.root, timeout=120,
            )

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(run, expected))
        for (command, want), result in zip(expected.items(), results):
            with self.subTest(command=command):
                self.assertNotIn("Traceback", result.stderr)
                self.assertEqual((result.returncode, result.stdout, result.stderr), want)

    def test_a_full_id_or_prefix_names_the_corrupt_meta_json(self):
        trace_dir = self._store("traces")
        refused = (1, "", f"Error: {self.corrupt}\n")
        expected = {}
        for typed in ("bbbb2222", "bbbb"):
            for command in (
                # These said "Session not found" even for the full ID.
                ("explain", typed),
                ("timeline", "--format", "json", typed),
                ("tree", "--format", "json", typed),
                ("replay", typed, "--tree"),
                ("stats", typed, "--include-subagents"),
                ("a2a-tree", typed),
                ("cost", typed),
                ("compare", "aaaa1111", typed),
                ("diff", "aaaa1111", typed),
                ("why", typed, "1"),
                ("share", typed, "--stdout"),
                ("share", typed, "--assignment"),
                ("freeze", typed),
                ("regression", str(self.fixture), typed),
                ("optimize", typed),
                ("export", typed, "--backend", "langfuse"),
                # These named it for the full ID only.
                ("inspect", typed),
                ("replay", typed),
                ("stats", typed),
                ("health", typed),
                ("export", typed, "--format", "json"),
                ("mcp-scan", "--session", typed),
            ):
                expected[command] = refused
            expected[("review", typed)] = (2, "", f"review: {self.corrupt}\n")
        # verify reads only events.ndjson, so the full ID still verifies.
        expected[("verify", "bbbb2222")] = (0, "✅ Chain intact — 1 events verified\n", "")
        expected[("verify", "bbbb")] = refused
        # cognitive-debt prints one line for any trace it cannot read.
        expected[("cognitive-debt", "--session", "bbbb")] = (
            1, "", "Error: trace input could not be read safely\n"
        )
        # The tenant of a corrupt session cannot be read, so a tenant lookup skips it.
        expected[("cost", "bbbb", "--tenant", "acme")] = (
            1, "", "Session not found for tenant acme: bbbb\n"
        )
        self._check(trace_dir, expected)

    def test_a_session_id_that_matches_nothing_is_named(self):
        trace_dir = self._store("traces")
        self._check(trace_dir, {
            ("optimize", "cccc"): (1, "", "Session not found: cccc\n"),
            ("export", "cccc", "--backend", "langfuse"): (1, "", "Session not found: cccc\n"),
        })

    def test_no_session_id_and_no_readable_session(self):
        trace_dir = self._store("only-corrupt", readable=False)
        no_session = "Session not found. Provide a session ID or record a session first.\n"
        self._check(trace_dir, {
            ("freeze",): (1, "", no_session),
            ("regression", str(self.fixture)): (1, "", no_session),
            ("optimize",): (1, "", "No sessions found.\n"),
        })


AMBIGUOUS_IDS = ("aaaa111100000001", "aaaa222200000002")
AMBIGUOUS = "session ID prefix aaaa matches 2 sessions: aaaa111100000001, aaaa222200000002"


class TestAmbiguousSessionPrefixCommands(unittest.TestCase):
    """A prefix that matches two sessions is refused, and nothing is written."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="ambiguous-lookup-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        (self.root / "home").mkdir()
        self.env = without_telemetry({
            key: value
            for key, value in os.environ.items()
            if not key.startswith("AGENT_STRACE_") and key != "AGENT_TRACE_DIR"
        })
        # standup is deprecated; its stderr warning is tested in test_cli.
        self.env["AGENT_STRACE_NO_DEPRECATION"] = "1"
        self.env["PYTHONPATH"] = str(SRC_ROOT)
        self.env["HOME"] = self.env["USERPROFILE"] = str(self.root / "home")
        self.env["PYTHONIOENCODING"] = "utf-8"
        from agent_trace.freeze import freeze_session

        self.trace_dir = self.root / "traces"
        store = TraceStore(str(self.trace_dir), use_workspace_env=False)
        for number, session_id in enumerate(AMBIGUOUS_IDS, start=1):
            store.create_session(SessionMeta(session_id=session_id, started_at=float(number)))
            store.append_event(session_id, TraceEvent(
                EventType.USER_PROMPT, timestamp=float(number), data={"prompt": "hi"}
            ))
        self.fixture = self.root / "fixture.json"
        self.fixture.write_text(
            freeze_session(store, AMBIGUOUS_IDS[0]).to_json() + "\n", encoding="utf-8"
        )
        # eval gate reads its config before it looks up the session.
        self.gate_config = self.root / "gate.yaml"
        self.gate_config.write_text(
            "evals:\n"
            "  - name: no-errors\n"
            "    scorer: error_count\n"
            "    threshold: 0\n"
            "    fail_on: above\n",
            encoding="utf-8",
        )

    def test_each_command_refuses_the_prefix_and_writes_nothing(self):
        first = AMBIGUOUS_IDS[0]
        commands = [
            ("inspect", "aaaa"),
            ("replay", "aaaa"),
            ("replay", "aaaa", "--tree"),
            ("export", "aaaa", "--format", "json"),
            ("export", "aaaa", "--format", "eu-ai-act"),
            ("export", "aaaa", "--backend", "langfuse"),
            ("export", "aaaa", "--anonymize"),
            ("stats", "aaaa"),
            ("stats", "aaaa", "--include-subagents"),
            ("cost", "aaaa"),
            ("explain", "aaaa"),
            ("timeline", "--format", "json", "aaaa"),
            ("tree", "--format", "json", "aaaa"),
            ("a2a-tree", "aaaa"),
            ("compare", first, "aaaa"),
            ("diff", first, "aaaa"),
            ("why", "aaaa", "1"),
            ("share", "aaaa", "--stdout"),
            ("share", "aaaa", "--assignment"),
            ("freeze", "aaaa"),
            ("regression", str(self.fixture), "aaaa"),
            ("optimize", "aaaa"),
            ("mcp-scan", "--session", "aaaa"),
            ("verify", "aaaa"),
            ("cognitive-debt", "--session", "aaaa"),
            ("identity", "sign", "aaaa"),
            ("identity", "verify", "aaaa"),
            ("audit", "aaaa"),
            ("postmortem", "aaaa"),
            ("token-budget", "aaaa"),
            ("standup", "--no-llm", "aaaa"),
            ("lint", "aaaa"),
            ("compaction", "aaaa"),
            ("skills", "aaaa"),
            ("baseline", "check", "aaaa"),
            ("compliance", "export", "aaaa"),
            ("policy", "generate", "--dry-run", "aaaa"),
            ("eval", "run", "aaaa"),
            ("eval", "gate", "aaaa", "--config", str(self.gate_config)),
            ("eval", "compare", first, "aaaa"),
        ]

        def run(command):
            return subprocess.run(
                [sys.executable, "-m", "agent_trace.entry", "--trace-dir", str(self.trace_dir),
                 *command],
                capture_output=True, text=True, encoding="utf-8",
                env=self.env, cwd=self.root, timeout=120,
            )

        before = tree_snapshot(self.root)
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(run, commands))
        for command, result in zip(commands, results):
            with self.subTest(command=command):
                self.assertEqual(
                    (result.returncode, result.stdout, result.stderr),
                    (1, "", f"Error: {AMBIGUOUS}\n"),
                )
        self.assertEqual(tree_snapshot(self.root), before)


# Each one cannot name a session directory.
INVALID_SESSION_ARGUMENTS = ("..", "a/b", "a\\b", "x\x01y")


class TestInvalidSessionArgument(unittest.TestCase):
    """An ID or prefix that cannot name a session directory raises
    InvalidSessionIDError, which shows the argument with repr()."""

    def test_lookups_and_session_path_helpers_raise_it(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = TraceStore(tmp.name, use_workspace_env=False)
        store.create_session(SessionMeta(session_id="okay", started_at=1.0))
        calls = {
            "session_exists": store.session_exists,
            "find_session": store.find_session,
            "load_meta": store.load_meta,
            "load_events": store.load_events,
            "checkpoint_path": store.checkpoint_path,
            "_session_dir": store._session_dir,
        }
        for value in INVALID_SESSION_ARGUMENTS:
            for name, call in calls.items():
                with self.subTest(value=value, call=name):
                    with self.assertRaises(InvalidSessionIDError) as raised:
                        call(value)
                    # Callers that catch ValueError still catch it.
                    self.assertIsInstance(raised.exception, ValueError)
                    self.assertEqual(
                        (str(raised.exception), raised.exception.value),
                        (f"invalid session ID or prefix: {value!r}", value),
                    )


SESSION_PATH_ESCAPES = "^session path escapes the trace store$"
SESSION_ID_RENAMED = "^session ID names another directory in the trace store$"


class TestSessionDirContainment(unittest.TestCase):
    """_session_dir checks the normalized path against the store on its own,
    and returns the store's own spelling of the path."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "a").mkdir()
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.root)

    def test_the_path_is_the_store_directory_joined_with_the_id(self):
        for base in ("traces", "a/../dotted", ".", str(self.root / "absolute")):
            with self.subTest(base=base):
                store = TraceStore(base, use_workspace_env=False)
                store.create_session(SessionMeta(session_id="run1", started_at=1.0))
                self.assertEqual(store._session_dir("run1"), Path(base) / "run1")
                self.assertEqual(store.load_meta("run1").session_id, "run1")

    def test_a_store_at_the_filesystem_root_keeps_its_sessions_below_it(self):
        # Nothing is written: read_only skips the .gitignore, and
        # _session_dir only looks at the path.
        anchor = Path(self.root.anchor)
        store = TraceStore(anchor, use_workspace_env=False, read_only=True)
        name = "agent-strace-test-" + os.urandom(8).hex()
        self.assertEqual(store._session_dir(name), anchor / name)

    def test_a_path_that_leaves_the_store_is_refused_without_the_id_check(self):
        store = TraceStore("traces", use_workspace_env=False)
        with patch("agent_trace.store.validate_session_argument", side_effect=str):
            for value in ("../outside", "a/../../outside", str(self.root / "outside")):
                with self.subTest(value=value):
                    with self.assertRaisesRegex(ValueError, SESSION_PATH_ESCAPES):
                        store._session_dir(value)
            # These stay in the store but normalize to another name.
            for value in ("a/../run1", "./run1"):
                with self.subTest(value=value):
                    with self.assertRaisesRegex(ValueError, SESSION_ID_RENAMED):
                        store._session_dir(value)

    def test_a_name_windows_trims_is_refused_there_and_kept_elsewhere(self):
        store = TraceStore("traces", use_workspace_env=False)
        for value in ("run1.", "run1 "):
            with self.subTest(value=value):
                if os.name == "nt":
                    # Windows drops the trailing dot or space, so the ID names run1.
                    with self.assertRaisesRegex(ValueError, SESSION_ID_RENAMED):
                        store._session_dir(value)
                else:
                    self.assertEqual(store._session_dir(value), Path("traces") / value)


class TestSessionTheStoreRefusesToRead(unittest.TestCase):
    """A session whose directory or meta.json is a symlink, or whose meta.json
    is not a regular file, reads as missing. Writes still refuse it."""

    def make(self, state: str) -> tuple[TraceStore, Path]:
        """Return a store with run1 in ``state`` next to run10, and the outside directory."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        outside = Path(tmp.name)
        store = TraceStore(str(outside / "traces"), use_workspace_env=False)
        for session_id in ("run1", "run10"):
            store.create_session(SessionMeta(session_id=session_id, started_at=1.0))
        if state == "meta.json a directory":
            meta = store.base_dir / "run1" / "meta.json"
            meta.unlink()
            meta.mkdir()
        else:
            make_run1_not_a_session(store.base_dir, outside, state)
        return store, outside

    def test_it_does_not_exist_and_no_prefix_finds_it(self):
        for state in ("run1 a symlinked directory", "meta.json a symlink", "meta.json a directory"):
            with self.subTest(state=state):
                store, _ = self.make(state)
                self.assertFalse(store.session_exists("run1"))
                self.assertIsNone(store.find_session("run1"))
                self.assertTrue(store.session_exists("run10"))

    def test_a_symlinked_session_directory_reads_as_missing_and_refuses_writes(self):
        store, outside = self.make("run1 a symlinked directory")
        target = tree_snapshot(outside / "run1")
        self.assertFalse(store.session_exists("run1"))
        writes = {
            "create_session": lambda: store.create_session(SessionMeta(session_id="run1")),
            "update_meta": lambda: store.update_meta(SessionMeta(session_id="run1")),
            "append_event": lambda: store.append_event(
                "run1", TraceEvent(EventType.USER_PROMPT, data={"prompt": "hi"})
            ),
        }
        for name, write in writes.items():
            with self.subTest(write=name):
                with self.assertRaisesRegex(ValueError, "^refusing symlinked session directory$"):
                    write()
        self.assertEqual(tree_snapshot(outside / "run1"), target)


OTHER_SESSION = "other-session-4c1d"
OTHER_TENANT = "other-tenant-4c1d"
# The byte 0xff is not UTF-8. The store writes ASCII JSON, so only another
# writer, an edit or a damaged disk leaves such a byte.
NOT_UTF8_LINE = b'{"event_type": "error", "data": {"m": "\xff"}}'


def event_line(**fields) -> str:
    """Return one readable event line, with ``fields`` set or replaced."""
    record = json.loads(TraceEvent(
        EventType.USER_PROMPT, timestamp=1.0, data={"prompt": "hi"}, tenant_id=""
    ).to_json())
    record.update(fields)
    return json.dumps(record)


def deep_event_line(levels: int) -> str:
    """Return an event line that nests ``levels`` objects, the event included."""
    return (
        '{"event_type":"tool_call","timestamp":1.0,"event_id":"deep","data":'
        + nested(levels - 1) + "}"
    )


def write_session_lines(
    store: TraceStore, lines: list[str | bytes], *, tenant_id: str = "", started_at: float = 1.0
) -> str:
    """Create a session whose events.ndjson holds ``lines`` as written. Returns its ID."""
    meta = SessionMeta(started_at=started_at, tenant_id=tenant_id)
    store.create_session(meta)
    events_file = store._session_dir(meta.session_id) / "events.ndjson"
    events_file.write_bytes(b"".join(
        (line if isinstance(line, bytes) else line.encode("utf-8")) + b"\n" for line in lines
    ))
    return meta.session_id


def name_other_session_in_meta(store: TraceStore, session_id: str) -> None:
    meta_file = store._session_dir(session_id) / "meta.json"
    data = json.loads(meta_file.read_text(encoding="utf-8"))
    data["session_id"] = OTHER_SESSION
    meta_file.write_text(json.dumps(data), encoding="utf-8")


def tree_snapshot(root: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(root)): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


class TestRefusedSessions(unittest.TestCase):
    """A session whose files name another session or tenant, or hold a line
    that is not an event, is refused with a message that names only the
    session directory."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = TraceStore(tmp.name, use_workspace_env=False)

    def assert_refused(self, error, session_id, reason):
        with self.assertRaises(error) as raised:
            self.store.load_events(session_id)
        exc = raised.exception
        self.assertEqual(str(exc), f"cannot read session {session_id}: {reason}")
        self.assertEqual((exc.session_id, exc.reason), (session_id, reason))
        self.assertNotIn(OTHER_SESSION, str(exc))
        self.assertNotIn(OTHER_TENANT, str(exc))

    def test_a_meta_json_that_names_another_session_is_refused_first(self):
        # load_events reads meta.json first, so this wins over the bad line.
        session_id = write_session_lines(self.store, ["{"])
        name_other_session_in_meta(self.store, session_id)
        for load in (self.store.load_meta, self.store.load_events):
            with self.subTest(load.__name__):
                with self.assertRaises(CorruptSessionMetaError) as raised:
                    load(session_id)
                self.assertEqual(
                    str(raised.exception),
                    f"session {session_id} has a corrupt meta.json: "
                    "metadata session ID does not match its directory",
                )

    def test_each_event_mismatch_names_the_directory_and_not_the_other_id(self):
        cases = [
            ("event session",
             write_session_lines(self.store, [event_line(), event_line(session_id=OTHER_SESSION)]),
             "event session ID does not match its directory"),
            ("numeric event session",
             write_session_lines(self.store, [event_line(session_id=5)]),
             "event session ID does not match its directory"),
            ("event tenant",
             write_session_lines(
                 self.store, [event_line(tenant_id=OTHER_TENANT)], tenant_id="team-a"
             ),
             "event tenant does not match session metadata"),
        ]
        for name, session_id, reason in cases:
            with self.subTest(name):
                self.assert_refused(SessionMismatchError, session_id, reason)

    def test_each_unreadable_kind_names_the_line_and_the_kind(self):
        cases = [
            ("{not json", "is not valid JSON"),
            ("   ", "is not valid JSON"),
            ("[" * TOO_DEEP_FOR_JSON + "]" * TOO_DEEP_FOR_JSON, "is nested too deeply"),
            (deep_event_line(MAX_EVENT_DEPTH + 1), "is nested too deeply"),
            (deep_event_line(TOO_DEEP_TO_COPY), "is nested too deeply"),
            ("[1, 2]", "is an array, not an object"),
            ('"made_up"', "is a string, not an object"),
            ("5", "is a number, not an object"),
            ("null", "is null, not an object"),
            ("true", "is a boolean, not an object"),
            ('{"timestamp": 1.0}', "has no event_type"),
        ]
        for event_type in ("made_up", 5, None, ["tool_call"], "TOOL_CALL"):
            cases.append((event_line(event_type=event_type), "has an unknown event_type"))
        digit_limit = sys.get_int_max_str_digits() if hasattr(sys, "get_int_max_str_digits") else 0
        if digit_limit:
            cases.append((
                '{"event_type": "user_prompt", "n": ' + "1" * (digit_limit + 1) + "}",
                "has a number with too many digits",
            ))
        for line, problem in cases:
            with self.subTest(line=line[:30], problem=problem):
                session_id = write_session_lines(self.store, [event_line(), line, event_line()])
                self.assert_refused(
                    UnreadableEventLineError, session_id, f"line 2 of events.ndjson {problem}"
                )

    def test_line_numbers_count_blank_lines_and_the_other_unreadable_lines(self):
        good = event_line()
        cases = [
            (["", "", good, "{", good], "line 4 of events.ndjson is not valid JSON"),
            (["\r", "\r", good + "\r", "{\r"], "line 4 of events.ndjson is not valid JSON"),
            ([good, "", "{", good], "line 3 of events.ndjson is not valid JSON"),
            ([good, "{", "[1]", good],
             "line 2 of events.ndjson is not valid JSON; 1 more line is unreadable"),
            ([good, "[1]", "{", '{"a": 1}', good],
             "line 2 of events.ndjson is an array, not an object; "
             "2 more lines are unreadable"),
        ]
        for lines, reason in cases:
            with self.subTest(reason):
                session_id = write_session_lines(self.store, lines)
                self.assert_refused(UnreadableEventLineError, session_id, reason)

    def test_a_mismatch_wins_over_an_unreadable_line(self):
        session_id = write_session_lines(self.store, ["{", event_line(session_id=OTHER_SESSION)])
        self.assert_refused(
            SessionMismatchError, session_id, "event session ID does not match its directory"
        )

    def test_unreadable_lines_list_collects_the_lines_and_keeps_the_events(self):
        good = event_line()
        session_id = write_session_lines(self.store, [good, "{", "[1]", good])
        lines: list[tuple[int, str]] = []
        events = self.store.load_events(session_id, unreadable_lines=lines)
        self.assertEqual(len(events), 2)
        self.assertEqual(lines, [(2, "is not valid JSON"), (3, "is an array, not an object")])
        self.assertEqual(
            unreadable_lines_reason(lines),
            "line 2 of events.ndjson is not valid JSON; 1 more line is unreadable",
        )
        # A mismatch still raises, and a store without unreadable lines adds none.
        mismatched = write_session_lines(self.store, ["{", event_line(session_id=OTHER_SESSION)])
        with self.assertRaises(SessionMismatchError):
            self.store.load_events(mismatched, unreadable_lines=[])
        clean: list[tuple[int, str]] = []
        self.store.load_events(write_session_lines(self.store, [good]), unreadable_lines=clean)
        self.assertEqual(clean, [])

    def test_a_line_that_is_not_utf8_is_unreadable(self):
        good = event_line()
        cases = [
            ([good, good, NOT_UTF8_LINE], "line 3 of events.ndjson is not valid UTF-8"),
            (["", good, NOT_UTF8_LINE], "line 3 of events.ndjson is not valid UTF-8"),
            ([good, NOT_UTF8_LINE, "{", good],
             "line 2 of events.ndjson is not valid UTF-8; 1 more line is unreadable"),
            ([good, "{", NOT_UTF8_LINE],
             "line 2 of events.ndjson is not valid JSON; 1 more line is unreadable"),
            # In Latin-1, 0x85 is a line break and 0xa0 is a space.
            ([b"\x85", good, b"\xa0"],
             "line 1 of events.ndjson is not valid UTF-8; 1 more line is unreadable"),
        ]
        for lines, reason in cases:
            with self.subTest(lines=lines):
                session_id = write_session_lines(self.store, lines)
                self.assert_refused(UnreadableEventLineError, session_id, reason)

    def test_a_mismatch_wins_over_a_line_that_is_not_utf8(self):
        session_id = write_session_lines(
            self.store, [NOT_UTF8_LINE, event_line(session_id=OTHER_SESSION)]
        )
        self.assert_refused(
            SessionMismatchError, session_id, "event session ID does not match its directory"
        )

    def test_the_json_escape_of_such_a_byte_still_loads(self):
        # json.dumps writes the code point U+DCFF as the six characters \udcff.
        escaped = event_line(data={"m": "\udcff"})
        self.assertIn("\\udcff", escaped)
        session_id = write_session_lines(self.store, [escaped])
        self.assertEqual(self.store.load_events(session_id)[0].data, {"m": "\udcff"})
        session_id = write_session_lines(self.store, [escaped, NOT_UTF8_LINE])
        self.assert_refused(
            UnreadableEventLineError, session_id, "line 2 of events.ndjson is not valid UTF-8"
        )

    def test_writers_refuse_a_line_that_is_not_utf8_and_write_nothing(self):
        reason = "line 2 of events.ndjson is not valid UTF-8; 1 more line is unreadable"
        good = event_line()
        # load_events reads CRLF and a lone CR as one line break, so each file
        # holds the same three lines. The writers read the bytes as written
        # and must name the same line.
        files = {
            "LF": [good, NOT_UTF8_LINE, "{"],
            "CRLF": [good + "\r", NOT_UTF8_LINE + b"\r", "{\r"],
            "lone CR": [good.encode("utf-8") + b"\r" + NOT_UTF8_LINE, "{"],
        }

        def event():
            return TraceEvent(EventType.USER_PROMPT, timestamp=2.0, data={}, tenant_id="")

        writers = {
            "append_event": lambda session_id: self.store.append_event(session_id, event()),
            "append_events": lambda session_id: self.store.append_events(session_id, [event()]),
            "tag_session": lambda session_id: self.store.tag_session(session_id, "team-a"),
        }
        for ending, lines in files.items():
            for name, write in writers.items():
                with self.subTest(ending, writer=name):
                    session_id = write_session_lines(self.store, lines)
                    self.assert_refused(UnreadableEventLineError, session_id, reason)
                    before = tree_snapshot(self.store.base_dir)
                    with self.assertRaises(UnreadableEventLineError) as raised:
                        write(session_id)
                    self.assertEqual(
                        str(raised.exception), f"cannot read session {session_id}: {reason}"
                    )
                    self.assertEqual(tree_snapshot(self.store.base_dir), before)

    def test_an_event_at_the_depth_limit_loads_and_round_trips(self):
        line = deep_event_line(MAX_EVENT_DEPTH)
        session_id = write_session_lines(self.store, [event_line(), line])
        events = self.store.load_events(session_id)
        self.assertEqual(len(events), 2)
        self.assertEqual(json.loads(events[1].to_json())["data"], json.loads(line)["data"])
        self.assertEqual(TraceEvent.from_json(events[1].to_json()).data, events[1].data)

    def test_from_json_refuses_an_event_nested_too_deeply(self):
        for line in (
            deep_event_line(MAX_EVENT_DEPTH + 1),
            deep_event_line(TOO_DEEP_TO_COPY),
            "[" * TOO_DEEP_FOR_JSON + "]" * TOO_DEEP_FOR_JSON,
        ):
            with self.subTest(length=len(line)):
                with self.assertRaisesRegex(
                    ValueError, f"^event nests more than {MAX_EVENT_DEPTH} levels$"
                ):
                    TraceEvent.from_json(line)

    def test_writers_refuse_an_event_nested_too_deeply_and_write_nothing(self):
        @dataclass
        class Node:
            child: Any

        @dataclass
        class DictNode(dict):
            child: Any

        def nested_dicts(levels):
            # Built in Python: json.loads cannot read 3,000 levels on 3.10 and 3.11.
            data = "x"
            for _ in range(levels - 1):
                data = {"a": data}
            return data

        def nested(node_class):
            def build(levels):
                # asdict writes each node as an object of its fields, one level
                # under its parent, even a node that is also a dict.
                node = "x"
                for _ in range(levels - 2):
                    node = node_class(node)
                return {"a": node}

            build.__name__ = f"nested_{node_class.__name__}"
            return build

        def event(data):
            return TraceEvent(EventType.TOOL_CALL, timestamp=1.0, data=data, tenant_id="")

        writers = {
            "append_event": lambda session_id, e: self.store.append_event(session_id, e),
            "append_events": lambda session_id, e: self.store.append_events(session_id, [e]),
            "to_json": lambda session_id, e: e.to_json(),
        }
        for build in (nested_dicts, nested(Node), nested(DictNode)):
            for levels in (MAX_EVENT_DEPTH + 1, TOO_DEEP_TO_COPY):
                for name, write in writers.items():
                    with self.subTest(build.__name__, levels=levels, writer=name):
                        session_id = write_session_lines(self.store, [event_line()])
                        before = tree_snapshot(self.store.base_dir)
                        with self.assertRaisesRegex(
                            ValueError, f"^event nests more than {MAX_EVENT_DEPTH} levels$"
                        ):
                            write(session_id, event(build(levels)))
                        self.assertEqual(tree_snapshot(self.store.base_dir), before)
            with self.subTest(build.__name__, levels=MAX_EVENT_DEPTH):
                session_id = write_session_lines(self.store, [event_line()])
                self.store.append_event(session_id, event(build(MAX_EVENT_DEPTH)))
                self.assertEqual(len(self.store.load_events(session_id)), 2)

    def test_tag_session_refuses_an_event_nested_too_deeply_before_it_writes(self):
        session_id = write_session_lines(
            self.store, [event_line(), deep_event_line(MAX_EVENT_DEPTH + 1)]
        )
        before = tree_snapshot(self.store.base_dir)
        with self.assertRaisesRegex(ValueError, "event nests more than"):
            self.store.tag_session(session_id, "team-a")
        self.assertEqual(tree_snapshot(self.store.base_dir), before)


class TestRefusedSessionCommands(unittest.TestCase):
    """Read commands print one Error line for a refused session and write nothing."""

    def test_read_commands_print_one_line_that_names_only_the_session(self):
        root = Path(tempfile.mkdtemp(prefix="refused-session-"))
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        (root / "home").mkdir()
        good = event_line()
        single = [["replay"], ["inspect"], ["export", "--format", "json"], ["stats"]]
        cases = {}

        def case(name, lines, reason, commands, *, tenant_id="", meta_names_other=False):
            trace_dir = root / name
            store = TraceStore(str(trace_dir), use_workspace_env=False)
            write_session_lines(store, [good], started_at=1.0)
            session_id = write_session_lines(store, lines, tenant_id=tenant_id, started_at=2.0)
            message = f"cannot read session {session_id}: {reason}"
            if meta_names_other:
                name_other_session_in_meta(store, session_id)
                message = f"session {session_id} has a corrupt meta.json: {reason}"
            cases[name] = (trace_dir, session_id, message, commands)

        case("meta-session", [good], "metadata session ID does not match its directory",
             single, meta_names_other=True)
        case("event-session", [good, event_line(session_id=OTHER_SESSION)],
             "event session ID does not match its directory", single + [["standup"]])
        case("event-session-number", [event_line(session_id=5)],
             "event session ID does not match its directory", [["replay"]])
        case("event-tenant", [event_line(tenant_id=OTHER_TENANT)],
             "event tenant does not match session metadata", single, tenant_id="team-a")
        case("not-json", [good, "{", good], "line 2 of events.ndjson is not valid JSON",
             [["replay"], ["standup"]])
        case("not-utf8", [good, NOT_UTF8_LINE, good], "line 2 of events.ndjson is not valid UTF-8",
             single + [["standup"], ["export", "--format", "eu-ai-act"]])
        case("array", [good, "[1]"], "line 2 of events.ndjson is an array, not an object",
             [["replay"]])
        case("no-event-type", ['{"timestamp": 1.0}'], "line 1 of events.ndjson has no event_type",
             [["replay"]])
        case("unknown-event-type", [event_line(event_type="made_up")],
             "line 1 of events.ndjson has an unknown event_type", [["replay"]])
        # json.loads parses this line, but to_json once ran out of stack on it.
        case("too-deep", [good, deep_event_line(TOO_DEEP_TO_COPY)],
             "line 2 of events.ndjson is nested too deeply",
             single + [["share"], ["export", "--format", "otlp"]])

        env = without_telemetry({
            key: value
            for key, value in os.environ.items()
            if not key.startswith("AGENT_STRACE_") and key != "AGENT_TRACE_DIR"
        })
        env["PYTHONPATH"] = str(SRC_ROOT)
        env["HOME"] = env["USERPROFILE"] = str(root / "home")
        env["PYTHONIOENCODING"] = "utf-8"
        # standup is deprecated; its stderr warning is tested in test_cli.
        env["AGENT_STRACE_NO_DEPRECATION"] = "1"
        jobs = [(name, command) for name, spec in cases.items() for command in spec[3]]
        before = tree_snapshot(root)

        def run(job):
            name, command = job
            trace_dir, session_id = cases[name][:2]
            # standup with no session ID reads the newest session.
            argv = command[:1] + ([] if command[0] == "standup" else [session_id]) + command[1:]
            return subprocess.run(
                [sys.executable, "-m", "agent_trace.entry", "--trace-dir", str(trace_dir), *argv],
                capture_output=True, text=True, encoding="utf-8",
                env=env, cwd=root, timeout=120,
            )

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(run, jobs))
        for (name, command), result in zip(jobs, results):
            message = cases[name][2]
            with self.subTest(case=name, command=" ".join(command)):
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertEqual(result.stderr, f"Error: {message}\n")
                self.assertNotIn(OTHER_SESSION, result.stderr)
                self.assertNotIn(OTHER_TENANT, result.stderr)
        self.assertEqual(tree_snapshot(root), before)


# ---------------------------------------------------------------------------
# Event index: stored seq values, counts and the next prev_hash
# ---------------------------------------------------------------------------

def seq_line(seq: object, **fields) -> str:
    """Return one readable event line whose seq is ``seq``."""
    return event_line(event_id=f"e{seq}", seq=seq, **fields)


def whole_stream_prev_hash(text: str) -> str:
    """Return the prev_hash append_event computes from a read of the whole stream."""
    last_line = text.rstrip("\r\n").rsplit("\n", 1)[-1] if text.strip() else ""
    return hashlib.sha256(last_line.encode()).hexdigest() if last_line else ""


# Streams with the line endings, blank lines, whitespace and unfinished last
# lines that the hash and the counts must handle as a whole read does.
_ODD_STREAMS = (
    "", "\n", "\n\n", " ", " \n", "\r\n", "\r\n\r\n", "\r", "\r\r\n",
    seq_line(1), seq_line(1) + "\n", seq_line(1) + "\r\n", seq_line(1) + "\r\r\n",
    seq_line(1) + "\n\n\n", seq_line(1) + "\n \n", seq_line(1) + "\n\t\n",
    seq_line(1) + "\n" + seq_line(2), seq_line(1) + "\n" + seq_line(2)[:20],
    seq_line(1) + "\n\r", seq_line(1) + "\n\u2028", "\u2028" + seq_line(1) + "\n",
    seq_line(1) + "\u2028\n", "\x85\n" + seq_line(1) + "\x85", "\n\n" + seq_line(1),
    "{\n" + seq_line(1) + "\n", seq_line(1) + "\n{",
)


class TestStoredSeq(unittest.TestCase):
    def test_a_seq_is_an_integer_from_1_to_2_to_the_53_minus_1(self):
        self.assertEqual(MAX_SEQ, 2**53 - 1)
        for value in (1, 2, MAX_SEQ):
            with self.subTest(value=value):
                self.assertEqual(stored_seq(value), value)
        for value in (0, -1, MAX_SEQ + 1, 10**400, 1.0, 2.0, 1.5, float("nan"),
                      float("inf"), True, False, "1", "", None, [1], {"seq": 1}):
            with self.subTest(value=value):
                self.assertIsNone(stored_seq(value))


class TestSeqRuns(unittest.TestCase):
    def test_consecutive_values_are_one_run(self):
        runs = _SeqRuns()
        for seq in range(1, 1001):
            runs.add(seq)
        self.assertEqual((len(runs), runs.highest), (1, 1000))
        self.assertIn(1, runs)
        self.assertIn(1000, runs)
        self.assertNotIn(0, runs)
        self.assertNotIn(1001, runs)

    def test_runs_hold_what_a_set_holds(self):
        rng = random.Random(42)
        for _ in range(300):
            runs, values = _SeqRuns(), set()
            for _ in range(rng.randint(0, 60)):
                seq = rng.randint(1, 80)
                runs.add(seq)
                values.add(seq)
            self.assertEqual([seq for seq in range(82) if seq in runs], sorted(values))
            self.assertEqual(runs.highest, max(values, default=0))
            starts = [seq for seq in sorted(values) if seq - 1 not in values]
            ends = [seq for seq in sorted(values) if seq + 1 not in values]
            self.assertEqual((list(runs.starts), list(runs.ends)), (starts, ends))

    def test_update_holds_what_a_set_holds(self):
        rng = random.Random(7)
        # Below and above the size update inserts one value at a time.
        for size in (0, 1, 255, 256, 1000):
            for _ in range(20):
                runs, values = _SeqRuns(), set()
                for seq in (rng.randint(1, 3 * size + 50) for _ in range(rng.randint(0, 30))):
                    runs.add(seq)
                    values.add(seq)
                batch = [rng.randint(1, 3 * size + 50) for _ in range(size)]
                runs.update(batch)
                values.update(batch)
                with self.subTest(size=size):
                    ordered = sorted(values)
                    starts = [seq for seq in ordered if seq - 1 not in values]
                    ends = [seq for seq in ordered if seq + 1 not in values]
                    self.assertEqual((list(runs.starts), list(runs.ends)), (starts, ends))

    def test_the_largest_seq_fits(self):
        runs = _SeqRuns()
        for seq in (MAX_SEQ, 1, MAX_SEQ - 1):
            runs.add(seq)
        self.assertEqual((len(runs), runs.highest), (2, MAX_SEQ))
        self.assertIn(MAX_SEQ - 1, runs)
        self.assertNotIn(MAX_SEQ - 2, runs)


class TestEventIndex(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.path = self.dir / "events.ndjson"

    def write(self, path: Path, lines: list[str]) -> None:
        path.write_text("".join(line + "\n" for line in lines), encoding="utf-8", newline="\n")

    def append(self, path: Path, text: str) -> None:
        with open(path, "a", encoding="utf-8", newline="\n") as handle:
            handle.write(text)

    def counted_reads(self, index: EventIndex, path: Path):
        """Return the stream and the number of lines this read parsed."""
        import agent_trace.store as store_module

        with patch.object(store_module, "_line_facts", wraps=store_module._line_facts) as facts:
            stream = index.read(path)
        return stream, facts.call_count

    def test_a_missing_stream_holds_nothing_and_is_not_kept(self):
        index = EventIndex()
        stream = index.read(self.path)
        self.assertEqual((stream.event_count, stream.max_seq, stream.prev_hash), (0, 0, ""))
        self.assertFalse(stream.holds(1))
        self.assertEqual(len(index), 0)

    def test_counts_event_lines_and_the_highest_seq(self):
        # A line without seq counts; a line that is not an event does not.
        self.write(self.path, [seq_line(3), event_line(), seq_line(1), "{", "", seq_line(2)])
        stream = EventIndex().read(self.path)
        self.assertEqual((stream.event_count, stream.max_seq), (4, 3))
        self.assertEqual([seq for seq in range(5) if stream.holds(seq)], [1, 2, 3])

    def test_a_lone_cr_ends_a_line_as_load_events_reads_it(self):
        store = TraceStore(str(self.dir / "store"))
        store.create_session(SessionMeta(session_id="cr", started_at=1.0))
        events_file = store._session_dir("cr") / "events.ndjson"
        events_file.write_bytes((seq_line(1) + "\r" + seq_line(2) + "\n" + seq_line(3) + "\r").encode())
        stream = EventIndex().read(events_file)
        self.assertEqual(len(store.load_events("cr")), 3)
        self.assertEqual((stream.event_count, stream.max_seq), (3, 3))
        self.assertEqual([seq for seq in range(5) if stream.holds(seq)], [1, 2, 3])
        # read_text(newline="") needs Python 3.13; this is the same text.
        self.assertEqual(stream.prev_hash, whole_stream_prev_hash(events_file.read_bytes().decode("utf-8")))

    def test_a_cr_outside_a_crlf_ends_a_line_wherever_it_is(self):
        # load_events reads with universal newlines, so a CR outside a CRLF
        # splits a line. append_event hashes the whole LF line.
        cases = {
            seq_line(1) + "\r" + seq_line(2) + "\n": (2, 2),
            seq_line(1) + "\r" + seq_line(2): (2, 2),
            seq_line(1) + "\r\r" + seq_line(3) + "\r\n": (2, 3),
            seq_line(1) + "\r\n" + seq_line(2) + "\r": (2, 2),
            seq_line(1) + "\r\n": (1, 1),
        }
        for text, counts in cases.items():
            with self.subTest(text=text):
                self.path.write_bytes(text.encode("utf-8"))
                stream = EventIndex().read(self.path)
                self.assertEqual((stream.event_count, stream.max_seq), counts)
                self.assertTrue(stream.holds(1))
                self.assertEqual(stream.prev_hash, whole_stream_prev_hash(text))

    def test_a_seq_the_store_cannot_use_is_not_held(self):
        values = ["1", 0, -1, 1.5, 2.0, True, None, 2**53, [1]]
        self.write(self.path, [seq_line(value) for value in values])
        stream = EventIndex().read(self.path)
        self.assertEqual((stream.event_count, stream.max_seq), (len(values), 0))
        self.assertFalse(any(stream.holds(seq) for seq in (1, 2, 2**53)))

    def test_a_later_read_parses_only_the_appended_lines(self):
        index = EventIndex()
        self.write(self.path, [seq_line(seq) for seq in range(1, 51)])
        _, parsed = self.counted_reads(index, self.path)
        self.assertEqual(parsed, 50)
        stream, parsed = self.counted_reads(index, self.path)
        self.assertEqual((parsed, stream.event_count), (0, 50))
        self.append(self.path, seq_line(51) + "\n" + seq_line(52) + "\n")
        stream, parsed = self.counted_reads(index, self.path)
        self.assertEqual(parsed, 2)
        self.assertEqual((stream.event_count, stream.max_seq), (52, 52))

    def test_a_stream_stored_in_falling_order_is_merged_not_inserted(self):
        # One insert per line would move every run each time: quadratic.
        import agent_trace.store as store_module

        self.write(self.path, [seq_line(seq) for seq in range(4000, 0, -2)])
        merged = []

        def update(runs, values):
            merged.append(len(values))
            original_update(runs, values)

        original_update = _SeqRuns.update
        with patch.object(store_module, "_MERGE_BATCH", 500), patch.object(
            _SeqRuns, "add", autospec=True, side_effect=_SeqRuns.add
        ) as add, patch.object(_SeqRuns, "update", update):
            stream = EventIndex().read(self.path)
        self.assertEqual(add.call_count, 1)
        # The seqs below the highest wait until there are 500 of them, or as
        # many as the runs, so the merges walk the runs a few times in all.
        self.assertEqual(merged, [500, 501, 998])
        self.assertEqual((len(stream.seqs), stream.event_count, stream.max_seq), (2000, 2000, 4000))
        self.assertTrue(stream.holds(2))
        self.assertFalse(stream.holds(3))

    def test_prev_hash_is_the_one_a_whole_read_gives(self):
        for text in _ODD_STREAMS:
            with self.subTest(text=text):
                self.path.write_bytes(text.encode("utf-8"))
                self.assertEqual(
                    EventIndex().read(self.path).prev_hash, whole_stream_prev_hash(text)
                )
                # The same stream grown a few characters at a time, read
                # after each write by one index.
                index = EventIndex()
                self.path.write_bytes(b"")
                for end in range(0, len(text) + 3, 3):
                    self.path.write_bytes(text[:end].encode("utf-8"))
                    self.assertEqual(
                        index.read(self.path).prev_hash, whole_stream_prev_hash(text[:end]),
                        text[:end],
                    )

    def test_counts_match_load_events_for_every_stream_it_reads(self):
        store = TraceStore(str(self.dir / "store"))
        meta = SessionMeta(session_id="counted", started_at=1.0)
        store.create_session(meta)
        events_file = store._session_dir("counted") / "events.ndjson"
        pieces = ["\n", "\r\n", "\r", " ", "\t\n", "\u2028", "\x85", "{", "\n\n",
                  seq_line(1), seq_line(2), seq_line(3), event_line()]
        rng = random.Random(3)
        streams = list(_ODD_STREAMS) + [
            "".join(rng.choice(pieces) for _ in range(rng.randint(1, 8))) for _ in range(500)
        ]
        read = 0
        for text in streams:
            events_file.write_bytes(text.encode("utf-8"))
            try:
                events = store.load_events("counted")
            except UnreadableEventLineError:
                continue
            read += 1
            with self.subTest(text=text):
                stream = EventIndex().read(events_file)
                seqs = [stored_seq(extra_fields(e).get("seq")) for e in events]
                self.assertEqual(stream.event_count, len(events))
                self.assertEqual(stream.max_seq, max([s for s in seqs if s] or [0]))
                held = sorted({s for s in seqs if s})
                self.assertEqual([s for s in (1, 2, 3) if stream.holds(s)], held)
        self.assertGreater(read, 100)

    def test_an_unfinished_last_line_counts_until_the_stream_grows(self):
        index = EventIndex()
        self.path.write_text(seq_line(1) + "\n" + seq_line(2), encoding="utf-8")
        stream = index.read(self.path)
        self.assertEqual((stream.event_count, stream.max_seq), (2, 2))
        self.assertTrue(stream.holds(2))
        # A writer has written half of the next line.
        self.append(self.path, "\n" + seq_line(3)[:30])
        stream = index.read(self.path)
        self.assertEqual((stream.event_count, stream.max_seq), (2, 2))
        self.assertFalse(stream.holds(3))
        self.append(self.path, seq_line(3)[30:] + "\n")
        stream = index.read(self.path)
        self.assertEqual((stream.event_count, stream.max_seq), (3, 3))
        self.assertEqual(stream.prev_hash, whole_stream_prev_hash(self.path.read_text()))

    def test_a_replaced_stream_is_read_again(self):
        index = EventIndex()
        self.write(self.path, [seq_line(1), seq_line(2), seq_line(3)])
        index.read(self.path)
        # An atomic rewrite, as tag_session does: another file, larger.
        replacement = self.dir / "replacement"
        self.write(replacement, [seq_line(seq) for seq in (7, 8, 9, 10)])
        os.replace(replacement, self.path)
        stream = index.read(self.path)
        self.assertEqual((stream.event_count, stream.max_seq), (4, 10))
        self.assertFalse(stream.holds(1))
        # A replacement that changes only a line more than 4 KiB before the
        # end of the last read, and adds a line, is noticed by its inode.
        filler = [event_line(event_id=f"f{n}") for n in range(60)]
        self.write(self.path, [seq_line(1)] + filler)
        index.read(self.path)
        self.write(replacement, [seq_line(2)] + filler + [seq_line(3)])
        os.replace(replacement, self.path)
        stream = index.read(self.path)
        self.assertEqual([seq for seq in range(5) if stream.holds(seq)], [2, 3])

    def test_a_shorter_stream_is_read_again(self):
        index = EventIndex()
        self.write(self.path, [seq_line(1), seq_line(2)])
        index.read(self.path)
        os.truncate(self.path, 0)
        self.append(self.path, seq_line(5) + "\n")
        stream = index.read(self.path)
        self.assertEqual((stream.event_count, stream.max_seq), (1, 5))
        self.assertFalse(stream.holds(1))

    def test_a_stream_rewritten_in_place_is_read_again(self):
        # Same size and a new mtime: nothing was appended, so it changed.
        index = EventIndex()
        self.write(self.path, [seq_line(1), seq_line(2)])
        index.read(self.path)
        self.path.write_text(seq_line(3) + "\n" + seq_line(4) + "\n", encoding="utf-8")
        info = self.path.stat()
        os.utime(self.path, ns=(info.st_atime_ns, info.st_mtime_ns + 1_000_000_000))
        stream = index.read(self.path)
        self.assertEqual([seq for seq in range(6) if stream.holds(seq)], [3, 4])
        # Larger, and different before the point the last read stopped.
        self.path.write_text(
            seq_line(5) + "\n" + seq_line(6) + "\n" + seq_line(7) + "\n", encoding="utf-8"
        )
        stream = index.read(self.path)
        self.assertEqual([seq for seq in range(9) if stream.holds(seq)], [5, 6, 7])

    @unittest.skipUnless(hasattr(os, "O_NOFOLLOW") and hasattr(os, "symlink"), "needs O_NOFOLLOW")
    def test_a_symlink_is_not_followed(self):
        target = self.dir / "target.ndjson"
        self.write(target, [seq_line(1)])
        os.symlink(target, self.path)
        with self.assertRaises(OSError):
            EventIndex().read(self.path)

    @unittest.skipUnless(hasattr(os, "mkfifo"), "needs FIFOs")
    def test_a_fifo_is_refused_without_waiting_for_a_writer(self):
        os.mkfifo(self.path)
        outcome = []

        def read():
            try:
                EventIndex().read(self.path)
            except ValueError as exc:
                outcome.append(str(exc))

        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        reader.join(5)
        if reader.is_alive():
            # Open the FIFO for writing so the blocked open returns.
            try:
                os.close(os.open(self.path, os.O_WRONLY | os.O_NONBLOCK))
            except OSError:
                pass
            reader.join(5)
            self.fail("EventIndex.read waited for a writer to open the FIFO")
        self.assertEqual(outcome, ["event stream is not a regular file"])

    def test_the_least_recently_read_stream_is_dropped_first(self):
        index = EventIndex(max_sessions=2)
        paths = [self.dir / f"{name}.ndjson" for name in "abc"]
        for path in paths:
            self.write(path, [seq_line(1), seq_line(2)])
        for path in (paths[0], paths[1], paths[0], paths[2]):
            index.read(path)
        self.assertEqual(len(index), 2)
        # b was read least recently, so it is read whole again.
        self.assertEqual(self.counted_reads(index, paths[0])[1], 0)
        self.assertEqual(self.counted_reads(index, paths[1])[1], 2)

    def test_the_run_limit_drops_streams(self):
        index = EventIndex(max_runs=3)
        first, second = self.dir / "first.ndjson", self.dir / "second.ndjson"
        self.write(first, [seq_line(1), seq_line(3)])
        self.write(second, [seq_line(5), seq_line(7)])
        index.read(first)
        self.assertEqual((len(index), index.runs), (1, 2))
        index.read(second)
        self.assertEqual((len(index), index.runs), (1, 2))
        self.assertEqual(self.counted_reads(index, first)[1], 2)

    def test_a_stream_with_more_runs_than_the_limit_is_kept_alone(self):
        index = EventIndex(max_runs=2)
        other = self.dir / "other.ndjson"
        self.write(other, [seq_line(1)])
        index.read(other)
        self.write(self.path, [seq_line(1), seq_line(3), seq_line(5)])
        stream = index.read(self.path)
        self.assertEqual((stream.event_count, stream.max_seq), (3, 5))
        self.assertTrue(stream.holds(3))
        self.assertEqual((len(index), index.runs), (1, 3))
        # The next line of the batch reads only what was appended.
        self.append(self.path, seq_line(7) + "\n")
        self.assertEqual(self.counted_reads(index, self.path)[1], 1)

    def test_reading_another_stream_drops_one_over_the_limit(self):
        index = EventIndex(max_runs=2)
        self.write(self.path, [seq_line(1), seq_line(3), seq_line(5)])
        index.read(self.path)
        other = self.dir / "other.ndjson"
        self.write(other, [seq_line(1)])
        index.read(other)
        self.assertEqual((len(index), index.runs), (1, 1))
        stream, parsed = self.counted_reads(index, self.path)
        self.assertEqual((parsed, stream.event_count), (3, 3))

    def test_limits_below_one_are_refused(self):
        for limits in ({"max_sessions": 0}, {"max_runs": 0}):
            with self.subTest(limits=limits), self.assertRaises(ValueError):
                EventIndex(**limits)


_APPEND_ONCE_SCRIPT = """
from agent_trace.models import TraceEvent
from agent_trace.store import EventIndex, TraceStore
store = TraceStore(sys.argv[2])
index = EventIndex()
session_id = sys.argv[3]
lines = sys.argv[4].split("\\n")
wait_for_start()
written = 0
for line in lines:
    written += store.append_event(session_id, TraceEvent.from_json(line), index=index)
print(written)
"""


class TestAppendEventOnce(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        self.store = TraceStore(tmp.name)
        self.store.create_session(SessionMeta(session_id="once", started_at=1.0))
        self.events_file = Path(tmp.name) / "once" / "events.ndjson"

    def event(self, seq: object, **fields) -> TraceEvent:
        return TraceEvent.from_json(seq_line(seq, session_id="once", **fields))

    def test_a_stored_seq_is_written_once(self):
        index = EventIndex()
        self.assertTrue(self.store.append_event("once", self.event(1), index=index))
        self.assertFalse(self.store.append_event("once", self.event(1), index=index))
        self.assertTrue(self.store.append_event("once", self.event(2), index=index))
        # A new index, as after a restart, reads what is stored.
        self.assertFalse(self.store.append_event("once", self.event(2), index=EventIndex()))
        self.assertEqual(
            [json.loads(line)["seq"] for line in self.events_file.read_text().splitlines()],
            [1, 2],
        )

    @unittest.skipIf(os.name == "nt", "st_ctime_ns is the creation time on Windows")
    def test_a_same_size_rewrite_that_puts_the_mtime_back_is_read_again(self):
        # A tool that rewrites in place and restores the mtime, such as
        # cp -p, touch -r or rsync -t --inplace, still moves the ctime.
        index = EventIndex()
        for seq in (1, 2, 3):
            self.assertTrue(self.store.append_event("once", self.event(seq), index=index))
        index.read(self.events_file)  # the index has read every line
        before = os.stat(self.events_file)
        data = self.events_file.read_bytes()
        self.assertEqual(data.count(b'"seq":3'), 1)
        with open(self.events_file, "r+b") as handle:
            handle.write(data.replace(b'"seq":3', b'"seq":4'))
        # Linux stamps files from a clock that ticks every few milliseconds,
        # so put the mtime back until the ctime has moved past the read's.
        for _ in range(500):
            os.utime(self.events_file, ns=(before.st_atime_ns, before.st_mtime_ns))
            after = os.stat(self.events_file)
            if after.st_ctime_ns != before.st_ctime_ns:
                break
            time.sleep(0.01)
        self.assertEqual(
            (after.st_size, after.st_mtime_ns), (before.st_size, before.st_mtime_ns)
        )
        self.assertNotEqual(after.st_ctime_ns, before.st_ctime_ns)
        self.assertTrue(self.store.append_event("once", self.event(3), index=index))
        self.assertFalse(self.store.append_event("once", self.event(4), index=index))
        self.assertEqual(
            [json.loads(line)["seq"] for line in self.events_file.read_text().splitlines()],
            [1, 2, 4, 3],
        )

    def test_a_seq_after_a_lone_cr_is_written_once(self):
        stored = seq_line(1, session_id="once") + "\r" + seq_line(2, session_id="once") + "\n"
        self.events_file.write_bytes(stored.encode("utf-8"))
        for seq in (1, 2):
            self.assertFalse(self.store.append_event("once", self.event(seq), index=EventIndex()))
        self.assertEqual(self.events_file.read_bytes(), stored.encode("utf-8"))
        self.assertEqual(len(self.store.load_events("once")), 2)

    def test_appends_to_a_stream_over_the_run_limit_read_it_once(self):
        # A stream that was not kept was read whole twice for each event.
        import agent_trace.store as store_module

        self.events_file.write_text(
            "".join(seq_line(seq, session_id="once") + "\n" for seq in range(1, 20, 2)),
            encoding="utf-8",
        )
        index = EventIndex(max_runs=4)
        with patch.object(store_module, "_line_facts", wraps=store_module._line_facts) as facts:
            for seq in (21, 23, 25):
                self.assertTrue(self.store.append_event("once", self.event(seq), index=index))
        # The 10 stored lines once, then each appended line once. The index
        # reads before it writes, so it has not read seq 25 yet.
        self.assertEqual(facts.call_count, 10 + 2)
        self.assertEqual((len(index), index.runs), (1, 12))
        self.assertFalse(self.store.append_event("once", self.event(25), index=index))

    def test_without_an_index_every_event_is_written(self):
        self.assertTrue(self.store.append_event("once", self.event(1)))
        self.assertTrue(self.store.append_event("once", self.event(1)))
        self.assertEqual(len(self.events_file.read_text().splitlines()), 2)

    def test_a_line_without_a_usable_seq_is_written_each_time(self):
        index = EventIndex()
        for _ in range(2):
            self.assertTrue(self.store.append_event(
                "once", TraceEvent.from_json(event_line(session_id="once")), index=index
            ))
            self.assertTrue(self.store.append_event("once", self.event("1"), index=index))
        self.assertEqual(len(self.events_file.read_text().splitlines()), 4)

    def test_an_index_writes_the_bytes_a_whole_read_writes(self):
        # The same events, from the same odd start, into two stores.
        other_root = tempfile.TemporaryDirectory()
        self.addCleanup(other_root.cleanup)
        other = TraceStore(other_root.name)
        other.create_session(SessionMeta(session_id="once", started_at=1.0))
        start = (seq_line(100, session_id="once") + "\r\n\n \n").encode()
        self.events_file.write_bytes(start)
        (Path(other_root.name) / "once" / "events.ndjson").write_bytes(start)
        index = EventIndex()
        for seq in (1, 2, "none", 3, 4):
            line = event_line(session_id="once", event_id=f"e{seq}")
            if seq != "none":
                line = seq_line(seq, session_id="once")
            self.store.append_event("once", TraceEvent.from_json(line), index=index)
            other.append_event("once", TraceEvent.from_json(line))
        self.assertEqual(
            self.events_file.read_bytes(),
            (Path(other_root.name) / "once" / "events.ndjson").read_bytes(),
        )

    def test_an_index_does_not_read_the_whole_stream(self):
        index = EventIndex()
        self.store.append_event("once", self.event(1), index=index)
        with patch("agent_trace.store.refuse_lines_not_utf8") as whole_read:
            self.store.append_event("once", self.event(2), index=index)
            whole_read.assert_not_called()
            self.store.append_event("once", self.event(3))
            whole_read.assert_called_once()

    def test_a_stream_that_is_not_utf8_is_refused_with_an_index_too(self):
        self.events_file.write_bytes(seq_line(1, session_id="once").encode() + b"\xff\n")
        for index in (EventIndex(), None):
            with self.subTest(index=index), self.assertRaises(UnreadableEventLineError):
                self.store.append_event("once", self.event(2), index=index)

    def test_a_repeat_does_not_tag_an_untagged_session(self):
        index = EventIndex()
        self.store.append_event("once", self.event(1), index=index)
        before = self.events_file.read_bytes()
        self.assertFalse(
            self.store.append_event("once", self.event(1, tenant_id="team-a"), index=index)
        )
        self.assertEqual(self.store.load_meta("once").tenant_id, "")
        self.assertEqual(self.events_file.read_bytes(), before)
        # A new seq with a tenant tags it, as without an index.
        self.assertTrue(
            self.store.append_event("once", self.event(2, tenant_id="team-a"), index=index)
        )
        self.assertEqual(self.store.load_meta("once").tenant_id, "team-a")
        self.assertFalse(self.store.append_event("once", self.event(1), index=index))

    def test_tag_session_unless_held_checks_under_its_lock(self):
        index = EventIndex()
        self.assertFalse(index.read(self.events_file).holds(1))
        other = TraceStore(self.root)
        real_lock = self.store.write_lock
        calls = []

        def write_lock():
            # A second collector stores seq 1 at the start of tag_session.
            if not calls:
                other.append_event("once", self.event(1), index=EventIndex())
            calls.append(None)
            return real_lock()

        with patch.object(self.store, "write_lock", write_lock):
            self.assertIsNone(self.store.tag_session("once", "team-a", unless_held=(index, 1)))
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.store.load_meta("once").tenant_id, "")
        self.assertEqual([event.tenant_id for event in self.store.load_events("once")], [""])
        # A seq no line has tags the session as before.
        self.assertEqual(self.store.tag_session("once", "team-a", unless_held=(index, 2)), 1)
        self.assertEqual(self.store.load_meta("once").tenant_id, "team-a")

    def race_another_store(self, session_id: str, before_lock: int):
        """Race append_event against a second TraceStore on the same root.

        This store appends a tagged seq 1, and the other stores an untagged
        seq 1 just before this one takes its write lock for the
        *before_lock*-th time. Return what append_event returned, how many
        times it took the lock, the session's tenant and its stored events.
        """
        self.store.create_session(SessionMeta(session_id=session_id, started_at=1.0))
        other = TraceStore(self.root)
        real_lock = self.store.write_lock
        calls = []

        def write_lock():
            calls.append(None)
            if len(calls) == before_lock:
                other.append_event(
                    session_id,
                    TraceEvent.from_json(seq_line(1, session_id=session_id)),
                    index=EventIndex(),
                )
            return real_lock()

        event = TraceEvent.from_json(seq_line(1, session_id=session_id, tenant_id="team-a"))
        with patch.object(self.store, "write_lock", write_lock):
            written = self.store.append_event(session_id, event, index=EventIndex())
        return (
            written, len(calls), self.store.load_meta(session_id).tenant_id,
            self.store.load_events(session_id),
        )

    def test_a_seq_another_store_writes_before_any_lock_never_tags(self):
        # Whichever lock the second store writes before, a repeat is not
        # written and does not tag: the check, the tag and the write take one
        # lock, so there is no gap between two of them to write in.
        for before_lock in (1, 2, 3):
            with self.subTest(before_lock=before_lock):
                written, locks, tenant, stored = self.race_another_store(
                    f"race{before_lock}", before_lock
                )
                self.assertEqual(len(stored), 1)
                if before_lock <= locks:
                    self.assertEqual((written, tenant, stored[0].tenant_id), (False, "", ""))
                else:
                    self.assertEqual(
                        (written, tenant, stored[0].tenant_id), (True, "team-a", "team-a")
                    )

    def test_a_repeat_into_a_session_another_store_tagged_meanwhile_is_refused(self):
        # Between this store's first look at the session and its lock, a
        # second store tags the session for another tenant and stores seq 1.
        # The repeat is refused for its tenant, as any repeat would be.
        other = TraceStore(self.root)
        real_lock = self.store.write_lock
        calls = []

        def write_lock():
            if not calls:
                other.tag_session("once", "team-b")
                other.append_event("once", self.event(1, tenant_id="team-b"), index=EventIndex())
            calls.append(None)
            return real_lock()

        with patch.object(self.store, "write_lock", write_lock):
            with self.assertRaisesRegex(ValueError, "does not match session tenant 'team-b'"):
                self.store.append_event(
                    "once", self.event(1, tenant_id="team-a"), index=EventIndex()
                )
        self.assertEqual(len(calls), 1)
        self.assertEqual(
            [event.tenant_id for event in self.store.load_events("once")], ["team-b"]
        )

    def test_a_repeat_from_another_tenant_is_refused(self):
        index = EventIndex()
        self.store.append_event("once", self.event(1, tenant_id="team-a"), index=index)
        with self.assertRaisesRegex(ValueError, "does not match session tenant"):
            self.store.append_event("once", self.event(1, tenant_id="team-b"), index=index)

    def test_processes_racing_one_batch_store_each_seq_once(self):
        lines = "\n".join(seq_line(seq, session_id="once") for seq in range(1, 31))
        outputs = run_concurrently(
            _APPEND_ONCE_SCRIPT, [[self.root, "once", lines] for _ in range(4)]
        )
        self.assertEqual(sum(int(out) for out in outputs), 30)
        stored = self.events_file.read_text(encoding="utf-8").splitlines()
        self.assertEqual(sorted(json.loads(line)["seq"] for line in stored), list(range(1, 31)))
        self.assertEqual(json.loads(stored[0]).get("prev_hash", ""), "")
        for previous, line in zip(stored, stored[1:]):
            self.assertEqual(
                json.loads(line)["prev_hash"], hashlib.sha256(previous.encode()).hexdigest()
            )


if __name__ == "__main__":
    unittest.main()
