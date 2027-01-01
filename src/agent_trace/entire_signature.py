"""Check the signatures on the commits that hold Entire checkpoints.

Entire signs a checkpoint commit with the author's git signing setup when
that setup signs commits. A good signature shows who wrote the checkpoint
and that it was not changed after it was signed. It never shows that what
the checkpoint says is true, so the state is reported and never graded.

Each checkpoint gets one state:

- ``signed_same_key``: a good signature by the key that signed the head commit
- ``signed_other_key``: a good signature, not shown to be the head commit's key
- ``signed_unverifiable``: a signature that could not be checked here
- ``bad_signature``: the signature does not match the commit
- ``unsigned``: the commit has no signature
- ``not_found``: the checkpoint is not in this clone
"""

from __future__ import annotations

import os
import re
import shutil
import sys
import tempfile
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Sequence

from .ci_crosscheck import _CIReadError, head_sha
from .entire_checkpoint import EntireCheckpointError, locate_checkpoint
from .external_evidence import _git
from .inert import inert
from .pr_comment import (
    DEFAULT_GITHUB_API_URL,
    PRCommentError,
    _platform_token,
    _request_json,
    _valid_project,
    _validate_api_url,
)

STATES = (
    "signed_same_key",
    "signed_other_key",
    "signed_unverifiable",
    "bad_signature",
    "unsigned",
    "not_found",
)
NOT_GRADED = "A signature shows who wrote a checkpoint, not that it is true. Not graded."

_ARMOR = {
    "-----BEGIN PGP SIGNATURE-----": "openpgp",
    "-----BEGIN PGP MESSAGE-----": "openpgp",
    "-----BEGIN SIGNED MESSAGE-----": "x509",
    "-----BEGIN SSH SIGNATURE-----": "ssh",
}
_PROGRAMS = {"openpgp": "gpg", "x509": "gpgsm", "ssh": "ssh-keygen"}
_KEY_RE = re.compile(r"^[A-Za-z0-9:+/=_.-]{1,128}$")
_REASON_RE = re.compile(r"^[a-z_]{1,40}$")
_HEX_RE = re.compile(r"^[0-9A-Fa-f]+$")
_SHORT = 12


@dataclass(frozen=True)
class CheckpointSignature:
    """The signature state of one checkpoint's commit."""

    checkpoint_id: str
    state: str
    commit: str | None = None
    key: str | None = None
    checked_by: str | None = None
    head_commit: str | None = None
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "checkpoint_id": self.checkpoint_id,
            "state": self.state,
            "commit": self.commit,
            "key": self.key,
            "checked_by": self.checked_by,
            "head_commit": self.head_commit,
            "reason": self.reason or None,
        }


@dataclass(frozen=True)
class _Read:
    """One commit's signature as git or GitHub sees it."""

    # "good", "bad", "unverifiable", "unsigned" or "missing"
    result: str
    key_id: str = ""
    fingerprint: str = ""
    checked_by: str = ""
    reason: str = ""

    @property
    def key(self) -> str:
        return self.fingerprint or self.key_id


@dataclass(frozen=True)
class _GitHub:
    api_url: str
    repo: str
    token: str
    opener: Callable[..., Any] | None


def _clean_key(value: str) -> str:
    value = value.strip()
    return value if _KEY_RE.match(value) else ""


def _object_format(cwd: str | None) -> str:
    out = _git(["rev-parse", "--show-object-format"], cwd)
    return (out or "").strip() or "sha1"


def _signature_header(sha: str, header: str, cwd: str | None) -> str | None:
    """Return the first line of the commit's signature, "" if unsigned, or None if missing."""
    raw = _git(["cat-file", "commit", sha], cwd)
    if raw is None:
        return None
    prefix = header + " "
    for line in raw.split("\n"):
        if not line:
            break
        if line.startswith(prefix):
            return line[len(prefix):].strip() or "-"
    return ""


def _program(kind: str, cwd: str | None) -> str:
    names = [f"gpg.{kind}.program"] + (["gpg.program"] if kind == "openpgp" else [])
    for name in names:
        value = _git(["config", "--get", name], cwd)
        if value and value.strip():
            return value.strip()
    return _PROGRAMS[kind]


def _git_status(sha: str, cwd: str | None, *config: str) -> tuple[str, str, str]:
    out = _git([
        *config, "log", "-1", "--no-show-signature", "--format=%G?%x00%GK%x00%GF", sha,
    ], cwd)
    parts = (out or "").strip("\n").split("\x00")
    parts += [""] * (3 - len(parts))
    return parts[0].strip(), _clean_key(parts[1]), _clean_key(parts[2])


def _ssh_status(sha: str, cwd: str | None) -> tuple[str, str, str]:
    """Check an SSH signature against no allowed signers.

    Without an allowed signers file git checks nothing and reports N. With an
    empty one it checks the signature itself and reports U and the key's
    fingerprint, or B.
    """
    handle, path = tempfile.mkstemp(prefix="agent-strace-signers-")
    os.close(handle)
    try:
        return _git_status(sha, cwd, "-c", f"gpg.ssh.allowedSignersFile={path}")
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def _read_local(sha: str, header: str, cwd: str | None) -> tuple[_Read, str]:
    """Return what git says about *sha*'s signature, and the %G? code it gave."""
    line = _signature_header(sha, header, cwd)
    if line is None:
        return _Read("missing", reason="the commit is not in this clone"), ""
    if not line:
        return _Read("unsigned", checked_by="git"), "N"
    kind = _ARMOR.get(line, "")
    if not kind:
        return _Read("unverifiable", reason="git does not know this signature's format"), "N"
    program = _program(kind, cwd)
    if shutil.which(program) is None:
        # A missing ssh-keygen makes git report B, a bad signature, so look first.
        name = inert(os.path.basename(program))
        return _Read("unverifiable", reason=f"{name} is not installed here"), "N"
    code, key_id, fingerprint = _git_status(sha, cwd)
    if kind == "ssh" and code == "N":
        code, key_id, fingerprint = _ssh_status(sha, cwd)
    if code in ("G", "U"):
        return _Read("good", key_id, fingerprint, "git"), code
    if code == "B":
        return _Read(
            "bad", key_id, fingerprint, "git",
            "the signature does not match the commit: it changed after it was signed",
        ), code
    if code == "E":
        if kind == "openpgp":
            what = f"public key {key_id}" if key_id else "the public key"
            reason = f"this machine does not have {what}"
        else:
            reason = "this machine cannot check the signature"
        return _Read("unverifiable", key_id, fingerprint, reason=reason), code
    reasons = {
        "X": "the signature has expired",
        "Y": "the signing key has expired",
        "R": "the signing key has been revoked",
    }
    reason = reasons.get(code, "git could not check the signature here")
    return _Read("unverifiable", key_id, fingerprint, reason=reason), code


def _github_from_env(opener: Callable[..., Any] | None = None) -> tuple[_GitHub | None, str]:
    """Return how to ask GitHub, or None and why not, in a GitHub Actions job."""
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return None, ""
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    if not _valid_project(repo, "github") or {".", ".."} & set(repo.split("/")):
        return None, "GITHUB_REPOSITORY is not an owner/repo name"
    try:
        api_url = _validate_api_url(os.environ.get("GITHUB_API_URL") or DEFAULT_GITHUB_API_URL)
    except PRCommentError as exc:
        return None, str(exc)
    token, _ = _platform_token("github")
    if not token:
        return None, "set GITHUB_TOKEN or GH_TOKEN to ask GitHub"
    return _GitHub(api_url, repo, token, opener), ""


def _read_github(sha: str, github: _GitHub, local: _Read) -> _Read:
    """Ask GitHub's commits API about a signature git could not check."""
    try:
        data = _request_json(
            "GET", f"{github.api_url}/repos/{github.repo}/commits/{sha}", github.token,
            platform="github", opener=github.opener,
        )
        commit = data.get("commit") if isinstance(data, dict) else None
        verification = commit.get("verification") if isinstance(commit, dict) else None
        if not isinstance(verification, dict):
            raise PRCommentError("GitHub API returned an unexpected response")
    except PRCommentError as exc:
        return _Read(
            "unverifiable", local.key_id, local.fingerprint,
            reason=f"{local.reason}, and GitHub could not be asked: {inert(exc)[:120]}",
        )
    if verification.get("verified") is True:
        return _Read("good", local.key_id, local.fingerprint, "github")
    reason = verification.get("reason")
    reason = reason if isinstance(reason, str) and _REASON_RE.match(reason) else "no reason given"
    if reason == "invalid":
        return _Read(
            "bad", local.key_id, local.fingerprint, "github",
            "GitHub says the signature does not match the commit",
        )
    return _Read(
        "unverifiable", local.key_id, local.fingerprint,
        reason=f"{local.reason}, and GitHub could not verify it either ({reason})",
    )


class _Reader:
    """Reads commit signatures in one clone, asking GitHub at most once per commit."""

    def __init__(self, cwd: str | None, github: _GitHub | None, why_not: str) -> None:
        self.cwd = cwd
        self.github = github
        self.why_not = why_not
        self.header = "gpgsig-sha256" if _object_format(cwd) == "sha256" else "gpgsig"
        self.cache: dict[str, _Read] = {}
        # Commits that GitHub was not asked about, for the reason in why_not.
        self.not_asked = 0

    def read(self, sha: str) -> _Read:
        if sha not in self.cache:
            self.cache[sha] = self._read(sha)
        return self.cache[sha]

    def _read(self, sha: str) -> _Read:
        local, code = _read_local(sha, self.header, self.cwd)
        if local.result == "missing" or (local.result == "unverifiable" and code in ("E", "N")):
            if self.github is not None:
                return _read_github(sha, self.github, local)
            if self.why_not:
                self.not_asked += 1
                return _Read(
                    local.result, local.key_id, local.fingerprint,
                    reason=f"{local.reason} ({self.why_not})",
                )
        return local


def _norm(key: str) -> str:
    # OpenPGP key IDs are hex in either case; SSH fingerprints are base64.
    return key.upper() if _HEX_RE.match(key) else key


def _same_key(a: _Read, b: _Read) -> bool | None:
    if a.fingerprint and b.fingerprint:
        return _norm(a.fingerprint) == _norm(b.fingerprint)
    if a.key_id and b.key_id:
        return _norm(a.key_id) == _norm(b.key_id)
    return None


def _against_head(read: _Read, head: _Read | None, head_error: str) -> tuple[str, str]:
    if head is None:
        return "signed_other_key", f"the head commit is unknown: {head_error}"
    if head.result == "unsigned":
        return "signed_other_key", "the head commit is unsigned"
    if head.result == "bad":
        return "signed_other_key", "the head commit's signature does not match it"
    if head.result != "good":
        return "signed_other_key", f"the head commit's signature cannot be checked: {head.reason}"
    same = _same_key(read, head)
    if same:
        return "signed_same_key", ""
    if same is None:
        return "signed_other_key", "the keys cannot be compared"
    return "signed_other_key", f"the head commit was signed by key {head.key}"


def _checkpoint_commit(checkpoint_id: str, cwd: str | None) -> str | None:
    """Return the commit that last wrote the checkpoint, or None if it is not here.

    On the git-refs backend that is the ref's commit. On the v1 branch it is
    the last commit that changed the checkpoint's directory, not the branch
    head, which can be a later commit for another checkpoint.
    """
    try:
        located = locate_checkpoint(checkpoint_id, cwd)
    except EntireCheckpointError:
        return None
    if located is None:
        return None
    backend, commit, prefix = located
    if backend == "git-refs":
        return commit
    out = _git(["log", "-1", "--format=%H", commit, "--", prefix], cwd)
    return (out or "").strip() or None


def check_signatures(
    checkpoint_ids: Iterable[str],
    rev_range: str = "",
    cwd: str | None = None,
    *,
    opener: Callable[..., Any] | None = None,
    offline: bool = False,
    prog: str = "review",
) -> tuple[CheckpointSignature, ...]:
    """Return each checkpoint's signature state, compared with the head commit's key.

    The head commit is picked as ``--ci-checks`` picks it: the pull request's
    head in a pull request job, else the end of *rev_range*, else ``HEAD``.
    In a GitHub Actions job, a signature git cannot check here is checked
    with GitHub's commits API. With *offline*, as in a dry run, GitHub is
    not asked: the reason says so, and a line on stderr too.
    """
    ids = list(dict.fromkeys(checkpoint_ids))
    if not ids:
        return ()
    github, why_not = _github_from_env(opener)
    skipped = offline and github is not None
    if skipped:
        github, why_not = None, "GitHub is not asked in a dry run"
    reader = _Reader(cwd, github, why_not)
    signatures = _check(ids, rev_range, cwd, reader)
    if skipped and reader.not_asked:
        sys.stderr.write(
            f"{prog}: checkpoint signatures that git cannot check here are not checked "
            "with GitHub in a dry run\n"
        )
    return signatures


def _check(
    ids: list[str], rev_range: str, cwd: str | None, reader: _Reader,
) -> tuple[CheckpointSignature, ...]:
    head: _Read | None = None
    head_commit: str | None = None
    head_error = ""
    signatures = []
    for checkpoint_id in ids:
        commit = _checkpoint_commit(checkpoint_id, cwd)
        if commit is None:
            signatures.append(CheckpointSignature(
                checkpoint_id, "not_found", reason="the checkpoint is not in this clone",
            ))
            continue
        read = reader.read(commit)
        key = read.key or None
        if read.result == "unsigned":
            state, reason = "unsigned", ""
        elif read.result == "bad":
            state, reason = "bad_signature", read.reason
        elif read.result != "good":
            state, reason = "signed_unverifiable", read.reason
        else:
            if head is None and not head_error:
                try:
                    head_commit = head_sha(rev_range, cwd or ".")
                    head = reader.read(head_commit)
                except _CIReadError as exc:
                    head_error = str(exc) or "it cannot be resolved"
            state, reason = _against_head(read, head, head_error)
        compared = head_commit if state in ("signed_same_key", "signed_other_key") else None
        signatures.append(CheckpointSignature(
            checkpoint_id, state, commit, key, read.checked_by or None, compared, reason,
        ))
    return tuple(signatures)


def describe_signature(signature: CheckpointSignature, code: Callable[[str], str] = inert) -> str:
    """Return one line about a checkpoint's signature, without a trailing period."""
    where = f"Checkpoint {code(signature.checkpoint_id)}"
    if signature.commit:
        where += f" (commit {code(signature.commit[:_SHORT])})"
    text = f"{where}: {code(signature.state)}"
    key = f"key {code(signature.key)}" if signature.key else "an unknown key"
    by = " (checked by GitHub)" if signature.checked_by == "github" else ""
    if signature.state == "signed_same_key":
        text += f", signed by the head commit's {key}{by}"
    elif signature.state == "signed_other_key":
        text += f", a good signature from {key}{by}, but {signature.reason}"
    elif signature.state == "unsigned":
        text += ", the checkpoint commit has no signature"
    elif signature.reason:
        text += f", {signature.reason}"
    return text


def signature_warnings(
    signatures: Sequence[CheckpointSignature], code: Callable[[str], str] = inert,
) -> list[str]:
    """Return a warning for each checkpoint whose signature does not match its commit."""
    return [
        f"Checkpoint {code(item.checkpoint_id)} changed after it was signed: "
        "its signature does not match its commit."
        for item in signatures if item.state == "bad_signature"
    ]


__all__ = [
    "NOT_GRADED",
    "STATES",
    "CheckpointSignature",
    "check_signatures",
    "describe_signature",
    "signature_warnings",
]
