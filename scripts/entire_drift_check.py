#!/usr/bin/env python3
"""Check that agent-strace still reads the checkpoints an Entire release writes.

    ENTIRE_BIN=/path/to/entire python3 scripts/entire_drift_check.py
    python3 scripts/entire_drift_check.py --entire /path/to/entire --backend refs

For each checkpoint backend (refs, the default since Entire 0.10.0, and the
legacy entire/checkpoints/v1 branch) the script:

1. creates a git repository in a temporary directory with its own HOME, XDG
   directories and git config, and a PATH limited to that Entire binary, git's
   directory and /usr/bin and /bin;
2. runs `entire enable --agent claude-code` with telemetry off;
3. replays tests/fixtures/entire_drift/claude-code-transcript.jsonl, a
   synthetic Claude Code session, through Entire's Claude Code hooks
   (session-start, user-prompt-submit, stop), applies the session's edits and
   commits them, so Entire's git hooks add the Entire-Checkpoint trailer and
   write the checkpoint. No model, account or network is used: telemetry and
   the update check are off, and Entire's optional summaries stay disabled;
4. runs `agent-strace review --entire` and `agent-strace import --entire` on
   the commit and checks that the session was read from the checkpoint.

Exit status: 0 when every backend passes, 1 when Entire's output drifted from
what agent-strace reads, 2 for bad arguments, a missing tool or a work
directory that cannot be created.
POSIX only. See docs/capture-matrix.md#format-drift-check.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any, Optional, Sequence

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "entire_drift" / "claude-code-transcript.jsonl"
BACKENDS = ("refs", "branch")
BRANCH = "feature/word-count"
COMMIT_MESSAGE = "Add word_count helper"
TRAILER = re.compile(r"^Entire-Checkpoint:\s*(\S+)\s*$", re.MULTILINE)
CORE_FINDINGS = ("rationale", "scope", "validation")
# Reader notes that mean the checkpoint was found but not understood, or that
# part of it was dropped. The synthetic session is one agent work session, so
# a skipped or duplicate session is drift too.
DRIFT_NOTES = (
    "no Entire session was read",
    "could not be read",
    "not compact transcript",
    "not in this clone",
    "that are not agent work sessions",
    "whose agent-trace session ID",
)
TIMEOUT = 120

BASELINE = {
    "textkit.py": '"""Small text helpers."""\n\n\ndef shout(text):\n    return text.upper() + "!"\n',
    "tests/test_textkit.py": (
        "import unittest\n\nfrom textkit import shout\n\n\n"
        "class ShoutTest(unittest.TestCase):\n"
        "    def test_shout(self):\n"
        '        self.assertEqual(shout("hi"), "HI!")\n'
    ),
}


class Drift(Exception):
    """Entire's behaviour or output no longer matches what agent-strace reads."""


class SetupError(Exception):
    """The check could not run: bad arguments or a missing tool."""


def run(
    argv: Sequence[str], *, cwd: Path, env: dict[str, str], stdin: Optional[str] = None,
    step: str, check: bool = True,
) -> subprocess.CompletedProcess[str]:
    try:
        # A new session has no controlling terminal, so Entire's git hooks
        # cannot prompt on /dev/tty when the check runs from a shell.
        proc = subprocess.run(
            list(argv), cwd=cwd, env=env, input=stdin, capture_output=True, text=True,
            timeout=TIMEOUT, start_new_session=True,
            **({} if stdin is not None else {"stdin": subprocess.DEVNULL}),
        )
    except subprocess.TimeoutExpired as exc:
        raise Drift(f"{step}: timed out after {TIMEOUT}s") from exc
    if check and proc.returncode != 0:
        raise Drift(
            f"{step}: `{' '.join(argv)}` exited {proc.returncode}\n"
            f"stdout:\n{proc.stdout.strip()}\nstderr:\n{proc.stderr.strip()}"
        )
    return proc


def isolated_env(work: Path, entire: Path, git: str) -> dict[str, str]:
    """An environment that cannot reach the real HOME, git config or agent CLIs."""
    home = work / "home"
    bin_dir = work / "bin"
    for path in (home / ".config", home / ".local" / "share", home / ".local" / "state",
                 home / ".cache", bin_dir):
        path.mkdir(parents=True, exist_ok=True)
    (bin_dir / "entire").symlink_to(entire)
    gitconfig = home / ".gitconfig"
    gitconfig.write_text("", encoding="utf-8")
    path_dirs: list[str] = []
    for entry in (str(bin_dir), os.path.dirname(git), "/usr/bin", "/bin"):
        if entry not in path_dirs:
            path_dirs.append(entry)
    env = {
        key: value for key, value in os.environ.items()
        if key in ("LANG", "LC_ALL", "LC_CTYPE", "TZ", "TMPDIR")
    }
    env.update({
        "PATH": os.pathsep.join(path_dirs),
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_DATA_HOME": str(home / ".local" / "share"),
        "XDG_STATE_HOME": str(home / ".local" / "state"),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "GIT_CONFIG_GLOBAL": str(gitconfig),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        # Entire asks whether to link each commit unless it runs in CI.
        "CI": "1",
        "ENTIRE_TELEMETRY_OPTOUT": "1",
        "ENTIRE_NO_AUTO_UPDATE": "1",
        "DO_NOT_TRACK": "1",
        "AGENT_STRACE_TELEMETRY": "0",
        "PYTHONPATH": str(ROOT / "src"),
    })
    return env


def entire_version(entire: Path, env: dict[str, str], cwd: Path) -> str:
    proc = run([str(entire), "version"], cwd=cwd, env=env, step="entire version")
    first = proc.stdout.strip().splitlines()[0] if proc.stdout.strip() else "unknown"
    return first.removeprefix("Entire CLI ").strip()


def render_fixture(repo: str, session_id: str) -> list[dict[str, Any]]:
    """Fixture records with the repository path and session ID filled in."""

    def fill(value: Any) -> Any:
        if isinstance(value, str):
            return value.replace("__REPO__", repo).replace("__SESSION_ID__", session_id)
        if isinstance(value, list):
            return [fill(item) for item in value]
        if isinstance(value, dict):
            return {key: fill(item) for key, item in value.items()}
        return value

    with FIXTURE.open(encoding="utf-8") as handle:
        return [fill(json.loads(line)) for line in handle if line.strip()]


def write_jsonl(path: Path, records: Sequence[dict[str, Any]]) -> None:
    path.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")


def apply_edits(repo: Path, records: Sequence[dict[str, Any]]) -> list[str]:
    """Apply the session's Edit tool calls to the working tree, as the agent did."""
    touched: list[str] = []
    for record in records:
        if record.get("type") != "assistant":
            continue
        for block in record["message"]["content"]:
            if block.get("type") != "tool_use" or block.get("name") != "Edit":
                continue
            target = Path(block["input"]["file_path"])
            text = target.read_text(encoding="utf-8")
            old, new = block["input"]["old_string"], block["input"]["new_string"]
            if old not in text:
                raise SetupError(f"fixture edit does not match the baseline of {target.name}")
            target.write_text(text.replace(old, new, 1), encoding="utf-8")
            relative = target.relative_to(repo).as_posix()
            if relative not in touched:
                touched.append(relative)
    return touched


def hook(entire: Path, verb: str, payload: dict[str, Any], *, repo: Path, env: dict[str, str]) -> None:
    run(
        [str(entire), "hooks", "claude-code", verb], cwd=repo, env=env,
        stdin=json.dumps(payload), step=f"entire hooks claude-code {verb}",
    )


def agent_strace(args: Sequence[str], *, repo: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return run(
        [sys.executable, "-m", "agent_trace.cli", *args], cwd=repo, env=env,
        step=f"agent-strace {args[2]}", check=False,
    )


def drift_notes(stderr: str) -> list[str]:
    return [line for line in stderr.splitlines() if any(note in line for note in DRIFT_NOTES)]


def check_backend(entire: Path, backend: str, work: Path) -> list[str]:
    """Generate one checkpoint with this backend and read it back. Returns report lines."""
    git = shutil.which("git")
    if git is None:
        raise SetupError("git is not on PATH")
    env = isolated_env(work, entire, git)
    repo = work / "repo"
    repo.mkdir()
    report: list[str] = []

    def git_run(*args: str, step: str) -> str:
        return run([git, *args], cwd=repo, env=env, step=step).stdout.strip()

    git_run("init", "-q", step="git init")
    git_run("symbolic-ref", "HEAD", "refs/heads/main", step="git symbolic-ref")
    for key, value in (("user.name", "Drift Check"), ("user.email", "drift-check@example.invalid"),
                       ("commit.gpgsign", "false"), ("core.autocrlf", "false")):
        git_run("config", key, value, step="git config")
    for name, text in BASELINE.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text, encoding="utf-8")
    git_run("add", "-A", step="git add baseline")
    git_run("commit", "-q", "-m", "Initial textkit", step="git commit baseline")

    run(
        [str(entire), "enable", "--agent", "claude-code", "--telemetry=false",
         "--skip-push-sessions", "--checkpoint-backend", backend],
        cwd=repo, env=env, step=f"entire enable --checkpoint-backend {backend}",
    )
    git_run("add", "-A", step="git add Entire settings")
    git_run("commit", "-q", "-m", "Enable Entire", step="git commit Entire settings")
    git_run("switch", "-q", "-c", BRANCH, step="git switch")
    base = git_run("rev-parse", "HEAD", step="git rev-parse")
    toplevel = git_run("rev-parse", "--show-toplevel", step="git rev-parse --show-toplevel")
    report.append("entire enable: ok")

    # Claude Code keeps transcripts under ~/.claude/projects/<path with - for
    # each non-alphanumeric character>/<session id>.jsonl.
    session_id = str(uuid.uuid4())
    records = render_fixture(toplevel, session_id)
    transcript_dir = Path(env["HOME"]) / ".claude" / "projects" / re.sub(r"[^A-Za-z0-9]", "-", toplevel)
    transcript_dir.mkdir(parents=True)
    transcript = transcript_dir / f"{session_id}.jsonl"
    prompt = records[0]["message"]["content"]
    common = {"session_id": session_id, "transcript_path": str(transcript), "cwd": toplevel}

    write_jsonl(transcript, records[:1])
    hook(entire, "session-start", {**common, "hook_event_name": "SessionStart", "source": "startup"},
         repo=repo, env=env)
    hook(entire, "user-prompt-submit",
         {**common, "hook_event_name": "UserPromptSubmit", "prompt": prompt}, repo=repo, env=env)
    touched = apply_edits(repo, records)
    write_jsonl(transcript, records)
    hook(entire, "stop", {**common, "hook_event_name": "Stop", "stop_hook_active": False},
         repo=repo, env=env)
    report.append("entire hooks claude-code session-start, user-prompt-submit, stop: ok")

    git_run("add", "--", *touched, step="git add session edits")
    git_run("commit", "-q", "-m", COMMIT_MESSAGE, step="git commit session edits")
    message = git_run("log", "-1", "--format=%B", step="git log")
    trailer = TRAILER.search(message)
    if trailer is None:
        raise Drift(
            "prepare-commit-msg did not add an Entire-Checkpoint trailer to the commit\n"
            f"commit message:\n{message}"
        )
    checkpoint_id = trailer.group(1)
    refs = git_run("for-each-ref", "--format=%(refname)", "refs/entire/", "refs/heads/entire/",
                   step="git for-each-ref")
    report.append(f"commit trailer: Entire-Checkpoint: {checkpoint_id}")
    report.append("checkpoint refs: " + (", ".join(refs.splitlines()) or "none"))
    rev_range = f"{base}..HEAD"

    review_dir, import_dir = work / "review-traces", work / "import-traces"
    review = agent_strace(
        ["--trace-dir", str(review_dir), "review", "--entire", "--commits", rev_range,
         "--format", "json"], repo=repo, env=env,
    )
    problems = drift_notes(review.stderr)
    if problems or review.returncode not in (0, 1):
        raise Drift(
            f"agent-strace review --entire exited {review.returncode}\n"
            + "\n".join(problems or [review.stderr.strip()])
            + f"\ncheckpoint refs: {refs or 'none'}"
        )
    try:
        data = json.loads(review.stdout)
    except ValueError as exc:
        raise Drift(f"agent-strace review --entire printed no JSON report: {exc}") from exc
    sessions = data.get("sessions") or []
    if not sessions:
        raise Drift("agent-strace review --entire read no session from the checkpoint")
    links = sorted({str(session.get("link")) for session in sessions})
    if links != ["entire_checkpoint"]:
        raise Drift(f"review sessions are linked by {', '.join(links)}, not entire_checkpoint")
    statuses = {finding.get("name"): finding.get("status") for finding in data.get("findings", [])}
    core = {name: statuses.get(name, "missing") for name in CORE_FINDINGS}
    report.append(
        f"review: result={data.get('result')} sessions={len(sessions)} link=entire_checkpoint "
        + " ".join(f"{name}={status}" for name, status in core.items())
    )
    if all(status in ("inconclusive", "missing") for status in core.values()):
        raise Drift(
            "review found rationale, scope and validation all inconclusive: the checkpoint's "
            "prompt and transcript were not understood"
        )

    imported = agent_strace(
        ["--trace-dir", str(import_dir), "import", "--entire", "--commits", rev_range],
        repo=repo, env=env,
    )
    problems = drift_notes(imported.stderr)
    if problems or imported.returncode != 0:
        raise Drift(
            f"agent-strace import --entire exited {imported.returncode}\n"
            + "\n".join(problems or [imported.stderr.strip()])
        )
    event_files = sorted(import_dir.glob("*/events.ndjson"))
    if len(event_files) != 1:
        raise Drift(f"agent-strace import --entire stored {len(event_files)} sessions, expected 1")
    tools: set[str] = set()
    kinds: set[str] = set()
    with event_files[0].open(encoding="utf-8") as handle:
        for line in handle:
            event = json.loads(line)
            kinds.add(event.get("event_type", ""))
            if event.get("event_type") == "tool_call":
                tools.add(str((event.get("data") or {}).get("tool_name")))
    missing = [name for name in ("Read", "Edit", "Bash") if name not in tools]
    if "user_prompt" not in kinds or missing:
        raise Drift(
            "the imported session lost transcript content: "
            f"user_prompt {'present' if 'user_prompt' in kinds else 'missing'}, "
            f"tool calls missing: {', '.join(missing) or 'none'}"
        )
    summary = next(
        (line for line in (imported.stdout + imported.stderr).splitlines() if line.startswith("Imported")),
        f"stored {len(event_files)} session",
    )
    report.append(f"import: {summary}; tool calls: {', '.join(sorted(tools))}")
    return report


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--entire", default=os.environ.get("ENTIRE_BIN") or shutil.which("entire"),
                        help="the Entire binary to check (default: $ENTIRE_BIN, then entire on PATH)")
    parser.add_argument("--backend", choices=(*BACKENDS, "all"), default="all",
                        help="checkpoint backend to check (default: all)")
    parser.add_argument("--work-dir", help="where to create the temporary repositories "
                        "(default: the system temporary directory, honouring TMPDIR)")
    parser.add_argument("--keep", action="store_true", help="keep the temporary repositories")
    args = parser.parse_args(argv)

    if sys.version_info < (3, 10):
        print("entire drift check: needs Python 3.10 or newer", file=sys.stderr)
        return 2
    if os.name != "posix":
        print("entire drift check: runs on Linux and macOS only", file=sys.stderr)
        return 2
    if not args.entire:
        print("entire drift check: no Entire binary; pass --entire or set ENTIRE_BIN", file=sys.stderr)
        return 2
    if not os.path.isfile(args.entire) or not os.access(args.entire, os.X_OK):
        print(f"entire drift check: {args.entire} is not an executable file", file=sys.stderr)
        return 2
    entire = Path(args.entire).resolve()
    backends = BACKENDS if args.backend == "all" else (args.backend,)

    try:
        root = Path(tempfile.mkdtemp(prefix="entire-drift-", dir=args.work_dir)).resolve()
    except OSError as exc:
        print(f"entire drift check: cannot create a temporary directory: {exc}", file=sys.stderr)
        print("\nresult: error")
        return 2
    status = 0
    try:
        probe = root / "probe"
        probe.mkdir()
        version = entire_version(entire, isolated_env(probe, entire, shutil.which("git") or "/usr/bin/git"), probe)
        print(f"Entire drift check: Entire {version}, backends: {', '.join(backends)}")
        for backend in backends:
            print(f"\n[{backend}]")
            work = root / backend
            work.mkdir()
            try:
                for line in check_backend(entire, backend, work):
                    print(f"  {line}")
            except Drift as exc:
                status = 1
                detail = str(exc).replace("\n", "\n    ")
                print(f"  DRIFT: Entire {version}, {backend} backend: {detail}")
                continue
            print(f"  PASS: Entire {version}, {backend} backend")
    except (SetupError, OSError) as exc:
        print(f"entire drift check: {exc}", file=sys.stderr)
        status = 2
    except Drift as exc:
        print(f"DRIFT: {exc}")
        status = 1
    finally:
        if args.keep:
            print(f"\nkept {root}")
        else:
            shutil.rmtree(root, ignore_errors=True)
    print("\nresult: " + ("pass" if status == 0 else "drift" if status == 1 else "error"))
    return status


if __name__ == "__main__":
    sys.exit(main())
