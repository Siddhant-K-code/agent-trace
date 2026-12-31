"""Tests for what ``hook --metadata-only`` streams (push.stream_session, push.stream_line).

With AGENT_STRACE_ENDPOINT set, a ``--metadata-only`` hook writes no event
lines: it sends each one to the collector. It sends the line ``push`` sends
for the line it would have written, without ``seq``, and the session body
``push`` sends. These tests run every hook event of every provider, replay
the events the hooks made through the local path, and compare what
``push.plan_session`` makes of those lines with what the hooks sent. The
round trip runs against a real ``agent-strace server`` handler.
"""

from __future__ import annotations

import contextlib
import copy
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from collections import Counter
from http.server import HTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

try:  # keeps product telemetry off in this process and its children
    import _no_telemetry  # noqa: F401
except ImportError:  # pragma: no cover - run as a package module
    from tests import _no_telemetry  # noqa: F401

from agent_trace import cli, hooks, login, push
from agent_trace import server as server_module
from agent_trace.audit import verify_chain, verify_chain_lines
from agent_trace.models import EventType, SessionMeta, TraceEvent
from agent_trace.store import TraceStore

# Text in a session's content that must never reach the collector. A label
# key (source, reason, stop_reason, status) gets it after a space, so push's
# label rule does not keep it either.
MARKER = "CONTENT-MARKER-5b9e"
KEY = "ast_" + "7c" * 16
NOW = 1_800_000_000.0
PROVIDERS = tuple(hooks._PROVIDER_AGENT)
# Every event `agent-strace hook` handles, in the order a session runs them.
# pre-tool comes twice: once before a result, once before a failure.
SEQUENCE = (
    "session-start", "user-prompt", "pre-tool", "post-tool", "pre-tool",
    "post-tool-failure", "file-write", "post-model-request", "subagent-start",
    "subagent-stop", "stop", "session-end",
)
# The event types those hooks record. llm_request, file_read and decision
# come from other recorders.
# A background OpenCode completion requires a shell launch, absent from SEQUENCE.
HOOK_EVENT_TYPES = frozenset(EventType) - {
    EventType.LLM_REQUEST, EventType.FILE_READ, EventType.DECISION, EventType.SHELL_COMPLETION,
}
# Providers whose subagent is a session of its own, named by agent_id.
CHILD_SESSION_PROVIDERS = frozenset({"copilot", "opencode"})
HOOK_SETTINGS = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "agent-strace hook stop"}]}]}}
# Each provider's hook settings file in a project, as hook_config finds it.
PROJECT_HOOK_FILES = {
    "claude": ".claude/settings.json",
    "codex": ".codex/hooks.json",
    "gemini": ".gemini/settings.json",
    "cursor": ".cursor/hooks.json",
    "copilot": ".github/hooks/agent-strace.json",
    "opencode": ".opencode/plugins/agent-strace.js",
}
ENV_CLEARED = (
    "AGENT_TRACE_DIR", "AGENT_TRACE_REDACT", "AGENT_TRACE_NO_REDACT", "AGENT_STRACE_NO_REDACT",
    "AGENT_STRACE_ENDPOINT", "AGENT_STRACE_AUTH_KEY", "AGENT_STRACE_TENANT_ID",
    "AGENT_STRACE_WORKSPACE", "AGENT_STRACE_TICKET", "AGENT_STRACE_ENRICH",
    "AGENT_TRACE_SESSION_ID", "CLAUDE_CONFIG_DIR", "CODEX_HOME", "GEMINI_CLI_HOME",
    "COPILOT_HOME", "XDG_CONFIG_HOME", "OPENCODE_CONFIG_DIR",
    "http_proxy", "HTTP_PROXY", "https_proxy", "HTTPS_PROXY", "all_proxy", "ALL_PROXY",
    *(name for name in hooks._PROVIDER_ENV.values()),
)


def with_seq(streamed: str, seq: int) -> str:
    """Return a streamed line as push writes it for line *seq*: seq is its last field."""
    assert streamed.endswith("}") and '"seq"' not in streamed
    return f'{streamed[:-1]},"seq":{seq}}}'


def child_of(session_id: str) -> str:
    """Return the session ID of the subagent a session's hooks name."""
    return f"{session_id[:10]}-child"


def payload(provider: str, event: str, session_id: str, cwd: Path, step: int) -> dict:
    """Return a hook payload for *event* with MARKER in each content field."""
    data = {"sessionId" if provider == "copilot" else "session_id": session_id}
    child = child_of(session_id)
    read_path = f"{cwd}/{MARKER}.py"
    if event == "session-start":
        data.update(source=f"startup {MARKER}", model="test-model", cwd=str(cwd),
                    transcript_path=f"/home/{MARKER}/t.jsonl", permission_mode="default")
    elif event == "user-prompt":
        data.update(prompt=f"please read {MARKER}")
    elif event == "pre-tool" and step < 4:
        data.update(tool_name="Read", tool_use_id="tu-read", tool_input={"file_path": read_path, "limit": 5})
    elif event == "post-tool":
        data.update(tool_name="Read", tool_use_id="tu-read", tool_input={"file_path": read_path, "limit": 5},
                    tool_response={"type": "text", "file": {"filePath": read_path, "content": "print(1)\n",
                                                           "numLines": 1, "startLine": 1, "totalLines": 1}})
    elif event == "pre-tool":
        data.update(tool_name="Bash", tool_use_id="tu-bash",
                    tool_input={"command": f"cat {MARKER}.csv", "timeout": 30})
    elif event == "post-tool-failure":
        data.update(tool_name="Bash", tool_use_id="tu-bash", tool_input={"command": f"cat {MARKER}.csv"},
                    error=f"cat: {MARKER}.csv: No such file")
    elif event == "file-write":
        data.update(tool_name="Write", file_path=f"{cwd}/{MARKER}.txt", content=f"text {MARKER}",
                    tool_input={"file_path": f"{cwd}/{MARKER}.txt", "content": f"text {MARKER}"})
    elif event == "post-model-request":
        data.update(model="test-model", status=f"done {MARKER}", turn_id="turn-1",
                    message_id=f"msg {MARKER}", error=f"rate limited {MARKER}",
                    token_usage={"input_tokens": 3, "output_tokens": 4, "total_tokens": 7, "note": MARKER})
    elif event == "subagent-start":
        data.update(agent_id=child, agent_type="explore", agent_name="helper", prompt=f"look for {MARKER}")
    elif event == "subagent-stop":
        data.update(agent_id=child, agent_type="explore", agent_name="helper",
                    last_assistant_message=f"found {MARKER}", stop_reason=f"because {MARKER}",
                    agent_transcript_path=f"/home/{MARKER}/sub.jsonl")
    elif event == "stop":
        data.update(last_assistant_message=f"done {MARKER}", stop_reason=f"because {MARKER}")
    elif event == "session-end":
        data.update(reason=f"exit {MARKER}", cwd=str(cwd), transcript_path=f"/home/{MARKER}/t.jsonl")
    return data


class Collector:
    """agent-strace server's handler on a free port, keeping each request body it read."""

    def __init__(self, test: unittest.TestCase) -> None:
        self.storage = Path(tempfile.mkdtemp(prefix="stream-collector-")).resolve()
        test.addCleanup(shutil.rmtree, self.storage, ignore_errors=True)
        self.received: list[tuple[str, str, bytes]] = []
        # Every request, with or without a body: (method, path).
        self.requests: list[tuple[str, str]] = []
        # A status to answer every request with, as agent-strace server sends an error.
        self.refuse_with: int | None = None
        handler = server_module._make_handler(TraceStore(self.storage), threading.Lock(), auth_key=KEY)
        received, requests, collector = self.received, self.requests, self

        class Recording(handler):
            def parse_request(self):
                parsed = super().parse_request()
                if parsed:
                    requests.append((self.command, self.path))
                    if collector.refuse_with:
                        self.close_connection = True
                        self._send_json(collector.refuse_with, {"error": "refused in this test"})
                        return False
                return parsed

            def _read_body(self):
                body = super()._read_body()
                if body is not None:
                    received.append((self.command, self.path, body))
                return body

            def log_message(self, *args):
                pass

        self.httpd = HTTPServer(("127.0.0.1", 0), Recording)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        test.addCleanup(self.httpd.server_close)
        test.addCleanup(self.httpd.shutdown)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def get(self, path: str) -> bytes:
        import urllib.request

        request = urllib.request.Request(self.url + path, headers={"Authorization": f"Bearer {KEY}"})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(request, timeout=10) as response:
            return response.read()


class StreamCase(unittest.TestCase):
    """A fresh HOME and trace store, a project with each provider's hook settings, and a spy on the hooks."""

    maxDiff = None

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="stream-test-")).resolve()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.home = self.root / "home"
        self.home.mkdir()
        env = mock.patch.dict(os.environ, {"HOME": str(self.home), "USERPROFILE": str(self.home)})
        env.start()
        self.addCleanup(env.stop)
        for name in ENV_CLEARED:
            os.environ.pop(name, None)
        self.traces = self.root / "traces"
        os.environ["AGENT_TRACE_DIR"] = str(self.traces)
        os.environ["AGENT_STRACE_TICKET"] = f"T-{MARKER}"
        # A git root above the project, so each hook settings file's path names
        # the folder MARKER is in.
        (self.root / "repo" / ".git").mkdir(parents=True)
        self.cwd = self.root / "repo" / f"pkg {MARKER}"
        for provider, name in PROJECT_HOOK_FILES.items():
            path = self.cwd / name
            path.parent.mkdir(parents=True, exist_ok=True)
            if name.endswith(".js"):
                from agent_trace.opencode_setup import GENERATED_MARKER

                path.write_text(f"// {GENERATED_MARKER}\n", encoding="utf-8")
            else:
                path.write_text(json.dumps(HOOK_SETTINGS), encoding="utf-8")
        old = os.getcwd()
        os.chdir(self.cwd)
        self.addCleanup(os.chdir, old)
        for target, value in (
            ("_detect_os_user", f"user-{MARKER}"),
            ("_detect_hostname", f"host-{MARKER}"),
            ("_detect_process_ancestry", [f"shell-{MARKER}"]),
            ("_detect_git_context", (f"https://git.example/{MARKER}.git", f"feature/{MARKER}", "abc1234")),
        ):
            patcher = mock.patch(f"agent_trace.attribution.{target}", return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        # What the hooks give _write_event, before it changes the event.
        self.made: list[tuple[TraceStore, str, TraceEvent]] = []
        real_write = hooks._write_event
        self.real_write = real_write

        def spy(store, session_id, event):
            self.made.append((store, session_id, copy.deepcopy(event)))
            return real_write(store, session_id, event)

        patcher = mock.patch.object(hooks, "_write_event", spy)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.errors = io.StringIO()

    def hook(self, args: list[str], data: dict) -> None:
        with mock.patch.object(sys, "stdin", io.StringIO(json.dumps(data))), \
                contextlib.redirect_stderr(self.errors):
            try:
                hooks.hook_main(args)
            except SystemExit as exc:
                self.fail(f"hook {args} exited {exc.code}: {self.errors.getvalue()}")

    def run_session(self, provider: str, session_id: str, *, flags=("--metadata-only",)) -> dict[str, int]:
        """Run every hook event of a session; return how many events each made.

        Before the subagent starts, its own session sends a prompt, so it has
        metadata without a session-start, and a Copilot or OpenCode subagent
        start links it to its parent.
        """
        made = Counter()
        for step, event in enumerate(SEQUENCE):
            if event == "subagent-start":
                child = child_of(session_id)
                self.hook(["--provider", provider, *flags, "user-prompt"],
                          payload(provider, "user-prompt", child, self.cwd, step))
            before = len(self.made)
            self.hook(["--provider", provider, *flags, event], payload(provider, event, session_id, self.cwd, step))
            made[event] += len(self.made) - before
        return made

    def local_lines(self) -> dict[str, list[push.Line]]:
        """Write the events the hooks made through the local path; return push's lines for them.

        The replay is the local path the same hook takes without
        AGENT_STRACE_ENDPOINT, into the same store, so its lines are the
        lines a hook would have written.
        """
        token = hooks._HOOK_METADATA_ONLY.set(True)
        try:
            with mock.patch.dict(os.environ):
                os.environ.pop("AGENT_STRACE_ENDPOINT", None)
                for store, session_id, event in self.made:
                    self.real_write(store, session_id, copy.deepcopy(event))
        finally:
            hooks._HOOK_METADATA_ONLY.reset(token)
        store = TraceStore(self.traces, read_only=True)
        sessions = {session_id for _store, session_id, _event in self.made}
        return {sid: push.plan_session(store, store.load_meta(sid), "project").lines for sid in sessions}

    def plan_body(self, session_id: str) -> dict:
        """Return the body push sends for the session now."""
        store = TraceStore(self.traces, read_only=True)
        return push.plan_session(store, store.load_meta(session_id), "project").body

    def push_body(self, session_id: str) -> dict:
        """Return the body push sends for the session now, less local_chain_ok.

        After local_lines() the session has event lines, and push's body says
        whether they verify; a streamed body has no lines to say it of.
        """
        return {name: value for name, value in self.plan_body(session_id).items() if name != "local_chain_ok"}


class Wire:
    """Stands in for the two senders the hooks use under --metadata-only."""

    def __init__(self, case: StreamCase) -> None:
        self.case = case
        self.lines: list[str] = []
        self.bodies: list[tuple[dict, dict]] = []  # (sent, push's body at that moment)

    def line(self, line, endpoint):
        self.lines.append(line)
        return True

    def body(self, body, endpoint):
        # The store has no event lines while the hooks stream, so push's body
        # for it has no local_chain_ok either: the two are the same.
        self.bodies.append((body, self.case.plan_body(body["session_id"])))
        return True

    @contextlib.contextmanager
    def installed(self):
        def refuse(*args, **kwargs):
            raise AssertionError("a --metadata-only hook used a sender that sends the event or meta as recorded")

        with mock.patch.dict(os.environ, {"AGENT_STRACE_ENDPOINT": "https://collector.invalid"}), \
                mock.patch("agent_trace.server.send_event_line_to_endpoint", self.line), \
                mock.patch("agent_trace.server.send_session_body_to_endpoint", self.body), \
                mock.patch("agent_trace.server.send_event_to_endpoint", refuse), \
                mock.patch("agent_trace.server.send_session_meta_to_endpoint", refuse):
            yield self


# ---------------------------------------------------------------------------
# A streamed line is push's line
# ---------------------------------------------------------------------------


class TestStreamedLineIsPushsLine(StreamCase):
    def test_every_hook_event_of_every_provider_streams_pushs_line(self):
        for provider in PROVIDERS:
            with self.subTest(provider=provider):
                self.made.clear()
                session_id = f"stream-{provider}-01"[:16]
                wire = Wire(self)
                with wire.installed():
                    made = self.run_session(provider, session_id)
                # Every hook event made an event, and each went out once.
                self.assertEqual(sorted(made), sorted(set(SEQUENCE)))
                self.assertEqual(sorted(name for name, count in made.items() if count == 0), [])
                self.assertEqual(len(wire.lines), len(self.made))
                types = {json.loads(line)["event_type"] for line in wire.lines}
                self.assertEqual(types, {event_type.value for event_type in HOOK_EVENT_TYPES})
                # Nothing was written to events.ndjson: the stream replaces it.
                child = child_of(session_id)
                for sid in (session_id, child):
                    self.assertEqual((self.traces / sid / "events.ndjson").read_bytes(), b"")
                expected = self.local_lines()
                streamed: dict[str, list[str]] = {}
                for line in wire.lines:
                    streamed.setdefault(json.loads(line)["session_id"], []).append(line)
                self.assertEqual(set(streamed), {session_id, child})
                self.assertEqual(set(streamed), set(expected))
                for sid, lines in expected.items():
                    self.assertEqual(len(streamed[sid]), len(lines))
                    for sent, local in zip(streamed[sid], lines):
                        self.assertEqual(with_seq(sent, local.seq), local.text)
                # Each session body is push's body for meta.json when it was sent:
                # the start, the subagent's first event, and the end, and the
                # link of a subagent that is a session of its own.
                sent_for = Counter(sent["session_id"] for sent, _expected in wire.bodies)
                links = 1 if provider in CHILD_SESSION_PROVIDERS else 0
                self.assertEqual(sent_for, {session_id: 2, child: 1 + links})
                for sent, expected_body in wire.bodies:
                    self.assertEqual(sent, expected_body)
                    self.assertEqual(sent["upload_tier"], "metadata")
                    self.assertNotIn("local_chain_ok", sent)
                    self.assertNotIn("command", sent)
                linked = [sent for sent, _expected in wire.bodies if sent.get("parent_session_id")]
                self.assertEqual([sent["parent_session_id"] for sent in linked], [session_id] * links)
                for sid in (session_id, child):
                    last = [sent for sent, _expected in wire.bodies if sent["session_id"] == sid][-1]
                    self.assertEqual(last, self.push_body(sid))

    def test_the_local_line_kept_what_push_leaves_out(self):
        # The replay shows the hooks recorded these locally; the wire has none.
        wire = Wire(self)
        with wire.installed():
            self.run_session("claude", "streamkept000001")
        expected = self.local_lines()
        store = TraceStore(self.traces, read_only=True)
        local = [json.loads(line) for line in (self.traces / "streamkept000001" / "events.ndjson").read_text().splitlines()]
        start = next(event for event in local if event["event_type"] == "session_start")
        self.assertIn(MARKER, start["data"]["hook_config"][0]["path"])
        self.assertIn(MARKER, start["data"]["source"])
        result = next(event for event in local if event["event_type"] == "tool_result")
        self.assertRegex(result["data"]["read"]["sha256"], "^[0-9a-f]{64}$")
        self.assertTrue(all("prev_hash" in event for event in local[1:]))
        meta = json.loads((self.traces / "streamkept000001" / "meta.json").read_text())
        self.assertIn(MARKER, meta["command"])
        self.assertIn(MARKER, meta["attribution"]["working_dir"])
        self.assertIn(MARKER, json.dumps(meta["tickets"]))
        sent = [json.loads(line) for line in wire.lines]
        sent_start = next(event for event in sent if event["event_type"] == "session_start")
        self.assertEqual(sent_start["data"]["hook_config"][0],
                         {"path": "[OMITTED]", "digest": "[OMITTED]", "agent_strace": True})
        self.assertEqual(sent_start["data"]["source"], "[OMITTED]")
        sent_result = next(event for event in sent if event["event_type"] == "tool_result")
        self.assertNotIn("sha256", sent_result["data"]["read"])
        self.assertEqual(sent_result["data"]["read"]["bytes"], 9)
        for event in sent:
            self.assertNotIn("prev_hash", event)
            self.assertNotIn("seq", event)
        self.assertEqual(sum(len(lines) for lines in expected.values()), len(sent))
        self.assertTrue(store.load_meta("streamkept000001").command)

    def test_hook_events_list_covers_every_event_the_hook_takes(self):
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors), mock.patch.object(sys, "stdin", io.StringIO("{}")):
            with self.assertRaises(SystemExit):
                hooks.hook_main(["no-such-event"])
        valid = errors.getvalue().split("Valid events: ", 1)[1].strip().split(", ")
        self.assertEqual(sorted(valid), sorted(set(SEQUENCE) | {"shell-completion"}))

    def test_opencode_shell_receipt_streams_only_its_lifecycle(self):
        wire = Wire(self)
        args = ["--provider", "opencode", "--metadata-only"]
        shared = {"session_id": "stream-shell-001", "cwd": str(self.cwd)}
        with wire.installed():
            self.hook([*args, "session-start"], shared)
            self.hook([*args, "shell-completion"], {
                **shared, "shell_id": "job123", "state": "completed", "completed_ms": 1234000,
                "exit_code": 0, "output": MARKER,
            })
        sent = json.loads(wire.lines[-1])
        self.assertEqual(sent["event_type"], "shell_completion")
        self.assertEqual(sent["data"]["exit_code"], 0)
        self.assertEqual(sent["data"]["completed_at"], 1234)
        self.assertRegex(sent["data"]["opencode_shell_ref"], "^[0-9a-f]{24}$")
        self.assertNotIn("job123", wire.lines[-1])
        self.assertNotIn(MARKER, wire.lines[-1])

    def test_a_negative_duration_is_dropped_as_push_drops_it(self):
        store = TraceStore(self.traces, redact=True)
        store.create_session(SessionMeta(session_id="streamdur0000001", started_at=NOW, tenant_id=""))
        wire = Wire(self)
        token = hooks._HOOK_METADATA_ONLY.set(True)
        try:
            with wire.installed():
                for duration in (-5.0, 12.5, 0.0):
                    hooks._write_event(store, "streamdur0000001", TraceEvent(
                        event_type=EventType.TOOL_RESULT, timestamp=NOW, session_id="streamdur0000001",
                        tenant_id="", duration_ms=duration, data={"tool_name": "Bash"}))
        finally:
            hooks._HOOK_METADATA_ONLY.reset(token)
        sent = [json.loads(line) for line in wire.lines]
        self.assertNotIn("duration_ms", sent[0])
        self.assertEqual(sent[1]["duration_ms"], 12.5)
        self.assertEqual(sent[2]["duration_ms"], 0.0)
        lines = self.local_lines()["streamdur0000001"]
        local = [json.loads(line) for line in (self.traces / "streamdur0000001" / "events.ndjson").read_text().splitlines()]
        # The local line keeps it as recorded; push leaves it out.
        self.assertEqual(local[0]["duration_ms"], -5.0)
        for sent_line, line in zip(wire.lines, lines):
            self.assertEqual(with_seq(sent_line, line.seq), line.text)

    def test_the_line_names_the_sessions_tenant_as_push_does(self):
        store = TraceStore(self.traces, redact=True)
        store.create_session(SessionMeta(session_id="streamtenant0001", started_at=NOW, tenant_id="team-a"))
        wire = Wire(self)
        token = hooks._HOOK_METADATA_ONLY.set(True)
        try:
            with wire.installed(), contextlib.redirect_stderr(self.errors):
                for tenant in ("", "team-a", "team-b"):
                    hooks._write_event(store, "streamtenant0001", TraceEvent(
                        event_type=EventType.USER_PROMPT, timestamp=NOW, session_id="streamtenant0001",
                        tenant_id=tenant, data={"prompt": MARKER}))
        finally:
            hooks._HOOK_METADATA_ONLY.reset(token)
        # The store would refuse the team-b event, so it is not sent.
        self.assertEqual([json.loads(line)["tenant_id"] for line in wire.lines], ["team-a", "team-a"])
        self.assertIn("names a tenant other than the session's", self.errors.getvalue())
        self.made = self.made[:2]
        lines = self.local_lines()["streamtenant0001"]
        for sent_line, line in zip(wire.lines, lines):
            self.assertEqual(with_seq(sent_line, line.seq), line.text)

    def test_a_session_without_a_tenant_streams_none_when_the_hook_env_names_one(self):
        # Locally the store would tag the session with the environment's
        # tenant on its next line. A hook that streams writes no line, so the
        # session keeps none, and so do its lines and its body, as push's.
        session_id = "streamenvten0001"
        wire = Wire(self)
        with wire.installed():
            self.hook(["--metadata-only", "session-start"], payload("claude", "session-start", session_id, self.cwd, 0))
            with mock.patch.dict(os.environ, {"AGENT_STRACE_TENANT_ID": "team-env"}):
                for step, event in enumerate(SEQUENCE[1:], 1):
                    if not event.startswith("subagent"):
                        self.hook(["--metadata-only", event], payload("claude", event, session_id, self.cwd, step))
        # The environment's tenant reached the events the hooks made.
        self.assertEqual({event.tenant_id for _store, _sid, event in self.made[1:]}, {"team-env"})
        self.assertEqual(len(wire.lines), len(self.made))
        for line in wire.lines:
            self.assertNotIn("tenant_id", json.loads(line))
        self.assertEqual(len(wire.bodies), 2)
        for sent, expected in wire.bodies:
            self.assertNotIn("tenant_id", sent)
            self.assertEqual(sent, expected)
        self.assertEqual(TraceStore(self.traces, read_only=True).load_meta(session_id).tenant_id, "")
        self.assertNotIn("team-env", (self.traces / session_id / "meta.json").read_text())

    def test_a_store_the_hook_cannot_write_streams_nothing(self):
        # What a --metadata-only hook sends comes from meta.json. Without
        # --metadata-only, the hooks still stream the events they can.
        blocker = self.root / "not-a-folder"
        blocker.write_text("x", encoding="utf-8")
        os.environ["AGENT_TRACE_DIR"] = str(blocker / "traces")

        def run(session_id: str, flags: tuple[str, ...]) -> None:
            # A hook that fails says so on stderr and exits 0.
            for step, event in enumerate(SEQUENCE):
                data = payload("claude", event, session_id, self.cwd, step)
                with mock.patch.object(sys, "stdin", io.StringIO(json.dumps(data))), \
                        contextlib.redirect_stderr(self.errors):
                    try:
                        hooks.hook_main([*flags, event])
                    except SystemExit as exc:
                        self.assertEqual(exc.code, 0, event)

        wire = Wire(self)
        with wire.installed():
            run("streamnostore001", ("--metadata-only",))
        self.assertEqual((wire.lines, wire.bodies), ([], []))
        errors = self.errors.getvalue()
        self.assertIn("agent-strace: event not sent to the collector: meta.json cannot be read", errors)
        sent = []
        with mock.patch.dict(os.environ, {"AGENT_STRACE_ENDPOINT": "https://collector.invalid"}), \
                mock.patch("agent_trace.server.send_event_to_endpoint",
                           side_effect=lambda event, endpoint: sent.append(event.event_type) or True):
            run("fullnostore00001", ())
        self.assertIn(EventType.USER_PROMPT, sent)
        self.assertIn(EventType.TOOL_CALL, sent)

    def test_a_session_push_would_not_send_streams_nothing(self):
        store = TraceStore(self.traces, redact=True)
        # No meta.json, a corrupt one, and an ID outside the contract.
        (self.traces / "streamnometa0001").mkdir(parents=True)
        store.create_session(SessionMeta(session_id="streamcorrupt001", started_at=NOW, tenant_id=""))
        (self.traces / "streamcorrupt001" / "meta.json").write_text("{not json", encoding="utf-8")
        legacy = self.traces / "legacy id 1"
        legacy.mkdir()
        (legacy / "meta.json").write_text(json.dumps({"session_id": "legacy id 1", "started_at": NOW}))
        (legacy / "events.ndjson").write_text("")
        wire = Wire(self)
        token = hooks._HOOK_METADATA_ONLY.set(True)
        try:
            with wire.installed(), contextlib.redirect_stderr(self.errors):
                for session_id in ("streamnometa0001", "streamcorrupt001", "legacy id 1"):
                    hooks._write_event(store, session_id, TraceEvent(
                        event_type=EventType.USER_PROMPT, timestamp=NOW, session_id=session_id,
                        tenant_id="", data={"prompt": MARKER}))
                    hooks._write_session_meta(store, SessionMeta(session_id=session_id, tenant_id=""))
        finally:
            hooks._HOOK_METADATA_ONLY.reset(token)
        self.assertEqual((wire.lines, wire.bodies), ([], []))
        errors = self.errors.getvalue()
        self.assertEqual(errors.count("agent-strace: event not sent to the collector:"), 3)
        self.assertEqual(errors.count("agent-strace: session metadata not sent to the collector:"), 3)
        self.assertIn("it has no meta.json", errors)
        self.assertIn("meta.json cannot be read", errors)
        self.assertIn("its ID is not one the collector contract accepts", errors)
        self.assertNotIn(MARKER, errors)

    def test_a_line_push_would_not_send_is_not_streamed(self):
        store = TraceStore(self.traces, redact=True)
        store.create_session(SessionMeta(session_id="streamtime000001", started_at=NOW, tenant_id=""))
        wire = Wire(self)
        token = hooks._HOOK_METADATA_ONLY.set(True)
        try:
            with wire.installed(), contextlib.redirect_stderr(self.errors):
                for timestamp in (-1.0, NOW):
                    hooks._write_event(store, "streamtime000001", TraceEvent(
                        event_type=EventType.USER_PROMPT, timestamp=timestamp, session_id="streamtime000001",
                        tenant_id="", data={"prompt": MARKER}))
                # An event of another session than the one it is written to.
                hooks._write_event(store, "streamtime000001", TraceEvent(
                    event_type=EventType.USER_PROMPT, timestamp=NOW, session_id="streamother00001",
                    tenant_id="", data={"prompt": MARKER}))
        finally:
            hooks._HOOK_METADATA_ONLY.reset(token)
        self.assertEqual([json.loads(line)["timestamp"] for line in wire.lines], [NOW])
        self.assertIn("event not sent to the collector: the event has no usable timestamp", self.errors.getvalue())
        self.assertIn("event not sent to the collector: the event names another session", self.errors.getvalue())

    def test_a_line_without_event_id_is_not_streamed(self):
        # The contract: a client does not send a line without event_id.
        store = TraceStore(self.traces, redact=True)
        store.create_session(SessionMeta(session_id="streamnoid000001", started_at=NOW, tenant_id=""))
        wire = Wire(self)
        token = hooks._HOOK_METADATA_ONLY.set(True)
        try:
            with wire.installed(), contextlib.redirect_stderr(self.errors):
                for event_id in ("", "e1"):
                    hooks._write_event(store, "streamnoid000001", TraceEvent(
                        event_type=EventType.USER_PROMPT, timestamp=NOW, event_id=event_id,
                        session_id="streamnoid000001", tenant_id="", data={"prompt": MARKER}))
        finally:
            hooks._HOOK_METADATA_ONLY.reset(token)
        self.assertEqual([json.loads(line)["event_id"] for line in wire.lines], ["e1"])
        self.assertIn("event not sent to the collector: the event has no event_id", self.errors.getvalue())

    def test_a_session_whose_tenant_a_receiver_may_refuse_streams_nothing(self):
        store = TraceStore(self.traces, redact=True)
        for index, tenant in enumerate(("t" * 257, "team\x07a", "\u3000 ")):
            session_id = f"streamrefuse{index:04d}"
            store.create_session(SessionMeta(session_id=session_id, started_at=NOW, tenant_id=""))
            meta = self.traces / session_id / "meta.json"
            meta.write_text(json.dumps({**json.loads(meta.read_text()), "tenant_id": tenant}), encoding="utf-8")
            wire = Wire(self)
            token = hooks._HOOK_METADATA_ONLY.set(True)
            try:
                with self.subTest(tenant=tenant), wire.installed(), contextlib.redirect_stderr(self.errors):
                    hooks._write_session_meta(store, SessionMeta(session_id=session_id, tenant_id=""))
                    hooks._write_event(store, session_id, TraceEvent(
                        event_type=EventType.USER_PROMPT, timestamp=NOW, session_id=session_id,
                        tenant_id="", data={"prompt": MARKER}))
                    self.assertEqual((wire.lines, wire.bodies), ([], []))
            finally:
                hooks._HOOK_METADATA_ONLY.reset(token)
        self.assertEqual(self.errors.getvalue().count("its tenant_id is not one the collector contract accepts"), 6)

    def test_a_decision_reason_never_leaves(self):
        store = TraceStore(self.traces, redact=True)
        store.create_session(SessionMeta(session_id="streamdecide0001", started_at=NOW, tenant_id=""))
        wire = Wire(self)
        token = hooks._HOOK_METADATA_ONLY.set(True)
        try:
            with wire.installed():
                for reason in ("cache", f"because {MARKER}"):
                    hooks._write_event(store, "streamdecide0001", TraceEvent(
                        event_type=EventType.DECISION, timestamp=NOW, session_id="streamdecide0001",
                        tenant_id="", data={"choice": "use_cache", "reason": reason}))
        finally:
            hooks._HOOK_METADATA_ONLY.reset(token)
        self.assertEqual([json.loads(line)["data"]["reason"] for line in wire.lines], ["[OMITTED]"] * 2)
        lines = self.local_lines()["streamdecide0001"]
        self.assertEqual([with_seq(sent, line.seq) for sent, line in zip(wire.lines, lines)],
                         [line.text for line in lines])

    def test_streaming_reads_the_store_and_changes_nothing_in_it(self):
        wire = Wire(self)
        with wire.installed():
            self.hook(["--metadata-only", "session-start"], payload("claude", "session-start", "streamlocal00001", self.cwd, 0))
        store = TraceStore(self.traces, redact=True)
        files = {path: path.read_bytes() for path in self.traces.rglob("*") if path.is_file()}
        token = hooks._HOOK_METADATA_ONLY.set(True)
        try:
            with wire.installed():
                hooks._write_session_meta(store, store.load_meta("streamlocal00001"))
                hooks._write_event(store, "streamlocal00001", TraceEvent(
                    event_type=EventType.USER_PROMPT, timestamp=NOW, session_id="streamlocal00001",
                    tenant_id="", data={"prompt": MARKER}))
        finally:
            hooks._HOOK_METADATA_ONLY.reset(token)
        self.assertEqual(len(wire.lines), 2)
        self.assertEqual(len(wire.bodies), 2)
        self.assertEqual({path: path.read_bytes() for path in self.traces.rglob("*") if path.is_file()}, files)

    def test_the_local_meta_json_is_what_the_hook_records_without_a_collector(self):
        # meta.json keeps command, attribution and tickets in both modes.
        with Wire(self).installed():
            self.hook(["--metadata-only", "session-start"], payload("claude", "session-start", "streammeta000001", self.cwd, 0))
        self.hook(["--metadata-only", "session-start"], payload("claude", "session-start", "localmeta0000001", self.cwd, 0))
        streamed = json.loads((self.traces / "streammeta000001" / "meta.json").read_text())
        local = json.loads((self.traces / "localmeta0000001" / "meta.json").read_text())
        for document in (streamed, local):
            for name in ("session_id", "conversation_id", "started_at"):
                document.pop(name)
            for name in ("pid", "ppid"):
                document["attribution"].pop(name, None)
        self.assertEqual(streamed, local)
        self.assertIn(MARKER, streamed["command"])


# ---------------------------------------------------------------------------
# Without --metadata-only, streaming is as before
# ---------------------------------------------------------------------------


class TestWithoutMetadataOnly(StreamCase):
    def test_the_event_and_the_meta_go_as_recorded(self):
        sent_events, sent_meta = [], []
        with mock.patch.dict(os.environ, {"AGENT_STRACE_ENDPOINT": "https://collector.invalid"}), \
                mock.patch("agent_trace.server.send_event_to_endpoint",
                           side_effect=lambda event, endpoint: sent_events.append(event) or True), \
                mock.patch("agent_trace.server.send_session_meta_to_endpoint",
                           side_effect=lambda meta, endpoint: sent_meta.append(meta) or True), \
                mock.patch("agent_trace.push.stream_line", side_effect=AssertionError("push rules ran")), \
                mock.patch("agent_trace.push.stream_session", side_effect=AssertionError("push rules ran")):
            self.hook(["session-start"], payload("claude", "session-start", "streamfull000001", self.cwd, 0))
            self.hook(["user-prompt"], payload("claude", "user-prompt", "streamfull000001", self.cwd, 1))
        self.assertIsInstance(sent_meta[0], SessionMeta)
        self.assertIn(MARKER, sent_meta[0].command)
        self.assertEqual([event.event_type for event in sent_events], [EventType.SESSION_START, EventType.USER_PROMPT])
        self.assertEqual(sent_events[1].data["prompt"], f"please read {MARKER}")
        self.assertIn(MARKER, sent_events[0].data["hook_config"][0]["path"])

    def test_the_wire_holds_the_same_bytes_as_before(self):
        # send_event_to_endpoint and send_session_meta_to_endpoint post what
        # they posted before: the event's JSON line, and meta.json's text.
        posted = []

        class Opener:
            def open(self, request, timeout):
                posted.append((request.full_url, request.data, dict(request.header_items())))
                raise OSError("no network in this test")

        meta = SessionMeta(session_id="streambytes00001", started_at=NOW, command=f"run {MARKER}", tenant_id="")
        event = TraceEvent(event_type=EventType.USER_PROMPT, timestamp=NOW, session_id="streambytes00001",
                           tenant_id="", data={"prompt": MARKER})
        # Keys out of sorted order, an object, and text outside ASCII: the
        # body goes as json.dumps writes it, as push's POST /sessions does.
        body = {"session_id": "s", "started_at": NOW, "agent_name": "agent \u00e9",
                "attribution": {"agent_provider": "claude", "os_user": "[OMITTED]"}, "upload_tier": "metadata"}
        with mock.patch("agent_trace.http_post.no_redirect_opener", return_value=Opener()), \
                mock.patch.dict(os.environ, {"AGENT_STRACE_AUTH_KEY": KEY}), \
                contextlib.redirect_stderr(self.errors):
            self.assertFalse(server_module.send_event_to_endpoint(event, "https://c.invalid/"))
            self.assertFalse(server_module.send_session_meta_to_endpoint(meta, "https://c.invalid"))
            self.assertFalse(server_module.send_event_line_to_endpoint('{"a":1}', "https://c.invalid"))
            self.assertFalse(server_module.send_session_body_to_endpoint(body, "https://c.invalid"))
        self.assertEqual([(url, data) for url, data, _headers in posted], [
            ("https://c.invalid/events", (event.to_json() + "\n").encode()),
            ("https://c.invalid/sessions", meta.to_json().encode()),
            ("https://c.invalid/events", b'{"a":1}\n'),
            ("https://c.invalid/sessions",
             b'{"session_id": "s", "started_at": 1800000000.0, "agent_name": "agent \\u00e9", '
             b'"attribution": {"agent_provider": "claude", "os_user": "[OMITTED]"}, "upload_tier": "metadata"}'),
        ])
        for _url, _data, headers in posted:
            self.assertEqual(headers["Authorization"], f"Bearer {KEY}")
        self.assertEqual([headers["Content-type"] for _url, _data, headers in posted],
                         ["application/x-ndjson", "application/json"] * 2)


# ---------------------------------------------------------------------------
# No content reaches the collector, and agent-strace server round-trips
# ---------------------------------------------------------------------------


class TestCollectorRoundTrip(StreamCase):
    def setUp(self):
        super().setUp()
        self.collector = Collector(self)
        os.environ["AGENT_STRACE_ENDPOINT"] = self.collector.url
        os.environ["AGENT_STRACE_AUTH_KEY"] = KEY
        self.sent: list[str] = []
        real = server_module.send_event_line_to_endpoint

        def keep(line, endpoint):
            self.sent.append(line)
            return real(line, endpoint)

        patcher = mock.patch("agent_trace.server.send_event_line_to_endpoint", keep)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_no_content_reaches_the_collector(self):
        # The workspace names the store's folder, so only this test sets it.
        with mock.patch.dict(os.environ, {"AGENT_STRACE_WORKSPACE": f"ws-{MARKER}"}):
            for provider in PROVIDERS:
                self.run_session(provider, f"wire-{provider}-01"[:16])
            store = TraceStore(self.traces, read_only=True)
            metas = [store.load_meta(f"wire-{provider}-01"[:16]) for provider in PROVIDERS]
        self.assertGreater(len(self.collector.received), len(PROVIDERS) * len(SEQUENCE))
        for _method, path, body in self.collector.received:
            self.assertNotIn(MARKER.encode(), body, path)
        for path in self.collector.storage.rglob("*"):
            if path.is_file():
                self.assertNotIn(MARKER.encode(), path.read_bytes(), path)
        # The marker was there to leave: the local store holds it.
        for meta in metas:
            self.assertIn(MARKER, meta.command)
            self.assertIn(MARKER, meta.workspace_id)
            self.assertIn(MARKER, meta.attribution["os_user"])
            self.assertIn(MARKER, json.dumps(meta.tickets))

    def test_the_collector_stores_what_was_sent_and_verify_passes(self):
        for provider in PROVIDERS:
            self.made.clear()
            self.sent.clear()
            parent = f"trip-{provider}-01"[:16]
            self.run_session(provider, parent)
            expected = self.local_lines()
            for session_id in (parent, child_of(parent)):
                with self.subTest(provider=provider, session=session_id):
                    self.check_round_trip(session_id, expected[session_id])
            # A subagent that is a session of its own is linked at the collector too.
            child = json.loads(self.collector.get(f"/sessions/{child_of(parent)}"))
            linked = provider in CHILD_SESSION_PROVIDERS
            self.assertEqual(child.get("parent_session_id"), parent if linked else None)

    def check_round_trip(self, session_id: str, lines: list[push.Line]) -> None:
        sent = [line for line in self.sent if json.loads(line)["session_id"] == session_id]
        self.assertEqual([with_seq(line, local.seq) for line, local in zip(sent, lines)],
                         [local.text for local in lines])
        exported = self.collector.get(f"/sessions/{session_id}/events").decode().splitlines()
        stored = [json.loads(line) for line in exported]
        # The collector chains the lines it stores: each is the line sent, with
        # the collector's prev_hash, in the order sent.
        self.assertEqual([{k: v for k, v in event.items() if k != "prev_hash"} for event in stored],
                         [json.loads(line) for line in sent])
        self.assertNotIn("prev_hash", stored[0])
        self.assertTrue(verify_chain_lines(exported, session_id=session_id).ok)
        self.assertTrue(verify_chain(TraceStore(self.collector.storage), session_id).ok)
        args = cli.build_parser().parse_args(["--trace-dir", str(self.collector.storage), "verify", session_id])
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.cmd_verify(args), 0, out.getvalue())
        # No line has seq, so the collector stored each once, as sent.
        meta = json.loads(self.collector.get(f"/sessions/{session_id}"))
        self.assertEqual((meta["event_count"], meta["max_seq"]), (len(sent), 0))
        self.assertEqual(meta["upload_tier"], "metadata")
        self.assertNotIn("local_chain_ok", meta)
        self.assertNotIn("command", meta)
        self.assertEqual(meta["attribution"]["working_dir"], "[OMITTED]")
        # The last body the collector read for the session is push's, in the
        # bytes push posts it as, less local_chain_ok.
        bodies = [body for _method, path, body in self.collector.received if path == "/sessions"]
        self.assertEqual([body for body in bodies if json.loads(body)["session_id"] == session_id][-1],
                         json.dumps(self.push_body(session_id)).encode("utf-8"))

    # -- push after streaming ------------------------------------------------

    def login_for(self, *session_ids: str) -> None:
        """Save push.json for the collector, with the sessions' projects turned on."""
        store = TraceStore(self.traces, read_only=True)
        fallback = login.project_fallback(store)
        projects = {login.session_project(store.load_meta(sid), fallback): {"upload": True} for sid in session_ids}
        path = self.home / ".agent-strace" / "push.json"
        path.parent.mkdir(mode=0o700, exist_ok=True)
        path.write_text(json.dumps({
            "version": 1, "endpoint": self.collector.url, "key": KEY, "machine_name": "test-machine",
            "saved_at": int(NOW), "projects": projects,
        }), encoding="utf-8")

    def push(self, *argv: str) -> tuple[int, str]:
        args = cli.build_parser().parse_args(["--trace-dir", str(self.traces), "push", *argv])
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = push.run_push(args)
        return code, out.getvalue()

    def ledger_entry(self, session_id: str) -> dict | None:
        ledger = push.read_ledger(self.traces / push.LEDGER_FILE, io.StringIO())
        return push.ledger_entry(ledger, self.collector.url, session_id)

    def stored(self, session_id: str) -> tuple[int, int]:
        meta = json.loads(self.collector.get(f"/sessions/{session_id}"))
        return meta["event_count"], meta["max_seq"]

    def record_locally(self, session_id: str, events=("session-start", "user-prompt")) -> None:
        with mock.patch.dict(os.environ):
            os.environ.pop("AGENT_STRACE_ENDPOINT")
            for step, event in enumerate(events):
                self.hook(["--metadata-only", event], payload("claude", event, session_id, self.cwd, step))

    def stream(self, session_id: str, events: tuple[str, ...], first_step: int = 0) -> None:
        for step, event in enumerate(events, first_step):
            self.hook(["--metadata-only", event], payload("claude", event, session_id, self.cwd, step))

    def edit_meta(self, session_id: str, **fields) -> None:
        """Change fields of the local meta.json, and nothing else."""
        path = self.traces / session_id / "meta.json"
        meta = json.loads(path.read_text(encoding="utf-8"))
        meta.update(fields)
        path.write_text(json.dumps(meta), encoding="utf-8")

    def lose_collector_lines(self, session_id: str, keep: int) -> None:
        """Keep only the first *keep* lines the collector stored for the session."""
        path = self.collector.storage / session_id / "events.ndjson"
        path.write_bytes(b"".join(path.read_bytes().splitlines(keepends=True)[:keep]))

    def test_push_after_streaming_names_the_session_and_does_not_fail(self):
        # The hooks wrote no lines, so push has none to send, and the
        # collector's lines have no seq to confirm them by.
        session_id = "streamthenpush01"
        child = child_of(session_id)
        self.run_session("claude", session_id)
        before = {sid: self.stored(sid) for sid in (session_id, child)}
        self.assertEqual([seq for _count, seq in before.values()], [0, 0])
        self.login_for(session_id, child)
        code, out = self.push()
        self.assertEqual(code, 0, out)
        for sid in (session_id, child):
            self.assertEqual(out.count(f"  {sid}  "), 1, out)
            self.assertIn(
                f"  {sid}  streamed, not confirmable: the collector has {push._plural(before[sid][0], 'event')} "
                "without seq, and this machine has none\n", out)
        self.assertIn("Done: 0 uploaded, 0 up to date, 0 not uploaded, 2 streamed.\n", out)
        self.assertNotIn(push._REFUSED_EVERY_SESSION, out)
        # No line sent.
        self.assertEqual({sid: self.stored(sid) for sid in (session_id, child)}, before)

    def test_a_streamed_session_costs_requests_only_until_it_is_recorded(self):
        session_id = "streamonce000001"
        for step, event in enumerate(("session-start", "user-prompt")):
            self.hook(["--metadata-only", event], payload("claude", event, session_id, self.cwd, step))
        self.login_for(session_id)
        named = f"  {session_id}  streamed, not confirmable: the collector has 2 events without seq"

        def run(*argv):
            before = len(self.collector.requests)
            code, out = self.push(*argv)
            self.assertEqual(code, 0, out)
            return out, self.collector.requests[before:]

        out, requests = run()
        # With no event lines here, push reads the counts first. The hooks sent
        # the metadata with the lines, so push posts nothing over it.
        self.assertEqual(requests, [("GET", f"/sessions/{session_id}")])
        self.assertIn(named, out)
        self.assertIn("Done: 0 uploaded, 0 up to date, 0 not uploaded, 1 streamed.\n", out)
        # The ledger records it as an earlier push reads an uploaded session
        # with no lines, with the collector's count.
        entry = self.ledger_entry(session_id)
        self.assertEqual({name: entry[name] for name in ("status", "confirmed_seq", "confirmed_count",
                                                         "confirmed_bytes", "streamed_count")},
                         {"status": "uploaded", "confirmed_seq": 0, "confirmed_count": 0,
                          "confirmed_bytes": 0, "streamed_count": 2})
        self.assertRegex(entry["meta_sha256"], "^[0-9a-f]{64}$")
        # The next two runs send nothing and name nothing, and count it.
        for _run in range(2):
            out, requests = run()
            self.assertEqual(requests, [])
            self.assertNotIn(session_id, out)
            self.assertIn("Done: 0 uploaded, 0 up to date, 0 not uploaded, 1 streamed.\n", out)
        out, requests = run("--dry-run")
        self.assertEqual(requests, [])
        self.assertIn("Streamed, not confirmable: 1 session.\n", out)
        # A blank line changes the file's size but adds no event line: push
        # reads the file again, and still has nothing to ask.
        with (self.traces / session_id / "events.ndjson").open("a", encoding="utf-8") as handle:
            handle.write("\n")
        out, requests = run()
        self.assertEqual(requests, [])
        self.assertIn("Done: 0 uploaded, 0 up to date, 0 not uploaded, 1 streamed.\n", out)
        # So does a change to a field of meta.json that push leaves out.
        self.edit_meta(session_id, command="claude --resume")
        out, requests = run()
        self.assertEqual(requests, [])
        self.assertIn("Done: 0 uploaded, 0 up to date, 0 not uploaded, 1 streamed.\n", out)
        # The session goes on and ends: meta.json changes, so push asks again.
        for step, event in enumerate(("stop", "session-end"), 2):
            self.hook(["--metadata-only", event], payload("claude", event, session_id, self.cwd, step))
        out, requests = run()
        self.assertEqual(requests, [("GET", f"/sessions/{session_id}")])
        self.assertIn(f"  {session_id}  streamed, not confirmable: the collector has 4 events without seq", out)
        entry = self.ledger_entry(session_id)
        # It covers the blank line, so the next run does not read the file.
        self.assertEqual((entry["streamed_count"], entry["confirmed_bytes"]), (4, 1))
        out, requests = run()
        self.assertEqual(requests, [])
        # Each of those reads had no seq in it, of a session the collector
        # stores as the metadata tier, with nothing posted: the count is exact.
        self.assertEqual(self.ledger_entry(session_id)["streamed_exact"], 4)
        # A local line: the session is looked at again. The collector holds 4
        # lines this machine never had, so no body claims a chain result, and
        # the dry run shows none.
        self.record_locally(session_id, events=("user-prompt",))
        code, out = self.push("--dry-run", "--show")
        self.assertEqual(code, 0, out)
        self.assertIn("POST /sessions", out)
        self.assertNotIn("local_chain_ok", out)
        before, posted = len(self.collector.requests), len(self.collector.received)
        code, out = self.push()
        # The collector has the local line and those 4, and no more: the run
        # settles the session by exact count, with the requests any run that
        # sends a line makes.
        self.assertEqual(code, 0, out)
        self.assertEqual(self.collector.requests[before:], [
            ("POST", "/sessions"), ("GET", f"/sessions/{session_id}"), ("POST", "/events"),
            ("POST", "/sessions"), ("GET", f"/sessions/{session_id}")])
        bodies = [json.loads(body) for _method, path, body in self.collector.received[posted:]
                  if path == "/sessions"]
        self.assertEqual((len(bodies), [body for body in bodies if "local_chain_ok" in body]), (2, []))
        self.assertIn(f"  {session_id}  settled by exact count: 1 event confirmed (1 sent in this run), "
                      "next to the 4 events without seq the hooks streamed\n", out)
        self.assertIn("Done: 0 uploaded, 0 up to date, 0 not uploaded, 1 settled by exact count.\n", out)
        entry = self.ledger_entry(session_id)
        # The blank line keeps its number, so the local line has seq 2.
        self.assertEqual({name: entry.get(name) for name in (
            "status", "confirmed_seq", "confirmed_count", "streamed_count", "streamed_exact", "settled", "error")},
            {"status": "uploaded", "confirmed_seq": 2, "confirmed_count": 1, "streamed_count": 4,
             "streamed_exact": 4, "settled": "exact_count", "error": None})
        # Then it is up to date: no request, in a run or a dry run.
        out, requests = run()
        self.assertEqual(requests, [])
        self.assertIn("Done: 0 uploaded, 1 up to date, 0 not uploaded.\n", out)
        out, requests = run("--dry-run")
        self.assertEqual(requests, [])
        self.assertIn("Up to date: 1 session.\n", out)
        self.assertNotIn("Streamed, not confirmable", out)

    def test_a_failed_run_keeps_what_an_earlier_one_found_streamed(self):
        session_id = "streamthenfail01"
        self.stream(session_id, ("session-start", "user-prompt"))
        self.login_for(session_id)
        self.assertEqual(self.push()[0], 0)
        self.record_locally(session_id, events=("user-prompt",))
        failed = push._SessionFailed("http_503", "the collector answered HTTP 503")
        with mock.patch.object(push.Uploader, "upload", side_effect=failed):
            code, out = self.push()
        self.assertEqual(code, 1, out)
        entry = self.ledger_entry(session_id)
        # The run read no counts, so the collector still has the streamed lines.
        self.assertEqual((entry["status"], entry["error"], entry["streamed_count"]), ("sending", "http_503", 2))
        posted = len(self.collector.received)
        code, out = self.push()
        self.assertEqual(code, 1, out)
        bodies = [json.loads(body) for _method, path, body in self.collector.received[posted:] if path == "/sessions"]
        self.assertEqual((len(bodies), [body for body in bodies if "local_chain_ok" in body]), (2, []))
        self.assertEqual(self.ledger_entry(session_id)["streamed_count"], 2)

    def test_counts_the_streamed_lines_do_not_explain_drop_them(self):
        # The collector has as many events as the streamed ones and the line
        # push sent, but no seq: not the line push sent, so not what was streamed.
        session_id = "streamunexplain1"
        self.stream(session_id, ("session-start", "user-prompt"))
        self.login_for(session_id)
        self.assertEqual(self.push()[0], 0)
        self.record_locally(session_id, events=("user-prompt",))
        with mock.patch.object(push.Uploader, "counts", lambda uploader, sid, missing_ok=False: (3, 0)):
            code, out = self.push()
        self.assertEqual(code, 1, out)
        self.assertIn(f"  {session_id}  not uploaded: the collector has 3 events up to seq 0, "
                      "and this machine has 1 up to seq 1", out)
        entry = self.ledger_entry(session_id)
        self.assertEqual((entry["status"], entry["error"]), ("sending", "count_mismatch"))
        self.assertNotIn("streamed_count", entry)

    def test_the_streamed_lines_explain_counts_only_with_every_local_line(self):
        # An entry has a confirmed seq and streamed_count when push learns
        # streamed lines for a session it uploaded first. Here the ledger says
        # line 1 was confirmed, and push sends line 2 only, so the collector
        # has the 2 streamed lines and that one: enough for the lines sent,
        # not for every line of the file.
        session_id = "streamconfirmed1"
        self.stream(session_id, ("session-start", "user-prompt"))
        self.login_for(session_id)
        self.assertEqual(self.push()[0], 0)
        self.record_locally(session_id, events=("user-prompt", "stop"))
        path = self.traces / push.LEDGER_FILE
        ledger = json.loads(path.read_text(encoding="utf-8"))
        ledger["endpoints"][self.collector.url]["sessions"][session_id].update(
            status="sending", confirmed_seq=1, confirmed_count=1)
        path.write_text(json.dumps(ledger), encoding="utf-8")
        code, out = self.push()
        self.assertEqual(code, 1, out)
        self.assertIn(f"  {session_id}  not uploaded: the collector has 3 events up to seq 2, "
                      "and this machine has 2 up to seq 2\n", out)
        entry = self.ledger_entry(session_id)
        self.assertEqual((entry["status"], entry["error"]), ("sending", "count_mismatch"))
        self.assertNotIn("streamed_count", entry)

    def test_push_posts_no_body_over_a_session_hooks_streamed_without_metadata_only(self):
        # Without --metadata-only the hooks send each event and the session as
        # recorded. push cannot tell that from a --metadata-only stream, so it
        # posts no metadata of its own over it.
        session_id = "streamnoflag0001"
        for step, event in enumerate(("session-start", "user-prompt")):
            self.hook([event], payload("claude", event, session_id, self.cwd, step))
        stored = json.loads(self.collector.get(f"/sessions/{session_id}"))
        self.assertNotIn("upload_tier", stored)
        self.assertIn("command", stored)
        self.login_for(session_id)
        before, posted = len(self.collector.requests), len(self.collector.received)
        code, out = self.push()
        self.assertEqual(code, 0, out)
        self.assertEqual(self.collector.requests[before:], [("GET", f"/sessions/{session_id}")])
        self.assertEqual(self.collector.received[posted:], [])
        self.assertIn(f"  {session_id}  streamed, not confirmable: the collector has 2 events without seq", out)
        self.assertEqual(self.ledger_entry(session_id)["streamed_count"], 2)

    def test_streamed_lines_the_collector_lost_fail_the_run_that_finds_them(self):
        session_id = "streamlost000001"
        self.stream(session_id, ("session-start", "user-prompt", "stop"))
        self.login_for(session_id)
        code, out = self.push()
        self.assertEqual((code, self.ledger_entry(session_id)["streamed_count"]), (0, 3), out)
        # The collector loses two lines; then the session ends, and its end is streamed.
        self.lose_collector_lines(session_id, keep=1)
        self.stream(session_id, ("session-end",), 3)
        self.assertEqual(self.stored(session_id), (2, 0))
        code, out = self.push()
        self.assertEqual(code, 1, out)
        self.assertIn(f"  {session_id}  not uploaded: the collector now has 2 events, fewer than the 3 streamed "
                      "events it had; this machine has no copy of the streamed lines to send again\n", out)
        self.assertIn("Done: 0 uploaded, 0 up to date, 1 not uploaded.\n", out)
        entry = self.ledger_entry(session_id)
        # It keeps, as streamed_count, the 2 streamed lines the collector still has.
        self.assertEqual({name: value for name, value in entry.items() if name != "updated_at"}, {
            "confirmed_seq": 0, "confirmed_count": 0, "confirmed_bytes": 0, "meta_sha256": "",
            "status": "sending", "tier": "metadata", "sanitizer_version": "1", "error": "streamed_lost",
            "streamed_count": 2})
        # This machine has no copy to send: the next run takes what the collector has.
        code, out = self.push()
        self.assertEqual(code, 0, out)
        self.assertIn(f"  {session_id}  streamed, not confirmable: the collector has 2 events without seq", out)
        entry = self.ledger_entry(session_id)
        self.assertEqual(entry["streamed_count"], 2)
        self.assertNotIn("error", entry)

    def test_lines_lost_in_the_run_that_sends_a_local_line_leave_the_rest_streamed(self):
        # The collector loses a streamed line in the run that sends a new local
        # line. That run fails; the entry keeps the streamed lines still there,
        # so no later run claims a chain result for the collector's copy.
        session_id = "streamlostlocal1"
        self.stream(session_id, ("session-start", "user-prompt", "stop"))
        self.login_for(session_id)
        self.assertEqual(self.push()[0], 0)
        self.lose_collector_lines(session_id, keep=2)
        self.record_locally(session_id, events=("user-prompt",))
        posted = len(self.collector.received)
        code, out = self.push()
        self.assertEqual(code, 1, out)
        self.assertIn(f"  {session_id}  not uploaded: the collector now has 3 events, fewer than the 3 streamed "
                      "events it had plus the 1 line sent in this run", out)
        entry = self.ledger_entry(session_id)
        # 3 events, less the line sent: 2 streamed lines left.
        self.assertEqual((entry["error"], entry["streamed_count"]), ("streamed_lost", 2))
        for _run in range(2):
            before = len(self.collector.requests)
            code, out = self.push()
            self.assertEqual(code, 1, out)
            # The entry has the streamed count, so push does not read the counts first.
            self.assertEqual(self.collector.requests[before:], [
                ("POST", "/sessions"), ("GET", f"/sessions/{session_id}"), ("POST", "/events"),
                ("POST", "/sessions"), ("GET", f"/sessions/{session_id}")])
            self.assertIn(f"  {session_id}  not uploaded: the collector has 3 events up to seq 1, "
                          "and this machine has 1 up to seq 1\n", out)
            entry = self.ledger_entry(session_id)
            self.assertEqual((entry["error"], entry["streamed_count"]), ("count_mismatch", 2))
        bodies = [json.loads(body) for _method, path, body in self.collector.received[posted:] if path == "/sessions"]
        self.assertEqual((len(bodies), [body for body in bodies if "local_chain_ok" in body]), (6, []))

    def settled_fields(self, session_id: str) -> dict:
        entry = self.ledger_entry(session_id)
        return {name: entry.get(name) for name in (
            "status", "error", "confirmed_seq", "confirmed_count", "streamed_count", "streamed_exact", "settled")}

    def stream_then_record_and_settle(self, session_id: str) -> int:
        """Stream two lines, record one here with no push in between, and push: the run settles.

        Returns the index in collector.received before that push.
        """
        self.stream(session_id, ("session-start", "user-prompt"))
        self.record_locally(session_id, events=("user-prompt",))
        self.login_for(session_id)
        posted = len(self.collector.received)
        code, out = self.push()
        self.assertEqual(code, 0, out)
        self.assertEqual(self.settled_fields(session_id), {
            "status": "uploaded", "error": None, "confirmed_seq": 1, "confirmed_count": 1,
            "streamed_count": 2, "streamed_exact": 2, "settled": "exact_count"})
        return posted

    def test_a_session_streamed_then_recorded_settles_by_exact_count_and_claims_no_chain_result(self):
        # The hooks streamed, then one ran without AGENT_STRACE_ENDPOINT, with
        # no push in between, so the ledger has no entry. push reads the counts
        # first, finds the streamed lines, and leaves local_chain_ok out of
        # every body, the first one too. No event there has a seq, the
        # collector stores the session as the metadata tier, and no push posted
        # it, so the count is exact: with the local line and those lines, and
        # no more, the session is settled.
        session_id = "mixedfirstpush01"
        self.stream(session_id, ("session-start", "user-prompt"))
        self.record_locally(session_id, events=("user-prompt",))
        self.login_for(session_id)
        before, posted = len(self.collector.requests), len(self.collector.received)
        code, out = self.push()
        self.assertEqual(code, 0, out)
        # The counts read first also show the collector reports them, so no
        # other GET comes before the batch.
        self.assertEqual(self.collector.requests[before:], [
            ("GET", f"/sessions/{session_id}"), ("POST", "/sessions"), ("POST", "/events"),
            ("POST", "/sessions"), ("GET", f"/sessions/{session_id}")])
        self.assertIn(f"  {session_id}  settled by exact count: 1 event confirmed (1 sent in this run), "
                      "next to the 2 events without seq the hooks streamed\n", out)
        self.assertIn("Done: 0 uploaded, 0 up to date, 0 not uploaded, 1 settled by exact count.\n", out)
        self.assertEqual(self.settled_fields(session_id), {
            "status": "uploaded", "error": None, "confirmed_seq": 1, "confirmed_count": 1,
            "streamed_count": 2, "streamed_exact": 2, "settled": "exact_count"})
        self.assertEqual(self.stored(session_id), (3, 1))
        # Unchanged, it sends nothing more.
        before = len(self.collector.requests)
        code, out = self.push()
        self.assertEqual((code, self.collector.requests[before:]), (0, []), out)
        self.assertIn("Done: 0 uploaded, 1 up to date, 0 not uploaded.\n", out)
        # A line streamed since, and one recorded here: the count is no longer
        # exact. Counts the streamed lines explain raise the count recorded to
        # the events beyond the file's, and each run fails, as for any session
        # with lines here and streamed lines it cannot count exactly.
        self.stream(session_id, ("stop",), 2)
        self.record_locally(session_id, events=("stop",))
        for _run in range(2):
            code, out = self.push()
            self.assertEqual(code, 1, out)
            self.assertIn(f"  {session_id}  not uploaded: the collector has 5 events up to seq 2, "
                          "and this machine has 2 up to seq 2\n", out)
            self.assertEqual(self.settled_fields(session_id), {
                "status": "sending", "error": "count_mismatch", "confirmed_seq": 1, "confirmed_count": 1,
                "streamed_count": 3, "streamed_exact": None, "settled": None})
        bodies = [json.loads(body) for _method, path, body in self.collector.received[posted:] if path == "/sessions"]
        self.assertEqual((len(bodies), [body for body in bodies if "local_chain_ok" in body]), (6, []))

    def test_a_settled_session_with_new_lines_here_settles_again(self):
        session_id = "settledgrows0001"
        posted = self.stream_then_record_and_settle(session_id)
        self.record_locally(session_id, events=("stop",))
        before = len(self.collector.requests)
        code, out = self.push()
        self.assertEqual(code, 0, out)
        # No counts read first: the entry has the streamed count. These are
        # the requests of any run that sends a confirmed session's new line.
        self.assertEqual(self.collector.requests[before:], [
            ("POST", "/sessions"), ("GET", f"/sessions/{session_id}"), ("POST", "/events"),
            ("POST", "/sessions"), ("GET", f"/sessions/{session_id}")])
        self.assertIn(f"  {session_id}  settled by exact count: 2 events confirmed (1 sent in this run), "
                      "next to the 2 events without seq the hooks streamed\n", out)
        self.assertEqual(self.settled_fields(session_id), {
            "status": "uploaded", "error": None, "confirmed_seq": 2, "confirmed_count": 2,
            "streamed_count": 2, "streamed_exact": 2, "settled": "exact_count"})
        # New metadata alone: a body and the counts, as for an uploaded session.
        self.edit_meta(session_id, ended_at=NOW + 60)
        before = len(self.collector.requests)
        code, out = self.push()
        self.assertEqual(code, 0, out)
        self.assertEqual(self.collector.requests[before:], [
            ("POST", "/sessions"), ("GET", f"/sessions/{session_id}")])
        self.assertIn(f"  {session_id}  settled by exact count: 2 events confirmed (0 sent in this run)", out)
        self.assertEqual(self.chain_claims(posted), (5, []))

    def test_lines_streamed_in_the_run_that_would_settle_keep_it_failing(self):
        # The count read first is exact, but a hook streams a line while the
        # run sends the local one: the collector has one event more than
        # those, so nothing settles, as before.
        session_id = "streamduring0001"
        self.stream(session_id, ("session-start", "user-prompt"))
        self.record_locally(session_id, events=("user-prompt",))
        self.login_for(session_id)
        real = push.Uploader.post_events

        def post_events(uploader, sid, lines, attempt=1):
            real(uploader, sid, lines, attempt)
            self.stream(session_id, ("stop",), 2)

        with mock.patch.object(push.Uploader, "post_events", post_events):
            code, out = self.push()
        self.assertEqual(code, 1, out)
        self.assertIn(f"  {session_id}  not uploaded: the collector has 4 events up to seq 1, "
                      "and this machine has 1 up to seq 1\n", out)
        self.assertEqual(self.settled_fields(session_id), {
            "status": "sending", "error": "count_mismatch", "confirmed_seq": 0, "confirmed_count": 0,
            "streamed_count": 3, "streamed_exact": None, "settled": None})
        # Later runs read no counts first, so no count is exact again.
        code, out = self.push()
        self.assertEqual(code, 1, out)
        self.assertIn(f"  {session_id}  not uploaded: the collector has 4 events up to seq 1", out)

    def test_streamed_lines_of_a_session_not_stored_as_the_metadata_tier_settle_nothing(self):
        # Hooks without --metadata-only send the session as recorded, with no
        # upload_tier: those lines may hold content, so no count of them
        # confirms the lines here.
        session_id = "rawthenlocal0001"
        for step, event in enumerate(("session-start", "user-prompt")):
            self.hook([event], payload("claude", event, session_id, self.cwd, step))
        self.assertNotIn("upload_tier", json.loads(self.collector.get(f"/sessions/{session_id}")))
        self.record_locally(session_id, events=("stop",))
        self.login_for(session_id)
        for _run in range(2):
            code, out = self.push()
            self.assertEqual(code, 1, out)
            self.assertIn(f"  {session_id}  not uploaded: the collector has 3 events up to seq 1", out)
            self.assertEqual(self.settled_fields(session_id)["settled"], None)
            self.assertNotIn("streamed_exact", self.ledger_entry(session_id))

    def test_a_session_streamed_without_metadata_only_gets_no_exact_count(self):
        # With no line here, it is streamed, as before, but its count is not
        # exact: a line recorded here later settles nothing.
        session_id = "rawstreamonly001"
        for step, event in enumerate(("session-start", "user-prompt")):
            self.hook([event], payload("claude", event, session_id, self.cwd, step))
        self.login_for(session_id)
        code, out = self.push()
        self.assertEqual(code, 0, out)
        self.assertIn(f"  {session_id}  streamed, not confirmable", out)
        self.assertEqual(self.settled_fields(session_id)["streamed_count"], 2)
        self.assertNotIn("streamed_exact", self.ledger_entry(session_id))
        self.record_locally(session_id, events=("stop",))
        code, out = self.push()
        self.assertEqual(code, 1, out)
        self.assertIn(f"  {session_id}  not uploaded: the collector has 3 events up to seq 1", out)

    def test_a_session_a_failed_run_posted_settles_nothing(self):
        # The run that read the counts first failed after it posted the
        # session: a receiver that sets the fields an update sends now has
        # push's upload_tier, so the next runs count nothing exactly.
        session_id = "failedposted0001"
        self.stream(session_id, ("session-start", "user-prompt"))
        self.record_locally(session_id, events=("user-prompt",))
        self.login_for(session_id)
        failed = push._SessionFailed("http_500", "the collector answered HTTP 500")
        with mock.patch.object(push.Uploader, "post_events", side_effect=failed):
            self.assertEqual(self.push()[0], 1)
        self.assertEqual(self.settled_fields(session_id)["streamed_count"], 2)
        for _run in range(2):
            code, out = self.push()
            self.assertEqual(code, 1, out)
            self.assertIn(f"  {session_id}  not uploaded: the collector has 3 events up to seq 1", out)
            self.assertNotIn("streamed_exact", self.ledger_entry(session_id))

    def test_entries_a_push_without_the_exact_count_wrote_settle_nothing(self):
        # A push that does not know streamed_exact writes a failed run's
        # entry from the one it read, as sending, and an uploaded streamed
        # one anew, without it. Neither counts the streamed lines exactly.
        for session_id, rewrite in (
            ("oldsending000001", lambda entry: entry.update(status="sending", error="count_mismatch")),
            ("olduploaded00001", lambda entry: entry.pop("streamed_exact")),
            ("oldnomatch000001", lambda entry: entry.update(streamed_count=entry["streamed_count"] - 1)),
        ):
            with self.subTest(session_id=session_id):
                # A store of its own, so each run sends this session alone.
                self.traces = self.root / f"traces-{session_id}"
                os.environ["AGENT_TRACE_DIR"] = str(self.traces)
                self.stream(session_id, ("session-start", "user-prompt"))
                self.login_for(session_id)
                self.assertEqual(self.push()[0], 0)
                path = self.traces / push.LEDGER_FILE
                ledger = json.loads(path.read_text(encoding="utf-8"))
                entry = ledger["endpoints"][self.collector.url]["sessions"][session_id]
                self.assertEqual(entry["streamed_exact"], 2)
                rewrite(entry)
                path.write_text(json.dumps(ledger), encoding="utf-8")
                self.record_locally(session_id, events=("user-prompt",))
                posted = len(self.collector.received)
                code, out = self.push()
                self.assertEqual(code, 1, out)
                self.assertIn(f"  {session_id}  not uploaded: the collector has 3 events up to seq 1", out)
                self.assertNotIn("streamed_exact", self.ledger_entry(session_id))
                self.assertEqual(self.chain_claims(posted), (2, []))

    def test_a_settled_entry_a_push_without_the_exact_count_wrote_settles_nothing(self):
        # Such a push fails a settled session that gains a line, and keeps
        # the entry's fields on a sending entry: this push then counts
        # nothing exactly, and leaves local_chain_ok out.
        session_id = "settledoldfail01"
        posted = self.stream_then_record_and_settle(session_id)
        path = self.traces / push.LEDGER_FILE
        ledger = json.loads(path.read_text(encoding="utf-8"))
        ledger["endpoints"][self.collector.url]["sessions"][session_id].update(
            status="sending", error="count_mismatch")
        path.write_text(json.dumps(ledger), encoding="utf-8")
        self.record_locally(session_id, events=("stop",))
        code, out = self.push()
        self.assertEqual(code, 1, out)
        self.assertIn(f"  {session_id}  not uploaded: the collector has 4 events up to seq 2, "
                      "and this machine has 2 up to seq 2\n", out)
        self.assertEqual(self.settled_fields(session_id), {
            "status": "sending", "error": "count_mismatch", "confirmed_seq": 1, "confirmed_count": 1,
            "streamed_count": 2, "streamed_exact": None, "settled": None})
        self.assertEqual(self.chain_claims(posted), (4, []))

    def test_a_settled_session_that_lost_a_streamed_line_is_not_settled_again(self):
        session_id = "settledlost00001"
        self.stream_then_record_and_settle(session_id)
        events = self.collector.storage / session_id / "events.ndjson"
        lines = events.read_bytes().splitlines(keepends=True)
        streamed = [n for n, line in enumerate(lines) if "seq" not in json.loads(line)]
        events.write_bytes(b"".join(line for n, line in enumerate(lines) if n != streamed[0]))
        self.record_locally(session_id, events=("stop",))
        code, out = self.push()
        self.assertEqual(code, 1, out)
        self.assertIn(f"  {session_id}  not uploaded: the collector has 3 events up to seq 2, "
                      "and this machine has 2 up to seq 2\n", out)
        self.assertEqual(self.settled_fields(session_id)["settled"], None)

    def test_a_failure_after_the_counts_read_first_keeps_what_they_showed(self):
        session_id = "mixedfirstfail01"
        self.stream(session_id, ("session-start", "user-prompt"))
        self.record_locally(session_id, events=("user-prompt",))
        self.login_for(session_id)
        failed = push._SessionFailed("http_503", "the collector answered HTTP 503")
        with mock.patch.object(push.Uploader, "upload", side_effect=failed):
            self.assertEqual(self.push()[0], 1)
        entry = self.ledger_entry(session_id)
        self.assertEqual((entry["error"], entry["streamed_count"]), ("http_503", 2))
        posted = len(self.collector.received)
        self.assertEqual(self.push()[0], 1)
        bodies = [json.loads(body) for _method, path, body in self.collector.received[posted:] if path == "/sessions"]
        self.assertEqual((len(bodies), [body for body in bodies if "local_chain_ok" in body]), (2, []))

    def test_a_session_whose_runs_all_failed_reads_the_counts_first_again(self):
        # The first run failed before the hooks streamed anything, so its entry
        # has confirmed no line and found none streamed. The next run reads the
        # counts first too, and finds the line streamed since.
        session_id = "failedthenstrm01"
        self.record_locally(session_id, events=("session-start",))
        self.login_for(session_id)
        failed = push._SessionFailed("http_503", "the collector answered HTTP 503")
        with mock.patch.object(push.Uploader, "upload", side_effect=failed):
            self.assertEqual(self.push()[0], 1)
        self.assertNotIn("streamed_count", self.ledger_entry(session_id))
        self.stream(session_id, ("user-prompt",), 1)
        before, posted = len(self.collector.requests), len(self.collector.received)
        self.assertEqual(self.push()[0], 1)
        self.assertEqual(self.collector.requests[before], ("GET", f"/sessions/{session_id}"))
        bodies = [json.loads(body) for _method, path, body in self.collector.received[posted:] if path == "/sessions"]
        self.assertEqual((len(bodies), [body for body in bodies if "local_chain_ok" in body]), (2, []))
        self.assertEqual(self.ledger_entry(session_id)["streamed_count"], 1)

    def test_lines_sent_here_and_lines_streamed_are_found_by_the_counts_read_first(self):
        # A run sent both lines, and its last GET failed, so the ledger has
        # confirmed none. Then a hook streamed a line. The collector has 3
        # events up to seq 2, and a line with a seq is stored once, so at
        # least 1 has none: no body claims a chain result, from that run on.
        session_id = "sentthenstream01"
        self.record_locally(session_id)
        self.login_for(session_id)
        real, calls = push.Uploader.counts, []

        def counts(uploader, sid, missing_ok=False):
            calls.append(missing_ok)
            if len(calls) == 3:
                raise push._SessionFailed("http_500", "the collector answered HTTP 500")
            return real(uploader, sid, missing_ok=missing_ok)

        with mock.patch.object(push.Uploader, "counts", counts):
            self.assertEqual(self.push()[0], 1)
        # The counts read first, the check before the batch, and the last read, which failed.
        self.assertEqual(calls, [True, False, False])
        entry = self.ledger_entry(session_id)
        self.assertEqual((entry["error"], entry["confirmed_count"]), ("http_500", 0))
        self.assertNotIn("streamed_count", entry)
        self.stream(session_id, ("user-prompt",), 2)
        self.assertEqual(self.stored(session_id), (3, 2))
        before, posted = len(self.collector.requests), len(self.collector.received)
        code, out = self.push()
        self.assertEqual(code, 1, out)
        self.assertEqual(self.collector.requests[before:], [
            ("GET", f"/sessions/{session_id}"), ("POST", "/sessions"), ("POST", "/events"),
            ("POST", "/sessions"), ("GET", f"/sessions/{session_id}")])
        bodies = [json.loads(body) for _method, path, body in self.collector.received[posted:] if path == "/sessions"]
        self.assertEqual((len(bodies), [body for body in bodies if "local_chain_ok" in body]), (2, []))
        self.assertIn(f"  {session_id}  not uploaded: the collector has 3 events up to seq 2, "
                      "and this machine has 2 up to seq 2\n", out)
        entry = self.ledger_entry(session_id)
        self.assertEqual((entry["error"], entry["streamed_count"]), ("count_mismatch", 1))

    def sent_with_a_seq_gap_then_last_get_failed(self, session_id):
        """Record two lines around a blank one, seq 1 and 3; push them, failing the last GET."""
        self.record_locally(session_id)
        path = self.traces / session_id / "events.ndjson"
        first, rest = path.read_bytes().split(b"\n", 1)
        path.write_bytes(first + b"\n\n" + rest)
        self.login_for(session_id)
        real, calls = push.Uploader.counts, []

        def counts(uploader, sid, missing_ok=False):
            calls.append(missing_ok)
            if len(calls) == 3:
                raise push._SessionFailed("http_500", "the collector answered HTTP 500")
            return real(uploader, sid, missing_ok=missing_ok)

        with mock.patch.object(push.Uploader, "counts", counts):
            self.assertEqual(self.push()[0], 1)
        self.assertEqual(calls, [True, False, False])
        self.assertEqual(self.stored(session_id), (2, 3))
        self.assertEqual(self.ledger_entry(session_id)["confirmed_count"], 0)

    def chain_claims(self, posted):
        bodies = [json.loads(body) for _method, path, body in self.collector.received[posted:] if path == "/sessions"]
        return len(bodies), [body["local_chain_ok"] for body in bodies if "local_chain_ok" in body]

    def test_streamed_lines_hidden_in_a_seq_gap_are_learned_from_the_counts_at_the_end(self):
        # Two streamed lines: 4 events up to seq 3. The counts read first show
        # 1 beyond max_seq, as one hides in the gap at seq 2. The counts at
        # the end have the file's max_seq and 2 more events than its 2 lines,
        # so the ledger records 2, and a later loss of one is caught.
        session_id = "seqgapstreamed01"
        self.sent_with_a_seq_gap_then_last_get_failed(session_id)
        self.stream(session_id, ("user-prompt", "stop"), 2)
        self.assertEqual(self.stored(session_id), (4, 3))
        posted = len(self.collector.received)
        code, out = self.push()
        self.assertEqual(code, 1, out)
        self.assertEqual(self.chain_claims(posted), (2, []))
        self.assertIn(f"  {session_id}  not uploaded: the collector has 4 events up to seq 3, "
                      "and this machine has 2 up to seq 3\n", out)
        entry = self.ledger_entry(session_id)
        self.assertEqual((entry["error"], entry["streamed_count"]), ("count_mismatch", 2))
        events = self.collector.storage / session_id / "events.ndjson"
        lines = events.read_bytes().splitlines(keepends=True)
        streamed = [n for n, line in enumerate(lines) if "seq" not in json.loads(line)]
        events.write_bytes(b"".join(line for n, line in enumerate(lines) if n != streamed[-1]))
        self.assertEqual(self.stored(session_id), (3, 3))
        code, out = self.push()
        self.assertEqual(code, 1, out)
        self.assertIn(f"  {session_id}  not uploaded: the collector now has 3 events, fewer than the 2 streamed "
                      "events it had plus the 2 lines sent in this run; this machine has no copy of the streamed "
                      "lines to send again\n", out)
        entry = self.ledger_entry(session_id)
        self.assertEqual((entry["error"], entry["streamed_count"]), ("streamed_lost", 1))

    def test_a_seq_gap_with_nothing_streamed_is_no_streamed_line(self):
        # 2 events up to seq 3: the gap is a blank line here, not a line the
        # collector lacks a seq for. The difference is below 0, so the counts
        # read first find nothing streamed, in a run that fails and in one
        # that uploads. They find events, though, and a line streamed into the
        # gap would give the same counts, so no body claims a passed chain.
        session_id = "seqgapnostream01"
        self.sent_with_a_seq_gap_then_last_get_failed(session_id)
        posted = len(self.collector.received)
        failed = push._SessionFailed("http_503", "the collector answered HTTP 503")
        with mock.patch.object(push.Uploader, "upload", side_effect=failed):
            self.assertEqual(self.push()[0], 1)
        entry = self.ledger_entry(session_id)
        self.assertEqual((entry["error"], entry["confirmed_count"]), ("http_503", 0))
        self.assertNotIn("streamed_count", entry)
        before = len(self.collector.requests)
        code, out = self.push()
        self.assertEqual(code, 0, out)
        self.assertEqual(self.collector.requests[before], ("GET", f"/sessions/{session_id}"))
        self.assertEqual(self.chain_claims(posted), (2, []))
        self.assertIn(f"  {session_id}  uploaded: 2 events confirmed (2 sent in this run)\n", out)
        self.assertNotIn("streamed_count", self.ledger_entry(session_id))

    def test_lines_streamed_after_an_upload_are_learned_from_the_counts(self):
        # Uploaded first, streamed after: the ledger confirms lines, so push
        # does not read the counts first, and that run claims no passed chain
        # either. The collector has more events than the file, up to its
        # max_seq, so the entry learns streamed_count, and later runs claim none.
        session_id = "uploadedthenstr1"
        self.record_locally(session_id)
        self.login_for(session_id)
        self.assertEqual(self.push()[0], 0)
        self.stream(session_id, ("user-prompt",), 2)
        self.record_locally(session_id, events=("stop",))
        posted = len(self.collector.received)
        code, out = self.push()
        self.assertEqual(code, 1, out)
        self.assertIn(f"  {session_id}  not uploaded: the collector has 4 events up to seq 3, "
                      "and this machine has 3 up to seq 3\n", out)
        self.assertEqual(self.chain_claims(posted), (2, []))
        entry = self.ledger_entry(session_id)
        self.assertEqual((entry["error"], entry["streamed_count"]), ("count_mismatch", 1))
        posted = len(self.collector.received)
        self.assertEqual(self.push()[0], 1)
        bodies = [json.loads(body) for _method, path, body in self.collector.received[posted:] if path == "/sessions"]
        self.assertEqual((len(bodies), [body for body in bodies if "local_chain_ok" in body]), (2, []))
        self.assertEqual(self.ledger_entry(session_id)["streamed_count"], 1)

    def test_a_line_streamed_into_a_seq_gap_gets_no_chain_claim(self):
        # One streamed line hides in the gap at seq 2: 3 events up to seq 3,
        # so the counts read first show none beyond max_seq. They show events,
        # though, so no body claims a passed chain, and the counts at the end
        # learn the hidden line.
        session_id = "seqgaphidden0001"
        self.sent_with_a_seq_gap_then_last_get_failed(session_id)
        self.stream(session_id, ("user-prompt",), 2)
        self.assertEqual(self.stored(session_id), (3, 3))
        before, posted = len(self.collector.requests), len(self.collector.received)
        code, out = self.push()
        self.assertEqual(code, 1, out)
        self.assertEqual(self.collector.requests[before], ("GET", f"/sessions/{session_id}"))
        self.assertEqual(self.chain_claims(posted), (2, []))
        entry = self.ledger_entry(session_id)
        self.assertEqual((entry["error"], entry["streamed_count"]), ("count_mismatch", 1))

    def break_chain(self, session_id: str) -> None:
        """Append a line whose prev_hash does not chain, so verify fails on this copy."""
        path = self.traces / session_id / "events.ndjson"
        last = json.loads(path.read_bytes().splitlines()[-1])
        last.update(event_id="broken-1", prev_hash="0" * 64)
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(last) + "\n")

    def test_a_run_with_confirmed_lines_still_sends_a_broken_chain(self):
        # The first run's counts read first find no such session, so it
        # claims the chain. The next reads nothing first; a chain that fails
        # claims nothing about lines this machine never had, so it goes.
        session_id = "brokenchain00001"
        self.record_locally(session_id)
        self.login_for(session_id)
        posted = len(self.collector.received)
        self.assertEqual(self.push()[0], 0)
        self.assertEqual(self.chain_claims(posted), (2, [True, True]))
        self.break_chain(session_id)
        before, posted = len(self.collector.requests), len(self.collector.received)
        code, out = self.push()
        self.assertEqual(code, 0, out)
        self.assertEqual(self.collector.requests[before], ("POST", "/sessions"))
        self.assertEqual(self.chain_claims(posted), (2, [False, False]))

    def test_counts_read_first_with_no_event_still_claim_the_chain(self):
        # The first run posts the session and its batch fails: the collector
        # holds the session with no event. The next run's counts read first
        # find that, so no line there can be one this machine never had.
        session_id = "postednoevents01"
        self.record_locally(session_id)
        self.login_for(session_id)
        failed = push._SessionFailed("http_503", "the collector answered HTTP 503")
        with mock.patch.object(push.Uploader, "post_events", side_effect=failed):
            self.assertEqual(self.push()[0], 1)
        self.assertEqual(self.stored(session_id), (0, 0))
        before, posted = len(self.collector.requests), len(self.collector.received)
        code, out = self.push()
        self.assertEqual(code, 0, out)
        self.assertEqual(self.collector.requests[before], ("GET", f"/sessions/{session_id}"))
        self.assertEqual(self.chain_claims(posted), (2, [True, True]))

    def test_the_dry_run_shows_the_chain_a_run_sends(self):
        session_id = "dryconfirmed0001"
        self.record_locally(session_id)
        self.login_for(session_id)
        # Nothing confirmed: the dry run shows what a run sends when its
        # counts read first find nothing of the session.
        code, out = self.push("--dry-run", "--show")
        self.assertEqual(code, 0, out)
        self.assertIn('"local_chain_ok": true', out)
        posted = len(self.collector.received)
        self.assertEqual(self.push()[0], 0)
        self.assertEqual(self.chain_claims(posted), (2, [True, True]))
        # Confirmed lines and a new one: the run reads nothing first, and so
        # claims no passed chain; the dry run shows the same body.
        self.record_locally(session_id, events=("stop",))
        code, out = self.push("--dry-run", "--show")
        self.assertEqual(code, 0, out)
        self.assertIn(f"--- {session_id}: POST /sessions\n", out)
        self.assertNotIn("local_chain_ok", out)
        posted = len(self.collector.received)
        self.assertEqual(self.push()[0], 0)
        self.assertEqual(self.chain_claims(posted), (2, []))
        # A chain that does not verify goes as false in both.
        self.break_chain(session_id)
        code, out = self.push("--dry-run", "--show")
        self.assertEqual(code, 0, out)
        self.assertIn('"local_chain_ok": false', out)
        posted = len(self.collector.received)
        self.assertEqual(self.push()[0], 0)
        self.assertEqual(self.chain_claims(posted), (2, [False, False]))

    def test_a_streamed_session_deleted_at_the_collector_is_not_uploaded_at_zero(self):
        session_id = "streamdeleted001"
        self.stream(session_id, ("session-start", "user-prompt"))
        self.login_for(session_id)
        self.assertEqual(self.push()[0], 0)
        # Deleted there, as DELETE /sessions/<id> would. Here the metadata push
        # sends changes, with no event line; push's POST /sessions creates it again.
        shutil.rmtree(self.collector.storage / session_id)
        self.edit_meta(session_id, ended_at=NOW + 60)
        before = len(self.collector.requests)
        code, out = self.push()
        self.assertEqual(code, 1, out)
        # The collector has no such session, so push posts the metadata as for any.
        self.assertEqual(self.collector.requests[before:], [
            ("GET", f"/sessions/{session_id}"), ("POST", "/sessions"), ("GET", f"/sessions/{session_id}")])
        self.assertIn(f"  {session_id}  not uploaded: the collector now has 0 events, fewer than the 2 streamed "
                      "events it had; this machine has no copy of the streamed lines to send again\n", out)
        self.assertNotIn("uploaded: 0 events confirmed", out)
        entry = self.ledger_entry(session_id)
        # No streamed line is left there, so the entry has no streamed_count.
        self.assertEqual(entry["error"], "streamed_lost")
        self.assertNotIn("streamed_count", entry)
        # The next run: the collector has no events for it, and neither has this
        # machine. With no lines there, push posts the metadata before it confirms.
        before = len(self.collector.requests)
        code, out = self.push()
        self.assertEqual(code, 0, out)
        self.assertEqual(self.collector.requests[before:], [
            ("GET", f"/sessions/{session_id}"), ("POST", "/sessions"), ("GET", f"/sessions/{session_id}")])
        self.assertIn(f"  {session_id}  uploaded: 0 events confirmed (0 sent in this run)\n", out)
        self.assertNotIn("error", self.ledger_entry(session_id))

    def test_lost_streamed_lines_are_counted_with_the_lines_push_sent(self):
        session_id = "streamlostlocal1"
        self.stream(session_id, ("session-start", "user-prompt"))
        self.login_for(session_id)
        self.assertEqual(self.push()[0], 0)
        # The collector loses one of its two lines, and a line is recorded here.
        self.lose_collector_lines(session_id, keep=1)
        self.record_locally(session_id, events=("user-prompt",))
        code, out = self.push()
        self.assertEqual(code, 1, out)
        # It has 2: the line push sent and 1 streamed line, not the 2 streamed lines and it.
        self.assertEqual(self.stored(session_id), (2, 1))
        self.assertIn(f"  {session_id}  not uploaded: the collector now has 2 events, fewer than the 2 streamed "
                      "events it had plus the 1 line sent in this run; this machine has no copy of the streamed "
                      "lines to send again\n", out)
        # After that, its streamed line next to a local one is a mismatch, as for any such session.
        code, out = self.push()
        self.assertEqual(code, 1, out)
        self.assertIn(f"  {session_id}  not uploaded: the collector has 2 events up to seq 1, "
                      "and this machine has 1 up to seq 1\n", out)

    def test_lost_lines_of_a_session_never_streamed_stay_a_count_mismatch(self):
        # Fewer events than this run sent, with no streamed_count: the collector
        # lost lines push sent, and push sends them again.
        session_id = "neverstreamed001"
        self.record_locally(session_id)
        self.login_for(session_id)
        with mock.patch.object(push.Uploader, "counts",
                               lambda uploader, sid, missing_ok=False: None if missing_ok else (1, 2)):
            code, out = self.push()
        self.assertEqual(code, 1, out)
        self.assertIn(f"  {session_id}  not uploaded: the collector has 1 event up to seq 2, and this machine "
                      "has 2 up to seq 2; the next run sends the whole session again\n", out)
        self.assertEqual(self.ledger_entry(session_id)["error"], "count_mismatch")

    def test_lost_streamed_lines_are_found_in_an_entry_an_earlier_push_left_sending(self):
        # #972's push does not know streamed_count. When a streamed session
        # changes, it fails it as a count_mismatch, updating only status, error
        # and updated_at: the entry is sending, and keeps streamed_count.
        lost, kept = "streamlostold001", "streamkeptold001"
        for session_id in (lost, kept):
            self.stream(session_id, ("session-start", "user-prompt", "stop"))
        self.login_for(lost, kept)
        self.assertEqual(self.push()[0], 0)
        for session_id in (lost, kept):
            self.stream(session_id, ("session-end",), 3)
        path = self.traces / push.LEDGER_FILE
        ledger = json.loads(path.read_text(encoding="utf-8"))
        for entry in ledger["endpoints"][self.collector.url]["sessions"].values():
            entry.update(status="sending", error="count_mismatch", updated_at=int(NOW))
        path.write_text(json.dumps(ledger), encoding="utf-8")
        self.assertEqual(self.ledger_entry(lost)["streamed_count"], 3)
        self.lose_collector_lines(lost, keep=1)
        code, out = self.push()
        self.assertEqual(code, 1, out)
        self.assertIn(f"  {lost}  not uploaded: the collector now has 1 event, fewer than the 3 streamed events "
                      "it had; this machine has no copy of the streamed lines to send again\n", out)
        self.assertEqual(self.ledger_entry(lost)["error"], "streamed_lost")
        # With all its lines still there, the same entry is a streamed session.
        self.assertIn(f"  {kept}  streamed, not confirmable: the collector has 4 events without seq", out)
        self.assertEqual(self.ledger_entry(kept)["streamed_count"], 4)
        self.assertIn("Done: 0 uploaded, 0 up to date, 1 not uploaded, 1 streamed.\n", out)

    def test_a_streamed_entry_keeps_nothing_of_an_earlier_failed_run(self):
        session_id = "streamafterfail1"
        self.stream(session_id, ("session-start", "user-prompt"))
        self.login_for(session_id)
        failed = push._SessionFailed("http_503", "the collector answered HTTP 503")
        with mock.patch.object(push.Uploader, "streamed_counts", side_effect=failed):
            code, out = self.push()
        self.assertEqual(code, 1, out)
        self.assertEqual(self.ledger_entry(session_id)["error"], "http_503")
        code, out = self.push()
        self.assertEqual(code, 0, out)
        self.assertEqual(sorted(self.ledger_entry(session_id)), [
            "confirmed_bytes", "confirmed_count", "confirmed_seq", "meta_sha256", "sanitizer_version",
            "status", "streamed_count", "tier", "updated_at"])

    def test_a_session_without_events_anywhere_is_uploaded_not_streamed(self):
        # No local lines and none at the collector: the counts match, at 0.
        session_id = "emptyeverywhere1"
        TraceStore(self.traces, redact=True).create_session(SessionMeta(
            session_id=session_id, started_at=NOW, agent_name="claude-code",
            attribution={"working_dir": str(self.cwd)}, tenant_id=""))
        self.login_for(session_id)
        code, out = self.push()
        self.assertEqual(code, 0, out)
        self.assertIn(f"  {session_id}  uploaded: 0 events confirmed", out)
        self.assertIn("Done: 1 uploaded, 0 up to date, 0 not uploaded.\n", out)
        self.assertNotIn("streamed_count", self.ledger_entry(session_id))

    def test_only_a_count_above_zero_marks_an_uploaded_entry_streamed(self):
        for value, counts in ((3, (0, 1)), (0, (1, 0)), (True, (1, 0)), ("3", (1, 0)), (-1, (1, 0)), (None, (1, 0))):
            with self.subTest(streamed_count=value):
                selection = push._Selection()
                entry = {"status": "uploaded"} if value is None else {"status": "uploaded", "streamed_count": value}
                push._count_unchanged(selection, entry)
                self.assertEqual((selection.up_to_date, selection.streamed), counts)

    def test_push_claims_no_chain_result_for_a_session_without_event_lines(self):
        store = TraceStore(self.traces, redact=True)
        for session_id in ("chainempty000001", "chainblank000001", "chainlines000001"):
            store.create_session(SessionMeta(session_id=session_id, started_at=NOW, tenant_id=""))
        self.assertNotIn("local_chain_ok", self.plan_body("chainempty000001"))
        # Blank lines are not event lines.
        (self.traces / "chainblank000001" / "events.ndjson").write_text("\n \n", encoding="utf-8")
        self.assertNotIn("local_chain_ok", self.plan_body("chainblank000001"))
        store.append_event("chainlines000001", TraceEvent(
            event_type=EventType.USER_PROMPT, timestamp=NOW, session_id="chainlines000001", tenant_id="",
            data={"prompt": "hi"}))
        self.assertIs(self.plan_body("chainlines000001")["local_chain_ok"], True)

    def test_push_of_a_session_with_local_lines_and_streamed_ones_still_fails(self):
        session_id = "localthenstream1"
        self.record_locally(session_id)
        # The same session, streamed to the collector after that.
        self.hook(["--metadata-only", "stop"], payload("claude", "stop", session_id, self.cwd, 9))
        self.assertEqual(self.stored(session_id), (1, 0))
        self.login_for(session_id)
        code, out = self.push()
        self.assertEqual(code, 1, out)
        self.assertIn(f"  {session_id}  not uploaded: the collector has 3 events up to seq 2, "
                      "and this machine has 2 up to seq 2\n", out)
        self.assertIn("Done: 0 uploaded, 0 up to date, 1 not uploaded.\n", out)
        self.assertNotIn("streamed", out)
        self.assertEqual(self.ledger_entry(session_id)["error"], "count_mismatch")

    def test_push_of_a_session_with_local_lines_fails_whatever_seq_the_collector_reports(self):
        # A collector that reports no seq for the lines push sent: with local
        # lines, counts that do not match are a failure, never "streamed".
        session_id = "localnoseq000001"
        self.record_locally(session_id)
        self.login_for(session_id)
        with mock.patch.object(push.Uploader, "counts",
                               lambda uploader, sid, missing_ok=False: None if missing_ok else (3, 0)):
            code, out = self.push()
        self.assertEqual(code, 1, out)
        self.assertIn(f"  {session_id}  not uploaded: the collector has 3 events up to seq 0, "
                      "and this machine has 2 up to seq 2", out)
        self.assertNotIn("streamed", out)

    def test_push_of_a_session_whose_collector_lines_have_seq_still_fails(self):
        # No local lines, but the collector's have seq: they came from push,
        # not from a hook that streamed, so the counts not matching is a failure.
        session_id = "pushedthencut001"
        self.record_locally(session_id)
        self.login_for(session_id)
        code, out = self.push()
        self.assertEqual((code, self.stored(session_id)), (0, (2, 2)), out)
        (self.traces / session_id / "events.ndjson").write_bytes(b"")
        before = len(self.collector.requests)
        code, out = self.push()
        self.assertEqual(code, 1, out)
        self.assertEqual(self.collector.requests[before:], [
            ("GET", f"/sessions/{session_id}"), ("POST", "/sessions"), ("GET", f"/sessions/{session_id}")])
        self.assertIn(f"  {session_id}  not uploaded: the collector has 2 events up to seq 2, "
                      "and this machine has 0 up to seq 0\n", out)
        self.assertNotIn("streamed", out)

    def test_push_of_a_session_whose_collector_has_lines_with_seq_and_without_still_fails(self):
        # No local lines, and the collector has push's lines and a streamed
        # one: not a session only the hooks sent, so push posts its metadata
        # and fails it, as when every line there has a seq.
        session_id = "pushedcutstream1"
        self.record_locally(session_id)
        self.login_for(session_id)
        self.assertEqual(self.push()[0], 0)
        self.stream(session_id, ("user-prompt",), 2)
        (self.traces / session_id / "events.ndjson").write_bytes(b"")
        self.assertEqual(self.stored(session_id), (3, 2))
        before, posted = len(self.collector.requests), len(self.collector.received)
        code, out = self.push()
        self.assertEqual(code, 1, out)
        self.assertEqual(self.collector.requests[before:], [
            ("GET", f"/sessions/{session_id}"), ("POST", "/sessions"), ("GET", f"/sessions/{session_id}")])
        self.assertIn(f"  {session_id}  not uploaded: the collector has 3 events up to seq 2, "
                      "and this machine has 0 up to seq 0\n", out)
        self.assertNotIn("streamed", out)
        # With no lines here the body claims no chain result, and the ledger
        # keeps no count of streamed lines that don't explain the counts.
        bodies = [json.loads(body) for _method, path, body in self.collector.received[posted:] if path == "/sessions"]
        self.assertEqual((len(bodies), [body for body in bodies if "local_chain_ok" in body]), (1, []))
        self.assertNotIn("streamed_count", self.ledger_entry(session_id))

    def test_a_streamed_session_is_not_a_403_to_every_session(self):
        # One session gets a 403 and the other was streamed: the collector
        # answered for the streamed one, so the run does not say every
        # session got a 403. Alone in the store, the 403 session does.
        refused = "refused403000001"
        store = TraceStore(self.traces, redact=True)
        store.create_session(SessionMeta(session_id=refused, started_at=NOW, agent_name="claude-code",
                                         attribution={"working_dir": str(self.root / "other")}, tenant_id=""))
        store.append_events(refused, [TraceEvent(event_type=EventType.USER_PROMPT, timestamp=NOW,
                                                 session_id=refused, tenant_id="", data={"prompt": "hi"})])
        real = push.Uploader.upload

        def upload(uploader, plan, start_seq):
            if plan.session_id == refused:
                uploader.refused_for_key += 1
                raise push._SessionFailed("forbidden", "the collector refused this session for this key: HTTP 403")
            return real(uploader, plan, start_seq)

        streamed = "streamplus403001"
        with mock.patch.object(push.Uploader, "upload", upload):
            self.login_for(refused)
            code, out = self.push()
            self.assertEqual(code, 1, out)
            self.assertIn(push._REFUSED_EVERY_SESSION, out)
            for step, event in enumerate(("session-start", "user-prompt")):
                self.hook(["--metadata-only", event], payload("claude", event, streamed, self.cwd, step))
            self.login_for(refused, streamed)
            code, out = self.push()
        self.assertEqual(code, 1, out)
        self.assertIn(f"  {streamed}  streamed, not confirmable", out)
        self.assertIn(f"  {refused}  not uploaded: the collector refused this session for this key", out)
        self.assertIn("Done: 0 uploaded, 0 up to date, 1 not uploaded, 1 streamed.\n", out)
        self.assertNotIn(push._REFUSED_EVERY_SESSION, out)


    def test_a_collector_that_answers_403_to_everything_gets_one_get_a_session(self):
        # The counts read first get the 403: each session fails there, nothing
        # is posted, and the run says every session got a 403.
        streamed, local = "refusedstream001", "refusedlocal0001"
        self.stream(streamed, ("session-start", "user-prompt"))
        self.record_locally(local)
        self.login_for(streamed, local)
        self.collector.refuse_with = 403
        before = len(self.collector.requests)
        code, out = self.push()
        self.assertEqual(code, 1, out)
        self.assertEqual(sorted(self.collector.requests[before:]),
                         [("GET", f"/sessions/{local}"), ("GET", f"/sessions/{streamed}")])
        self.assertIn(push._REFUSED_EVERY_SESSION, out)
        for session_id in (streamed, local):
            self.assertIn(f"  {session_id}  not uploaded: the collector refused this session for this key", out)
            self.assertEqual(self.ledger_entry(session_id)["error"], "forbidden")

    def test_only_a_404_to_the_counts_read_first_means_no_such_session(self):
        # Any other answer fails the session there, and push posts nothing.
        streamed, local = "readfailedstrm01", "readfailedlocl01"
        self.stream(streamed, ("session-start", "user-prompt"))
        self.record_locally(local)
        self.login_for(streamed, local)
        self.collector.refuse_with = 400
        before = len(self.collector.requests)
        code, out = self.push()
        self.assertEqual(code, 1, out)
        self.assertEqual(sorted(self.collector.requests[before:]),
                         [("GET", f"/sessions/{local}"), ("GET", f"/sessions/{streamed}")])
        for session_id in (streamed, local):
            self.assertIn(f"  {session_id}  not uploaded: could not read the collector's counts: HTTP 400", out)
        self.assertNotIn(push._REFUSED_EVERY_SESSION, out)


# ---------------------------------------------------------------------------
# A hook that streams stays light
# ---------------------------------------------------------------------------

_MODULE_DUMP = (
    "import atexit, os, sys\n"
    "atexit.register(lambda: open(os.environ['MODULES_OUT'], 'w').write('\\n'.join(sorted(sys.modules))))\n"
    "from agent_trace.entry import main\n"
    "sys.exit(main())\n"
)
# What push imported for its upload path, which a hook that streams does not run.
_UPLOAD_ONLY_MODULES = (
    "agent_trace.login", "agent_trace.audit", "agent_trace.skills",
    "getpass", "statistics", "decimal", "fractions",
)


class TestStreamingHookImports(unittest.TestCase):
    def test_a_streaming_hook_imports_push_without_its_upload_modules(self):
        collector = Collector(self)
        root = Path(tempfile.mkdtemp(prefix="stream-imports-")).resolve()
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        project = root / "project"
        project.mkdir()
        src = Path(__file__).resolve().parents[1] / "src"
        env = {name: value for name, value in os.environ.items() if name not in ENV_CLEARED}
        env.update({
            "HOME": str(root),
            "PYTHONPATH": os.pathsep.join(filter(None, (str(src), env.get("PYTHONPATH")))),
            "AGENT_TRACE_DIR": str(root / "traces"),
            "AGENT_STRACE_TELEMETRY_CONFIG": str(root / "telemetry.json"),
            "AGENT_STRACE_ENDPOINT": collector.url,
            "AGENT_STRACE_AUTH_KEY": KEY,
            "MODULES_OUT": str(root / "modules.txt"),
        })
        tool = {"session_id": "streamimports001", "tool_name": "Bash", "tool_input": {"command": "ls"},
                "tool_use_id": "t1"}
        for event, data in (
            ("session-start", {"session_id": "streamimports001", "source": "startup"}),
            ("pre-tool", tool),
            ("post-tool", {**tool, "tool_response": "ok"}),
            ("session-end", {"session_id": "streamimports001", "reason": "exit"}),
        ):
            with self.subTest(event=event):
                proc = subprocess.run(
                    [sys.executable, "-c", _MODULE_DUMP, "hook", "--metadata-only", event],
                    input=json.dumps({**data, "cwd": str(project)}), capture_output=True, text=True,
                    cwd=project, env=env, timeout=60,
                )
                self.assertEqual((proc.returncode, proc.stderr), (0, ""))
                modules = set((root / "modules.txt").read_text().split())
                self.assertIn("agent_trace.push", modules)
                self.assertNotIn("agent_trace.cli", modules)
                for name in _UPLOAD_ONLY_MODULES:
                    self.assertNotIn(name, modules)
        # Each event went to the collector.
        self.assertEqual(json.loads(collector.get("/sessions/streamimports001"))["event_count"], 4)


if __name__ == "__main__":
    unittest.main()
