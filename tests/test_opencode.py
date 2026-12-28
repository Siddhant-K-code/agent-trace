"""OpenCode support: the opencode hook provider, the plugin and its setup."""

import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

try:  # keeps product telemetry off in this process and its children
    import _no_telemetry  # noqa: F401
except ImportError:  # pragma: no cover - run as a package module
    from tests import _no_telemetry  # noqa: F401

from agent_trace import __version__, opencode_setup
from agent_trace.cli import main as cli_main
from agent_trace.evidence_health import assess_evidence_health
from agent_trace.health import assess_session, load_capture_matrix
from agent_trace.hooks import _PROVIDER_ENV, hook_main
from agent_trace.models import EventType
from agent_trace.opencode_shell import shell_evidence
from agent_trace.reviewability import Threshold, _Session, assess_validation
from agent_trace.store import TraceStore

ROOT = Path(__file__).resolve().parents[1]
PARENT = "ses_dc3de8b97ffeWoDV3JwEIu2igw"
CHILD = "ses_dc3de8a10002Qm9xYk3TjGv8Lp"
CHILD2 = "ses_dc3de8b00004Zr7wQe2PlMn5Xc"


def local(session_id):
    return session_id[:16]


class _HookTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.root = self.tmp / ".agent-traces"
        env = patch.dict(os.environ, {"AGENT_TRACE_DIR": str(self.root)}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        for name in (
            *_PROVIDER_ENV.values(),
            "AGENT_TRACE_REDACT",
            "AGENT_TRACE_NO_REDACT",
            "AGENT_STRACE_TENANT_ID",
            "AGENT_STRACE_WORKSPACE",
            "AGENT_STRACE_ENDPOINT",
            "AGENT_STRACE_PARENT_SESSION",
        ):
            os.environ.pop(name, None)

    def dispatch(self, event, session_id, **payload):
        body = {"session_id": session_id, "cwd": str(self.tmp), **payload}
        err = io.StringIO()
        with patch.object(sys, "stdin", io.StringIO(json.dumps(body))), redirect_stderr(err):
            hook_main(["--provider", "opencode", event])
        self.assertEqual(err.getvalue(), "", event)

    def store(self):
        return TraceStore(self.root)

    def events(self, session_id, event_type=None):
        events = self.store().load_events(local(session_id))
        return [e for e in events if event_type is None or e.event_type == event_type]

    def health(self, session_id):
        store = self.store()
        sid = local(session_id)
        return assess_session(store, sid, store.load_meta(sid), store.load_events(sid), load_capture_matrix())


class TestOpenCodeHooks(_HookTest):
    def test_shell_metadata_only_and_unmatched_notices(self):
        self.dispatch("session-start", PARENT)

        def send(event, **fields):
            data = {"session_id": PARENT, "cwd": str(self.tmp), **fields}
            with patch.object(sys, "stdin", io.StringIO(json.dumps(data))):
                hook_main(["--provider", "opencode", "--metadata-only", event])

        send("pre-tool", tool_name="shell", tool_use_id="a", tool_input={"command": "private-command"},
             shell_launch_ms=1000)
        send("post-tool", tool_name="shell", tool_use_id="a", background_shell=True, shell_id="private-id",
             tool_response="private-output")
        for sid in ("other", "", "private-id"):
            send("shell-completion", shell_id=sid, state="cancelled", completed_ms=2000, output="private-notice")
        events = self.events(PARENT)
        self.assertEqual(len(events), 4)
        self.assertNotIn("private-", "".join(event.to_json() for event in events))
        job = shell_evidence(events)[1]
        self.assertEqual(job.outcome[0], "unknown")
        self.assertEqual(job.facts["status"], "cancelled")
        self.assertEqual(events[-1].parent_id, events[1].event_id)
        session = _Session(local(PARENT), "branch", self.store().load_meta(local(PARENT)), events, "opencode", None)
        facts = assess_validation([session]).facts
        self.assertEqual(facts["runs"], [])
        self.assertEqual(facts["background_shells"][0]["status"], "cancelled")

    def test_unclassified_job_does_not_turn_into_a_validation_pass(self):
        self.dispatch("session-start", PARENT)
        self.dispatch("pre-tool", PARENT, tool_name="shell", tool_use_id="a", shell_launch_ms=1000,
                      tool_input={"command": "make project-specific"})
        self.dispatch("post-tool", PARENT, tool_name="shell", tool_use_id="a", background_shell=True,
                      shell_id="s1", tool_response="launch acknowledged")
        sid = local(PARENT)
        session = _Session(sid, "branch", self.store().load_meta(sid), self.events(PARENT), "opencode", None)
        prior = assess_validation([session])
        self.dispatch("shell-completion", PARENT, shell_id="s1", state="completed", completed_ms=3000, exit_code=0)
        session.events = self.events(PARENT)
        finding = assess_validation([session])
        self.assertEqual((finding.status, finding.confidence), ("missing", "medium"))
        self.assertEqual(Threshold().fails(finding), Threshold().fails(prior))
        self.assertTrue(Threshold().fails(finding))
        self.assertEqual(finding.facts["runs"], [])
        self.assertEqual(finding.facts["background_shells"][0]["exit_code"], 0)
        self.assertNotIn("project-specific", json.dumps(finding.facts))

    def test_shell_without_a_reference_or_receipt_is_not_a_pass(self):
        self.dispatch("session-start", PARENT)
        for call, ref in (("one", None), ("two", "job2")):
            common = dict(tool_name="shell", tool_use_id=call)
            self.dispatch("pre-tool", PARENT, tool_input={"command": "pytest"}, **common)
            self.dispatch("post-tool", PARENT, background_shell=True, shell_id=ref,
                          tool_response="Exit code 0", **common)
        self.dispatch("session-end", PARENT, last_assistant_message="Tests passed")
        events = self.events(PARENT)
        session = _Session(local(PARENT), "branch", self.store().load_meta(local(PARENT)), events, "opencode", None)
        runs = assess_validation([session]).facts["runs"]
        self.assertEqual([r["outcome"] for r in runs], ["unknown", "unknown"])
        self.assertIn("no usable job reference", runs[0]["background_shell"]["reason"])
        self.assertIn("completion not recorded", runs[1]["background_shell"]["reason"])

    def test_runs_end_and_resume_one_session(self):
        self.dispatch("session-start", PARENT, source="startup")
        self.dispatch("user-prompt", PARENT, prompt="list files")
        self.dispatch("pre-tool", PARENT, tool_name="bash", tool_input={"command": "ls"}, tool_use_id="call_1")
        self.dispatch("post-tool-failure", PARENT, tool_name="bash", tool_input={"command": "ls"},
                      tool_use_id="call_1", error="permission denied")
        # The plugin ends a run with one call that carries the reply; the reply is written first.
        self.dispatch("session-end", PARENT, reason="completed", stop_reason="completed",
                      last_assistant_message="Could not list.")

        meta = self.store().load_meta(local(PARENT))
        self.assertEqual(meta.agent_name, "opencode")
        self.assertIsNotNone(meta.ended_at)
        kinds = [e.event_type for e in self.events(PARENT)]
        self.assertEqual(kinds[-2:], [EventType.ASSISTANT_RESPONSE, EventType.SESSION_END])
        self.assertEqual(self.events(PARENT, EventType.ASSISTANT_RESPONSE)[0].data["text"], "Could not list.")
        [error] = self.events(PARENT, EventType.ERROR)
        self.assertIn("permission denied", json.dumps(error.data))
        report = self.health(PARENT)
        self.assertEqual(report.provider.provider, "opencode")
        self.assertIs(report.session_finalized, True)
        self.assertEqual(report.entry["id"], "opencode")

        # The next run resumes the same trace; while it runs the session is active.
        self.dispatch("session-start", PARENT, source="resume")
        self.dispatch("user-prompt", PARENT, prompt="again")
        self.assertIsNone(self.store().load_meta(local(PARENT)).ended_at)
        self.assertIs(self.health(PARENT).session_finalized, False)
        self.dispatch("session-end", PARENT, reason="interrupted", stop_reason="user", last_assistant_message="")

        self.assertIs(self.health(PARENT).session_finalized, True)
        self.assertEqual(len(self.events(PARENT, EventType.ASSISTANT_RESPONSE)), 1)
        self.assertEqual(len(self.events(PARENT, EventType.SESSION_START)), 2)
        self.assertEqual(len(self.events(PARENT, EventType.SESSION_END)), 2)
        self.assertEqual(len(self.events(PARENT, EventType.USER_PROMPT)), 2)

    def test_subagent_child_is_linked_to_parent(self):
        self.dispatch("session-start", PARENT, source="startup")
        self.dispatch("pre-tool", PARENT, tool_name="subagent", tool_use_id="call_1",
                      tool_input={"agent": "explore", "prompt": "look around"})
        self.dispatch("session-start", CHILD, source="startup")
        self.dispatch("subagent-start", PARENT, agent_id=CHILD, agent_type="explore")
        self.dispatch("user-prompt", CHILD, prompt="look around")
        self.dispatch("session-end", CHILD, reason="completed", stop_reason="completed")
        self.dispatch("subagent-stop", PARENT, agent_id=CHILD, agent_type="explore", stop_reason="completed")

        [call] = self.events(PARENT, EventType.TOOL_CALL)
        [start] = self.events(PARENT, EventType.SUBAGENT_START)
        self.assertEqual(start.data["child_link"], "linked")
        child = self.store().load_meta(local(CHILD))
        self.assertEqual(child.parent_session_id, local(PARENT))
        self.assertEqual(child.parent_event_id, call.event_id)
        self.assertEqual(child.agent_name, "opencode")
        self.assertEqual(len(self.events(PARENT, EventType.SUBAGENT_STOP)), 1)

    # A step as OpenCode 2.5.1 reports it: input without the cache, output without reasoning.
    STEP_TOKENS = {"input": 2, "output": 205, "reasoning": 111, "cache": {"read": 474056, "write": 1816}}

    def test_model_step_records_model_tokens_and_cost(self):
        self.dispatch("session-start", PARENT, source="startup")
        self.dispatch("user-prompt", PARENT, prompt="hi")
        self.dispatch("post-model-request", PARENT, message_id="msg_1",
                      model={"id": "claude-sonnet-4-5", "providerID": "anthropic", "variant": "high"},
                      finish="tool-calls", tokens=self.STEP_TOKENS, cost=0.42)
        self.dispatch("session-end", PARENT, reason="completed", stop_reason="completed",
                      last_assistant_message="done")

        [step] = self.events(PARENT, EventType.LLM_RESPONSE)
        self.assertEqual(step.data["model"], "claude-sonnet-4-5")
        self.assertEqual(step.data["model_provider"], "anthropic")
        self.assertEqual(step.data["message_id"], "msg_1")
        self.assertEqual(step.data["finish"], "tool-calls")
        self.assertEqual(step.data["cost_usd"], 0.42)
        self.assertEqual(step.data["token_usage"], {
            "input_tokens": 2 + 474056 + 1816,
            "cached_input_tokens": 474056,
            "cache_write_input_tokens": 1816,
            "output_tokens": 205 + 111,
            "reasoning_output_tokens": 111,
            "total_tokens": 2 + 474056 + 1816 + 205 + 111,
        })
        self.assertNotIn("status", step.data)
        self.assertNotIn("tokens", step.data)
        meta = self.store().load_meta(local(PARENT))
        self.assertEqual(meta.total_tokens, 2 + 474056 + 1816 + 205 + 111)
        self.assertEqual(meta.errors, 0)

        # The cost report reads the recorded usage, with its cache split, instead of event sizes.
        from agent_trace.cost import cost_inputs_captured, session_event_usage, usage_detail
        events = self.events(PARENT)
        self.assertTrue(cost_inputs_captured(events))
        usage, has_input, has_output = usage_detail(step.data)
        self.assertTrue(has_input and has_output)
        self.assertEqual((usage.input_tokens, usage.output_tokens), (475874, 316))
        self.assertEqual((usage.cache_read_tokens, usage.cache_write_tokens), (474056, 1816))
        self.assertEqual(sum(u.input_tokens for u in session_event_usage(events)), 475874)

    def test_failed_and_interrupted_steps(self):
        self.dispatch("session-start", PARENT, source="startup")
        # OpenCode reports a step the user interrupted as an aborted error: cancelled, not an error.
        self.dispatch("post-model-request", PARENT, message_id="msg_1", model={"id": "gpt-5"},
                      error={"type": "aborted", "message": "Step interrupted"})
        self.dispatch("post-model-request", PARENT, message_id="msg_2", model={"id": "gpt-5"},
                      error={"type": "provider.rate_limit", "message": "slow down", "status": 429,
                             "response": {"body": "zebra-quartz-77 raw provider body"},
                             "retryAfterMs": 1000},
                      tokens={"input": 10, "output": 0, "reasoning": 0, "cache": {"read": 0, "write": 0}})
        self.dispatch("post-model-request", PARENT, message_id="msg_3", model={"id": "gpt-5"},
                      finish="error", tokens=self.STEP_TOKENS, cost=0)

        cancelled, failed, finished_in_error = self.events(PARENT, EventType.LLM_RESPONSE)
        self.assertEqual(cancelled.data["status"], "cancelled")
        self.assertNotIn("error", cancelled.data)
        self.assertEqual(failed.data["status"], "failed")
        self.assertEqual(failed.data["error"],
                         {"type": "provider.rate_limit", "message": "slow down", "status": 429})
        self.assertNotIn("zebra-quartz-77", json.dumps([e.data for e in self.events(PARENT)]))
        self.assertEqual(failed.data["token_usage"]["input_tokens"], 10)
        self.assertEqual(finished_in_error.data["status"], "failed")
        self.assertEqual(finished_in_error.data["cost_usd"], 0)
        self.assertEqual(self.store().load_meta(local(PARENT)).errors, 2)

    def test_step_values_that_are_not_counts_are_left_out(self):
        from agent_trace.hooks import _opencode_token_usage

        self.assertIsNone(_opencode_token_usage(None))
        self.assertIsNone(_opencode_token_usage({"reasoning": 5}))
        self.assertIsNone(_opencode_token_usage({"input": -1, "output": True}))
        usage = _opencode_token_usage({"input": 3.0, "output": 4, "reasoning": "x", "cache": "y"})
        self.assertEqual(usage, {
            "input_tokens": 3, "cached_input_tokens": 0, "cache_write_input_tokens": 0,
            "output_tokens": 4, "reasoning_output_tokens": 0, "total_tokens": 7,
        })
        self.assertIsNone(_opencode_token_usage({"input": 2.5, "output": float("nan")}))
        self.dispatch("session-start", PARENT, source="startup")
        self.dispatch("post-model-request", PARENT, message_id="msg_1", model="not-a-ref",
                      tokens="lots", cost=float("inf"))
        [step] = self.events(PARENT, EventType.LLM_RESPONSE)
        self.assertEqual(step.data["model"], "not-a-ref")
        for key in ("token_usage", "cost_usd", "input_tokens", "model_provider"):
            self.assertNotIn(key, step.data)

    def test_unreadable_payload_does_not_end_the_active_session(self):
        self.dispatch("session-start", PARENT, source="startup")
        # A truncated payload has no session_id; it must not fall back to the active session.
        with patch.object(sys, "stdin", io.StringIO('{"session_id": "ses_')), redirect_stderr(io.StringIO()):
            hook_main(["--provider", "opencode", "session-end"])

        self.assertIsNone(self.store().load_meta(local(PARENT)).ended_at)
        self.assertEqual(self.events(PARENT, EventType.SESSION_END), [])


class TestOpenCodeSetup(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.config = Path(self._tmp.name) / "opencode"
        env = patch.dict(os.environ, {"OPENCODE_CONFIG_DIR": str(self.config)}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        self.plugin = self.config / "plugins" / "agent-trace.js"
        self.backup = self.config / "plugins" / "agent-trace.js.agent-strace.bak"

    def setup(self, *flags):
        out, err = io.StringIO(), io.StringIO()
        argv = ["agent-strace", "setup", "--cli", "opencode", *flags]
        with redirect_stdout(out), redirect_stderr(err), patch.object(sys, "argv", argv), \
                patch("shutil.which", return_value=None):
            try:
                code = cli_main()
            except SystemExit as exc:
                code = exc.code
        return code or 0, out.getvalue(), err.getvalue()

    def test_template_has_each_placeholder_once(self):
        text = (ROOT / "src" / "agent_trace" / "opencode_plugin.js").read_text(encoding="utf-8")
        tokens = (
            "__AGENT_STRACE_VERSION__",
            '/* agent-strace:bin */ ""',
            "/* agent-strace:env */ {}",
            "/* agent-strace:hook-args */ []",
        )
        for token in tokens:
            self.assertEqual(text.count(token), 1, token)
        self.assertIn(opencode_setup.GENERATED_MARKER, text)

    def test_config_dir_follows_opencode(self):
        with patch.dict(os.environ, {"OPENCODE_CONFIG_DIR": "", "XDG_CONFIG_HOME": "/xdg"}):
            self.assertEqual(opencode_setup.opencode_config_dir(), Path("/xdg/opencode"))
        with patch.dict(os.environ, {"OPENCODE_CONFIG_DIR": "", "XDG_CONFIG_HOME": ""}):
            self.assertEqual(opencode_setup.opencode_config_dir(), Path("~/.config/opencode").expanduser())

    def test_writes_plugin_and_prints_mcp_config(self):
        code, out, err = self.setup("--redact")
        self.assertEqual(code, 0, err)
        text = self.plugin.read_text(encoding="utf-8")
        self.assertIn(f"agent-strace {__version__}", text)
        self.assertIn('const SETUP_ENV = /* agent-strace:env */ {"AGENT_TRACE_REDACT": "1"}', text)
        self.assertIn('const SETUP_BIN = /* agent-strace:bin */ ""', text)
        self.assertIn("const SETUP_HOOK_ARGS = /* agent-strace:hook-args */ []", text)
        self.assertEqual(
            json.loads(out),
            {"mcp": {"servers": {"agent-trace": {"type": "local", "command": ["agent-strace", "mcp"]}}}},
        )
        self.assertFalse(self.backup.exists())

        code, _, err = self.setup("--no-redact")
        self.assertEqual(code, 0, err)
        self.assertIn('{"AGENT_TRACE_NO_REDACT": "1"}', self.plugin.read_text(encoding="utf-8"))
        self.assertFalse(self.backup.exists(), "a plugin setup wrote is replaced without a backup")
        self.assertEqual(self.setup("--no-redact")[0], 0)
        self.assertIn("up to date", self.setup("--no-redact")[2])

    def test_backs_up_a_plugin_it_did_not_write_once(self):
        self.plugin.parent.mkdir(parents=True)
        self.plugin.write_text("// hand-written\n", encoding="utf-8")
        code, _, err = self.setup()
        self.assertEqual(code, 0, err)
        self.assertEqual(self.backup.read_text(encoding="utf-8"), "// hand-written\n")
        self.assertIn("Backed up", err)

        self.plugin.write_text("// edited again\n", encoding="utf-8")
        code, _, err = self.setup()
        self.assertEqual(code, 0, err)
        self.assertEqual(self.backup.read_text(encoding="utf-8"), "// hand-written\n")
        self.assertIn("not overwritten", err)


_HARNESS = textwrap.dedent(
    r"""
    import { existsSync, readFileSync } from "node:fs"
    const [pluginPath, repo, outside, other, log] = process.argv.slice(2)
    const plugin = (await import(pluginPath)).default
    const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms))
    const completed = () => (existsSync(log) ? readFileSync(log, "utf8").split("\n").filter(Boolean).length : 0)
    async function settle(count) {
      for (let i = 0; i < 1200 && completed() < count; i++) await sleep(25)
      if (completed() !== count) throw new Error(`expected ${count} hooks, saw ${completed()}`)
      await sleep(100)
      if (completed() !== count) throw new Error(`expected ${count} hooks, saw ${completed()}`)
    }

    const PARENT = "ses_dc3de8b97ffeWoDV3JwEIu2igw"
    const CHILD = "ses_dc3de8a10002Qm9xYk3TjGv8Lp"
    const OUTSIDE = "ses_dc3de8000003AbCdEfGhIjKlMn"
    const CHILD2 = "ses_dc3de8b00004Zr7wQe2PlMn5Xc"
    const ELSEWHERE = "ses_dc3de8000005ElsEwhErEOtHeRr"
    const location = { directory: repo }
    const infos = {
      [PARENT]: { id: PARENT, location },
      [CHILD]: { id: CHILD, location, parentID: PARENT, agent: "explore" },
      [OUTSIDE]: { id: OUTSIDE, location: { directory: outside } },
      [CHILD2]: { id: CHILD2, location, parentID: PARENT, agent: "general" },
      // A git repository open in another location of the same OpenCode server.
      [ELSEWHERE]: { id: ELSEWHERE, location: { directory: other } },
    }
    const reply = (text) => [
      { type: "user", text: "q" },
      { type: "assistant", content: [{ type: "text", text }] },
      { type: "assistant", content: [{ type: "tool", name: "read" }] },
    ]
    const contexts = { [PARENT]: reply("parent reply"), [CHILD]: reply("child reply") }
    const hooks = {}
    const events = []
    let wake = () => {}
    const storage = new Map()
    const ctx = {
      location,
      session: {
        get: async ({ sessionID }) => infos[sessionID],
        context: async ({ sessionID }) => contexts[sessionID] ?? [],
        hook: async (name, fn) => { hooks[name] = fn },
        prompt: async () => {},
      },
      tool: {
        hook: async (name, fn) => { hooks[name] = fn },
        transform: async () => {},
      },
      command: { transform: async () => {} },
      storage: {
        get: async (key) => storage.get(key),
        set: async (key, value) => { storage.set(key, value) },
      },
      event: {
        subscribe: ({ signal }) => ({
          async *[Symbol.asyncIterator]() {
            while (!signal.aborted) {
              if (events.length) yield events.shift()
              else await new Promise((resolve) => { wake = resolve; signal.addEventListener("abort", resolve) })
            }
          },
        }),
      },
    }
    // Native OpenCode events carry no location.
    const emit = (type, data, created = Date.now()) => {
      events.push({ type, data, created })
      wake()
    }
    const prompt = (sessionID, text) => hooks.prompt({ sessionID, prompt: { text } })
    const before = (sessionID, tool, id, input) => hooks["execute.before"]({ sessionID, tool, id, input })
    const after = (sessionID, tool, id, input, extra) => hooks["execute.after"]({ sessionID, tool, id, input, ...extra })

    const stop = await plugin.setup(ctx)
    if (process.env.TEST_SHELL_EVENTS) {
      // The 2.6.7 tool result and session.synthetic metadata. No job is executed.
      const input = { command: "pytest" }
      for (const id of ["one", "two"]) {
        before(PARENT, "shell", id, input)
        after(PARENT, "shell", id, input, {
          status: "completed",
          result: {
            ...(id === "one" ? { metadata: { status: "running", shellID: id } } : { output: { shellID: id } }),
            content: "launch acknowledged",
          },
        })
      }
      await settle(5)
      emit("session.execution.succeeded", { sessionID: PARENT })
      await settle(6)
      const notice = (id, exit) => ({
        sessionID: PARENT, text: "private-job-output", description: "private-command",
        metadata: { source: "shell", jobID: id, shellID: id, state: "completed", exit },
      })
      const now = Date.now()
      emit("session.synthetic", { sessionID: PARENT, text: "exit 0" })
      emit("session.synthetic", notice("two", 1), now)
      emit("session.execution.started", { sessionID: PARENT })
      await settle(8)
      emit("session.synthetic", notice("two", 1), now)
      emit("session.synthetic", notice("one", 0))
      emit("session.execution.succeeded", { sessionID: PARENT })
      await settle(11)
      stop()
      process.exit(0)
    }
    prompt(PARENT, "hello")
    emit("session.execution.started", { sessionID: PARENT })
    before(PARENT, "subagent", "call_1", { agent: "explore", prompt: "look" })
    await settle(3)
    emit("session.execution.started", { sessionID: CHILD })
    prompt(CHILD, "look")
    before(CHILD, "read", "call_c", { path: "a.txt" })
    after(CHILD, "read", "call_c", { path: "a.txt" }, { status: "completed", result: { content: [{ type: "text", text: "A" }] } })
    await settle(8)
    emit("session.execution.succeeded", { sessionID: CHILD })
    await settle(10)
    after(PARENT, "subagent", "call_1", { agent: "explore", prompt: "look" }, { status: "completed", result: { content: "done" } })
    before(PARENT, "bash", "call_2", { command: "false" })
    after(PARENT, "bash", "call_2", { command: "false" }, { status: "error", error: { message: "exit 1" } })
    emit("session.execution.succeeded", { sessionID: PARENT })
    await settle(14)
    // A late duplicate of the first run's end must not close the next run.
    emit("session.execution.succeeded", { sessionID: PARENT }, Date.now() - 1000)
    emit("session.execution.started", { sessionID: ELSEWHERE })
    emit("session.execution.succeeded", { sessionID: ELSEWHERE })
    prompt(OUTSIDE, "not in git")
    prompt(PARENT, "again")
    await settle(16)
    emit("session.execution.interrupted", { sessionID: PARENT, reason: "user" })
    await settle(17)
    // The parent is interrupted while a subagent runs, before replying: no earlier reply is reported, and
    // the child's late subagent-stop neither reopens the parent nor lands after its session-end.
    // The child's run began long before the queue reached it; its own end, created after that start, counts.
    contexts[PARENT].push({ type: "user", text: "third" })
    prompt(PARENT, "third")
    before(PARENT, "subagent", "call_3", { agent: "general", prompt: "dig" })
    await settle(20)
    emit("session.execution.started", { sessionID: CHILD2 }, Date.now() - 5000)
    await settle(22)
    emit("session.execution.interrupted", { sessionID: PARENT, reason: "user" })
    await settle(23)
    emit("session.execution.interrupted", { sessionID: CHILD2, reason: "user" }, Date.now() - 4000)
    await settle(24)
    // A run with no prompt: OpenCode delivers a background subagent's result and the parent replies.
    contexts[PARENT].push({ type: "synthetic", text: "<background-result>" })
    contexts[PARENT].push({ type: "assistant", content: [{ type: "text", text: "background reply" }] })
    emit("session.execution.started", { sessionID: PARENT })
    await settle(25)
    emit("session.execution.succeeded", { sessionID: PARENT })
    await settle(26)
    // Another background result, and the parent ends without replying: no earlier reply is reported.
    contexts[PARENT].push({ type: "idle" }, { type: "synthetic", text: "<background-result>" })
    contexts[PARENT].push({ type: "assistant", content: [{ type: "tool", name: "read" }] }, { type: "idle" })
    emit("session.execution.started", { sessionID: PARENT })
    await settle(27)
    emit("session.execution.succeeded", { sessionID: PARENT })
    await settle(28)
    stop()
    """
)


# opencode run exits as soon as the run ends. The hook for the run's end starts slowly (the fake agent-strace
# sleeps first), so it reads its input only after OpenCode has gone.
_EXIT_HARNESS = textwrap.dedent(
    r"""
    import { existsSync, readFileSync } from "node:fs"
    const [pluginPath, repo, log] = process.argv.slice(2)
    const plugin = (await import(pluginPath)).default
    const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms))
    const completed = () => (existsSync(log) ? readFileSync(log, "utf8").split("\n").filter(Boolean).length : 0)
    const PARENT = "ses_dc3de8b97ffeWoDV3JwEIu2igw"
    const location = { directory: repo }
    const big = "x".repeat(200_000) + " END"
    const hooks = {}
    const events = []
    let wake = () => {}
    const ctx = {
      location,
      session: {
        get: async () => ({ id: PARENT, location }),
        context: async () => [{ type: "user", text: "q" }, { type: "assistant", content: [{ type: "text", text: big }] }],
        hook: async (name, fn) => { hooks[name] = fn },
        prompt: async () => {},
      },
      tool: { hook: async () => {}, transform: async () => {} },
      command: { transform: async () => {} },
      storage: { get: async () => undefined, set: async () => {} },
      event: {
        subscribe: ({ signal }) => ({
          async *[Symbol.asyncIterator]() {
            while (!signal.aborted) {
              if (events.length) yield events.shift()
              else await new Promise((resolve) => { wake = resolve; signal.addEventListener("abort", resolve) })
            }
          },
        }),
      },
    }
    const emit = (type, data) => {
      events.push({ type, data, created: Date.now() })
      wake()
    }
    await plugin.setup(ctx)
    hooks.prompt({ sessionID: PARENT, prompt: { text: "hello" } })
    for (let i = 0; i < 1200 && completed() < 2; i++) await sleep(25)
    emit("session.execution.succeeded", { sessionID: PARENT })
    await sleep(200)
    process.exit(0)
    """
)


# Model steps as OpenCode 2.5.1 emits them: session.step.started names the model, session.step.ended or
# session.step.failed carries the tokens and cost.
_STEP_HARNESS = textwrap.dedent(
    r"""
    import { existsSync, readFileSync } from "node:fs"
    const [pluginPath, repo, other, log] = process.argv.slice(2)
    const plugin = (await import(pluginPath)).default
    const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms))
    const completed = () => (existsSync(log) ? readFileSync(log, "utf8").split("\n").filter(Boolean).length : 0)
    async function settle(count) {
      for (let i = 0; i < 1200 && completed() < count; i++) await sleep(25)
      if (completed() !== count) throw new Error(`expected ${count} hooks, saw ${completed()}`)
      await sleep(100)
      if (completed() !== count) throw new Error(`expected ${count} hooks, saw ${completed()}`)
    }
    const PARENT = "ses_dc3de8b97ffeWoDV3JwEIu2igw"
    const ELSEWHERE = "ses_dc3de8000005ElsEwhErEOtHeRr"
    const location = { directory: repo }
    const infos = { [PARENT]: { id: PARENT, location }, [ELSEWHERE]: { id: ELSEWHERE, location: { directory: other } } }
    const hooks = {}
    const events = []
    let wake = () => {}
    const ctx = {
      location,
      session: {
        get: async ({ sessionID }) => infos[sessionID],
        context: async () => [{ type: "user", text: "q" }, { type: "assistant", content: [{ type: "text", text: "ok" }] }],
        hook: async (name, fn) => { hooks[name] = fn },
        prompt: async () => {},
      },
      tool: { hook: async () => {}, transform: async () => {} },
      command: { transform: async () => {} },
      storage: { get: async () => undefined, set: async () => {} },
      event: {
        subscribe: ({ types, signal }) => {
          globalThis.subscribed = types
          return {
            async *[Symbol.asyncIterator]() {
              while (!signal.aborted) {
                if (events.length) yield events.shift()
                else await new Promise((resolve) => { wake = resolve; signal.addEventListener("abort", resolve) })
              }
            },
          }
        },
      },
    }
    const emit = (type, data) => {
      events.push({ type, data, created: Date.now() })
      wake()
    }
    const model = { id: "claude-sonnet-4-5", providerID: "anthropic", variant: "high" }
    const tokens = { input: 2, output: 205, reasoning: 111, cache: { read: 474056, write: 1816 } }

    const stop = await plugin.setup(ctx)
    for (const type of ["session.step.started", "session.step.ended", "session.step.failed"]) {
      if (!globalThis.subscribed.includes(type)) throw new Error(`not subscribed to ${type}`)
    }
    hooks.prompt({ sessionID: PARENT, prompt: { text: "hello" } })
    emit("session.execution.started", { sessionID: PARENT })
    await settle(2)
    emit("session.step.started", { sessionID: PARENT, assistantMessageID: "msg_1", agent: "build", model, started: 1 })
    emit("session.step.ended", { sessionID: PARENT, assistantMessageID: "msg_1", finish: "tool-calls", cost: 0.42, tokens })
    emit("session.step.started", { sessionID: PARENT, assistantMessageID: "msg_2", agent: "build", model, started: 2 })
    emit("session.step.failed", {
      sessionID: PARENT, assistantMessageID: "msg_2",
      error: { type: "provider.overloaded", message: "try later", status: 529, response: { body: "zebra-quartz-77" } },
    })
    emit("session.step.started", { sessionID: PARENT, assistantMessageID: "msg_3", agent: "build", model, started: 3 })
    emit("session.step.failed", { sessionID: PARENT, assistantMessageID: "msg_3", error: { type: "aborted", message: "Step interrupted" } })
    // Another location's session, and a step with no start seen: neither may open a run or be recorded there.
    emit("session.step.ended", { sessionID: ELSEWHERE, assistantMessageID: "msg_x", finish: "stop", cost: 1, tokens })
    await settle(5)
    emit("session.execution.succeeded", { sessionID: PARENT })
    await settle(6)
    // A step that ends after its run ended must not reopen the run or follow its session-end.
    emit("session.step.ended", { sessionID: PARENT, assistantMessageID: "msg_4", finish: "stop", cost: 0, tokens })
    await sleep(500)
    await settle(6)
    stop()
    """
)


@unittest.skipUnless(shutil.which("node"), "node is not installed")
@unittest.skipIf(os.name == "nt", "the fake agent-strace is a shell script")
class TestOpenCodePlugin(unittest.TestCase):
    """Run the shipped plugin in Node against a fake OpenCode and the real hook."""

    def _setup(self, tmp, harness_source, *, slow_end=False):
        log = tmp / "hooks.log"
        bin_path = tmp / "agent-strace"
        bin_path.write_text(
            "#!/bin/sh\n"
            + ('[ "$4" = session-end ] && sleep 1\n' if slow_end else "")
            + f'"{sys.executable}" -m agent_trace.entry "$@"\n'
            "code=$?\n"
            f'echo "$4 $code" >> "{log}"\n'
            "exit $code\n",
            encoding="utf-8",
        )
        bin_path.chmod(bin_path.stat().st_mode | stat.S_IXUSR)
        plugin = tmp / "agent-trace.mjs"
        plugin.write_text(opencode_setup.render_plugin(None), encoding="utf-8")
        harness = tmp / "harness.mjs"
        harness.write_text(harness_source, encoding="utf-8")
        env = {
            key: value for key, value in os.environ.items()
            if not key.startswith(("AGENT_TRACE", "AGENT_STRACE"))
        }
        env.update(
            AGENT_STRACE_BIN=str(bin_path),
            PYTHONPATH=os.pathsep.join([str(ROOT / "src"), env.get("PYTHONPATH", "")]),
            HOME=str(tmp),
        )
        return log, plugin, harness, env

    def test_run_end_survives_opencode_exiting(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp).resolve()
            repo = tmp / "repo"
            (repo / ".git").mkdir(parents=True)
            scratch = tmp / "scratch"
            scratch.mkdir()
            log, plugin, harness, env = self._setup(tmp, _EXIT_HARNESS, slow_end=True)
            env["TMPDIR"] = str(scratch)
            proc = subprocess.run(
                ["node", str(harness), plugin.as_uri(), str(repo), str(log)],
                env=env, capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            for _ in range(600):
                if log.exists() and len(log.read_text(encoding="utf-8").splitlines()) >= 3:
                    break
                time.sleep(0.05)
            lines = log.read_text(encoding="utf-8").splitlines()
            self.assertEqual(lines, ["session-start 0", "user-prompt 0", "session-end 0"])

            store = TraceStore(repo / ".agent-traces")
            [reply] = [e for e in store.load_events(local(PARENT)) if e.event_type == EventType.ASSISTANT_RESPONSE]
            self.assertTrue(reply.data["text"].endswith(" END"))
            self.assertIsNotNone(store.load_meta(local(PARENT)).ended_at)
            self.assertEqual(list(scratch.iterdir()), [])

    def test_background_shell_across_resume(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp).resolve()
            repo = tmp / "repo"
            (repo / ".git").mkdir(parents=True)
            log, plugin, harness, env = self._setup(tmp, _HARNESS)
            proc = subprocess.run(
                ["node", str(harness), plugin.as_uri(), str(repo), "", "", str(log)],
                env={**env, "TEST_SHELL_EVENTS": "1"}, capture_output=True, text=True, timeout=90,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertNotIn("agent-trace:", proc.stderr)
            store = TraceStore(repo / ".agent-traces")
            sid = local(PARENT)
            events = store.load_events(sid)
            self.assertNotIn("private-", "".join(e.to_json() for e in events))
            self.assertEqual(sum(e.event_type == EventType.SHELL_COMPLETION for e in events), 2)
            self.assertEqual([e.data["result"] for e in events if e.event_type == EventType.TOOL_RESULT],
                             ["launch acknowledged"] * 2)
            jobs = shell_evidence(events)
            self.assertEqual(jobs[1].outcome, ("passed", 0, ""))
            self.assertEqual(jobs[3].outcome[:2], ("failed", 1))
            self.assertLess(jobs[3].completion_index, jobs[1].completion_index)
            cutoff = jobs[1].facts["completed_at"]
            self.assertEqual(shell_evidence(events, before=cutoff)[1].outcome[0], "unknown")
            session = _Session(sid, "branch", store.load_meta(sid), events, "opencode", None)
            validation = assess_validation([session])
            self.assertEqual([r["outcome"] for r in validation.facts["runs"]], ["failed", "passed"])
            self.assertEqual(validation.facts["latest"][0]["background_shell"], jobs[1].facts)
            health = assess_evidence_health(events, provider="opencode")
            self.assertNotIn("events_after_session_end", [r.code for r in health.reasons])

    def test_records_runs_subagents_and_failures(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp).resolve()
            repo = tmp / "repo"
            (repo / ".git").mkdir(parents=True)
            outside = tmp / "outside"
            outside.mkdir()
            other = tmp / "other"
            (other / ".git").mkdir(parents=True)
            log, plugin, harness, env = self._setup(tmp, _HARNESS)
            proc = subprocess.run(
                ["node", str(harness), plugin.as_uri(), str(repo), str(outside), str(other), str(log)],
                env=env, capture_output=True, text=True, timeout=120,
            )
            lines = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
            self.assertEqual(proc.returncode, 0, proc.stderr + "\n" + "\n".join(lines))
            self.assertEqual([line.split()[1] for line in lines], ["0"] * len(lines), lines)
            self.assertNotIn("agent-trace:", proc.stderr)
            self.assertFalse((outside / ".agent-traces").exists())
            self.assertFalse((other / ".agent-traces").exists())

            store = TraceStore(repo / ".agent-traces")
            parent = store.load_events(local(PARENT))
            kinds = [e.event_type for e in parent]
            starts = [e.data.get("source") for e in parent if e.event_type == EventType.SESSION_START]
            self.assertEqual(starts, ["startup", "resume", "resume", "resume", "resume"])
            ends = [e.data.get("reason") for e in parent if e.event_type == EventType.SESSION_END]
            self.assertEqual(ends, ["completed", "interrupted", "interrupted", "completed", "completed"])
            replies = [e.data for e in parent if e.event_type == EventType.ASSISTANT_RESPONSE]
            self.assertIn("parent reply", json.dumps(replies))
            self.assertEqual(kinds.count(EventType.ERROR), 1)
            links = [e for e in parent if e.event_type == EventType.SUBAGENT_START]
            self.assertEqual([e.data["child_link"] for e in links], ["linked", "linked"])
            self.assertEqual(kinds.count(EventType.SUBAGENT_STOP), 1)
            run_starts = [i for i, kind in enumerate(kinds) if kind == EventType.SESSION_START]
            third_run = parent[run_starts[2]:run_starts[3]]
            self.assertNotIn("parent reply", json.dumps([e.data for e in third_run]))
            fourth_run = parent[run_starts[3]:run_starts[4]]
            self.assertEqual(
                [e.event_type for e in fourth_run],
                [EventType.SESSION_START, EventType.ASSISTANT_RESPONSE, EventType.SESSION_END],
            )
            self.assertEqual(fourth_run[1].data["text"], "background reply")
            fifth_run = [e.event_type for e in parent[run_starts[4]:]]
            self.assertEqual(fifth_run, [EventType.SESSION_START, EventType.SESSION_END])
            health = assess_evidence_health(parent, provider="opencode")
            self.assertNotIn("events_after_session_end", [r.code for r in health.reasons])

            meta = store.load_meta(local(PARENT))
            self.assertEqual(meta.agent_name, "opencode")
            self.assertIsNotNone(meta.ended_at)
            child = store.load_meta(local(CHILD))
            self.assertEqual(child.parent_session_id, local(PARENT))
            calls = [e for e in parent if e.event_type == EventType.TOOL_CALL and "subagent" in json.dumps(e.data)]
            self.assertEqual(len(calls), 2)
            self.assertEqual(child.parent_event_id, calls[0].event_id)
            child_events = store.load_events(local(CHILD))
            self.assertIn("child reply", json.dumps([e.data for e in child_events]))
            self.assertIsNotNone(child.ended_at)
            child2 = store.load_meta(local(CHILD2))
            self.assertEqual(child2.parent_session_id, local(PARENT))
            self.assertEqual(child2.parent_event_id, calls[1].event_id)
            self.assertIsNotNone(child2.ended_at)

    def test_records_model_steps(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp).resolve()
            repo = tmp / "repo"
            (repo / ".git").mkdir(parents=True)
            other = tmp / "other"
            (other / ".git").mkdir(parents=True)
            log, plugin, harness, env = self._setup(tmp, _STEP_HARNESS)
            proc = subprocess.run(
                ["node", str(harness), plugin.as_uri(), str(repo), str(other), str(log)],
                env=env, capture_output=True, text=True, timeout=120,
            )
            lines = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
            self.assertEqual(proc.returncode, 0, proc.stderr + "\n" + "\n".join(lines))
            self.assertEqual(lines, [
                "session-start 0", "user-prompt 0",
                "post-model-request 0", "post-model-request 0", "post-model-request 0",
                "session-end 0",
            ])
            self.assertFalse((other / ".agent-traces").exists())

            store = TraceStore(repo / ".agent-traces")
            events = store.load_events(local(PARENT))
            kinds = [e.event_type for e in events]
            self.assertEqual(kinds[-1], EventType.SESSION_END)
            finished, failed, interrupted = [e.data for e in events if e.event_type == EventType.LLM_RESPONSE]
            self.assertEqual(finished["model"], "claude-sonnet-4-5")
            self.assertEqual(finished["model_provider"], "anthropic")
            self.assertEqual(finished["message_id"], "msg_1")
            self.assertEqual(finished["cost_usd"], 0.42)
            self.assertEqual(finished["token_usage"]["input_tokens"], 475874)
            self.assertEqual(finished["token_usage"]["output_tokens"], 316)
            self.assertEqual(failed["status"], "failed")
            self.assertEqual(failed["error"], {"type": "provider.overloaded", "message": "try later", "status": 529})
            self.assertEqual(failed["model"], "claude-sonnet-4-5")
            self.assertEqual(interrupted["status"], "cancelled")
            self.assertNotIn("zebra-quartz-77", json.dumps([e.data for e in events]))
            meta = store.load_meta(local(PARENT))
            self.assertEqual(meta.errors, 1)
            self.assertIsNotNone(meta.ended_at)
            health = assess_evidence_health(events, provider="opencode")
            self.assertNotIn("events_after_session_end", [r.code for r in health.reasons])

            from agent_trace.cost import cost_inputs_captured
            self.assertTrue(cost_inputs_captured(events))


if __name__ == "__main__":
    unittest.main()
