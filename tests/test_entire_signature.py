"""Tests for checking the signatures on Entire checkpoint commits."""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

try:
    from test_entire_checkpoint import (
        CLAUDE_ID,
        COPILOT_ID,
        _claude_lines,
        _EntireRepo,
        _session,
    )
except ImportError:  # pragma: no cover - run as a package module
    from tests.test_entire_checkpoint import (
        CLAUDE_ID,
        COPILOT_ID,
        _claude_lines,
        _EntireRepo,
        _session,
    )

from agent_trace.entire_checkpoint import import_sessions
from agent_trace.entire_signature import CheckpointSignature, check_signatures
from agent_trace.health import cmd_health
from agent_trace.models import EventType, SessionMeta, TraceEvent
from agent_trace.pr_comment import cmd_pr_comment
from agent_trace.reviewability import Threshold, build_report, cmd_review, render_markdown
from agent_trace.store import TraceStore

_CI_ENV = ("GITHUB_", "GH_", "CI_", "SYSTEM_", "BITBUCKET_", "GERRIT_", "BUILD_")


def _git_version() -> tuple[int, ...]:
    out = subprocess.run(["git", "version"], capture_output=True, text=True).stdout
    numbers = out.split()[2].split(".")[:2] if len(out.split()) > 2 else []
    return tuple(int(n) for n in numbers if n.isdigit())


class _FakeGitHub:
    """Answers GET /repos/{repo}/commits/{sha} with a verification object."""

    def __init__(self, verification: dict | None = None, error: int | None = None):
        self.verification = verification
        self.error = error
        self.urls: list[str] = []

    def __call__(self, request, timeout=None):
        self.urls.append(request.full_url)
        if self.error is not None:
            raise urllib.error.HTTPError(request.full_url, self.error, "Unprocessable", {}, None)
        return io.BytesIO(json.dumps({"commit": {"verification": self.verification}}).encode())


class _Repo(_EntireRepo):
    """An Entire repo with no CI environment, so the head commit is the range's end."""

    def setUp(self):
        super().setUp()
        for key in list(os.environ):
            if key.startswith(_CI_ENV):
                del os.environ[key]

    def ref(self, checkpoint_id: str) -> str:
        return f"refs/entire/checkpoints/{checkpoint_id[-2:]}/{checkpoint_id}"

    def check(self, *ids: str, opener=None):
        return check_signatures(ids, f"{self.base}..HEAD", self.repo, opener=opener)


class TestUnsignedCheckpoints(_Repo):
    def test_review_reports_an_unsigned_checkpoint_without_grading_it(self):
        self.checkpoint(CLAUDE_ID, [_session(_claude_lines())])
        self.linked_commit(CLAUDE_ID)
        code, report, err = self.review("--entire")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(report["checkpoint_signatures"], [{
            "checkpoint_id": CLAUDE_ID, "state": "unsigned",
            "commit": self.git("rev-parse", self.ref(CLAUDE_ID)), "key": None,
            "checked_by": "git", "head_commit": None, "reason": None,
        }])
        code, out, _ = self.run_cmd(
            cmd_review, "review", "--entire", "--commits", f"{self.base}..HEAD",
        )
        self.assertIn("Checkpoint signatures:\n", out)
        self.assertIn(f"Checkpoint {CLAUDE_ID} (commit ", out)
        self.assertIn("unsigned, the checkpoint commit has no signature", out)
        self.assertIn("not that it is true. Not graded.", out)

    def test_review_without_entire_reports_no_signatures(self):
        self.checkpoint(CLAUDE_ID, [_session(_claude_lines())])
        self.linked_commit(CLAUDE_ID)
        _, report, _ = self.review()
        self.assertNotIn("checkpoint_signatures", report)

    def test_change_record_states_the_signature_in_its_limits(self):
        self.checkpoint(CLAUDE_ID, [_session(_claude_lines())])
        self.linked_commit(CLAUDE_ID)
        path = self.tmp / "change.json"
        code, _, err = self.review("--entire", "--change-record", str(path))
        self.assertEqual((code, err), (0, ""))
        [line] = [
            line for line in json.loads(path.read_text(encoding="utf-8"))["limits"]
            if "Entire checkpoint" in line
        ]
        self.assertIn("The checkpoint is the author's own record.", line)
        self.assertIn(f"not that it is true: checkpoint {CLAUDE_ID} is unsigned.", line)
        self.assertNotIn("unsigned and", line)

    def test_health_reports_the_signature_and_a_missing_checkpoint(self):
        self.checkpoint(CLAUDE_ID, [_session(_claude_lines())])
        self.linked_commit(CLAUDE_ID)
        [session] = self.read().sessions
        import_sessions(TraceStore(self.trace_dir), [session])
        sid = session.meta.session_id
        code, out, _ = self.run_cmd(cmd_health, "health", sid, "--format", "json")
        self.assertEqual(code, 0)
        report = json.loads(out)
        self.assertEqual(report["status"], "partial")
        [signature] = report["checkpoint_signatures"]
        self.assertEqual(
            (signature["checkpoint_id"], signature["state"]), (CLAUDE_ID, "unsigned"),
        )
        self.git("update-ref", "-d", self.ref(CLAUDE_ID))
        code, out, _ = self.run_cmd(cmd_health, "health", sid)
        self.assertEqual(code, 0)
        self.assertIn("Checkpoint signatures (1):\n", out)
        self.assertIn(f"Checkpoint {CLAUDE_ID}: not_found, the checkpoint is not in this clone", out)

    def test_health_leaves_signatures_out_for_other_sessions(self):
        store = TraceStore(self.trace_dir)
        store.create_session(SessionMeta(session_id="hooked", started_at=1.0, ended_at=2.0))
        store.append_event("hooked", TraceEvent(
            EventType.SESSION_START, 1.0, session_id="hooked",
            data={"mode": "claude-code-hooks", "checkpoint_ids": [CLAUDE_ID]},
        ))
        _, out, _ = self.run_cmd(cmd_health, "health", "hooked", "--format", "json")
        self.assertNotIn("checkpoint_signatures", json.loads(out))


@unittest.skipIf(shutil.which("ssh-keygen") is None, "ssh-keygen is not installed")
@unittest.skipIf(_git_version() < (2, 34), "git before 2.34 cannot sign with SSH keys")
class TestSshSignedCheckpoints(_Repo):
    def setUp(self):
        self.signer: str | None = None
        super().setUp()

    def git(self, *args: str, **kwargs) -> str:
        if self.signer and args and args[0] in ("commit", "commit-tree"):
            args = ("-c", "gpg.format=ssh", "-c", f"user.signingKey={self.signer}",
                    args[0], "-S", *args[1:])
        return super().git(*args, **kwargs)

    def key(self, name: str) -> tuple[str, str]:
        """Make an SSH key. Return its path and fingerprint."""
        path = str(self.tmp / name)
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", name, "-f", path],
                       check=True, capture_output=True)
        out = subprocess.run(["ssh-keygen", "-l", "-f", path + ".pub"], check=True,
                             capture_output=True, text=True).stdout
        return path, out.split()[1]

    def signed_checkpoint(self, checkpoint_id: str, signer: str, **kwargs) -> None:
        self.signer = signer
        self.checkpoint(checkpoint_id, [_session(_claude_lines())], **kwargs)
        self.signer = None

    def test_checkpoint_signed_with_the_head_commits_key(self):
        path, fingerprint = self.key("alice")
        self.signed_checkpoint(CLAUDE_ID, path)
        self.signer = path
        head = self.linked_commit(CLAUDE_ID)
        code, report, err = self.review("--entire")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(report["checkpoint_signatures"], [{
            "checkpoint_id": CLAUDE_ID, "state": "signed_same_key",
            "commit": self.git("rev-parse", self.ref(CLAUDE_ID)), "key": fingerprint,
            "checked_by": "git", "head_commit": head, "reason": None,
        }])
        # A configured allowed signers file gives the same state.
        signers = self.tmp / "allowed_signers"
        public = Path(path + ".pub").read_text(encoding="utf-8").split()
        signers.write_text(f"dev@example.com {public[0]} {public[1]}\n", encoding="utf-8")
        self.git("config", "--global", "gpg.ssh.allowedSignersFile", str(signers))
        [signature] = self.check(CLAUDE_ID)
        self.assertEqual((signature.state, signature.key), ("signed_same_key", fingerprint))

    def test_checkpoint_signed_with_another_key_or_an_unsigned_head(self):
        alice, alice_fpr = self.key("alice")
        bob, bob_fpr = self.key("bob")
        self.signed_checkpoint(CLAUDE_ID, alice)
        self.signer = bob
        self.linked_commit(CLAUDE_ID)
        [signature] = self.check(CLAUDE_ID)
        self.assertEqual((signature.state, signature.key), ("signed_other_key", alice_fpr))
        self.assertEqual(signature.reason, f"the head commit was signed by key {bob_fpr}")
        self.signer = None
        self.linked_commit(CLAUDE_ID)
        [signature] = self.check(CLAUDE_ID)
        self.assertEqual(
            (signature.state, signature.reason), ("signed_other_key", "the head commit is unsigned"),
        )

    def test_v1_branch_checks_the_commit_that_wrote_the_checkpoint(self):
        alice, alice_fpr = self.key("alice")
        bob, bob_fpr = self.key("bob")
        self.signed_checkpoint(CLAUDE_ID, alice, v1=True)
        written = self.git("rev-parse", "refs/heads/entire/checkpoints/v1")
        # The branch head is a later commit for another checkpoint, signed by another key.
        self.signed_checkpoint(COPILOT_ID, bob, v1=True)
        self.signer = alice
        self.linked_commit(CLAUDE_ID)
        claude, copilot = self.check(CLAUDE_ID, COPILOT_ID)
        self.assertEqual(
            (claude.state, claude.commit, claude.key), ("signed_same_key", written, alice_fpr),
        )
        self.assertEqual((copilot.state, copilot.key), ("signed_other_key", bob_fpr))

    def test_checkpoint_changed_after_signing_is_a_bad_signature(self):
        path, _ = self.key("alice")
        self.signed_checkpoint(CLAUDE_ID, path)
        raw = self.git("cat-file", "commit", self.ref(CLAUDE_ID))
        edited = self.git("hash-object", "-t", "commit", "-w", "--stdin",
                          input=raw.replace("Checkpoint:", "Checkpoint (edited):") + "\n")
        self.git("update-ref", self.ref(CLAUDE_ID), edited)
        self.signer = path
        self.linked_commit(CLAUDE_ID)
        code, out, err = self.run_cmd(cmd_review, "review", "--entire", "--format", "markdown",
                                      "--commits", f"{self.base}..HEAD")
        self.assertEqual((code, err), (0, ""))
        self.assertIn(
            f"**Warning:** Checkpoint `{CLAUDE_ID}` changed after it was signed: "
            "its signature does not match its commit.", out,
        )
        self.assertIn(
            f"- Checkpoint `{CLAUDE_ID}` (commit `{edited[:12]}`): `bad_signature`, the "
            "signature does not match the commit: it changed after it was signed", out,
        )
        self.assertIn("**Checkpoint signatures.** A signature shows who wrote a checkpoint, "
                      "not that it is true. Not graded.", out)

    def test_sha256_repository_reads_the_sha256_signature_header(self):
        if _git_version() < (2, 42):
            self.skipTest("git before 2.42 cannot sign SHA-256 commits reliably")
        shutil.rmtree(os.path.join(self.repo, ".git"))
        self.git("init", "-q", "-b", "main", "--object-format=sha256")
        self.base = self.commit("base")
        path, fingerprint = self.key("alice")
        self.signed_checkpoint(CLAUDE_ID, path)
        self.assertIn("\ngpgsig-sha256 ", self.git("cat-file", "commit", self.ref(CLAUDE_ID)))
        self.signer = path
        self.linked_commit(CLAUDE_ID)
        [signature] = self.check(CLAUDE_ID)
        self.assertEqual((signature.state, signature.key), ("signed_same_key", fingerprint))
        self.assertEqual(len(signature.commit or ""), 64)

    def test_github_checks_a_signature_git_cannot_check_here(self):
        path, _ = self.key("alice")
        self.signed_checkpoint(CLAUDE_ID, path)
        self.linked_commit(CLAUDE_ID)
        commit = self.git("rev-parse", self.ref(CLAUDE_ID))
        self.git("config", "--global", "gpg.ssh.program", "agent-strace-no-such-ssh-keygen")
        actions = {"GITHUB_ACTIONS": "true", "GITHUB_REPOSITORY": "octo/repo",
                   "GITHUB_TOKEN": "token"}
        cases = [
            ({"verified": True, "reason": "valid"}, None,
             "signed_other_key", "github", "the head commit is unsigned"),
            ({"verified": False, "reason": "invalid"}, None,
             "bad_signature", "github", "GitHub says the signature does not match the commit"),
            ({"verified": False, "reason": "unknown_key"}, None, "signed_unverifiable", None,
             "agent-strace-no-such-ssh-keygen is not installed here, and GitHub could not "
             "verify it either (unknown_key)"),
            (None, 422, "signed_unverifiable", None,
             "agent-strace-no-such-ssh-keygen is not installed here, and GitHub could not be "
             "asked: Github API request failed with HTTP 422: Unprocessable"),
        ]
        for verification, error, state, checked_by, reason in cases:
            with self.subTest(state=state, error=error), patch.dict(os.environ, actions):
                github = _FakeGitHub(verification, error)
                [signature] = self.check(CLAUDE_ID, opener=github)
                self.assertEqual(
                    (signature.state, signature.checked_by, signature.reason),
                    (state, checked_by, reason),
                )
                self.assertEqual(
                    github.urls, [f"https://api.github.com/repos/octo/repo/commits/{commit}"],
                )
        with patch.dict(os.environ, {"GITHUB_ACTIONS": "true", "GITHUB_REPOSITORY": "octo/repo"}):
            [signature] = self.check(CLAUDE_ID, opener=_FakeGitHub(error=500))
        self.assertEqual(signature.state, "signed_unverifiable")
        self.assertEqual(signature.reason, "agent-strace-no-such-ssh-keygen is not installed "
                                           "here (set GITHUB_TOKEN or GH_TOKEN to ask GitHub)")
        github = _FakeGitHub({"verified": True})
        [signature] = self.check(CLAUDE_ID, opener=github)
        self.assertEqual(
            (signature.state, signature.reason, github.urls),
            ("signed_unverifiable", "agent-strace-no-such-ssh-keygen is not installed here", []),
        )

    def test_offline_asks_github_nothing_and_says_so(self):
        path, _ = self.key("alice")
        self.signed_checkpoint(CLAUDE_ID, path)
        self.linked_commit(CLAUDE_ID)
        self.git("config", "--global", "gpg.ssh.program", "agent-strace-no-such-ssh-keygen")
        actions = {"GITHUB_ACTIONS": "true", "GITHUB_REPOSITORY": "octo/repo", "GITHUB_TOKEN": "token"}
        github = _FakeGitHub({"verified": True, "reason": "valid"})
        err = io.StringIO()
        with patch.dict(os.environ, actions), patch("sys.stderr", err):
            [signature] = check_signatures([CLAUDE_ID], f"{self.base}..HEAD", self.repo, opener=github,
                                           offline=True, prog="pr-comment")
        self.assertEqual(github.urls, [])
        self.assertEqual((signature.state, signature.reason), (
            "signed_unverifiable",
            "agent-strace-no-such-ssh-keygen is not installed here (GitHub is not asked in a dry run)",
        ))
        self.assertEqual(err.getvalue(), "pr-comment: checkpoint signatures that git cannot check here "
                                         "are not checked with GitHub in a dry run\n")
        # pr-comment --dry-run passes it on: GitHub is not asked, and the comment says why.
        with patch.dict(os.environ, actions), \
                patch("agent_trace.entire_signature._request_json", side_effect=AssertionError("asked GitHub")):
            code, out, err = self.run_cmd(cmd_pr_comment, "pr-comment", "--dry-run", "--review", "--entire",
                                          "--commits", f"{self.base}..HEAD")
        self.assertEqual(code, 0, err)
        self.assertIn("is not installed here (GitHub is not asked in a dry run)", out)
        self.assertIn("are not checked with GitHub in a dry run\n", err)


@unittest.skipIf(shutil.which("gpg") is None, "gpg is not installed")
class TestGpgSignedCheckpoints(_Repo):
    def setUp(self):
        self.signer: str | None = None
        super().setUp()
        # A short path: gpg-agent's socket path has a length limit.
        home = tempfile.mkdtemp(prefix="gpg", dir="/tmp" if os.path.isdir("/tmp") else None)
        self.addCleanup(shutil.rmtree, home, True)
        os.chmod(home, 0o700)
        os.environ["GNUPGHOME"] = home
        self.addCleanup(subprocess.run, ["gpgconf", "--kill", "gpg-agent"],
                        capture_output=True, env={**os.environ, "GNUPGHOME": home})
        made = subprocess.run(
            ["gpg", "--batch", "--passphrase", "", "--quick-generate-key",
             "Dev <dev@example.com>", "ed25519", "sign", "never"],
            capture_output=True,
        )
        listed = subprocess.run(["gpg", "--batch", "--with-colons", "--list-keys"],
                                capture_output=True, text=True)
        fingerprints = [line.split(":")[9] for line in listed.stdout.splitlines()
                        if line.startswith("fpr:")]
        if made.returncode or not fingerprints:
            self.skipTest("gpg could not make a key here")
        self.fingerprint = fingerprints[0]

    def git(self, *args: str, **kwargs) -> str:
        if self.signer and args and args[0] in ("commit", "commit-tree"):
            args = ("-c", f"user.signingKey={self.signer}", args[0], "-S", *args[1:])
        return super().git(*args, **kwargs)

    def test_missing_public_key_is_unverifiable_and_github_can_check_it(self):
        self.signer = self.fingerprint
        self.checkpoint(CLAUDE_ID, [_session(_claude_lines())])
        self.linked_commit(CLAUDE_ID)
        self.signer = None
        [signature] = self.check(CLAUDE_ID)
        self.assertEqual((signature.state, signature.key), ("signed_same_key", self.fingerprint))
        # A clone without the author's public key, as in CI.
        empty = tempfile.mkdtemp(prefix="gpg", dir="/tmp" if os.path.isdir("/tmp") else None)
        self.addCleanup(shutil.rmtree, empty, True)
        os.chmod(empty, 0o700)
        self.addCleanup(subprocess.run, ["gpgconf", "--kill", "gpg-agent"],
                        capture_output=True, env={**os.environ, "GNUPGHOME": empty})
        long_id = self.fingerprint[-16:]
        with patch.dict(os.environ, {"GNUPGHOME": empty}):
            [signature] = self.check(CLAUDE_ID)
            self.assertEqual(signature.state, "signed_unverifiable")
            self.assertEqual(signature.key, long_id)
            self.assertEqual(signature.reason, f"this machine does not have public key {long_id}")
            with patch.dict(os.environ, {"GITHUB_ACTIONS": "true",
                                         "GITHUB_REPOSITORY": "octo/repo", "GH_TOKEN": "t"}):
                [signature] = self.check(CLAUDE_ID, opener=_FakeGitHub({"verified": True}))
        # The head commit is checked the same way, and the key IDs match.
        self.assertEqual(
            (signature.state, signature.key, signature.checked_by),
            ("signed_same_key", long_id, "github"),
        )


class TestSignatureMarkdown(unittest.TestCase):
    def test_markdown_lists_ten_checkpoints_then_counts_the_rest_by_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            report = build_report(TraceStore(tmp), [], Threshold())
        states = ["unsigned"] * 10 + ["bad_signature"]
        signatures = tuple(
            CheckpointSignature(f"{index:012x}", state, commit=f"{index:040x}")
            for index, state in enumerate(states, 1)
        )
        report = replace(report, checkpoint_signatures=signatures)
        markdown = render_markdown(report)
        for index in range(1, 11):
            self.assertIn(f"- Checkpoint `{index:012x}`", markdown)
        self.assertNotIn(f"- Checkpoint `{11:012x}`", markdown)
        self.assertIn("- +1 more: 1 bad_signature\n", markdown)
        self.assertIn(f"**Warning:** Checkpoint `{11:012x}` changed after it was signed", markdown)
        self.assertEqual(len(report.to_dict()["checkpoint_signatures"]), 11)

        more = ["signed_unverifiable", "unsigned", "signed_unverifiable", "unsigned", "unsigned"]
        report = replace(report, checkpoint_signatures=signatures + tuple(
            CheckpointSignature(f"{index:012x}", state)
            for index, state in enumerate(more, 12)
        ))
        self.assertIn(
            "- +6 more: 3 unsigned, 2 signed_unverifiable, 1 bad_signature\n",
            render_markdown(report),
        )


if __name__ == "__main__":
    unittest.main()
