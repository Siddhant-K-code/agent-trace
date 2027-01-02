"""Tests for the readers of the setup recorded at session start (#831).

They cover the change record, ``list --loaded``, ``audit`` and the exports.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from agent_trace import recorded_setup
from agent_trace.atif_export import EXTENSION_NAMESPACE, session_to_atif
from agent_trace.audit import _audit_events, format_audit
from agent_trace.autofa_export import session_to_autofa
from agent_trace.cli import build_parser, cmd_list
from agent_trace.hooks import OMITTED, handle_session_start, metadata_only_data
from agent_trace.models import EventType, SessionMeta, TraceEvent
from agent_trace.recorded_setup import (
    parse_digest,
    session_agent_version,
    session_models,
    unpinned_mcp_servers,
)
from agent_trace.review_gate import _limits, _setup_fields, session_entries
from agent_trace.store import TraceStore

GOOD, BAD, SKILL, PLUGIN = ("a" * 32, "b" * 32, "c" * 32, "d" * 32)
WHOLE, OTHER = "1" * 32, "2" * 32


def _server(name="docs", **fields):
    return {"name": name, "scope": "project", "transport": "stdio", "program": "npx",
            "package": "@acme/docs", "version": "latest", "pinned": False, **fields}


def _setup(digest=WHOLE, *, file=GOOD, **fields):
    return {
        "schema": 1, "agent": "claude-code", "agent_version": "2.1.358",
        "files": [{"kind": "instructions", "scope": "project", "path": "CLAUDE.md", "digest": file}],
        "skills": [{"name": "deploy", "scope": "user", "digest": SKILL}],
        "plugins": [{"name": "fmt", "scope": "user", "version": "1.0", "digest": PLUGIN}],
        "mcp_servers": [], "complete": True, "digest": digest, **fields,
    }


def _start(setup=None, at=1000.0, **data):
    if setup is not None:
        data["config_inventory"] = setup
    return TraceEvent(EventType.SESSION_START, at, data=data)


class TestReaders(unittest.TestCase):
    def test_models_are_distinct_and_in_trace_order(self):
        events = [
            _start(model="claude-opus-5-6"),
            TraceEvent(EventType.LLM_RESPONSE, 1.0, data={"model": " claude-haiku-5-5 "}),
            TraceEvent(EventType.ASSISTANT_RESPONSE, 2.0, data={"model_id": "claude-opus-5-6"}),
            TraceEvent(EventType.TOOL_CALL, 3.0, data={"modelId": "@cf/meta/llama"}),
        ]
        self.assertEqual(session_models(events), ["claude-opus-5-6", "claude-haiku-5-5", "@cf/meta/llama"])

    def test_a_value_that_is_no_model_name_is_left_out(self):
        for value in ("<synthetic>", "unknown", OMITTED, "", None, {"id": "x"}, ["x"], 5,
                      "a\x1b[31mb", "two\nlines", "\ud800", "m" * 201):
            with self.subTest(value):
                self.assertEqual(session_models([_start(model=value)]), [])
        for data in (None, [], "text"):
            with self.subTest(data):
                self.assertEqual(session_models([TraceEvent(EventType.LLM_RESPONSE, 1.0, data=data)]), [])

    def test_the_version_is_the_latest_reported_one(self):
        unknown = _setup(agent_version="unknown", agent_version_reason="not_reported_on_resume")
        meta = SessionMeta(attribution={"agent_version": "1.0.0"})
        for name, events, expected in (
            ("latest", [_start(_setup(agent_version="2.0.0")), _start(_setup())], "2.1.358"),
            ("codex resume", [_start(_setup(agent_version="0.180.0")), _start(unknown)], "0.180.0"),
            ("import", [_start(agent_version="2.0.9")], "2.0.9"),
            ("meta.json", [_start(unknown)], "1.0.0"),
            ("metadata only", [_start(_setup(agent_version=OMITTED))], "1.0.0"),
            ("odd", [_start(_setup(agent_version=["2"]), agent_version={}), _start("text")], "1.0.0"),
        ):
            with self.subTest(name):
                self.assertEqual(session_agent_version(events, meta), expected)
        for meta in (None, SessionMeta(attribution={"agent_version": "unknown"}), SessionMeta(attribution=[])):
            self.assertEqual(session_agent_version([], meta), "")

    def test_digest_forms(self):
        full = hashlib.sha256(b"x").hexdigest()
        for text in (full, full[:32], full.upper(), f"sha256:{full}", f"  {full}\n"):
            with self.subTest(text):
                self.assertEqual(parse_digest(text), full[:32])
        for text in ("", "CLAUDE.md", full[:31], full[:40], full + "0", "g" * 64, "sha256:"):
            with self.subTest(text), self.assertRaises(ValueError):
                parse_digest(text)


class TestChangeRecordFields(unittest.TestCase):
    def test_fields_of_a_recorded_session(self):
        events = [_start(_setup(), model="claude-opus-5-6")]
        self.assertEqual(_setup_fields(SessionMeta(), events), {
            "agent_version": "2.1.358", "models": ["claude-opus-5-6"], "inventory_sha256": WHOLE,
            "inventory_complete": True, "inventory_changed": False,
        })

    def test_an_old_or_metadata_only_trace_has_no_setup(self):
        sent = {**_setup(), "digest": OMITTED}
        for events in ([], [_start()], [_start(sent)], [_start(_setup(digest="x" * 32))],
                       [_start(_setup(digest=7))], [TraceEvent(EventType.SESSION_START, 1.0, data=None)]):
            with self.subTest(events):
                fields = _setup_fields(SessionMeta(), events)
                self.assertEqual(fields["models"], [])
                self.assertNotIn("inventory_sha256", fields)

    def test_the_latest_start_counts_and_a_change_shows(self):
        fields = _setup_fields(SessionMeta(), [
            _start(_setup()), _start(_setup(OTHER, complete=False)), _start(),
        ])
        self.assertEqual(
            (fields["inventory_sha256"], fields["inventory_complete"], fields["inventory_changed"]),
            (OTHER, False, True),
        )

    def entries(self, events):
        linked = SimpleNamespace(session_id="s1", link="branch")
        meta = SessionMeta(session_id="s1", agent_name="claude-code")
        report = SimpleNamespace(note=None, sessions=[linked], assessed={"s1": (meta, events)})
        return session_entries(report, store=None)

    def test_the_session_entry_and_its_limits(self):
        change = dict.fromkeys(("forge", "ci", "event", "head_sha"))
        approval = {"recorded": False}
        for setups, incomplete, changed in (
            ([_setup()], False, False),
            ([_setup(complete=False)], True, False),
            ([_setup(), _setup(OTHER)], False, True),
            ([], False, False),
        ):
            with self.subTest(setups):
                [entry] = entries = self.entries([_start(setup) for setup in setups])
                self.assertEqual(entry["inventory_sha256"],
                                 setups[-1]["digest"] if setups else None)
                text = "\n".join(_limits(change, entries, [], approval))
                self.assertEqual("could not be read when it started" in text, incomplete)
                self.assertEqual("with different setups" in text, changed)


class TestAudit(unittest.TestCase):
    def audit(self, *events):
        report = _audit_events("s1", list(events), None)
        out = io.StringIO()
        format_audit(report, out)
        return report, out.getvalue()

    def test_lists_the_servers_that_are_not_pinned(self):
        report, out = self.audit(_start(_setup(mcp_servers=[
            _server(), _server("fixed", version="1.2.3", pinned=True),
            _server("local", program="node", pinned=None), _server("old", version="unknown", scope="user"),
        ])))
        self.assertIn("MCP servers not pinned to a version (2):\n"
                      "  docs  (project: npx @acme/docs, latest)\n"
                      "  old  (user: npx @acme/docs, version unknown)\n", out)
        self.assertEqual(report.denied, [])
        self.assertIn("No violations found.", out)

    def test_says_nothing_without_one(self):
        elsewhere = TraceEvent(EventType.TOOL_RESULT, 1.0, data=_start(_setup(mcp_servers=[_server()])).data)
        for events in ([], [_start()], [_start(_setup(mcp_servers=[_server(pinned=True)]))], [elsewhere]):
            with self.subTest(events):
                self.assertNotIn("MCP servers", self.audit(*events)[1])

    def test_a_server_counts_once_over_the_starts(self):
        setup = _setup(mcp_servers=[_server()])
        later = _setup(OTHER, mcp_servers=[_server(), _server("new")])
        found = unpinned_mcp_servers([_start(setup), _start(later), _start(setup)])
        self.assertEqual([server.name for server in found], ["docs", "new"])

    def test_metadata_only_servers_are_still_counted(self):
        data, _ = metadata_only_data({"config_inventory": _setup(mcp_servers=[_server("one"), _server("two")])})
        self.assertIn(f"not pinned to a version (2):\n  {OMITTED}  (project: ", self.audit(_start(**data))[1])

    def test_odd_entries(self):
        servers = [None, "x", {"pinned": "false"}, {"pinned": 0}, {"pinned": False, "name": ["x"]},
                   _server("a\x1b[2J\nb")]
        out = self.audit(_start(_setup(mcp_servers=servers)))[1]
        self.assertIn("(2):\n  unnamed  (unknown scope: version unknown)\n"
                      "  a\\x1b[2J\\nb  (project: ", out)
        self.assertEqual(unpinned_mcp_servers([_start(_setup(mcp_servers={"pinned": False}))]), [])


class TestListLoaded(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = temp.name
        self.store = TraceStore(self.dir)

    def add(self, name, *events):
        self.store.create_session(SessionMeta(session_id=name, started_at=1000.0))
        for event in events:
            self.store.append_event(name, event)

    def listed(self, *argv):
        args = build_parser().parse_args(["--trace-dir", self.dir, "list", *argv])
        out, err = io.StringIO(), io.StringIO()
        # list_sessions writes to the stdout it was defined with.
        from agent_trace.replay import list_sessions
        with patch("agent_trace.cli.list_sessions",
                   lambda *a, **k: list_sessions(*a, out=out, **k)), contextlib.redirect_stderr(err):
            code = cmd_list(args)
        names = {meta.session_id for meta in self.store.list_sessions() if f" {meta.session_id} " in out.getvalue()}
        return code, names, out.getvalue(), err.getvalue()

    def test_finds_a_file_skill_plugin_or_whole_setup_at_any_start(self):
        self.add("bad", _start(_setup(file=BAD)))
        self.add("resumed", _start(_setup(file=BAD)), _start(_setup(OTHER)))
        self.add("good", _start(_setup(OTHER)))
        for digest, expected in (
            (BAD, {"bad", "resumed"}), (BAD + "0" * 32, {"bad", "resumed"}), (GOOD, {"good", "resumed"}),
            (SKILL, {"bad", "resumed", "good"}), (PLUGIN, {"bad", "resumed", "good"}),
            (WHOLE, {"bad", "resumed"}), ("e" * 32, set()),
        ):
            with self.subTest(digest):
                code, names, out, _ = self.listed("--loaded", digest)
                self.assertEqual((code, names), (0, expected))
                self.assertNotIn("Cannot tell", out)
                self.assertEqual(f"Loaded: {digest[:32]}" in out, bool(expected))

    def test_counts_the_sessions_that_cannot_tell(self):
        self.add("bad", _start(_setup(file=BAD, complete=False)))
        self.add("old", _start())
        self.add("no-events")
        self.store._session_file("no-events", "events.ndjson", "event stream").unlink(missing_ok=True)
        self.add("sent", _start({**_setup(), "digest": OMITTED}))
        self.add("partial", _start(_setup(complete=False)))
        self.add("partly-sent", _start(_setup()), _start({**_setup(), "digest": OMITTED}))
        self.add("broken", _start(_setup()))
        path = self.store._session_file("broken", "events.ndjson", "event stream")
        path.write_text('{"config_inventory": \n')
        for digest, expected in ((BAD, {"bad"}), ("e" * 32, set())):
            with self.subTest(digest):
                _, names, out, _ = self.listed("--loaded", digest)
                self.assertEqual(names, expected)
                self.assertIn("Cannot tell: 3 session(s) with no recorded setup", out)
                self.assertIn(f"Cannot tell: {2 if expected else 3} session(s) whose recorded setup is incomplete", out)
                self.assertIn("Cannot tell: 1 session(s) whose events could not be read", out)

    def test_only_the_setup_of_a_session_start_counts(self):
        quoted = json.dumps({"config_inventory": _setup(file=BAD)})
        self.add("talk", _start(_setup()),
                 TraceEvent(EventType.TOOL_RESULT, 1001.0, data={"result": quoted}),
                 TraceEvent(EventType.TOOL_RESULT, 1002.0, data={"config_inventory": _setup(file=BAD)}))
        self.assertEqual(self.listed("--loaded", BAD)[1], set())

    def test_odd_lists_do_not_stop_the_search(self):
        self.add("odd", _start(_setup(files=None, skills="x", plugins=[None, 3, {"digest": [BAD]}])))
        self.add("text", _start("x"))
        self.assertEqual(self.listed("--loaded", BAD)[:2], (0, set()))

    def test_refuses_what_is_no_digest(self):
        for value in ("", "CLAUDE.md", "abc"):
            with self.subTest(value):
                code, _, out, err = self.listed("--loaded", value)
                self.assertEqual((code, out), (1, ""))
                self.assertIn("Error: --loaded: not a SHA-256", err)

    def test_goes_with_the_other_filters(self):
        self.add("one", _start(_setup()))
        self.add("two", _start(_setup()))
        meta = self.store.load_meta("one")
        meta.tickets = [{"id": "PAY-1", "source": "env"}]
        self.store.update_meta(meta)
        self.assertEqual(self.listed("--loaded", GOOD, "--ticket", "pay-1")[1], {"one"})

    def test_sha256sum_finds_a_session_that_a_hook_recorded(self):
        project = os.path.join(self.dir, "project")
        os.makedirs(os.path.join(project, ".git"))
        with open(os.path.join(project, "CLAUDE.md"), "wb") as handle:
            handle.write(b"Be careful.\r\n")
        env = {"AGENT_TRACE_DIR": self.dir, "HOME": self.dir, "USERPROFILE": self.dir,
               "CLAUDE_CONFIG_DIR": os.path.join(self.dir, "none")}
        with patch.dict(os.environ, env):
            handle_session_start({"session_id": "hooked", "cwd": project})
        self.assertEqual(
            self.listed("--loaded", hashlib.sha256(b"Be careful.\n").hexdigest())[1], {"hooked"})


class TestExports(unittest.TestCase):
    def atif(self, *events, meta=None):
        raw, _ = session_to_atif(list(events), meta or SessionMeta(session_id="s1"), session_id="s1")
        trajectory = json.loads(raw.splitlines()[1])["trajectory"]
        return trajectory, trajectory.get("extensions", {}).get(EXTENSION_NAMESPACE, {})

    def autofa(self, *events, meta=None):
        return json.loads(session_to_autofa(list(events), meta or SessionMeta(session_id="s1"))[0])

    def test_both_carry_the_latest_setup(self):
        first = _start(_setup(OTHER, agent_version="2.0.0"))
        last = _start(_setup(mcp_servers=[_server(pinned=None)]))
        trajectory, extension = self.atif(first, last)
        row = self.autofa(first, last)
        self.assertEqual(row["config_inventory"], last.data["config_inventory"])
        self.assertEqual(trajectory["agent"]["version"], "2.1.358")
        self.assertEqual(row["agent"]["version"], "2.1.358")
        self.assertIs(extension["config_inventory_changed"], True)
        self.assertIs(row["config_inventory_changed"], True)
        [server] = extension["config_inventory"]["mcp_servers"]
        # ATIF leaves a null out.
        self.assertNotIn("pinned", server)
        self.assertEqual(extension["config_inventory"]["digest"], WHOLE)
        self.assertNotIn("config_inventory_changed", self.autofa(last, last))

    def test_without_a_setup_nothing_is_added(self):
        meta = SessionMeta(session_id="s1", attribution={"agent_version": "1.9.0"})
        trajectory, extension = self.atif(_start(), meta=meta)
        row = self.autofa(_start(), meta=meta)
        self.assertEqual(extension, {})
        self.assertNotIn("config_inventory", row)
        self.assertEqual((trajectory["agent"]["version"], row["agent"]["version"]), ("1.9.0", "1.9.0"))

    def test_a_large_setup_keeps_its_digest(self):
        setup = _setup(mcp_servers=[_server(f"s{n}") for n in range(50)], note="x" * 300)
        with patch.object(recorded_setup, "MAX_EXPORT_BYTES", 2000):
            _, extension = self.atif(_start(setup))
            row = self.autofa(_start(setup))
        for found in (extension["config_inventory"], row["config_inventory"]):
            self.assertEqual(found, {
                "schema": 1, "agent": "claude-code", "agent_version": "2.1.358", "complete": True,
                "digest": WHOLE, "lists_omitted": True,
            })
        many = {f"k{n}": n for n in range(1000)}
        with patch.object(recorded_setup, "MAX_EXPORT_BYTES", 2000):
            self.assertNotIn("config_inventory", self.autofa(_start(many)))


if __name__ == "__main__":
    unittest.main()
