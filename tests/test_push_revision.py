"""Opt-in revision evidence in manual metadata batches."""

import contextlib
import io
import json
import os
from unittest import mock

try:
    import _no_telemetry  # noqa: F401
    from test_push import PushCase, forward, no_network, stored_events
    from test_verification import pair
except ImportError:
    from tests import _no_telemetry  # noqa: F401
    from tests.test_push import PushCase, forward, no_network, stored_events
    from tests.test_verification import pair

from agent_trace import push, revision_evidence
from agent_trace.store import TraceStore

URL = "https://github.com/example/repo/actions/runs/345"
RUN = revision_evidence.GitHubRun("example/repo", 12, 345, 2, "a" * 40, "b" * 40, "success", "pull_request")
CHECK = ("--verification", "--github-run", URL)


class TestPushRevision(PushCase):
    def record(self, sid="example-0001"):
        meta = self.make_session(sid)
        meta.attribution["git_repo"] = "https://github.com/example/repo.git"
        self.store.update_meta(meta)
        events = pair(exit_code=1)
        for event in events:
            event.session_id = sid
            event.data["verification_revision"] = {"untrusted-key": "matched"}
            event.data["code_state"] = {"version": 1, "duration_ms": 10, "base": RUN.commit, "tree": RUN.tree}
        events[0].data["code_state"]["files"] = []
        self.store.append_events(sid, events)
        return meta, events

    def test_revision_is_off_by_default_and_local_only_when_requested(self):
        meta, events = self.record()
        self.save_login("http://127.0.0.1:9")
        with no_network(), mock.patch.object(revision_evidence, "read_github_run") as read:
            self.assertNotIn("verification_revision", push.stream_line(self.store, meta.session_id, events[1]))
            previous = None
            for flags in ((), ("--verification",), ("--verification", "--revision")):
                code, out, err = self.run_push(*flags, "--dry-run", "--show")
                self.assertEqual(code, 0, err)
                self.assertNotIn("untrusted-key", out)
                call, result = [json.loads(line)["data"] for line in out.splitlines() if '"seq":' in line]
                self.assertNotIn("verification_revision", call)
                if "--revision" in flags:
                    self.assertEqual(result["verification_revision"],
                                     {"state": "local", "commit": RUN.commit, "tree": RUN.tree})
                    self.assertEqual(result["verification"], previous)
                else:
                    self.assertNotIn("verification_revision", result)
                    self.assertNotIn(RUN.commit, out)
                    previous = result.get("verification")
            read.assert_not_called()

    def test_one_run_for_all_stores_and_separate_local_outcome(self):
        self.save_login("http://127.0.0.1:9")
        stores = []
        for sid in ("example-0001", "example-0002"):
            self.store = TraceStore(self.root / sid / ".agent-traces", redact=False)
            self.record(sid)
            stores.append((self.store, {sid: self.project}))
        with no_network(), mock.patch("agent_trace.push_discovery.reviewed_stores", return_value=stores), \
                mock.patch.object(revision_evidence, "read_github_run", return_value=RUN) as read:
            code, out, err = self.run_push("--all", *CHECK, "--dry-run", "--show")
        self.assertEqual(code, 0, err)
        read.assert_called_once_with(URL)
        self.assertIn("queried GitHub", out)
        self.assertNotIn("example/repo", out)
        self.assertNotIn("private.py", out)
        results = [json.loads(line)["data"] for line in out.splitlines() if '"verification_revision":' in line]
        self.assertEqual(len(results), 2)
        for result in results:
            self.assertEqual(result["verification"]["outcome"], "failed")
            self.assertEqual(result["verification_revision"]["state"], "matched")
            self.assertEqual(result["verification_revision"]["ci"], "success")

    def test_upload_matches_preview_and_does_not_backfill(self):
        self.record()
        proxy, _port, _storage = self.proxied(forward)
        before = self.local_files()
        with mock.patch.object(revision_evidence, "read_github_run", return_value=RUN) as read:
            with no_network():
                code, out, err = self.run_push(*CHECK, "--dry-run", "--show")
                self.assertEqual(code, 0, err)
            self.assertEqual(self.run_push(*CHECK)[0], 0)
            self.assertEqual(self.run_push("--verification", "--revision")[0], 0)
        self.assertEqual(read.call_count, 2)
        self.assertEqual(self.local_files(), before)
        self.assertEqual(len(proxy.events_posts()), 1)
        self.assertEqual(proxy.events_posts()[0].body.decode().splitlines(),
                         [line for line in out.splitlines() if '"seq":' in line])
        self.assertNotIn("example/repo", self.ledger_file.read_text())

    def test_bundled_collector_stores_the_ids_redacted(self):
        # docs/collector-contract.md says so. Its secret redaction reads a
        # 40-digit hex ID as a token, as it does on every earlier version.
        meta, _ = self.record()
        # The collector's store reads these when it is made, and a shell
        # that exports one for the hooks must not change this result.
        with mock.patch.dict(os.environ):
            for name in ("AGENT_TRACE_NO_REDACT", "AGENT_STRACE_NO_REDACT"):
                os.environ.pop(name, None)
            _proxy, port, _storage = self.proxied(forward)
        with mock.patch.object(revision_evidence, "read_github_run", return_value=RUN):
            self.assertEqual(self.run_push(*CHECK)[0], 0)
        stored = [e for e in stored_events(port, meta.session_id) if "verification_revision" in e["data"]]
        self.assertEqual(len(stored), 1)
        hidden = "[REDACTED:hex-token]"
        self.assertEqual(stored[0]["data"]["verification_revision"], {
            "state": "matched", "commit": hidden, "tree": hidden, "repository_id": 12, "run_id": 345,
            "attempt": 2, "ci": "success", "event": "pull_request",
        })
        self.assertIs(stored[0]["redacted"], True)

    def test_short_flag_prefixes_cannot_enable_identifiers_or_a_lookup(self):
        with no_network(), contextlib.redirect_stderr(io.StringIO()):
            for args in (("--r",), ("--g", URL)):
                with self.subTest(args=args), self.assertRaises(SystemExit) as caught:
                    self.run_push("--verification", *args)
                self.assertEqual(caught.exception.code, 2)

    def test_invalid_modes_and_lookup_failure_stop_before_upload(self):
        self.record()
        self.save_login("http://127.0.0.1:9")
        before = self.push_json.read_bytes()
        with no_network(), mock.patch.object(revision_evidence, "read_github_run", side_effect=ValueError("private")) as read:
            for args in (("--revision",), ("--github-run", URL), (*CHECK, "on"), (*CHECK, "off", "--all"),
                         (*CHECK, "--discover", "."), (*CHECK, "--show")):
                with self.subTest(args=args):
                    self.assertEqual(self.run_push(*args)[0], push.EXIT_USAGE)
            read.assert_not_called()
            code, out, err = self.run_push(*CHECK)
            self.assertEqual(code, 1)
            self.assertIn("--github-run", err)
            self.assertNotIn("private", err + out)
            self.assertNotIn(URL, err + out)
        self.assertFalse(self.ledger_file.exists())
        self.assertEqual(self.push_json.read_bytes(), before)

    def test_malformed_run_url_is_a_usage_error_before_any_read(self):
        self.record()
        self.save_login("http://127.0.0.1:9")
        # A job page URL is what the Actions UI usually shows.
        for url in (URL + "/job/7", URL.replace("https", "http"), "https://x@github.com/example/repo/actions/runs/345"):
            with self.subTest(url=url), no_network(), \
                    mock.patch.object(push, "load_settings", side_effect=AssertionError("read settings")):
                code, out, err = self.run_push("--verification", "--github-run", url, "--dry-run")
                self.assertEqual(code, push.EXIT_USAGE, err)
                self.assertIn("https://github.com/OWNER/REPO/actions/runs/ID", err)
                self.assertNotIn(url, out + err)
        self.assertFalse(self.ledger_file.exists())

    def test_background_push_cannot_include_revision_evidence(self):
        with no_network(), self.assertRaises(push.PushError):
            push.push_store(self.store, None, None, None, [], started=123, verification=True, revision=True)

    def test_direct_plan_uses_verified_chain(self):
        meta, _ = self.record()
        path = self.events_path(meta.session_id)
        path.write_bytes(path.read_bytes().replace(b"private.py", b"edited.py"))
        plan = push.plan_session(self.store, meta, "", verification=True, github_run=RUN)
        self.assertFalse(plan.chain_ok)
        self.assertEqual(json.loads(plan.lines[1].text)["data"]["verification_revision"], {"state": "unverified"})
        self.assertNotIn(RUN.commit, plan.lines[1].text)

    def test_an_error_line_carries_revision_evidence(self):
        # Hooks record a failed call, such as a Claude Code PostToolUseFailure, as an error line.
        meta = self.make_session("example-0001")
        events = pair(result="Exit code 1\n1 failed in 0.01s", failure=True)
        for event in events:
            event.data["code_state"] = {"version": 1, "duration_ms": 10, "base": RUN.commit, "tree": RUN.tree}
        events[0].data["code_state"]["files"] = []
        self.store.append_events(meta.session_id, events)
        self.save_login("http://127.0.0.1:9")
        with no_network(), mock.patch.object(revision_evidence, "read_github_run") as read:
            code, out, err = self.run_push("--verification", "--revision", "--dry-run", "--show")
        self.assertEqual(code, 0, err)
        read.assert_not_called()
        self.assertNotIn("private.py", out)
        self.assertNotIn("1 failed", out)
        call, error = [json.loads(line) for line in out.splitlines() if '"seq":' in line]
        self.assertNotIn("verification_revision", call["data"])
        self.assertEqual(error["event_type"], "error")
        fact = error["data"]["verification"]
        self.assertEqual((fact["outcome"], fact["source"], fact["reply"]), ("failed", "exit_code", "recorded"))
        self.assertEqual(error["data"]["verification_revision"], {"state": "local", "commit": RUN.commit, "tree": RUN.tree})
