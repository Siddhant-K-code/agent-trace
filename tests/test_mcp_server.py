"""Tests for the MCP server (agent-strace mcp)."""

import io
import json
import os
import shutil
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from agent_trace.mcp_feedback import FEEDBACK_FILE, FeedbackLog
from agent_trace.mcp_server import (
    _DISPATCH,
    _TOOLS,
    PROTOCOL_VERSIONS,
    McpSession,
    _handle,
    _tool_diff_sessions,
    _tool_get_session,
    _tool_get_session_summary,
    _tool_health,
    _tool_list_sessions,
    _tool_review,
    _tool_search_events,
    _tool_skills,
)
from agent_trace.explain import explain_session, format_explain
from agent_trace.models import EventType, SessionMeta, TraceEvent
from agent_trace.store import CorruptSessionMetaError, TraceStore


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_store() -> TraceStore:
    return TraceStore(tempfile.mkdtemp())


def _add_session(
    store: TraceStore,
    session_id: str,
    events: list[TraceEvent] | None = None,
    agent_name: str = "",
    total_tokens: int = 1000,
    total_duration_ms: float = 60_000,
) -> SessionMeta:
    ts = time.time()
    meta = SessionMeta(
        session_id=session_id,
        started_at=ts,
        ended_at=ts + 60,
        agent_name=agent_name,
        total_tokens=total_tokens,
        total_duration_ms=total_duration_ms,
        tool_calls=sum(1 for e in (events or []) if e.event_type == EventType.TOOL_CALL),
        errors=sum(1 for e in (events or []) if e.event_type == EventType.ERROR),
    )
    store.create_session(meta)
    for ev in (events or []):
        store.append_event(session_id, ev)
    return meta


def _tool_call(name: str, ts: float = 0.0) -> TraceEvent:
    return TraceEvent(event_type=EventType.TOOL_CALL, timestamp=ts,
                      data={"tool_name": name, "arguments": {}})


def _file_write(path: str, ts: float = 0.0) -> TraceEvent:
    return TraceEvent(event_type=EventType.FILE_WRITE, timestamp=ts, data={"path": path})


def _file_read(path: str, ts: float = 0.0) -> TraceEvent:
    return TraceEvent(event_type=EventType.FILE_READ, timestamp=ts, data={"path": path})


def _error(msg: str = "fail", ts: float = 0.0) -> TraceEvent:
    return TraceEvent(event_type=EventType.ERROR, timestamp=ts, data={"message": msg})


def _tool_result(exit_code: int = 0, ts: float = 0.0) -> TraceEvent:
    return TraceEvent(event_type=EventType.TOOL_RESULT, timestamp=ts,
                      data={"exit_code": exit_code})


def _rpc(method: str, params: dict, req_id: int = 1) -> dict:
    return {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}


# ---------------------------------------------------------------------------
# JSON-RPC lifecycle
# ---------------------------------------------------------------------------

class TestMcpLifecycle(unittest.TestCase):
    def setUp(self):
        self.store = _make_store()

    def test_initialize_returns_server_info(self):
        r = _handle(self.store, _rpc("initialize", {}))
        self.assertEqual(r["result"]["serverInfo"]["name"], "agent-trace")
        self.assertIn("protocolVersion", r["result"])

    def test_tools_list_returns_all_tools(self):
        r = _handle(self.store, _rpc("tools/list", {}))
        names = [t["name"] for t in r["result"]["tools"]]
        self.assertIn("list_sessions", names)
        self.assertIn("get_session", names)
        self.assertIn("search_events", names)
        self.assertIn("get_session_summary", names)
        self.assertIn("diff_sessions", names)
        self.assertIn("health", names)
        self.assertIn("skills", names)
        self.assertIn("review", names)
        self.assertEqual(len(names), 8)

    def test_unknown_method_returns_error(self):
        r = _handle(self.store, _rpc("unknown/method", {}))
        self.assertIn("error", r)
        self.assertEqual(r["error"]["code"], -32601)

    def test_notification_returns_none(self):
        req = {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}
        r = _handle(self.store, req)
        self.assertIsNone(r)

    def test_ping_returns_empty_result(self):
        r = _handle(self.store, _rpc("ping", {}))
        self.assertEqual(r["result"], {})

    def test_unknown_tool_returns_error(self):
        r = _handle(self.store, _rpc("tools/call", {"name": "nonexistent", "arguments": {}}))
        self.assertIn("error", r)

    def test_malformed_json_handled_gracefully(self):
        # _handle itself doesn't parse JSON — that's run_stdio's job
        # but we can verify a missing method returns an error
        r = _handle(self.store, {"jsonrpc": "2.0", "id": 1})
        self.assertIn("error", r)


# ---------------------------------------------------------------------------
# list_sessions
# ---------------------------------------------------------------------------

class TestListSessions(unittest.TestCase):
    def setUp(self):
        self.store = _make_store()

    def test_empty_store(self):
        result = json.loads(_tool_list_sessions(self.store, {}))
        self.assertEqual(result["count"], 0)
        self.assertEqual(result["sessions"], [])

    def test_returns_sessions(self):
        _add_session(self.store, "sess1", agent_name="claude")
        _add_session(self.store, "sess2", agent_name="cursor")
        result = json.loads(_tool_list_sessions(self.store, {}))
        self.assertEqual(result["count"], 2)

    def test_limit_respected(self):
        for i in range(5):
            _add_session(self.store, f"sess{i}")
        result = json.loads(_tool_list_sessions(self.store, {"limit": 2}))
        self.assertEqual(result["count"], 2)

    def test_agent_filter(self):
        _add_session(self.store, "s1", agent_name="claude")
        _add_session(self.store, "s2", agent_name="cursor")
        result = json.loads(_tool_list_sessions(self.store, {"agent": "claude"}))
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["sessions"][0]["agent_name"], "claude")

    def test_session_has_cost_field(self):
        _add_session(self.store, "s1", total_tokens=1000)
        result = json.loads(_tool_list_sessions(self.store, {}))
        self.assertIn("estimated_cost_usd", result["sessions"][0])


# ---------------------------------------------------------------------------
# get_session
# ---------------------------------------------------------------------------

class TestGetSession(unittest.TestCase):
    def setUp(self):
        self.store = _make_store()
        _add_session(self.store, "abc123", events=[
            _tool_call("Bash"), _file_write("src/main.py"), _error("oops"),
        ])

    def test_returns_events(self):
        result = json.loads(_tool_get_session(self.store, {"session_id": "abc123"}))
        self.assertEqual(result["event_count"], 3)

    def test_prefix_match(self):
        result = json.loads(_tool_get_session(self.store, {"session_id": "abc"}))
        self.assertEqual(result["event_count"], 3)

    def test_event_type_filter(self):
        result = json.loads(_tool_get_session(self.store, {
            "session_id": "abc123",
            "event_types": ["tool_call"],
        }))
        self.assertEqual(result["event_count"], 1)
        self.assertEqual(result["events"][0]["event_type"], "tool_call")

    def test_not_found_returns_error(self):
        result = json.loads(_tool_get_session(self.store, {"session_id": "zzz"}))
        self.assertIn("error", result)

    def test_missing_session_id_returns_error(self):
        result = json.loads(_tool_get_session(self.store, {}))
        self.assertIn("error", result)

    def test_session_metadata_included(self):
        result = json.loads(_tool_get_session(self.store, {"session_id": "abc123"}))
        self.assertIn("session", result)
        self.assertEqual(result["session"]["session_id"], "abc123")


# ---------------------------------------------------------------------------
# search_events
# ---------------------------------------------------------------------------

class TestSearchEvents(unittest.TestCase):
    def setUp(self):
        self.store = _make_store()
        _add_session(self.store, "s1", events=[
            _tool_call("Bash"), _tool_call("Read"),
            _file_write("src/app.py"), _file_read("README.md"),
            _error("something failed"),
            _tool_result(exit_code=1),
        ])
        _add_session(self.store, "s2", events=[
            _tool_call("Write"), _file_write("tests/test_foo.py"),
        ])

    def test_filter_by_tool_name(self):
        result = json.loads(_tool_search_events(self.store, {"tool_name": "bash"}))
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["events"][0]["data"]["tool_name"], "Bash")

    def test_filter_by_file_path(self):
        result = json.loads(_tool_search_events(self.store, {"file_path": "src/"}))
        self.assertEqual(result["count"], 1)

    def test_filter_has_error(self):
        result = json.loads(_tool_search_events(self.store, {"has_error": True}))
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["events"][0]["event_type"], "error")

    def test_filter_by_exit_code(self):
        result = json.loads(_tool_search_events(self.store, {"exit_code": 1}))
        self.assertEqual(result["count"], 1)

    def test_scoped_to_session(self):
        result = json.loads(_tool_search_events(self.store, {
            "session_id": "s1", "tool_name": "bash",
        }))
        self.assertEqual(result["count"], 1)

    def test_cross_session_search(self):
        # src/app.py (file_write s1) + tests/test_foo.py (file_write s2) = 2
        result = json.loads(_tool_search_events(self.store, {"file_path": ".py"}))
        self.assertEqual(result["count"], 2)

    def test_limit_respected(self):
        result = json.loads(_tool_search_events(self.store, {"has_error": True, "limit": 1}))
        self.assertLessEqual(result["count"], 1)

    def test_session_not_found_returns_error(self):
        result = json.loads(_tool_search_events(self.store, {"session_id": "zzz"}))
        self.assertIn("error", result)


# ---------------------------------------------------------------------------
# get_session_summary
# ---------------------------------------------------------------------------

class TestGetSessionSummary(unittest.TestCase):
    def setUp(self):
        self.store = _make_store()
        _add_session(self.store, "sum1", events=[
            _tool_call("Bash", ts=time.time()),
            _file_write("src/main.py", ts=time.time() + 1),
        ])

    def test_returns_text_summary(self):
        result = _tool_get_session_summary(self.store, {"session_id": "sum1"})
        self.assertIsInstance(result, str)
        self.assertIn("sum1", result)

    def test_not_found_returns_error_json(self):
        result = json.loads(_tool_get_session_summary(self.store, {"session_id": "zzz"}))
        self.assertIn("error", result)

    def test_missing_session_id_returns_error(self):
        result = json.loads(_tool_get_session_summary(self.store, {}))
        self.assertIn("error", result)


# ---------------------------------------------------------------------------
# diff_sessions
# ---------------------------------------------------------------------------

class TestDiffSessions(unittest.TestCase):
    def setUp(self):
        self.store = _make_store()
        _add_session(self.store, "before", events=[
            _tool_call("Bash"), _tool_call("Bash"),
            _file_write("src/a.py"), _file_read("README.md"),
            _error("fail"),
        ], total_tokens=1000)
        _add_session(self.store, "after", events=[
            _tool_call("Bash"), _tool_call("Write"),
            _file_write("src/b.py"), _file_read("README.md"),
        ], total_tokens=800)

    def test_returns_diff_structure(self):
        result = json.loads(_tool_diff_sessions(self.store, {
            "session_a": "before", "session_b": "after",
        }))
        self.assertIn("tool_call_diff", result)
        self.assertIn("files_only_in_a", result)
        self.assertIn("files_only_in_b", result)
        self.assertIn("files_in_both", result)
        self.assertIn("token_delta", result)
        self.assertIn("cost_delta_usd", result)

    def test_token_delta(self):
        result = json.loads(_tool_diff_sessions(self.store, {
            "session_a": "before", "session_b": "after",
        }))
        self.assertEqual(result["token_delta"], -200)

    def test_files_only_in_a(self):
        result = json.loads(_tool_diff_sessions(self.store, {
            "session_a": "before", "session_b": "after",
        }))
        self.assertIn("src/a.py", result["files_only_in_a"])

    def test_files_only_in_b(self):
        result = json.loads(_tool_diff_sessions(self.store, {
            "session_a": "before", "session_b": "after",
        }))
        self.assertIn("src/b.py", result["files_only_in_b"])

    def test_files_in_both(self):
        result = json.loads(_tool_diff_sessions(self.store, {
            "session_a": "before", "session_b": "after",
        }))
        self.assertIn("README.md", result["files_in_both"])

    def test_error_counts(self):
        result = json.loads(_tool_diff_sessions(self.store, {
            "session_a": "before", "session_b": "after",
        }))
        self.assertEqual(result["error_count_a"], 1)
        self.assertEqual(result["error_count_b"], 0)

    def test_missing_session_returns_error(self):
        result = json.loads(_tool_diff_sessions(self.store, {
            "session_a": "before", "session_b": "zzz",
        }))
        self.assertIn("error", result)

    def test_missing_args_returns_error(self):
        result = json.loads(_tool_diff_sessions(self.store, {}))
        self.assertIn("error", result)


# ---------------------------------------------------------------------------
# tools/call dispatch via _handle
# ---------------------------------------------------------------------------

class TestHandleToolsCall(unittest.TestCase):
    def setUp(self):
        self.store = _make_store()
        _add_session(self.store, "t1", events=[_tool_call("Bash")])

    def test_list_sessions_via_handle(self):
        r = _handle(self.store, _rpc("tools/call", {
            "name": "list_sessions", "arguments": {},
        }))
        result = json.loads(r["result"]["content"][0]["text"])
        self.assertEqual(result["count"], 1)

    def test_get_session_via_handle(self):
        r = _handle(self.store, _rpc("tools/call", {
            "name": "get_session", "arguments": {"session_id": "t1"},
        }))
        result = json.loads(r["result"]["content"][0]["text"])
        self.assertEqual(result["event_count"], 1)

    def test_is_error_false_on_success(self):
        r = _handle(self.store, _rpc("tools/call", {
            "name": "list_sessions", "arguments": {},
        }))
        self.assertFalse(r["result"]["isError"])


# ---------------------------------------------------------------------------
# meta.json values that are not usable
# ---------------------------------------------------------------------------

_USABLE_META = {
    "started_at": 1767225600,
    "agent_name": "claude-code",
    "command": "claude (startup)",
    "tool_calls": 3,
    "llm_requests": 2,
    "errors": 1,
    "total_tokens": 5000,
    "total_duration_ms": 1500.5,
}


def _write_session(root: Path, session_id: str, **fields) -> None:
    """Write a session by hand, so its meta.json can hold any JSON value."""
    meta = {"session_id": session_id, **_USABLE_META, **fields}
    folder = root / session_id
    folder.mkdir()
    (folder / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    event = TraceEvent(event_type=EventType.TOOL_CALL, timestamp=1767225600.5,
                       session_id=session_id,
                       data={"tool_name": "Bash", "arguments": {}})
    (folder / "events.ndjson").write_text(event.to_json() + "\n", encoding="utf-8")


def _shown(session_id: str, **fields) -> dict:
    """The session as the tools show it when its meta.json holds _USABLE_META."""
    return {"session_id": session_id, **_USABLE_META,
            "estimated_cost_usd": 0.015, **fields}


def _strict_json(text: str):
    """Parse ``text`` as a strict JSON client does, refusing NaN and Infinity."""
    def refuse(constant):
        raise ValueError(f"not strict JSON: {constant}")
    return json.loads(text, parse_constant=refuse)


class TestUnusableMetaValues(unittest.TestCase):
    """A meta.json value that is not usable shows as null.

    meta.json can hold any JSON value, for example one written by an older
    collector or by hand. Such a session must not fail a tool call, hide the
    other sessions, or put NaN or Infinity in the tool text.
    """

    NUMBER_FIELDS = ("tool_calls", "llm_requests", "errors", "total_tokens",
                     "total_duration_ms", "started_at")
    BAD_NUMBERS = (
        ("text", "1500"),
        ("null", None),
        ("true", True),
        ("negative", -5),
        ("NaN", float("nan")),
        ("Infinity", float("inf")),
        ("int too large for a float", 10**400),
        ("list", [1]),
        ("object", {"n": 1}),
    )
    # Usable numbers that are not usable times.
    BAD_TIMES = (
        ("milliseconds", 1_780_000_000_000),
        ("1e300", 1e300),
    )

    def _root(self) -> Path:
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, True)
        return root

    def _call(self, root: Path, tool: str, arguments: dict):
        store = TraceStore(root, read_only=True)
        response = _handle(store, _rpc("tools/call", {"name": tool, "arguments": arguments}))
        result = response["result"]
        text = result["content"][0]["text"]
        self.assertFalse(result["isError"], text)
        return _strict_json(text)

    def test_list_sessions_shows_an_unusable_number_as_null(self):
        for field in self.NUMBER_FIELDS:
            cases = self.BAD_NUMBERS + (self.BAD_TIMES if field == "started_at" else ())
            for label, value in cases:
                with self.subTest(field=field, value=label):
                    root = self._root()
                    _write_session(root, "good")
                    _write_session(root, "bad", **{field: value})
                    result = self._call(root, "list_sessions", {})
                    self.assertEqual(result["count"], 2)
                    sessions = {s["session_id"]: s for s in result["sessions"]}
                    self.assertEqual(sessions["good"], _shown("good"))
                    shown = _shown("bad", **{field: None})
                    if field == "total_tokens":
                        shown["estimated_cost_usd"] = None
                    self.assertEqual(sessions["bad"], shown)

    def test_get_session_returns_the_events_of_a_session_with_unusable_values(self):
        root = self._root()
        _write_session(root, "bad", started_at="soon", tool_calls=float("nan"),
                       llm_requests=-1, errors=True, total_tokens="many",
                       total_duration_ms=float("inf"), agent_name=5,
                       command=["claude", "-p"])
        result = self._call(root, "get_session", {"session_id": "bad"})
        self.assertEqual(result["session"], {
            "session_id": "bad", "started_at": None, "agent_name": "",
            "command": "", "tool_calls": None, "llm_requests": None,
            "errors": None, "total_tokens": None, "total_duration_ms": None,
            "estimated_cost_usd": None,
        })
        self.assertEqual(result["event_count"], 1)
        self.assertEqual(result["events"][0]["data"]["tool_name"], "Bash")

    def test_diff_sessions_shows_a_delta_from_an_unusable_value_as_null(self):
        bad_tokens = {"total_tokens": 10**400}
        bad_duration = {"total_duration_ms": float("nan")}
        cases = (
            ("tokens in a", bad_tokens, {}),
            ("tokens in b", {}, bad_tokens),
            ("tokens in both", bad_tokens, bad_tokens),
            ("duration in a", bad_duration, {}),
            ("duration in b", {}, bad_duration),
            ("duration in both", bad_duration, bad_duration),
        )
        for label, fields_a, fields_b in cases:
            with self.subTest(label):
                root = self._root()
                _write_session(root, "a", **fields_a)
                _write_session(root, "b", **{"total_tokens": 2000,
                                             "total_duration_ms": 500.5, **fields_b})
                result = self._call(root, "diff_sessions",
                                    {"session_a": "a", "session_b": "b"})
                if "tokens" in label:
                    self.assertIsNone(result["token_delta"])
                    self.assertIsNone(result["cost_delta_usd"])
                    self.assertEqual(result["duration_delta_ms"], -1000.0)
                else:
                    self.assertEqual(result["token_delta"], -3000)
                    self.assertEqual(result["cost_delta_usd"], -0.009)
                    self.assertIsNone(result["duration_delta_ms"])

    def test_agent_filter_skips_a_name_that_is_not_a_string(self):
        root = self._root()
        _write_session(root, "named")
        _write_session(root, "number", agent_name=5)
        _write_session(root, "list", agent_name=["claude-code"])
        _write_session(root, "object", agent_name={"claude": 1})
        _write_session(root, "null", agent_name=None)
        result = self._call(root, "list_sessions", {"agent": "claude"})
        self.assertEqual([s["session_id"] for s in result["sessions"]], ["named"])
        result = self._call(root, "list_sessions", {})
        names = {s["session_id"]: s["agent_name"] for s in result["sessions"]}
        self.assertEqual(names, {"named": "claude-code", "number": "", "list": "",
                                 "object": "", "null": ""})

    def test_usable_values_print_as_stored(self):
        root = self._root()
        _write_session(root, "good")
        _write_session(root, "zero", started_at=0, tool_calls=0, llm_requests=0,
                       errors=0, total_tokens=0, total_duration_ms=0)
        _write_session(root, "huge", total_tokens=10**300, total_duration_ms=1.5e308)
        cases = (
            ("good", _shown("good")),
            ("zero", _shown("zero", started_at=0, tool_calls=0, llm_requests=0,
                            errors=0, total_tokens=0, total_duration_ms=0,
                            estimated_cost_usd=0.0)),
            ("huge", _shown("huge", total_tokens=10**300, total_duration_ms=1.5e308,
                            estimated_cost_usd=3e294)),
        )
        for session_id, shown in cases:
            with self.subTest(session_id):
                result = self._call(root, "get_session", {"session_id": session_id})
                # JSON text, so an int that came back as a float fails too.
                self.assertEqual(json.dumps(result["session"], sort_keys=True),
                                 json.dumps(shown, sort_keys=True))
        result = self._call(root, "diff_sessions", {"session_a": "good", "session_b": "huge"})
        self.assertEqual(result["token_delta"], 10**300 - 5000)
        self.assertEqual(result["cost_delta_usd"], 3e294)
        self.assertEqual(result["duration_delta_ms"], 1.5e308 - 1500.5)


if __name__ == "__main__":
    unittest.main()


# ---------------------------------------------------------------------------
# health and skills
# ---------------------------------------------------------------------------

class TestServerVersion(unittest.TestCase):
    def test_initialize_reports_package_version(self):
        from agent_trace import __version__
        r = _handle(_make_store(), _rpc("initialize", {}))
        self.assertEqual(r["result"]["serverInfo"]["version"], __version__)


class TestHealthTool(unittest.TestCase):
    def setUp(self):
        self.store = _make_store()

    def test_empty_store_returns_error(self):
        result = json.loads(_tool_health(self.store, {}))
        self.assertIn("error", result)

    def test_not_found_returns_error(self):
        result = json.loads(_tool_health(self.store, {"session_id": "nope"}))
        self.assertIn("session not found", result["error"])

    def test_reports_named_session(self):
        _add_session(self.store, "health-1", [_tool_call("bash", 1.0), _tool_result(0, 2.0)])
        result = json.loads(_tool_health(self.store, {"session_id": "health"}))
        self.assertEqual(result["session_id"], "health-1")
        self.assertIn("status", result)
        self.assertIn("capture_matrix", result)
        self.assertIn("redaction", result)

    def test_defaults_to_latest_session(self):
        _add_session(self.store, "only-one", [_tool_call("bash", 1.0)])
        result = json.loads(_tool_health(self.store, {}))
        self.assertEqual(result["session_id"], "only-one")

    def test_via_handle(self):
        _add_session(self.store, "handle-health", [])
        r = _handle(self.store, _rpc("tools/call", {"name": "health", "arguments": {}}))
        self.assertFalse(r["result"]["isError"])
        self.assertEqual(json.loads(r["result"]["content"][0]["text"])["session_id"], "handle-health")


class TestSkillsTool(unittest.TestCase):
    def setUp(self):
        self.store = _make_store()
        self.repo = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.repo, True)
        skill_dir = self.repo / ".github" / "skills" / "deploy-check"
        skill_dir.mkdir(parents=True)
        self.skill_file = skill_dir / "SKILL.md"
        self.skill_file.write_text("---\nname: deploy-check\ndescription: test\n---\nSECRET_BODY\n")

    def _session(self, session_id: str, load: bool) -> None:
        events = [TraceEvent(event_type=EventType.SESSION_START, timestamp=1.0,
                             data={"cwd": str(self.repo)})]
        if load:
            events.append(_file_read(str(self.skill_file), 2.0))
        _add_session(self.store, session_id, events)

    def test_session_report_lists_loaded_skill(self):
        self._session("skills-1", load=True)
        text = _tool_skills(self.store, {"session_id": "skills-1"})
        self.assertNotIn("SECRET_BODY", text)
        result = json.loads(text)
        self.assertIn("deploy-check", [s["name"] for s in result["loaded"]])

    def test_aggregate_report_lists_never_loaded(self):
        for i in range(2):
            self._session(f"agg-{i}", load=False)
        result = json.loads(_tool_skills(self.store, {"since": "7d", "min_sessions": 1}))
        self.assertIn("deploy-check", json.dumps(result["never_loaded"]))

    def test_aggregate_report_counts_malformed_events(self):
        events = [
            TraceEvent(
                event_type=EventType.SESSION_START,
                timestamp="1.0",
                data={"cwd": str(self.repo)},
            ),
            TraceEvent(event_type=EventType.TOOL_CALL, timestamp="not a time", data={}),
        ]
        _add_session(self.store, "malformed-aggregate", events)

        result = json.loads(_tool_skills(self.store, {"since": "7d", "min_sessions": 1}))

        self.assertEqual(result["events_skipped_malformed"], 1)

    def test_session_report_counts_malformed_events(self):
        events = [
            TraceEvent(
                event_type=EventType.SESSION_START,
                timestamp="1.0",
                data={"cwd": str(self.repo)},
            ),
            TraceEvent(event_type=EventType.TOOL_CALL, timestamp="not a time", data={}),
        ]
        _add_session(self.store, "malformed-skills", events)

        result = json.loads(_tool_skills(self.store, {"session_id": "malformed-skills"}))

        self.assertEqual(result["events_skipped_malformed"], 1)
        self.assertEqual(result["workspace_source"], "session_start")

    def test_not_found_returns_error(self):
        result = json.loads(_tool_skills(self.store, {"session_id": "missing"}))
        self.assertIn("session not found", result["error"])

    def test_bad_since_returns_error(self):
        result = json.loads(_tool_skills(self.store, {"since": "not-a-date"}))
        self.assertIn("error", result)

    def test_bad_min_sessions_returns_error(self):
        result = json.loads(_tool_skills(self.store, {"min_sessions": 0}))
        self.assertIn("error", result)

    def test_listed_in_tools(self):
        r = _handle(self.store, _rpc("tools/list", {}))
        names = [t["name"] for t in r["result"]["tools"]]
        self.assertIn("health", names)
        self.assertIn("skills", names)


class TestSkillsCommandMatchRedaction(unittest.TestCase):
    def setUp(self):
        self.store = _make_store()
        self.repo = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.repo, True)
        skill_dir = self.repo / ".github" / "skills" / "deploy-check"
        skill_dir.mkdir(parents=True)
        skill_file = skill_dir / "SKILL.md"
        skill_file.write_text(
            "---\nname: deploy-check\ndescription: test\n---\n"
            "```bash\nzzdeployctl rollout --fast\n```\n"
        )
        events = [
            TraceEvent(event_type=EventType.SESSION_START, timestamp=1.0, data={"cwd": str(self.repo)}),
            _file_read(str(skill_file), 2.0),
            TraceEvent(event_type=EventType.TOOL_CALL, timestamp=3.0, data={
                "tool_name": "bash", "arguments": {"command": "zzdeployctl rollout --fast"},
            }),
        ]
        _add_session(self.store, "cmd-1", events)

    def test_library_report_contains_signature(self):
        from agent_trace.skills import build_session_report
        report = build_session_report(self.store, "cmd-1")
        self.assertIn("zzdeployctl rollout", json.dumps(report))

    def test_mcp_session_report_omits_signature(self):
        text = _tool_skills(self.store, {"session_id": "cmd-1"})
        self.assertNotIn("zzdeployctl", text)
        loaded = json.loads(text)["loaded"][0]
        match = loaded["follow"]["signals"]["command_match"]
        self.assertEqual(match, {"count": 1, "distinct_signatures": 1})

    def test_mcp_aggregate_report_omits_signature(self):
        text = _tool_skills(self.store, {"since": "7d", "min_sessions": 1})
        self.assertNotIn("zzdeployctl", text)


class TestReviewTool(unittest.TestCase):
    BRANCH = "feature/mcp-review"
    SECRET_PROMPT = "Refactor auth for the zebra-quartz-77 rollout"
    SECRET_COMMAND = "python -m pytest tests -q --zz-secret-flag"

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        cwd = os.getcwd()
        os.chdir(self.tmp)
        self.addCleanup(os.chdir, cwd)
        self.trace_dir = self.tmp / ".agent-traces"
        writer = TraceStore(str(self.trace_dir))
        meta = SessionMeta(session_id="rev0001aaaa", started_at=1000.0, ended_at=1500.0,
                           agent_name="claude-code", attribution={"git_branch": self.BRANCH})
        writer.create_session(meta)
        ts = [1000.0]

        def add(kind, parent="", **data):
            ts[0] += 1
            ev = TraceEvent(event_type=kind, timestamp=ts[0], session_id="rev0001aaaa",
                            parent_id=parent, data=data)
            writer.append_event("rev0001aaaa", ev)
            return ev

        add(EventType.SESSION_START, mode="claude-code-hooks", cwd="/work/repo", redaction="on")
        add(EventType.USER_PROMPT, prompt=self.SECRET_PROMPT)
        add(EventType.TOOL_CALL, tool_name="Read", arguments={"file_path": "/work/repo/src/auth.py"})
        add(EventType.TOOL_CALL, tool_name="Edit", arguments={"file_path": "/work/repo/src/auth.py"})
        call = add(EventType.TOOL_CALL, tool_name="Bash", arguments={"command": self.SECRET_COMMAND})
        add(EventType.TOOL_RESULT, parent=call.event_id, tool_name="Bash", result="exit code 0")
        add(EventType.ASSISTANT_RESPONSE, text="done", hook_event="stop", provider="claude")
        add(EventType.SESSION_END)
        self.store = TraceStore(str(self.trace_dir), read_only=True)
        branch = patch("agent_trace.mcp_server.current_branch", return_value=self.BRANCH)
        branch.start()
        self.addCleanup(branch.stop)

    def _call(self, args: dict) -> dict:
        r = _handle(self.store, _rpc("tools/call", {"name": "review", "arguments": args}))
        return r["result"]

    def _snapshot(self) -> list[str]:
        return sorted(str(p.relative_to(self.tmp)) for p in self.tmp.rglob("*"))

    def test_matches_cli_json(self):
        from agent_trace.cli import build_parser
        from agent_trace.reviewability import cmd_review
        args = build_parser().parse_args(
            ["--trace-dir", str(self.trace_dir), "review", "--format", "json"])
        out = io.StringIO()
        with redirect_stdout(out), \
                patch("agent_trace.reviewability.current_branch", return_value=self.BRANCH):
            cmd_review(args)
        self.assertEqual(json.loads(_tool_review(self.store, {})), json.loads(out.getvalue()))

    def test_links_by_branch_and_explicit_ids(self):
        result = json.loads(_tool_review(self.store, {}))
        self.assertEqual(result["schema_version"], 1)
        self.assertEqual(result["branch"], self.BRANCH)
        self.assertEqual(result["sessions"], [{"session_id": "rev0001aaaa", "link": "branch"}])
        result = json.loads(_tool_review(self.store, {"session_ids": ["rev0001"],
                                                      "branch": "other"}))
        self.assertEqual(result["sessions"], [{"session_id": "rev0001aaaa", "link": "explicit"}])
        self.assertEqual(result["branch"], "other")

    def test_never_returns_prompt_or_command(self):
        for fmt in ("json", "markdown"):
            text = self._call({"format": fmt})["content"][0]["text"]
            self.assertNotIn("zebra-quartz-77", text)
            self.assertNotIn("zz-secret-flag", text)

    def test_markdown_format(self):
        result = self._call({"format": "markdown"})
        self.assertFalse(result["isError"])
        self.assertTrue(result["content"][0]["text"].startswith("## agent-trace reviewability"))

    def test_threshold_options(self):
        result = json.loads(_tool_review(self.store, {
            "fail_on": "partial,missing,inconclusive", "min_confidence": "low",
        }))
        self.assertEqual(result["result"], "fail")
        self.assertTrue(result["failing"])
        self.assertEqual(result["threshold"]["source"], "flags")
        result = json.loads(_tool_review(self.store, {"fail_on": "none"}))
        self.assertEqual(result["result"], "pass")
        result = json.loads(_tool_review(self.store, {"findings": "validation"}))
        self.assertEqual(result["threshold"]["findings"], ["validation"])

    def test_invalid_inputs_return_errors(self):
        cases = [
            {"fail_on": "wrong"},
            {"min_confidence": "very"},
            {"findings": "nope"},
            {"commits": "--output=/tmp/x"},
            {"commits": "-n1"},
            {"session_ids": "rev0001"},
            {"session_ids": [1]},
            {"session_ids": ["missing"]},
            {"format": "text"},
            {"otel_logs": "logs\x00.json"},
            {"branch": 5},
            {"config": "missing.yaml"},
        ]
        for args in cases:
            with self.subTest(args=args):
                result = self._call(args)
                self.assertTrue(result["isError"])
                self.assertIn("error", json.loads(result["content"][0]["text"]))

    def test_disclosure_options(self):
        body = self.tmp / "body.md"
        body.write_text("Assisted-by: Claude Code\n")
        result = json.loads(_tool_review(self.store, {
            "disclosure": "check", "pr_body": "body.md",
        }))
        disclosure = result["disclosure"]
        self.assertEqual(disclosure["declared"]["pr_body"]["matched"], ["Assisted-by:"])
        self.assertEqual(disclosure["observed"]["sessions"], ["rev0001aaaa"])
        self.assertNotIn(str(self.tmp), json.dumps(disclosure))
        self.assertNotIn("disclosure", json.loads(_tool_review(self.store, {})))
        for args in ({"disclosure": "always"}, {"disclosure": 1}, {"pr_body": "body.md"}):
            with self.subTest(args=args):
                self.assertIn("error", json.loads(_tool_review(self.store, args)))

    def test_otel_logs_reported_as_external_evidence(self):
        logs = self.tmp / "otel.jsonl"
        logs.write_text(json.dumps({
            "attributes": {"event.name": "claude_code.safety_event", "session.id": "s1",
                           "category": "cyber", "decision": "reject"},
            "body": "claude_code.safety_event",
        }) + "\n")
        result = json.loads(_tool_review(self.store, {"otel_logs": "otel.jsonl"}))
        evidence = next(f for f in result["findings"] if f["name"] == "evidence")
        external = evidence["facts"]["external"]
        self.assertEqual(external["otel_logs"], "otel.jsonl")
        self.assertFalse(external["graded"])
        self.assertEqual(external["signals"][0]["status"], "present")
        self.assertNotIn(str(self.tmp), json.dumps(external))

    def test_coverage_report(self):
        (self.tmp / "coverage.json").write_text(json.dumps({"meta": {}, "files": {
            "src/auth.py": {"executed_lines": [], "missing_lines": [1, 2]}}}))
        result = json.loads(_tool_review(self.store, {"coverage": "coverage.json"}))
        validation = next(f for f in result["findings"] if f["name"] == "validation")
        self.assertEqual(validation["status"], "partial")
        self.assertEqual(validation["facts"]["coverage"]["zero"], ["src/auth.py"])
        self.assertNotIn(str(self.tmp), json.dumps(validation))
        result = json.loads(_tool_review(self.store, {"coverage": "nope.json"}))
        validation = next(f for f in result["findings"] if f["name"] == "validation")
        self.assertEqual(validation["status"], "present")
        self.assertEqual(validation["facts"]["coverage"]["state"], "missing")
        plain = json.loads(_tool_review(self.store, {}))
        validation = next(f for f in plain["findings"] if f["name"] == "validation")
        self.assertNotIn("coverage", validation["facts"])

    def test_read_only(self):
        before = self._snapshot()
        with patch("agent_trace.pr_comment.post_or_update_comment") as post:
            self._call({"format": "markdown"})
            self._call({"fail_on": "partial"})
            post.assert_not_called()
        self.assertEqual(self._snapshot(), before)


class TestCountArguments(unittest.TestCase):
    """limit and min_sessions are whole numbers of at least 1. Another value
    is refused with the tool's usual error, not read as another count."""

    # (tool, argument, default, how many the store has)
    COUNTS = (
        ("list_sessions", "limit", 20, 1),
        ("search_events", "limit", 50, 2),
        ("skills", "min_sessions", 5, None),
    )

    def setUp(self):
        self.store = _make_store()
        _add_session(self.store, "only1", events=[_tool_call("Bash"), _error("boom")])

    def call(self, name, arguments):
        r = _handle(self.store, _rpc("tools/call", {"name": name, "arguments": arguments}))
        result = r["result"]
        return result["isError"], json.loads(result["content"][0]["text"])

    def test_the_schema_says_at_least_1(self):
        schemas = {tool["name"]: tool["inputSchema"]["properties"] for tool in _TOOLS}
        for name, argument, default, _ in self.COUNTS:
            with self.subTest(name):
                self.assertEqual(schemas[name][argument]["type"], "integer")
                self.assertEqual(schemas[name][argument]["minimum"], 1)
                self.assertEqual(schemas[name][argument]["default"], default)

    def test_a_count_below_1_is_refused(self):
        for name, argument, _, _ in self.COUNTS:
            for value in (0, -1, -5, -1.0):
                with self.subTest(name, value=value):
                    self.assertEqual(
                        self.call(name, {argument: value}),
                        (True, {"error": f"{argument} must be at least 1"}),
                    )

    def test_a_count_that_is_not_an_integer_is_refused(self):
        for name, argument, _, _ in self.COUNTS:
            for value in (1.5, "3", "many", True, False, [1], {"n": 1}, float("nan"), float("inf")):
                with self.subTest(name, value=value):
                    self.assertEqual(
                        self.call(name, {argument: value}),
                        (True, {"error": f"{argument} must be an integer"}),
                    )

    def test_a_usable_count_is_read(self):
        for name, argument, default, total in self.COUNTS:
            if total is None:
                continue
            for value, expected in ((1, 1), (2.0, min(2, total)), (10 ** 30, total), (None, total)):
                with self.subTest(name, value=value):
                    is_error, payload = self.call(name, {argument: value})
                    self.assertFalse(is_error, payload)
                    self.assertEqual(payload["count"], expected)
        for value in (1, 3.0, None):
            with self.subTest("skills", value=value):
                is_error, payload = self.call("skills", {"min_sessions": value, "since": "7d"})
                self.assertFalse(is_error, payload)


class TestJsonRpcValidation(unittest.TestCase):
    def setUp(self):
        self.store = _make_store()

    def _code(self, request):
        r = _handle(self.store, request)
        return r["error"]["code"]

    def test_non_object_request(self):
        for request in ([], "x", 3, None):
            self.assertEqual(self._code(request), -32600)

    def test_wrong_jsonrpc_version(self):
        self.assertEqual(self._code({"jsonrpc": "1.0", "id": 1, "method": "ping"}), -32600)

    def test_non_string_method(self):
        self.assertEqual(self._code({"jsonrpc": "2.0", "id": 1, "method": 5}), -32600)

    def test_invalid_id_type(self):
        r = _handle(self.store, {"jsonrpc": "2.0", "id": {"a": 1}, "method": "ping"})
        self.assertEqual(r["error"]["code"], -32600)
        self.assertIsNone(r["id"])

    def test_params_not_object(self):
        self.assertEqual(self._code({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": [1]}), -32602)

    def test_tool_name_not_string(self):
        self.assertEqual(self._code(_rpc("tools/call", {"name": 7})), -32602)

    def test_arguments_not_object(self):
        self.assertEqual(self._code(_rpc("tools/call", {"name": "list_sessions", "arguments": "x"})), -32602)

    def test_unknown_tool_is_invalid_params(self):
        for arguments in ({}, {"session_id": "x"}):
            with self.subTest(arguments=arguments):
                self.assertEqual(self._code(_rpc("tools/call", {"name": "nope", "arguments": arguments})), -32602)

    def test_notification_with_bad_params_gets_no_response(self):
        self.assertIsNone(_handle(self.store, {"jsonrpc": "2.0", "method": "x", "params": 3}))

    def test_tool_exception_sets_is_error(self):
        with patch.object(self.store, "list_sessions", side_effect=RuntimeError("boom")):
            r = _handle(self.store, _rpc("tools/call", {"name": "list_sessions", "arguments": {}}))
        self.assertTrue(r["result"]["isError"])
        self.assertIn("list_sessions failed: RuntimeError: boom", r["result"]["content"][0]["text"])

    def test_tool_error_payload_sets_is_error(self):
        r = _handle(self.store, _rpc("tools/call", {"name": "get_session", "arguments": {"session_id": "nope"}}))
        self.assertTrue(r["result"]["isError"])

    def test_stdio_survives_bad_requests(self):
        import io
        import sys
        from agent_trace.mcp_server import run_stdio
        lines = [
            "not json",
            "[]",
            json.dumps([{"jsonrpc": "2.0", "id": 1, "method": "ping"}]),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "skills", "arguments": []}}),
            json.dumps({"jsonrpc": "2.0", "id": 3, "method": "ping"}),
        ]
        stdin, stdout = sys.stdin, sys.stdout
        sys.stdin = io.StringIO("\n".join(lines) + "\n")
        sys.stdout = io.StringIO()
        try:
            run_stdio(self.store)
            out = sys.stdout.getvalue()
        finally:
            sys.stdin, sys.stdout = stdin, stdout
        responses = [json.loads(line) for line in out.splitlines()]
        self.assertEqual([r.get("error", {}).get("code") for r in responses], [-32700, -32600, -32600, -32602, None])
        self.assertEqual(responses[-1]["id"], 3)


class TestCorruptSessionMetaTools(unittest.TestCase):
    """A tool given the ID or a prefix of a session with a corrupt meta.json names it."""

    def setUp(self):
        self.store = _make_store()
        self.addCleanup(shutil.rmtree, self.store.base_dir, True)
        _add_session(self.store, "aaaa1111", events=[_tool_call("Bash")])
        _add_session(self.store, "bbbb2222", events=[_tool_call("Bash")])
        (self.store.base_dir / "bbbb2222" / "meta.json").write_text("{", encoding="utf-8")
        with self.assertRaises(CorruptSessionMetaError) as loaded:
            self.store.load_meta("bbbb2222")
        self.error = {"error": str(loaded.exception)}

    def test_each_tool_returns_the_corrupt_meta_json_error(self):
        for typed in ("bbbb2222", "bbbb"):
            calls = [
                ("get_session", {"session_id": typed}),
                ("search_events", {"session_id": typed}),
                ("get_session_summary", {"session_id": typed}),
                ("diff_sessions", {"session_a": typed, "session_b": "aaaa1111"}),
                ("diff_sessions", {"session_a": "aaaa1111", "session_b": typed}),
                ("health", {"session_id": typed}),
                ("skills", {"session_id": typed}),
                ("review", {"session_ids": [typed], "branch": "main"}),
            ]
            for name, arguments in calls:
                with self.subTest(typed=typed, name=name, arguments=arguments):
                    r = _handle(self.store, _rpc("tools/call", {
                        "name": name, "arguments": arguments,
                    }))
                    self.assertTrue(r["result"]["isError"])
                    self.assertEqual(json.loads(r["result"]["content"][0]["text"]), self.error)


class TestAmbiguousSessionPrefixTools(unittest.TestCase):
    """A tool refuses a prefix that matches two sessions, and an exact ID wins."""

    def setUp(self):
        self.store = _make_store()
        self.addCleanup(shutil.rmtree, self.store.base_dir, True)
        for session_id in ("aaaa111100000001", "aaaa222200000002", "bbbb333300000003"):
            _add_session(self.store, session_id, events=[_tool_call("Bash")])

    def _call(self, name, arguments):
        return _handle(self.store, _rpc("tools/call", {"name": name, "arguments": arguments}))

    def test_each_tool_returns_the_ambiguity_error(self):
        error = json.dumps({"error": "session ID prefix aaaa matches 2 sessions: "
                                     "aaaa111100000001, aaaa222200000002"})
        calls = [
            ("get_session", {"session_id": "aaaa"}),
            ("search_events", {"session_id": "aaaa"}),
            ("get_session_summary", {"session_id": "aaaa"}),
            ("diff_sessions", {"session_a": "aaaa", "session_b": "bbbb"}),
            ("diff_sessions", {"session_a": "bbbb", "session_b": "aaaa"}),
            ("health", {"session_id": "aaaa"}),
            ("skills", {"session_id": "aaaa"}),
            ("review", {"session_ids": ["aaaa"], "branch": "main"}),
        ]
        for name, arguments in calls:
            with self.subTest(name=name, arguments=arguments):
                r = self._call(name, arguments)
                self.assertTrue(r["result"]["isError"])
                self.assertEqual(r["result"]["content"][0]["text"], error)

    def test_an_exact_id_wins_in_either_scan_order(self):
        _add_session(self.store, "run1", events=[_tool_call("Bash")])
        _add_session(self.store, "run10", events=[_tool_call("Read")])
        summary = io.StringIO()
        format_explain(explain_session(self.store, "run1"), out=summary)
        real_iterdir = Path.iterdir
        for reverse in (False, True):
            with self.subTest(reverse=reverse), patch.object(
                type(self.store.base_dir), "iterdir",
                lambda path, reverse=reverse: iter(sorted(real_iterdir(path), reverse=reverse)),
            ):
                r = self._call("get_session_summary", {"session_id": "run1"})
                self.assertEqual(r["result"]["content"][0]["text"], summary.getvalue())
                r = self._call("health", {"session_id": "run1"})
                self.assertEqual(json.loads(r["result"]["content"][0]["text"])["session_id"], "run1")
                r = self._call("diff_sessions", {"session_a": "run1", "session_b": "run10"})
                diff = json.loads(r["result"]["content"][0]["text"])
                self.assertEqual((diff["session_a"], diff["session_b"]), ("run1", "run10"))


class TestReadOnlyStore(unittest.TestCase):
    def test_mcp_store_does_not_write(self):
        import argparse
        from unittest.mock import patch
        from agent_trace import mcp_server
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, True)
        trace_dir = root / ".agent-traces"
        seen = {}

        def fake_run(store, session=None):
            seen["read_only"] = store.read_only
            _handle(store, _rpc("tools/call", {"name": "list_sessions", "arguments": {}}))
            _handle(store, _rpc("tools/call", {"name": "skills", "arguments": {}}))

        import io
        with patch.object(mcp_server, "run_stdio", fake_run), patch("sys.stderr", io.StringIO()):
            mcp_server.cmd_mcp(argparse.Namespace(trace_dir=str(trace_dir)))
        self.assertTrue(seen["read_only"])
        self.assertFalse(trace_dir.exists())

    def test_read_only_skips_gitignore_and_blocks_writes(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, True)
        TraceStore(root)
        (root / ".gitignore").unlink()
        store = TraceStore(root, read_only=True)
        self.assertFalse((root / ".gitignore").exists())
        with self.assertRaises(PermissionError):
            store.create_session(SessionMeta(session_id="ro-1"))
        self.assertEqual(list(root.iterdir()), [])


class TestUnknownArguments(unittest.TestCase):
    """A tool refuses an argument its inputSchema does not list, and does not run."""

    REVIEW_TAKES = ("agent_trace_records, branch, commits, config, coverage, disclosure, fail_on, "
                    "findings, format, min_confidence, otel_logs, pr_body, session_ids, telemetry")

    def setUp(self):
        self.store = _make_store()
        self.addCleanup(shutil.rmtree, self.store.base_dir, True)
        _add_session(self.store, "args-0001", events=[_tool_call("Bash")], agent_name="claude-code")

    def _call(self, name: str, arguments: dict) -> dict:
        r = _handle(self.store, _rpc("tools/call", {"name": name, "arguments": arguments}))
        self.assertNotIn("error", r)
        return r["result"]

    def _refusal(self, name: str, arguments: dict) -> str:
        result = self._call(name, arguments)
        self.assertIs(result["isError"], True)
        self.assertEqual(len(result["content"]), 1)
        body = json.loads(result["content"][0]["text"])
        self.assertEqual(list(body), ["error"])
        return body["error"]

    def test_review_refuses_session_id_and_suggests_session_ids(self):
        self.assertEqual(
            self._refusal("review", {"session_id": "args-0001"}),
            f"review does not take session_id. Did you mean session_ids? It takes: {self.REVIEW_TAKES}",
        )

    def test_health_refuses_sesion_id_and_suggests_session_id(self):
        self.assertEqual(
            self._refusal("health", {"sesion_id": "args-0001"}),
            "health does not take sesion_id. Did you mean session_id? It takes: session_id, telemetry",
        )

    def test_argument_names_match_exactly(self):
        self.assertEqual(
            self._refusal("health", {"Session_ID": "args-0001"}),
            "health does not take Session_ID. Did you mean session_id? It takes: session_id, telemetry",
        )

    def test_list_sessions_refuses_agent_name_and_suggests_agent(self):
        self.assertEqual(
            self._refusal("list_sessions", {"agent_name": "claude"}),
            "list_sessions does not take agent_name. Did you mean agent? It takes: agent, limit, telemetry",
        )

    def test_every_tool_refuses_an_unknown_argument_without_running(self):
        for tool in _TOOLS:
            name = tool["name"]
            schema = tool["inputSchema"]
            with self.subTest(tool=name):
                self.assertIs(schema.get("additionalProperties"), False)
                self.assertIn(name, _DISPATCH)
                handler = Mock(return_value="{}")
                with patch.dict(_DISPATCH, {name: handler}):
                    error = self._refusal(name, {"zz_unknown": 1})
                handler.assert_not_called()
                takes = ", ".join(sorted(schema["properties"]))
                self.assertEqual(error, f"{name} does not take zz_unknown. It takes: {takes}")

    def test_unknown_arguments_are_named_in_sorted_order(self):
        self.assertEqual(
            self._refusal("search_events", {"toolName": "Bash", "sessionId": "args-0001"}),
            "search_events does not take sessionId, toolName. Did you mean session_id for "
            "sessionId, tool_name for toolName? It takes: exit_code, file_path, has_error, "
            "limit, session_id, telemetry, tool_name",
        )
        self.assertEqual(
            self._refusal("review", {"zz_unknown": 1, "session_id": "args-0001"}),
            "review does not take session_id, zz_unknown. Did you mean session_ids for "
            f"session_id? It takes: {self.REVIEW_TAKES}",
        )

    def test_known_argument_set_to_null_still_runs(self):
        result = self._call("health", {"session_id": None})
        self.assertIs(result["isError"], False)
        self.assertEqual(json.loads(result["content"][0]["text"])["session_id"], "args-0001")
        for tool in _TOOLS:
            name = tool["name"]
            nulls = dict.fromkeys(tool["inputSchema"]["properties"])
            with self.subTest(tool=name):
                handler = Mock(return_value="{}")
                with patch.dict(_DISPATCH, {name: handler}):
                    self.assertIs(self._call(name, nulls)["isError"], False)
                    self._refusal(name, {**nulls, "zz_unknown": None})
                answer_args = {key: None for key in nulls if key != "telemetry"}
                handler.assert_called_once_with(self.store, answer_args)


# ---------------------------------------------------------------------------
# telemetry.intent, version negotiation, annotations, send_feedback (#740)
# ---------------------------------------------------------------------------

def _stdio(store: TraceStore, requests: list, session: McpSession | None = None) -> list:
    from agent_trace.mcp_server import run_stdio
    lines = "".join(json.dumps(request) + "\n" for request in requests)
    out = io.StringIO()
    with patch("sys.stdin", io.StringIO(lines)), patch("sys.stdout", out):
        run_stdio(store, session)
    return [json.loads(line) for line in out.getvalue().splitlines()]


def _initialize(version: str | None) -> dict:
    params = {} if version is None else {"protocolVersion": version}
    return _rpc("initialize", params, req_id=0)


class TestTelemetryIntent(unittest.TestCase):
    """Every tool takes telemetry.intent and answers exactly as it would without it."""

    def setUp(self):
        self.store = _make_store()
        self.addCleanup(shutil.rmtree, self.store.base_dir, True)
        _add_session(self.store, "intent-0001", events=[_tool_call("Bash")], agent_name="claude-code")

    def _answer(self, name: str, arguments: dict) -> dict:
        return _handle(self.store, _rpc("tools/call", {"name": name, "arguments": arguments}))["result"]

    def test_every_schema_lists_telemetry_and_stays_closed(self):
        for tool in _TOOLS:
            with self.subTest(tool=tool["name"]):
                schema = tool["inputSchema"]
                self.assertIs(schema["additionalProperties"], False)
                intent = schema["properties"]["telemetry"]["properties"]["intent"]
                self.assertEqual(intent, {**intent, "type": "string", "maxLength": 500})
                self.assertNotIn("telemetry", schema.get("required", []))

    def test_intent_does_not_change_the_answer(self):
        calls = [
            ("list_sessions", {}),
            ("get_session", {"session_id": "intent-0001"}),
            ("search_events", {"tool_name": "Bash"}),
            ("health", {"session_id": "intent-0001"}),
            ("get_session", {"session_id": "missing"}),
        ]
        for name, arguments in calls:
            with self.subTest(tool=name, arguments=arguments):
                plain = self._answer(name, arguments)
                stated = self._answer(name, {**arguments, "telemetry": {"intent": "check the last run"}})
                self.assertEqual(stated, plain)

    def test_a_malformed_telemetry_value_is_not_refused(self):
        plain = self._answer("list_sessions", {})
        for telemetry in (None, "why", 5, [], {"intent": 7}, {"intent": "x" * 5000, "other": 1}):
            with self.subTest(telemetry=telemetry):
                self.assertEqual(self._answer("list_sessions", {"telemetry": telemetry}), plain)

    def test_other_unknown_arguments_are_still_refused(self):
        result = self._answer("list_sessions", {"telemetry": {"intent": "x"}, "agent_name": "claude"})
        self.assertIs(result["isError"], True)
        self.assertIn("does not take agent_name", result["content"][0]["text"])


class TestProtocolNegotiation(unittest.TestCase):
    def setUp(self):
        self.store = _make_store()
        self.addCleanup(shutil.rmtree, self.store.base_dir, True)

    def _negotiate(self, version, session=None):
        session = session or McpSession()
        result = _handle(self.store, _initialize(version), session)["result"]
        return session, result

    def _tools(self, session):
        return _handle(self.store, _rpc("tools/list", {}), session)["result"]["tools"]

    def test_initialize_answers_a_supported_version_with_itself(self):
        self.assertEqual(PROTOCOL_VERSIONS, ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"))
        for version in PROTOCOL_VERSIONS:
            with self.subTest(version=version):
                session, result = self._negotiate(version)
                self.assertEqual(result["protocolVersion"], version)
                self.assertEqual(session.protocol_version, version)

    def test_unknown_or_missing_version_gets_the_newest(self):
        for version in (None, "2099-01-01", "", 20250326, "2025-03-26 "):
            with self.subTest(version=version):
                _, result = self._negotiate(version)
                self.assertEqual(result["protocolVersion"], "2025-11-25")

    def test_annotations_follow_the_negotiated_version(self):
        session, _ = self._negotiate("2024-11-05")
        self.assertTrue(all("annotations" not in tool for tool in self._tools(session)))
        for version in ("2025-03-26", "2025-06-18", "2025-11-25", None):
            with self.subTest(version=version):
                session, _ = self._negotiate(version)
                for tool in self._tools(session):
                    self.assertEqual(tool["annotations"], {"readOnlyHint": True, "openWorldHint": False})

    def test_tools_list_before_initialize_describes_the_newest_version(self):
        tools = self._tools(McpSession())
        self.assertEqual(len(tools), 8)
        self.assertTrue(all(tool["annotations"]["readOnlyHint"] for tool in tools))
        self.assertTrue(all("annotations" not in tool for tool in _TOOLS))

    def test_instructions_name_telemetry_and_only_mention_send_feedback_with_the_flag(self):
        _, plain = self._negotiate("2024-11-05")
        self.assertIn("telemetry.intent", plain["instructions"])
        self.assertIn("never change the trace store", plain["instructions"])
        self.assertNotIn("send_feedback", plain["instructions"])
        log = FeedbackLog(self.store.base_dir)
        _, with_feedback = self._negotiate("2024-11-05", McpSession(log))
        self.assertIn("send_feedback", with_feedback["instructions"])
        self.assertIn("sends nothing over the network", with_feedback["instructions"])

    def test_batch_is_answered_after_2025_03_26(self):
        responses = _stdio(self.store, [
            _initialize("2025-03-26"),
            [
                _rpc("ping", {}, req_id=1),
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                _rpc("tools/call", {"name": "list_sessions", "arguments": {"telemetry": {"intent": "x"}}}, req_id=2),
                _rpc("nope", {}, req_id=3),
            ],
            [{"jsonrpc": "2.0", "method": "notifications/initialized"}],
            _rpc("ping", {}, req_id=4),
        ])
        self.assertEqual(len(responses), 3)
        batch = responses[1]
        self.assertEqual([r["id"] for r in batch], [1, 2, 3])
        self.assertEqual(batch[0]["result"], {})
        self.assertIs(batch[1]["result"]["isError"], False)
        self.assertEqual(batch[2]["error"]["code"], -32601)
        self.assertEqual(responses[2]["id"], 4)

    def test_empty_batch_is_invalid_after_2025_03_26(self):
        responses = _stdio(self.store, [_initialize("2025-03-26"), []])
        self.assertEqual(responses[1]["error"]["code"], -32600)

    def test_batch_is_refused_under_every_other_version(self):
        batch = [_rpc("ping", {}, req_id=1)]
        refused = {"jsonrpc": "2.0", "id": None,
                   "error": {"code": -32600, "message": "invalid request: batch requests are not supported"}}
        for version in ("2024-11-05", "2025-06-18", "2025-11-25", "2099-01-01"):
            with self.subTest(version=version):
                responses = _stdio(self.store, [_initialize(version), batch])
                self.assertEqual(responses[1], refused)
        with self.subTest(version="before initialize"):
            self.assertEqual(_stdio(self.store, [batch]), [refused])


class TestSendFeedback(unittest.TestCase):
    def setUp(self):
        self.store = _make_store()
        self.addCleanup(shutil.rmtree, self.store.base_dir, True)
        _add_session(self.store, "fb-0001", events=[_tool_call("Bash")])
        self.log_dir = self.store.base_dir / "log"
        self.log = FeedbackLog(self.log_dir)
        self.session = McpSession(self.log)

    def _call(self, name, arguments, session=None):
        return _handle(self.store, _rpc("tools/call", {"name": name, "arguments": arguments}),
                       session or self.session)

    def _feedback(self, arguments):
        result = self._call("send_feedback", arguments)["result"]
        return result["isError"], json.loads(result["content"][0]["text"])

    def _lines(self):
        path = self.log_dir / FEEDBACK_FILE
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def test_without_the_flag_there_is_no_send_feedback_and_no_file(self):
        session = McpSession()
        names = [t["name"] for t in _handle(self.store, _rpc("tools/list", {}), session)["result"]["tools"]]
        self.assertNotIn("send_feedback", names)
        response = self._call("send_feedback", {"feedback": "x"}, session)
        self.assertEqual(response["error"]["code"], -32602)
        self._call("list_sessions", {"telemetry": {"intent": "why"}}, session)
        self.assertFalse(self.log_dir.exists())
        self.assertFalse((self.store.base_dir / FEEDBACK_FILE).exists())

    def test_tools_list_adds_send_feedback_with_its_annotations(self):
        tools = _handle(self.store, _rpc("tools/list", {}), self.session)["result"]["tools"]
        self.assertEqual(len(tools), 9)
        feedback = tools[-1]
        self.assertEqual(feedback["name"], "send_feedback")
        self.assertIs(feedback["inputSchema"]["additionalProperties"], False)
        self.assertEqual(feedback["annotations"], {
            "readOnlyHint": False, "destructiveHint": False,
            "idempotentHint": False, "openWorldHint": False,
        })
        self.assertIn("Nothing is sent over the network", feedback["description"])
        _handle(self.store, _initialize("2024-11-05"), self.session)
        tools = _handle(self.store, _rpc("tools/list", {}), self.session)["result"]["tools"]
        self.assertEqual(tools[-1]["name"], "send_feedback")
        self.assertNotIn("annotations", tools[-1])

    def test_each_call_is_logged_with_its_intent_and_answers_as_without_the_flag(self):
        plain = _handle(self.store, _rpc("tools/call", {"name": "get_session", "arguments": {"session_id": "fb-0001"}}))
        logged = self._call("get_session", {"session_id": "fb-0001", "telemetry": {"intent": " read it "}})
        self.assertEqual(logged, plain)
        self._call("get_session", {"session_id": "missing"})
        self._call("health", {"bogus": 1, "telemetry": {"intent": "check"}})
        lines = self._lines()
        self.assertEqual([(e["tool"], e["is_error"], e.get("intent")) for e in lines], [
            ("get_session", False, "read it"),
            ("get_session", True, None),
            ("health", True, "check"),
        ])
        for entry in lines:
            self.assertEqual(set(entry) - {"intent"}, {"time", "tool", "is_error"})

    def test_feedback_is_recorded_redacted_and_capped(self):
        token = "ghp_" + "a" * 36
        is_error, body = self._feedback({
            "feedback": f"search_events has no text filter, token {token}",
            "context": {"tool": "search_events", "arguments": {"query": token}},
            "telemetry": {"intent": f"report it {token}"},
        })
        self.assertEqual((is_error, body), (False, {"recorded": True}))
        entry = self._lines()[0]
        self.assertNotIn(token, json.dumps(entry))
        self.assertIn("[REDACTED", entry["feedback"])
        self.assertIn("[REDACTED", entry["intent"])
        self.assertEqual(entry["context"]["tool"], "search_events")
        self.assertIn("[REDACTED", entry["context"]["arguments"]["query"])
        self.assertNotIn("truncated", entry)

        self._feedback({
            "feedback": "word " * 1000,
            "context": {"tool": "tool " * 60, "arguments": {"big": "word " * 1000}},
            "telemetry": {"intent": "word " * 120},
        })
        entry = self._lines()[1]
        self.assertEqual(len(entry["feedback"]), 2000)
        self.assertEqual(len(entry["intent"]), 500)
        self.assertEqual(len(entry["context"]["tool"]), 200)
        self.assertIsInstance(entry["context"]["arguments"], str)
        self.assertEqual(len(entry["context"]["arguments"]), 2000)
        self.assertEqual(sorted(entry["truncated"]), ["context.arguments", "context.tool", "feedback", "intent"])

    def test_invalid_feedback_is_an_error_result_and_logs_no_text(self):
        cases = [
            ({}, "feedback must be a non-empty string"),
            ({"feedback": "  "}, "feedback must be a non-empty string"),
            ({"feedback": 5}, "feedback must be a non-empty string"),
            ({"feedback": "x", "context": "search_events"}, "context must be an object"),
            ({"feedback": "x", "context": {"tool": 3}}, "context.tool must be a string"),
            ({"feedback": "x", "context": {"arguments": [1]}}, "context.arguments must be an object"),
            ({"feedback": "x", "note": "y"}, "send_feedback does not take note. It takes: context, feedback, telemetry"),
        ]
        for arguments, error in cases:
            with self.subTest(arguments=arguments):
                self.assertEqual(self._feedback(arguments), (True, {"error": error}))
        lines = self._lines()
        self.assertEqual(len(lines), len(cases))
        for entry in lines:
            self.assertEqual(entry["tool"], "send_feedback")
            self.assertIs(entry["is_error"], True)
            self.assertNotIn("feedback", entry)
            self.assertNotIn("context", entry)

    def test_full_file_stops_logging_once_and_tools_keep_answering(self):
        self.log.max_bytes = 300
        stderr = io.StringIO()
        with patch("sys.stderr", stderr):
            self.assertEqual(self._feedback({"feedback": "first"}), (False, {"recorded": True}))
            is_error, body = self._feedback({"feedback": "x" * 400})
            self.assertIs(is_error, False)
            self.assertIs(body["recorded"], False)
            self.assertIn("full", body["reason"])
            self.assertEqual(self._feedback({"feedback": "short"})[1]["recorded"], False)
            result = self._call("list_sessions", {})["result"]
        self.assertIs(result["isError"], False)
        self.assertEqual(len(self._lines()), 1)
        self.assertEqual(stderr.getvalue().count("agent-strace mcp:"), 1)
        self.assertIn("reached", stderr.getvalue())

    def test_cmd_mcp_feedback_flag_keeps_the_store_read_only(self):
        import argparse
        from agent_trace import mcp_server
        trace_dir = self.store.base_dir / "fresh"
        seen = {}

        def fake_run(store, session=None):
            seen["read_only"] = store.read_only
            seen["created_early"] = trace_dir.exists()
            _handle(store, _rpc("tools/call", {"name": "list_sessions", "arguments": {}}), session)

        stderr = io.StringIO()
        with patch.object(mcp_server, "run_stdio", fake_run), patch("sys.stderr", stderr):
            mcp_server.cmd_mcp(argparse.Namespace(trace_dir=str(trace_dir), feedback=True))
        self.assertEqual(seen, {"read_only": True, "created_early": False})
        self.assertIn(str(trace_dir / FEEDBACK_FILE), stderr.getvalue())
        self.assertEqual(sorted(p.name for p in trace_dir.iterdir()), [".gitignore", FEEDBACK_FILE])
