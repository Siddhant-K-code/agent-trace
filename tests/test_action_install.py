"""Tests for scripts/install-agent-strace.sh, the Action's CLI install step."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from importlib.util import find_spec
from pathlib import Path

try:
    from _planted_modules import plant_modules
except ImportError:  # pragma: no cover - run as a package module
    from tests._planted_modules import plant_modules

ROOT = Path(__file__).parents[1]
SCRIPT = ROOT / "scripts" / "install-agent-strace.sh"

# Stands in for python on PATH. Logs each pip call, which the script makes as
# python -c CODE that runs pip with runpy, fails the first SHIM_PIN_FAILURES
# exact-pin installs, and answers the version query.
PYTHON_SHIM = """#!/bin/sh
if [ "$1" = "-c" ]; then
  case "$2" in
    *run_module*) shift 2; set -- pip "$@" ;;
    *) echo "${SHIM_VERSION:-1.2.3}"; exit 0 ;;
  esac
fi
(IFS='|'; echo "$*") >> "$SHIM_LOG"
case "$*" in
  *agent-strace*==*)
    n=$(cat "$SHIM_COUNT" 2>/dev/null || echo 0)
    n=$((n + 1))
    echo "$n" > "$SHIM_COUNT"
    if [ "$n" -le "${SHIM_PIN_FAILURES:-0}" ]; then
      echo "ERROR: No matching distribution found" >&2
      exit 1
    fi
    ;;
esac
exit 0
"""

PIP = "pip|install|--disable-pip-version-check|"

# A call to python, python3, python3.12 or /usr/bin/python3 with an option.
PYTHON_CALL_RE = re.compile(r"(?<![\w.-])(?:[^\s\"'=(]*/)?python[0-9.]*\s+(?P<flags>-\S*)")
# A word that could start Python another way: quoted, through a variable such
# as $PYTHON_BIN, as py -3, or with its options on the next line.
PYTHON_WORD_RE = re.compile(r"(?i)(?<![\w.-])py(?:thon)?[0-9.]*(?![a-z0-9-])")
# A run: key in action.yml, also as a list item, and its value.
RUN_RE = re.compile(r"(?P<lead>\s*(?:-\s+)?)run:(?:\s+(?P<value>.*))?")
# The one-line run: value of a step that runs one of the Action's scripts.
SCRIPT_RUN_RE = re.compile(r'bash "\$GITHUB_ACTION_PATH/scripts/[\w.-]+\.sh"( [a-z]+)?')


def run_steps(action: str) -> tuple[list[str], list[str]]:
    """Return the lines of action.yml's multi-line run: values, and its one-line values."""
    blocks: list[str] = []
    single: list[str] = []
    indent = None
    for line in action.splitlines():
        if indent is not None:
            if not line.strip() or len(line) - len(line.lstrip()) > indent:
                blocks.append(line)
                continue
            indent = None
        match = RUN_RE.fullmatch(line)
        if not match:
            continue
        value = (match.group("value") or "").strip()
        if value in ("", "|", "|-", "|+", ">", ">-", ">+"):
            # A block or plain multi-line scalar: lines deeper than the key.
            indent = len(match.group("lead"))
        else:
            single.append(value)
    return blocks, single
# The lines that take the working directory off sys.path.
DROP_CWD = 'import sys\nif sys.path and sys.path[0] == "":\n    del sys.path[0]'


@unittest.skipUnless(shutil.which("bash"), "bash is required")
class TestInstallScript(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        shim = bin_dir / "python"
        shim.write_text(PYTHON_SHIM)
        shim.chmod(0o755)
        self.log = self.tmp / "pip.log"
        self.env = {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
            "SHIM_LOG": str(self.log),
            "SHIM_COUNT": str(self.tmp / "count"),
            "AGENT_STRACE_INSTALL_DELAY": "0",
        }

    def checkout(self, ref: str | None) -> Path:
        """Make an Action checkout as the runner lays it out for REF.

        None models `uses: ./`, where the Action path is the workspace.
        """
        if ref is None:
            path = self.tmp / "work" / "repo" / "repo"
        else:
            path = self.tmp / "work" / "_actions" / "Siddhant-K-code" / "agent-trace" / ref
        path.mkdir(parents=True)
        (path / "pyproject.toml").write_text('[project]\nname = "agent-strace"\n')
        return path

    def run_script(self, action_path: Path | str, **env: str) -> subprocess.CompletedProcess:
        full_env = dict(self.env, ACTION_PATH=str(action_path), **env)
        return subprocess.run(
            ["bash", str(SCRIPT)], env=full_env, capture_output=True, text=True, timeout=60,
        )

    def pip_calls(self) -> list[str]:
        if not self.log.exists():
            return []
        return self.log.read_text().splitlines()

    def test_release_tag_installs_exact_version(self):
        result = self.run_script(self.checkout("v0.108.1"), ACTION_REF="v0.108.1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.pip_calls(), [PIP + "agent-strace==0.108.1"])
        self.assertIn("installed from PyPI (Action ref v0.108.1)", result.stdout)

    def test_release_tag_with_extras(self):
        result = self.run_script(self.checkout("v0.108.1"), INSTALL_EXTRAS="openai, anthropic")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.pip_calls(), [PIP + "agent-strace[openai,anthropic]==0.108.1"])

    def test_tag_comes_from_path_not_stale_action_ref(self):
        # Inside composite steps github.action_ref can name a nested action's
        # ref (actions/runner#2473). The checkout path is what decides.
        result = self.run_script(self.checkout("v0.108.1"), ACTION_REF="v5")
        self.assertEqual(self.pip_calls(), [PIP + "agent-strace==0.108.1"])
        self.assertIn("github.action_ref: v5", result.stdout)

    def test_branch_installs_checkout(self):
        path = self.checkout("main")
        result = self.run_script(path, ACTION_REF="main")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.pip_calls(), [PIP + str(path)])
        self.assertIn("installed from the Action checkout (Action ref main)", result.stdout)

    def test_branch_with_slash_installs_checkout(self):
        path = self.checkout("feature/pin")
        result = self.run_script(path)
        self.assertEqual(self.pip_calls(), [PIP + str(path)])
        self.assertIn("Action ref from path: feature/pin", result.stdout)

    def test_sha_installs_checkout(self):
        sha = "e37e73d0c0ffee0123456789abcdef0123456789"
        path = self.checkout(sha)
        result = self.run_script(path, ACTION_REF=sha)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.pip_calls(), [PIP + str(path)])

    def test_non_release_tags_install_checkout(self):
        for ref in ("gha-v1", "v1", "v0.108", "v0.108.1-rc1"):
            with self.subTest(ref=ref):
                self.log.unlink(missing_ok=True)
                path = self.checkout(ref)
                self.run_script(path)
                self.assertEqual(self.pip_calls(), [PIP + str(path)])

    def test_empty_ref_installs_checkout(self):
        # uses: ./ leaves github.action_ref empty and points the Action path
        # at the workspace, outside _actions.
        path = self.checkout(None)
        result = self.run_script(path, ACTION_REF="")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.pip_calls(), [PIP + str(path)])
        self.assertIn("Action ref from path: <none>; github.action_ref: <empty>", result.stdout)

    def test_checkout_install_keeps_extras(self):
        path = self.checkout("main")
        self.run_script(path, INSTALL_EXTRAS="openai")
        self.assertEqual(self.pip_calls(), [PIP + f"{path}[openai]"])

    def test_override_wins_over_ref(self):
        for ref in ("v0.108.1", "main", None):
            with self.subTest(ref=ref):
                self.log.unlink(missing_ok=True)
                result = self.run_script(self.checkout(ref), AGENT_STRACE_VERSION="0.107.0")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.pip_calls(), [PIP + "agent-strace==0.107.0"])
                self.assertIn("installed from PyPI (agent-strace-version input)", result.stdout)

    def test_override_accepts_leading_v(self):
        self.run_script(self.checkout("main"), AGENT_STRACE_VERSION="v0.108.1")
        self.assertEqual(self.pip_calls(), [PIP + "agent-strace==0.108.1"])

    def test_override_does_not_fall_back(self):
        result = self.run_script(
            self.checkout("main"), AGENT_STRACE_VERSION="0.999.0",
            SHIM_PIN_FAILURES="99", AGENT_STRACE_INSTALL_ATTEMPTS="2",
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.pip_calls(), [PIP + "agent-strace==0.999.0"] * 2)
        self.assertIn("not installable from PyPI after 2 attempts", result.stderr)

    def test_rejects_unsafe_inputs(self):
        cases = (
            {"AGENT_STRACE_VERSION": ">=0.1"},
            {"AGENT_STRACE_VERSION": "0.1; rm -rf /"},
            {"AGENT_STRACE_VERSION": "latest"},
            {"INSTALL_EXTRAS": "openai] other-pkg ["},
            {"INSTALL_EXTRAS": "$(id)"},
        )
        for env in cases:
            with self.subTest(env=env):
                self.log.unlink(missing_ok=True)
                path = self.tmp / "work" / "_actions" / "o" / "r" / "v1.0.0"
                path.mkdir(parents=True, exist_ok=True)
                result = self.run_script(path, **env)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(self.pip_calls(), [])
                self.assertIn("::error::", result.stderr)

    def test_pypi_lag_retries_then_succeeds(self):
        result = self.run_script(self.checkout("v0.108.1"), SHIM_PIN_FAILURES="2")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.pip_calls(), [PIP + "agent-strace==0.108.1"] * 3)
        self.assertIn("attempt 3/4", result.stdout)
        self.assertIn("installed from PyPI (Action ref v0.108.1)", result.stdout)

    def test_pypi_lag_falls_back_to_checkout(self):
        path = self.checkout("v0.108.1")
        result = self.run_script(path, SHIM_PIN_FAILURES="99", INSTALL_EXTRAS="openai")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            self.pip_calls(),
            [PIP + "agent-strace[openai]==0.108.1"] * 4 + [PIP + f"{path}[openai]"],
        )
        self.assertIn("::warning::agent-strace==0.108.1 is not on PyPI yet", result.stdout)
        self.assertIn("installed from the Action checkout (Action ref v0.108.1)", result.stdout)

    @unittest.skipUnless(find_spec("pip"), "pip is required")
    def test_pip_and_the_version_query_skip_modules_in_the_checkout(self):
        # uses: ./ runs in the checkout, which could hold a pip/ of its own.
        work = self.tmp / "checkout"
        work.mkdir()
        marker = self.tmp / "imported.log"
        plant_modules(work, marker)
        real = self.tmp / "real"
        real.mkdir()
        (real / "python").write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
        (real / "python").chmod(0o755)
        script = SCRIPT.read_text(encoding="utf-8")
        start = script.index("DROP_CWD='")
        end = script.index("\n}\n", script.index("report() {")) + 3
        # --help stops before install's checks, such as PEP 668's. A usage
        # error exits 2, through runpy too.
        checks = ("pip_install --help || exit 9\n"
                  "pip_install --no-such-option\n[ $? -eq 2 ] || exit 8\n"
                  "report test\n")
        result = subprocess.run(
            ["bash", "-c", script[start:end] + checks],
            cwd=work, env={"PATH": f"{real}{os.pathsep}{os.environ.get('PATH', '')}"},
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(" -m pip install [options]", result.stdout)
        self.assertIn("installed from test", result.stdout)
        self.assertFalse(marker.exists(), marker.read_text() if marker.exists() else "")

    def test_missing_action_path_fails(self):
        result = self.run_script("")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("GITHUB_ACTION_PATH is empty", result.stderr)
        self.assertEqual(self.pip_calls(), [])

    def test_never_falls_back_to_unpinned_pypi(self):
        self.run_script(self.checkout("main"))
        self.run_script(self.checkout("v0.108.1"), SHIM_PIN_FAILURES="99")
        for call in self.pip_calls():
            self.assertNotRegex(call, r"\|agent-strace(\[[^\]]*\])?$")


class TestActionPython(unittest.TestCase):
    """No Python call the Action makes imports modules from the checkout."""

    def sources(self) -> dict[str, list[str]]:
        """The shell the Action runs: each script, and action.yml's run: | blocks."""
        action = (ROOT / "action.yml").read_text(encoding="utf-8")
        names = sorted(set(re.findall(r"\$GITHUB_ACTION_PATH/scripts/([\w.-]+\.sh)", action)))
        self.assertEqual(names, ["install-agent-strace.sh", "pr-evidence.sh",
                                 "resolve-inputs.sh", "team-debt.sh"])
        sources = {name: (ROOT / "scripts" / name).read_text(encoding="utf-8").splitlines()
                   for name in names}
        inline, single = run_steps(action)
        for value in single:
            with self.subTest(run=value):
                self.assertIsNotNone(SCRIPT_RUN_RE.fullmatch(value), value)
        self.assertEqual(len(single), 6)
        self.assertGreater(len(inline), 10)
        sources["action.yml"] = inline
        return sources

    def test_every_python_call_is_isolated(self):
        calls = 0
        for name, lines in self.sources().items():
            text = "\n".join(lines)
            for number, line in enumerate(lines, 1):
                if line.lstrip().startswith("#") or line == "PY":
                    continue
                spans = []
                for match in PYTHON_CALL_RE.finditer(line):
                    calls += 1
                    spans.append(match.span())
                    flags, rest = match.group("flags"), line[match.end():].strip()
                    with self.subTest(file=name, line=number):
                        if flags == "-I":
                            continue
                        # Without -I, the code must start by taking the
                        # working directory off sys.path: as $DROP_CWD for
                        # -c, or as the first lines of a script on stdin.
                        if flags == "-c":
                            self.assertEqual(rest, '"$DROP_CWD', line)
                            self.assertIn(f"\nDROP_CWD='{DROP_CWD}'\n", f"\n{text}\n")
                        else:
                            self.assertEqual(flags, "-", line)
                            self.assertRegex(rest, r"<<'PY'$")
                            self.assertEqual("\n".join(lines[number:number + 3]), DROP_CWD)
                with self.subTest(file=name, line=number, words=True):
                    # Any other python or py word is a call the regex cannot
                    # read, unless the line prints a message.
                    # A heredoc's PY delimiter is not a call.
                    words = PYTHON_WORD_RE.finditer(line.replace("<<'PY'", ""))
                    stray = [word.group() for word in words
                             if not any(a <= word.start() < b for a, b in spans)]
                    if stray:
                        self.assertRegex(line, r"^\s*echo ", line)
                        self.assertNotRegex(line, r"\$\(|`", line)
        self.assertEqual(calls, 13)

    def test_the_guard_reads_every_run_form(self):
        action = textwrap.dedent("""\
            runs:
              steps:
                - run: python3 -c 'import json'
                - run: |
                    python3 -c 'import json'
                - name: Plain
                  run:
                    python3 -c 'import json'
                - name: Folded
                  run: >-
                    python3 -c 'import json'
                - name: Script
                  run: bash "$GITHUB_ACTION_PATH/scripts/pr-evidence.sh" check
                  pre-run: python3 -c 'import json'
            """)
        blocks, single = run_steps(action)
        self.assertEqual([line.strip() for line in blocks], ["python3 -c 'import json'"] * 3)
        self.assertEqual(single, ["python3 -c 'import json'",
                                  'bash "$GITHUB_ACTION_PATH/scripts/pr-evidence.sh" check'])
        self.assertIsNone(SCRIPT_RUN_RE.fullmatch(single[0]))

    def test_the_word_sweep_names(self):
        for word in ('"$PYTHON_BIN" -c', '"$py3" -c', "python_cmd -c", "py -3 -c",
                     '"python3" -c', "python3 \\", "$PYTHON -c", "python3.12"):
            with self.subTest(word=word):
                self.assertIsNotNone(PYTHON_WORD_RE.search(word))
        for text in ("PYTHONPATH=src", "PYTHONSAFEPATH", "foo.py", "runpy", "happy",
                     "pyproject.toml", "mypy"):
            with self.subTest(text=text):
                self.assertIsNone(PYTHON_WORD_RE.search(text))


class TestActionWiring(unittest.TestCase):
    def test_install_step_uses_script_and_env(self):
        action = (ROOT / "action.yml").read_text(encoding="utf-8")
        self.assertIn("  agent-strace-version:\n", action)
        self.assertIn('run: bash "$GITHUB_ACTION_PATH/scripts/install-agent-strace.sh"', action)
        self.assertIn("ACTION_REF: ${{ github.action_ref }}", action)
        self.assertIn("INSTALL_EXTRAS: ${{ inputs.install-extras }}", action)
        self.assertIn("AGENT_STRACE_VERSION: ${{ inputs.agent-strace-version }}", action)
        self.assertNotRegex(action, r"pip install\s+\"?agent-strace")
        self.assertNotIn("\u2014", action)

    def test_no_expressions_inside_run_scripts(self):
        action = (ROOT / "action.yml").read_text(encoding="utf-8")
        for match in re.finditer(r"\n(\s+)run: (\|?)(.*)", action):
            indent, block, first = match.group(1), match.group(2), match.group(3)
            body = [first]
            if block:
                rest = action[match.end():].split("\n")[1:]
                for line in rest:
                    if line.strip() and not line.startswith(indent + "  "):
                        break
                    body.append(line)
            self.assertNotIn("${{", "\n".join(body))

    def test_script_is_executable(self):
        self.assertTrue(os.access(SCRIPT, os.X_OK))

    def test_every_action_is_pinned_to_a_commit(self):
        # Consumers run these steps, so a moved tag would change their builds.
        action = (ROOT / "action.yml").read_text(encoding="utf-8")
        refs = re.findall(r"^\s*(?:-\s+)?uses:\s*['\"]?([^\s'\"]+)", action, re.MULTILINE)
        self.assertGreaterEqual(len(refs), 2)
        for ref in refs:
            with self.subTest(ref=ref):
                self.assertRegex(ref, r"^[^@\s]+@[0-9a-f]{40}$")


class ActionSteps:
    def setUp(self):
        self.action = (ROOT / "action.yml").read_text(encoding="utf-8")

    def step(self, name: str) -> str:
        for block in self.action.split("\n    - name: ")[1:]:
            if block.startswith(name + "\n"):
                return block
        self.fail(f"action.yml has no step named {name!r}")

    def default(self, name: str) -> str:
        match = re.search(
            rf"\n  {re.escape(name)}:\n    description: [^\n]+\n    default: ([^\n]*)\n", self.action,
        )
        self.assertIsNotNone(match, name)
        return match.group(1).strip('"')


class TestResolveInputs(ActionSteps, unittest.TestCase):
    MODE_INPUTS = ("run-eval", "review", "post-pr-comment", "upload-traces", "cognitive-debt-team")

    def resolve(self, config: bool = False, **env: str) -> tuple[subprocess.CompletedProcess, dict]:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            output = work / "output"
            output.touch()
            if config:
                (work / ".agent-evals.yaml").write_text("scorers: []\n")
            full = {
                "PATH": os.environ.get("PATH", ""),
                "GITHUB_OUTPUT": str(output),
                "EVAL_CONFIG": ".agent-evals.yaml",
                "GITHUB_EVENT_NAME": "pull_request",
                "TOKEN_SET": "true",
                **env,
            }
            result = subprocess.run(
                ["bash", str(ROOT / "scripts" / "resolve-inputs.sh")], cwd=work, env=full,
                capture_output=True, text=True, timeout=30,
            )
            pairs = dict(line.split("=", 1) for line in output.read_text().splitlines())
            return result, pairs

    def resolved(self, config: bool = False, **env: str) -> dict:
        result, outputs = self.resolve(config, **env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return outputs

    def test_upload_artifact_steps_share_one_pinned_commit(self):
        refs = set(re.findall(r"uses: actions/upload-artifact@(.+)", self.action))
        self.assertEqual(len(refs), 1, refs)
        # Dependabot writes the full version (# v7.0.2) when it bumps a pin.
        self.assertRegex(refs.pop(), r"^[0-9a-f]{40} # v\d+(\.\d+){0,2}$")

    def test_first_step_resolves_the_mode_inputs(self):
        # The check runs first, so a bad value fails before anything else.
        first = self.action.split("\n  steps:\n    - name: ", 1)[1]
        self.assertTrue(first.startswith("Resolve inputs\n"))
        step = self.step("Resolve inputs")
        self.assertIn("      id: resolve\n", step)
        self.assertIn('run: bash "$GITHUB_ACTION_PATH/scripts/resolve-inputs.sh"', step)
        for env, name in (("RUN_EVAL", "run-eval"), ("EVAL_CONFIG", "config"), ("REVIEW", "review"),
                          ("POST_PR_COMMENT", "post-pr-comment"), ("UPLOAD_TRACES", "upload-traces"),
                          ("COGNITIVE_DEBT_TEAM", "cognitive-debt-team")):
            self.assertIn(f"{env}: ${{{{ inputs.{name} }}}}", step)
        # Only whether a token is set reaches this step, not the token.
        self.assertIn("TOKEN_SET: ${{ inputs.github-token != '' }}", step)
        # Later steps read the resolved values, never the raw inputs.
        for name in self.MODE_INPUTS:
            with self.subTest(name=name):
                self.assertEqual(self.action.count(f"inputs.{name} "), 1)
        self.assertIn("if: ${{ steps.resolve.outputs.run-eval == 'true' }}", self.step("Run evals"))
        self.assertIn("if: ${{ always() && steps.resolve.outputs.upload-traces == 'true' }}",
                      self.step("Upload trace artifacts"))
        for name in ("Prepare PR evidence", "Upload PR evidence", "Reviewability check",
                     "Upload review report"):
            with self.subTest(step=name):
                self.assertIn("if: ${{ always() && steps.resolve.outputs.review == 'true'",
                              self.step(name))
        comment = self.step("Post agent-trace PR comment")
        self.assertIn("steps.resolve.outputs.post-pr-comment == 'true'", comment)
        check = self.step("Reviewability check")
        self.assertIn("REVIEW_POST_COMMENT: ${{ steps.resolve.outputs.post-pr-comment }}", check)
        for name in ("Post agent-trace PR comment", "Reviewability check"):
            with self.subTest(step=name):
                self.assertIn("PR_COMMENT_FAILURE: ${{ steps.resolve.outputs.comment-failure }}",
                              self.step(name))

    def test_defaults_are_review_first(self):
        self.assertEqual(self.default("run-eval"), "auto")
        self.assertEqual(self.default("review"), "true")
        self.assertEqual(self.default("post-pr-comment"), "auto")
        self.assertEqual(self.default("upload-traces"), "auto")
        self.assertEqual(self.default("cognitive-debt-team"), "false")
        self.assertEqual(self.default("cognitive-debt-window"), "30d")
        self.assertEqual(self.default("github-token"), "${{ github.token }}")
        self.assertTrue(self.action.startswith("name: agent-trace review\n"))

    @unittest.skipUnless(shutil.which("bash"), "bash is required")
    def test_all_defaults(self):
        defaults = {
            "RUN_EVAL": self.default("run-eval"),
            "REVIEW": self.default("review"),
            "POST_PR_COMMENT": self.default("post-pr-comment"),
            "UPLOAD_TRACES": self.default("upload-traces"),
            "COGNITIVE_DEBT_TEAM": self.default("cognitive-debt-team"),
        }
        push = self.resolved(GITHUB_EVENT_NAME="push", **defaults)
        self.assertEqual(push, {"run-eval": "false", "review": "true", "post-pr-comment": "false",
                                "comment-failure": "warning", "upload-traces": "false",
                                "team": "false"})
        pull = self.resolved(config=True, **defaults)
        self.assertEqual(pull, {"run-eval": "true", "review": "true", "post-pr-comment": "true",
                                "comment-failure": "warning", "upload-traces": "true",
                                "team": "false"})

    @unittest.skipUnless(shutil.which("bash"), "bash is required")
    def test_team_turns_off_the_eval_review_and_comment(self):
        for value in ("true", "TRUE", "True"):
            with self.subTest(value=value):
                result, out = self.resolve(True, COGNITIVE_DEBT_TEAM=value, RUN_EVAL="true",
                                           POST_PR_COMMENT="true")
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(out, {"run-eval": "false", "review": "false",
                                       "post-pr-comment": "false", "comment-failure": "error",
                                       "upload-traces": "false", "team": "true"})
                self.assertIn("cognitive-debt-team is true, so the eval, the review and the PR "
                              "comment do not run.", result.stdout)
        # An explicit upload still uploads trace-dir.
        out = self.resolved(COGNITIVE_DEBT_TEAM="true", UPLOAD_TRACES="true")
        self.assertEqual((out["upload-traces"], out["team"]), ("true", "true"))
        for value in ("", "false", "FALSE"):
            with self.subTest(value=value):
                out = self.resolved(True, COGNITIVE_DEBT_TEAM=value)
                self.assertEqual((out["review"], out["team"]), ("true", "false"))

    def test_team_steps_run_only_in_team_mode(self):
        team = self.step("Team cognitive debt")
        self.assertIn("      id: team\n", team)
        self.assertIn("if: ${{ steps.resolve.outputs.team == 'true' }}", team)
        self.assertIn('run: bash "$GITHUB_ACTION_PATH/scripts/team-debt.sh"', team)
        for env, name in (("GITHUB_TOKEN", "github-token"), ("AGENT_TRACE_DIR", "trace-dir"),
                          ("COGNITIVE_DEBT_WINDOW", "cognitive-debt-window"),
                          ("REVIEW_FETCH_AGENT_REFS", "review-fetch-agent-refs"),
                          ("REVIEW_AGENT_TRACE_RECORDS", "review-agent-trace-records")):
            self.assertIn(f"{env}: ${{{{ inputs.{name} }}}}", team)
        self.assertEqual(self.action.count("inputs.cognitive-debt-window "), 1)
        upload = self.step("Upload team cognitive debt")
        self.assertIn("if: ${{ always() && steps.resolve.outputs.team == 'true' && "
                      "steps.team.outputs.artifacts-dir != '' }}", upload)
        self.assertIn("continue-on-error: true", upload)
        for name in ("cognitive-debt-json-path", "cognitive-debt-badge-path",
                     "cognitive-debt-status", "artifacts-dir"):
            with self.subTest(output=name):
                value = re.search(rf"\n  {name}:\n    description: [^\n]+\n    value: ([^\n]+)\n",
                                  self.action).group(1)
                self.assertTrue(value.endswith(f" || steps.team.outputs.{name} }}}}"), value)

    @unittest.skipUnless(shutil.which("bash"), "bash is required")
    def test_run_eval(self):
        for value, config, want in (
            ("auto", True, "true"),
            ("auto", False, "false"),
            ("", True, "true"),
            ("", False, "false"),
            ("true", False, "true"),
            ("True", False, "true"),
            ("false", True, "false"),
            ("FALSE", True, "false"),
        ):
            with self.subTest(value=value, config=config):
                self.assertEqual(self.resolved(config, RUN_EVAL=value)["run-eval"], want)

    @unittest.skipUnless(shutil.which("bash"), "bash is required")
    def test_run_eval_auto_needs_a_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "evals.yaml"
            self.assertEqual(self.resolved(RUN_EVAL="auto", EVAL_CONFIG=str(config))["run-eval"], "false")
            config.mkdir()
            self.assertEqual(self.resolved(RUN_EVAL="auto", EVAL_CONFIG=str(config))["run-eval"], "false")
            self.assertEqual(self.resolved(RUN_EVAL="auto", EVAL_CONFIG="")["run-eval"], "false")

    @unittest.skipUnless(shutil.which("bash"), "bash is required")
    def test_review(self):
        for value, want in (("true", "true"), ("", "true"), ("TRUE", "true"),
                            ("false", "false"), ("False", "false")):
            with self.subTest(value=value):
                self.assertEqual(self.resolved(REVIEW=value)["review"], want)

    @unittest.skipUnless(shutil.which("bash"), "bash is required")
    def test_post_pr_comment(self):
        for value, event, token, want, failure in (
            ("auto", "pull_request", "true", "true", "warning"),
            ("auto", "pull_request_target", "true", "true", "warning"),
            ("", "pull_request", "true", "true", "warning"),
            ("auto", "pull_request", "false", "false", "warning"),
            ("auto", "pull_request_target", "false", "false", "warning"),
            ("auto", "push", "true", "false", "warning"),
            ("auto", "workflow_dispatch", "true", "false", "warning"),
            ("auto", "issue_comment", "true", "false", "warning"),
            ("auto", "", "true", "false", "warning"),
            ("true", "push", "false", "true", "error"),
            ("True", "pull_request", "true", "true", "error"),
            ("false", "pull_request", "true", "false", "error"),
        ):
            with self.subTest(value=value, event=event, token=token):
                out = self.resolved(POST_PR_COMMENT=value, GITHUB_EVENT_NAME=event, TOKEN_SET=token)
                self.assertEqual((out["post-pr-comment"], out["comment-failure"]), (want, failure))

    @unittest.skipUnless(shutil.which("bash"), "bash is required")
    def test_upload_traces_follows_the_resolved_eval(self):
        for upload, run_eval, config, want in (
            ("auto", "auto", True, "true"),
            ("auto", "auto", False, "false"),
            ("", "auto", True, "true"),
            ("auto", "true", False, "true"),
            ("auto", "false", True, "false"),
            ("true", "false", False, "true"),
            ("false", "true", True, "false"),
        ):
            with self.subTest(upload=upload, run_eval=run_eval, config=config):
                out = self.resolved(config, UPLOAD_TRACES=upload, RUN_EVAL=run_eval)
                self.assertEqual(out["upload-traces"], want)

    @unittest.skipUnless(shutil.which("bash"), "bash is required")
    def test_unknown_value_fails_and_sets_nothing(self):
        for env, message in (
            ({"RUN_EVAL": "yes"}, "run-eval must be auto, true, or false."),
            ({"REVIEW": "auto"}, "review must be true or false."),
            ({"POST_PR_COMMENT": "on"}, "post-pr-comment must be auto, true, or false."),
            ({"UPLOAD_TRACES": "yes"}, "upload-traces must be auto, true, or false."),
            ({"COGNITIVE_DEBT_TEAM": "auto"}, "cognitive-debt-team must be true or false."),
        ):
            with self.subTest(env=env):
                result, outputs = self.resolve(True, **env)
                self.assertEqual(result.returncode, 2)
                self.assertIn(f"::error::{message}", result.stdout)
                self.assertEqual(outputs, {})
        result, outputs = self.resolve(RUN_EVAL="1", REVIEW="1")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout.count("::error::"), 2)
        self.assertEqual(outputs, {})


@unittest.skipUnless(shutil.which("bash"), "bash is required")
class TestEvalCommentStep(ActionSteps, unittest.TestCase):
    def post(self, failure: str, exit_code: int) -> subprocess.CompletedProcess:
        script = textwrap.dedent(self.step("Post agent-trace PR comment").split("      run: |\n", 1)[1])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            shim = bin_dir / "agent-strace"
            shim.write_text(f"#!/bin/sh\necho posting\nexit {exit_code}\n")
            shim.chmod(0o755)
            session = root / "traces" / "abc"
            session.mkdir(parents=True)
            (session / "meta.json").write_text("{}")
            env = {
                "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
                "PR_COMMENT_TRACE_DIR": str(root / "traces"),
                "PR_COMMENT_FAILURE": failure,
                "PR_HEAD_REPOSITORY": "o/r",
                "PR_BASE_REPOSITORY": "o/r",
            }
            # GitHub runs a bash step as bash -e -o pipefail.
            return subprocess.run(
                ["bash", "-e", "-o", "pipefail", "-c", script], env=env,
                capture_output=True, text=True, timeout=30,
            )

    def test_auto_failure_is_a_warning(self):
        result = self.post("warning", 1)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("::warning::The PR comment was not posted.", result.stdout)

    def test_explicit_failure_fails_the_step(self):
        result = self.post("error", 3)
        self.assertEqual(result.returncode, 3)
        self.assertNotIn("::warning::", result.stdout)

    def test_success_is_quiet(self):
        for failure in ("warning", "error"):
            with self.subTest(failure=failure):
                result = self.post(failure, 0)
                self.assertEqual(result.returncode, 0)
                self.assertNotIn("::", result.stdout)


@unittest.skipUnless(shutil.which("bash"), "bash is required")
class TestImportClaudeActionStep(ActionSteps, unittest.TestCase):
    NAME = "Import Claude Code Action run"

    def run_step(self, exists: bool, exit_code: int = 0) -> tuple[subprocess.CompletedProcess, str]:
        script = textwrap.dedent(self.step(self.NAME).split("      run: |\n", 1)[1])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            calls = root / "calls"
            shim = bin_dir / "agent-strace"
            shim.write_text(f'#!/bin/sh\necho "$@" >> "{calls}"\nexit {exit_code}\n')
            shim.chmod(0o755)
            execution = root / "claude-execution-output.json"
            if exists:
                execution.write_text("[]")
            env = {
                "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
                "AGENT_TRACE_DIR": str(root / "traces"),
                "IMPORT_CLAUDE_ACTION": str(execution),
            }
            result = subprocess.run(
                ["bash", "-e", "-o", "pipefail", "-c", script], env=env,
                capture_output=True, text=True, timeout=30,
            )
            called = calls.read_text() if calls.exists() else ""
            return result, called.replace(str(root), "ROOT")

    def test_imports_the_file_into_the_trace_dir(self):
        result, called = self.run_step(exists=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            called,
            "--trace-dir ROOT/traces import --claude-action ROOT/claude-execution-output.json\n",
        )
        self.assertNotIn("::", result.stdout)

    def test_missing_file_is_a_warning(self):
        result, called = self.run_step(exists=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(called, "")
        self.assertIn("::warning::The import-claude-action file does not exist", result.stdout)

    def test_import_failure_fails_the_step(self):
        result, _ = self.run_step(exists=True, exit_code=1)
        self.assertEqual(result.returncode, 1)

    def test_runs_after_install_and_before_the_eval_and_review(self):
        names = re.findall(r"^    - name: (.+)$", self.action, re.MULTILINE)
        index = names.index(self.NAME)
        self.assertEqual(names[index - 1], "Install agent-trace")
        self.assertLess(index, names.index("Run evals"))
        self.assertLess(index, names.index("Prepare PR evidence"))
        step = self.step(self.NAME)
        self.assertIn("if: ${{ inputs.import-claude-action != '' ", step)
        self.assertIn("IMPORT_CLAUDE_ACTION: ${{ inputs.import-claude-action }}", step)
        self.assertEqual(self.default("import-claude-action"), "")


if __name__ == "__main__":
    unittest.main()
