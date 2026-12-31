"""One GitHub run is evidence about its reported head, never a session verdict."""
import http.server
import io
import json
import os
from pathlib import Path
import threading
import unittest
from unittest.mock import patch

from agent_trace import pr_comment
from agent_trace.revision_evidence import read_github_run, revisions_for
from agent_trace.verification import verification_for

try:
    import _no_telemetry  # noqa: F401
    from test_verification import pair
except ImportError:
    from tests import _no_telemetry  # noqa: F401
    from tests.test_verification import pair

URL = "https://github.com/Acme/Widget/actions/runs/345"
REMOTE = "git@github.com:acme/widget.git"
PROJECT = {"id": 12, "full_name": "Acme/Widget"}
COMMIT, TREE = "a" * 40, "b" * 40
BEFORE = dict(version=1, duration_ms=9, base=COMMIT, tree=TREE, files=[])
AFTER = dict(version=1, duration_ms=5, base=COMMIT, tree=TREE)


def read(**changes):
    raw = dict(id=345, run_attempt=2, event="pull_request", status="completed", conclusion="success",
               repository=PROJECT, head_repository=PROJECT, head_sha=COMMIT, head_commit=dict(id=COMMIT, tree_id=TREE))
    with patch.object(pr_comment, "_request_json", return_value={**raw, **changes}) as fetch:
        run = read_github_run(URL)
    fetch.assert_called_once()
    return run


def report(before=BEFORE, after=AFTER, *, run=None, remote=REMOTE, chain=True):
    events = pair(exit_code=0)
    for e, snapshot in zip(events, (before, after)):
        if snapshot is not None:
            e.data["code_state"] = snapshot
    facts = verification_for(events, [1, 2])
    return revisions_for(events, facts, chain_ok=chain, attribution={"git_repo": remote, "git_commit": COMMIT},
                         github_run=run)[1]


class RevisionEvidenceTests(unittest.TestCase):
    def test_read_one_fixed_origin_only(self):
        with patch.object(pr_comment, "_request_json", return_value={}) as fetch:
            for bad in (URL + "?foo=x", URL + "#ok", URL + "/job/1", URL.replace("Acme/Widget", "Acme/.."),
                        URL.replace("github.com", "github.com.example"), URL.replace("github", "t@github"),
                        URL.replace("https", "http"), URL[:-3] + "0", URL[:-3] + "01", URL[:-3] + "9007199254740992"):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    read_github_run(bad)
            fetch.assert_not_called()
            # GITHUB_TOKEN wins over GH_TOKEN, and GITHUB_API_URL, which CI
            # always sets, never moves the token to another host.
            with patch.dict(os.environ, GITHUB_TOKEN="abc", GH_TOKEN="other",
                            GITHUB_API_URL="https://api.example.invalid"), self.assertRaises(ValueError):
                read_github_run(URL)
            fetch.assert_called_once_with("GET", "https://api.github.com/repos/Acme/Widget/actions/runs/345",
                                          "abc", platform="github", max_bytes=1 << 20)
            # An empty GITHUB_TOKEN counts as unset, as commands.md says.
            fetch.reset_mock()
            with patch.dict(os.environ, GITHUB_TOKEN="", GH_TOKEN="other"), self.assertRaises(ValueError):
                read_github_run(URL)
            self.assertEqual(fetch.call_args.args[2], "other")
            fetch.side_effect = pr_comment.PRCommentError("private diagnostic")
            with self.assertRaises(ValueError) as cm:
                read_github_run(URL)
            self.assertNotIn("private", str(cm.exception))

    def test_unusable_or_contradictory_github_response(self):
        for delta in (
            dict(repository={}), dict(id=1), dict(id=345.0), dict(run_attempt=True),
            dict(run_attempt=2**53), dict(head_sha=COMMIT[:8]), dict(head_sha="d" * 40),
            dict(head_commit=None), dict(head_commit=dict(id=COMMIT, tree_id="0" * 40)),
            dict(head_commit=dict(id=COMMIT, tree_id=COMMIT)), dict(head_repository=None),
            dict(repository=dict(PROJECT, id=True)), dict(head_repository=dict(PROJECT, id=54)),
            dict(head_repository=dict(PROJECT, full_name="Fork/Widget")), dict(event=None),
            dict(status="in_progress"), dict(status="done"), dict(conclusion=None),
        ):
            with self.subTest(delta=delta), self.assertRaises(ValueError):
                read(**delta)

    def test_only_the_reported_run_and_attempt(self):
        for end, expected in (("skipped", "inconclusive"), ("neutral", "inconclusive"), ("cancelled", "inconclusive"),
                              ("failure", "failure"), ("success", "success")):
            row = report(run=read(conclusion=end))
            self.assertEqual((row["state"], row["attempt"], row["ci"]), ("matched", 2, expected))
        self.assertEqual(report(run=read(event="schedule"))["event"], "other")
        self.assertEqual(report(run=read(status="queued", conclusion=None))["ci"], "pending")
        self.assertEqual(report(run=read(event="push"), remote="https://github.com/Acme/Widget")["event"], "push")

    def test_no_ids_without_a_clean_pair(self):
        run = read()
        for before, after, reason in (
            (None, None, "missing"), (BEFORE, None, "missing"),
            ({"version": 1, "unavailable": "timeout", "duration_ms": 1001}, None, "unavailable"),
            (dict(BEFORE, version=True), AFTER, "unavailable"), (AFTER, AFTER, "unavailable"),
            (BEFORE, {"unavailable": "timeout"}, "unavailable"),
            (BEFORE, dict(AFTER, unavailable="timeout"), "unavailable"),
            (BEFORE, dict(AFTER, duration_ms=False), "unavailable"),
            (BEFORE, dict(AFTER, files=None), "unavailable"),
            (BEFORE, dict(AFTER, tree=TREE[:8]), "unavailable"),
            (BEFORE, dict(AFTER, base="c" * 40), "changed"), (BEFORE, dict(AFTER, tree="c" * 40), "changed"),
            (dict(BEFORE, files=[{"path": "private"}]), AFTER, "dirty"),
            (BEFORE, dict(AFTER, files=[{}]), "dirty"),
            (dict(BEFORE, tree="c" * 40), dict(AFTER, tree="c" * 40), "different"),
            (dict(BEFORE, base="c" * 40), dict(AFTER, base="c" * 40), "different"),
        ):
            with self.subTest(reason=reason):
                self.assertEqual(report(before, after, run=run), {"state": reason})
        self.assertEqual(report(chain=False, run=run), {"state": "unverified"})
        # An origin this client cannot read is missing evidence, not a mismatch.
        for remote in ("https://x@github.com/acme/widget", "github.com/acme/widget", REMOTE + "/x", "", "unknown", None):
            with self.subTest(remote=remote):
                self.assertEqual(report(remote=remote, run=run), {"state": "unavailable"})
        for remote in ("git@github.com:acme/other.git", "https://github.com/other/widget"):
            with self.subTest(remote=remote):
                self.assertEqual(report(remote=remote, run=run), {"state": "different"})

    def test_closed_wire_examples(self):
        path = Path(__file__).parent / "fixtures" / "verification-revision.ndjson"
        examples = [json.loads(line)["data"]["verification_revision"]
                    for line in path.read_text(encoding="utf-8").splitlines()[1::2]]
        self.assertEqual(examples, [report(None, None), report(), report(run=read())])

    def test_only_the_paired_call_can_supply_a_snapshot(self):
        a, b = pair(exit_code=0), pair(1, exit_code=0)
        a[0].data["code_state"] = BEFORE
        b[1].data["code_state"] = AFTER
        events = a + b
        reports = revisions_for(events, verification_for(events, [1, 2, 3, 4]),
                                chain_ok=True, attribution={"git_repo": REMOTE}, github_run=read())
        self.assertEqual(reports, {1: {"state": "missing"}, 3: {"state": "missing"}})


RUN_JSON = json.dumps(dict(
    id=345, run_attempt=2, event="push", status="completed", conclusion="success", repository=PROJECT,
    head_repository=PROJECT, head_sha=COMMIT, head_commit=dict(id=COMMIT, tree_id=TREE),
)).encode()


class _Server(http.server.ThreadingHTTPServer):
    """A 127.0.0.1 server that records each request's path and Authorization header."""

    def __init__(self, answer):
        self.answer, self.seen = answer, []
        super().__init__(("127.0.0.1", 0), _Handler)
        threading.Thread(target=self.serve_forever, daemon=True).start()

    @property
    def base(self):
        return f"http://127.0.0.1:{self.server_address[1]}"


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.seen.append((self.path, self.headers.get("Authorization")))
        code, headers, body = self.server.answer(self.path)
        self.send_response(code)
        for name, value in headers:
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except OSError:
            pass  # the client stopped reading, as it should for an oversized body

    def log_message(self, *args):
        pass


class RealRequestTests(unittest.TestCase):
    """The real request code, sent to 127.0.0.1 instead of the fixed API origin."""

    def serve(self, answer):
        server = _Server(answer)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def lookup(self, api):
        real = pr_comment._request_json

        def local(method, url, token, **kwargs):
            self.assertTrue(url.startswith("https://api.github.com/repos/"), url)
            return real(method, url.replace("https://api.github.com", api.base, 1), token, **kwargs)

        env = {"GITHUB_TOKEN": "ghp_FAKEFAKE", "NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}
        with patch.dict(os.environ, env), patch.object(pr_comment, "_request_json", local):
            return read_github_run(URL)

    def test_token_reaches_only_the_api_origin(self):
        self.assertEqual(self.lookup(self.serve(lambda _path: (200, (), RUN_JSON))).commit, COMMIT)
        other = self.serve(lambda _path: (200, (), RUN_JSON))
        for code in (301, 302, 303, 307, 308):
            with self.subTest(code=code):
                api = self.serve(lambda path, code=code: (code, [("Location", other.base + path)], b""))
                with self.assertRaises(ValueError) as cm:
                    self.lookup(api)
                self.assertEqual(api.seen, [("/repos/Acme/Widget/actions/runs/345", "Bearer ghp_FAKEFAKE")])
                self.assertNotIn("ghp_FAKEFAKE", str(cm.exception))
        self.assertEqual(other.seen, [])

    def test_a_capped_read_never_holds_the_whole_body(self):
        sizes = []

        class Body(io.BytesIO):
            def read(self, size=-1):
                sizes.append(size)
                return super().read(size)

        with self.assertRaises(pr_comment.PRCommentError) as cm:
            pr_comment._request_json("GET", "https://api.github.com/x", "", platform="github", max_bytes=10,
                                     opener=lambda _request, timeout: Body(b" " * 100))
        self.assertEqual(sizes, [11])
        self.assertIn("exceeded 10 bytes", str(cm.exception))

    def test_error_pages_and_oversized_bodies_become_one_reason(self):
        page = b"<html>private page ghp_FAKEFAKE</html>"
        padded = b" " * (2 * 1024 * 1024) + RUN_JSON
        for answer in ((404, (), page), (500, (), page), (200, (), page), (200, (), RUN_JSON[:-9]), (200, (), padded)):
            with self.subTest(code=answer[0], size=len(answer[2])):
                with self.assertRaises(ValueError) as cm:
                    self.lookup(self.serve(lambda _path, answer=answer: answer))
                self.assertNotIn("private", str(cm.exception))
                self.assertNotIn("ghp_FAKEFAKE", str(cm.exception))
