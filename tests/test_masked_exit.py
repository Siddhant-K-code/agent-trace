"""Tests for the masked-exit-code and unread-pass-claim lint rules (Issue #790)."""

from __future__ import annotations

import io
import json
import tempfile
import time
import unittest
from argparse import Namespace
from contextlib import redirect_stdout
from pathlib import Path

from agent_trace.event_data import NonObjectEventDataError
from agent_trace.lint import DEFAULT_CONFIG, LintLevel, _load_config, cmd_lint, lint_session
from agent_trace.masked_exit import (
    DEFAULT_RUNNERS,
    MaskedRun,
    background_task_id,
    call_command,
    claims_pass,
    masked_run,
    notices,
    reads_output,
    rule_masked_exit_code,
    rule_unread_pass_claim,
    runner_words,
    runs_tests,
)
from agent_trace.compaction import _behavior_metrics
from agent_trace.models import EventType, SessionMeta, TraceEvent
from agent_trace.store import TraceStore

try:
    import _no_telemetry  # noqa: F401
except ImportError:  # pragma: no cover - package-style test discovery
    from tests import _no_telemetry  # noqa: F401


RUNNERS = runner_words({})
COMMAND = "python3 -m pytest -q 2>&1 | tail -5"
TASK = "b9ku1s6m2"
OUTPUT = "/private/tmp/claude-501/-work-agent-trace/tasks/b9ku1s6m2.output"
SECOND = "/private/tmp/claude-501/x/tasks/t2.output"
CLAIM = "Full test suite completed successfully: `python3 -m pytest -q` exited 0."


def _ev(event_type: EventType, **data) -> TraceEvent:
    return TraceEvent(event_type=event_type, timestamp=1.0, session_id="s1", data=data)


def _bash(command, tool_use_id: str, tool: str = "Bash") -> TraceEvent:
    return _ev(EventType.TOOL_CALL, tool_name=tool, arguments={"command": command},
               tool_use_id=tool_use_id)


def _result(tool_use_id: str, result: str, tool: str = "Bash") -> TraceEvent:
    return _ev(EventType.TOOL_RESULT, tool_name=tool, result=result, tool_use_id=tool_use_id)


def _read(path: str, tool_use_id: str) -> TraceEvent:
    return _ev(EventType.TOOL_CALL, tool_name="Read", arguments={"file_path": path},
               tool_use_id=tool_use_id)


def _background(tool_use_id: str = "call-55", task: str = TASK) -> TraceEvent:
    return _result(tool_use_id, json.dumps(
        {"stdout": "", "backgroundTaskId": task, "timedOutAfterMs": 120000},
        separators=(",", ":"),
    ))


def _notice(task: str = TASK, output: str = OUTPUT, command: str = COMMAND,
            code: int = 0, status: str = "completed") -> str:
    return (
        "<task-notification>\n"
        f"<task-id>{task}</task-id>\n"
        f"<output-file>{output}</output-file>\n"
        f"<status>{status}</status>\n"
        f'<summary>Background command "{command}" completed (exit code {code})</summary>\n'
        "</task-notification>\n"
        f"Read the output file to retrieve the result: {output}"
    )


def _say(text: str) -> TraceEvent:
    return _ev(EventType.ASSISTANT_RESPONSE, text=text)


def _prompt(text: str) -> TraceEvent:
    return _ev(EventType.USER_PROMPT, prompt=text)


def _filler() -> list[TraceEvent]:
    """Events 1-54: a session start, the task, then 26 file reads and results."""
    events = [_ev(EventType.SESSION_START, cwd="/work/agent-trace"), _prompt("Fix issue 42.")]
    for n in range(26):
        events.append(_read(f"/work/agent-trace/src/file_{n}.py", f"read-{n}"))
        events.append(_result(f"read-{n}", "contents", tool="Read"))
    return events


def _issue_session(claim: str = CLAIM) -> list[TraceEvent]:
    """The session in issue #790, at the same 1-based event positions."""
    events = _filler()
    events += [
        _bash(COMMAND, "call-55"),                          # 55
        _background("call-55"),                             # 56
        _read(OUTPUT, "call-57"),                           # 57
        _result("call-57", "", tool="Read"),                # 58
        _say("I changed the parser to accept empty input."),  # 59
        _prompt(_notice()),                                 # 60
        _say(claim),                                        # 61
        _ev(EventType.SESSION_END),                         # 62
    ]
    assert len(events) == 62
    return events


def _store(case: unittest.TestCase, events: list[TraceEvent]) -> tuple[TraceStore, str]:
    tmp = tempfile.TemporaryDirectory()
    case.addCleanup(tmp.cleanup)
    store = TraceStore(Path(tmp.name))
    session_id = store.create_session(SessionMeta(agent_name="claude", command="claude")).name
    for event in events:
        event.session_id = session_id
        store.append_event(session_id, event)
    return store, session_id


def _cfg(rule: str, **overrides) -> dict:
    return {**DEFAULT_CONFIG[rule], **overrides}


class TestMaskedRun(unittest.TestCase):
    def check(self, command: str) -> MaskedRun | None:
        return masked_run(command, RUNNERS)

    def test_runner_piped_into_tail_is_masked(self):
        self.assertEqual(self.check(COMMAND), MaskedRun("python -m pytest", "tail"))

    def test_runners_from_the_issue(self):
        for command, runner in [
            ("pytest -q | tail -5", "pytest"),
            ("python -m unittest discover -s tests 2>&1 | tail -3", "python -m unittest"),
            ("npm test 2>&1 | tail -20", "npm test"),
            ("pnpm test | head", "pnpm test"),
            ("yarn test | tail", "yarn test"),
            ("go test ./... | grep -v ok", "go test"),
            ("cargo test 2>&1 | tail", "cargo test"),
            ("jest --ci | tail", "jest"),
            ("vitest run | tail", "vitest"),
            ("make test | tail", "make test"),
        ]:
            with self.subTest(command=command):
                self.assertEqual(self.check(command).runner, runner)

    def test_pipe_forms(self):
        self.assertEqual(self.check("pytest |& tail").last, "tail")
        self.assertEqual(self.check("pytest -q |\n  tail -3").last, "tail")
        self.assertEqual(self.check("pytest | tee log.txt | tail").last, "tail")
        self.assertEqual(self.check("cd repo && pytest -q 2>&1 | tail -5; echo done").last, "tail")
        self.assertEqual(self.check("pytest -q 2>&1 >/dev/null | head").last, "head")

    def test_prefixes_and_paths(self):
        for command in [
            "FOO=1 pytest | tail",
            "uv run pytest | tail",
            "env CI=1 uv run python -m pytest | tail",
            "timeout 600 pytest | tail",
            "timeout -k 5 600 pytest | tail",
            ".venv/bin/pytest | tail",
            "/usr/bin/python3.12 -m pytest | tail",
            "npx jest | tail",
            "time pytest | tail",
        ]:
            with self.subTest(command=command):
                self.assertIsNotNone(self.check(command))

    def test_not_masked(self):
        for command in [
            "pytest -q",
            "pytest -q > out.txt 2>&1; tail out.txt",
            "cat list | pytest",
            "echo pytest | tail",
            "grep -r pytest . | head",
            "pytest || true | tail",
            "set -o pipefail; pytest -q | tail -5",
            "set -euo pipefail\npytest | tail",
            "pytest | tail; exit ${PIPESTATUS[0]}",
            "setopt pipefail; pytest | tail",
            "pytest | tail; echo $pipestatus",
            "",
        ]:
            with self.subTest(command=command):
                self.assertIsNone(self.check(command))

    def test_groups_and_compound_commands(self):
        for command, runner, last in [
            ("(cd sub && python -m pytest -q 2>&1) | tail -5", "python -m pytest", "tail"),
            ("{ pytest -q; } | tail", "pytest", "tail"),
            ("{ pytest -q; echo done; } 2>&1 | tail -3", "pytest", "tail"),
            ("for f in tests/*.py; do python -m pytest $f | tail -1; done", "python -m pytest", "tail"),
            ("if pytest | tail; then echo ok; fi", "pytest", "tail"),
            ("while true; do pytest | tail; done", "pytest", "tail"),
            ("! pytest | tail", "pytest", "tail"),
            ("pytest |(tail)", "pytest", ""),
            ("pytest >| out.txt | tail", "pytest", "tail"),
            ("out=$(pytest | tail -1); echo $out", "pytest", "tail"),
            ("(pytest | tail) && echo ok", "pytest", "tail"),
        ]:
            with self.subTest(command=command):
                self.assertEqual(self.check(command), MaskedRun(runner, last))
        for command in ["pytest >| out.txt", "(pytest) && echo ok", "(cd sub && pytest -q)",
                        "{ pytest; } > log", "echo $(pytest) > x"]:
            with self.subTest(command=command):
                self.assertIsNone(self.check(command))

    def test_guards_must_turn_pipefail_on(self):
        for command in [
            "python -m pytest -q 2>&1 | tail -5 # pipefail not set",
            "pytest tests/test_pipefail_cases.py | tail",
            "git log --grep pipefail; pytest | tail",
            "set +o pipefail; pytest | tail",
            "pytest -o pipefail | tail",
            "cat <<EOF > notes\nset -o pipefail\nEOF\npytest | tail",
        ]:
            with self.subTest(command=command):
                self.assertIsNotNone(self.check(command))
        for command in [
            "set -o pipefail && pytest | tail",
            "set -e -u -o pipefail\npytest | tail",
            "setopt PIPE_FAIL; pytest | tail",
            "bash -o pipefail -c 'pytest | tail'",
            'pytest | tail; echo "${PIPESTATUS[0]}"',
            "pytest | tail; test $pipestatus[1] = 0",
            "{ set -o pipefail; pytest | tail; }",
        ]:
            with self.subTest(command=command):
                self.assertIsNone(self.check(command))

    def test_more_wrappers_paths_and_options(self):
        for command in [
            "./.venv/bin/pytest | tail",
            "./venv/bin/python -m pytest | tail",
            "./node_modules/.bin/jest | tail",
            "python -u -m pytest | tail",
            "python -X dev -m pytest | tail",
            "env -u CI pytest | tail",
            "uv run --with pytest-cov pytest | tail",
            "npx --yes jest | tail",
            "sudo -E pytest | tail",
            "nohup pytest | tail",
            "stdbuf -oL pytest | tail",
            "xvfb-run -a npm test | tail",
            "make -C web test | tail",
            "npm --prefix web test | tail",
            "npm t | tail",
            "cargo +nightly test | tail",
            "fish -c 'pytest | tail'",
        ]:
            with self.subTest(command=command):
                self.assertIsNotNone(self.check(command))

    def test_compound_commands_piped_whole(self):
        for command in [
            "for f in a b; do pytest $f; done 2>&1 | tail -20",
            "if true; then pytest; fi | tail",
            "while read f; do pytest $f; done < list | tail",
            "until false; do pytest; done | tail",
            "select f in a b; do pytest; done | tail",
            "case $x in a) pytest;; esac | tail",
            "time (pytest) | tail",
            "time { pytest; } | tail",
        ]:
            with self.subTest(command=command):
                self.assertEqual(self.check(command), MaskedRun("pytest", "tail"))

    def test_function_bodies_and_case_items(self):
        for command in [
            "f() { pytest | tail; }; f",
            "function f { pytest | tail; }",
            "function f() { pytest | tail; }",
            "case $x in (a) pytest|tail;; esac",
            "case $x in a|b) pytest | tail ;; *) echo ;; esac",
            "x=$(case $y in a) pytest | tail;; esac)",
            'out="$(pytest -q 2>&1 | tail -5)"; echo "$out"',
            'echo "result: $(pytest | tail -1)"',
            'echo "$(echo "$(pytest | tail)")"',
            'echo "`pytest | tail -1`"',
            "out=`pytest | tail -1`",
            'echo "$(cat <<EOF\nx\nEOF\n)" "$(pytest | tail)"',
            'jq . <<< "$(pytest -q | tail -1)"',
            'grep x <<< "$y"\necho "$(pytest | tail)"',
            "grep x <<< '$y'\necho \"$(pytest | tail)\"",
            '((x=1<<2))\necho "$(pytest | tail)"',
            'let x=1<<2\necho "$(pytest | tail)"',
            "cat <<'EOF'\r\nbody\r\nEOF\r\necho \"$(pytest | tail)\"",
            "coproc T { pytest | tail; }",
            "coproc pytest | tail",
            "coproc { pytest | tail; }",
        ]:
            with self.subTest(command=command):
                self.assertEqual(self.check(command), MaskedRun("pytest", "tail"))
        for command in [
            "case $x in pytest|go) echo hi;; esac",   # a pattern, not a pipe
            "for pytest in a b; do echo $pytest; done | tail",
            "if pytest; then echo ok; fi",
            "{ echo } | tail",                       # } is echo's argument here
            'echo "$(pytest)" | tail',               # the substitution is not piped
            "git commit -m 'Run `pytest -q | tail -5` in CI'",
            'git commit -m "Run \\`pytest -q | tail -5\\` in CI"',
            "echo '$(pytest | tail)'",
            'echo "\\$(pytest | tail)"',
            "echo $'$(pytest | tail)'",
            "git commit -m \"$(cat <<'EOF'\nRun `pytest | tail` first; don't skip (it)\nEOF\n)\"",
            "echo hi # \"$(pytest | tail)\"",
            'echo "price: $5 (tax) | total"',
        ]:
            with self.subTest(command=command):
                self.assertIsNone(self.check(command))

    def test_unbalanced_and_deep_input_does_not_raise(self):
        for command in ["( pytest | tail", "{ pytest | tail", "if pytest | tail", ") | tail",
                        "} pytest | tail", "esac; pytest | tail", "case", "case x in a)",
                        "f() ", "$((1 + 2)) | tail", "(" * 500 + "pytest | tail" + ")" * 500]:
            with self.subTest(command=command[:40]):
                self.check(command)
        self.assertIsNotNone(self.check("( pytest | tail"))

    def test_parsing_is_linear(self):
        started = time.monotonic()
        for command in ['"$(' * 20_000 + "pytest | tail", '"' + "`x`" * 20_000 + '"',
                        "'" * 20_000 + "$(pytest | tail)", "<<EOF " * 20_000,
                        '"' + "$(pytest)" * 20_000 + '"',"{ " * 20_000 + "pytest | tail", "{ echo " + "} " * 20_000,
                        "env " * 20_000 + "pytest | tail", "if " * 20_000 + "pytest | tail",
                        "f() " * 20_000, "$(" * 20_000]:
            self.check(command)
        self.assertLess(time.monotonic() - started, 10.0)

    def test_commands_that_run_no_tests(self):
        for command in ["pytest --collect-only | wc -l", "pytest --co -q | tail",
                        "command -v pytest | head", "command -V jest | head",
                        "pytest --version | head", "jest --listTests | wc -l",
                        "go test -list . | head"]:
            with self.subTest(command=command):
                self.assertIsNone(self.check(command))

    def test_runs_tests(self):
        self.assertTrue(runs_tests("set -o pipefail; pytest | tail", RUNNERS))
        self.assertTrue(runs_tests('out="$(pytest -q)"', RUNNERS))
        self.assertFalse(runs_tests("git commit -m 'Fix parser; `pytest -q` passes'", RUNNERS))
        self.assertFalse(runs_tests('git commit -m "Fix parser; \\`pytest -q\\` passes"', RUNNERS))
        self.assertTrue(runs_tests('grep -q ok <<< "$s"\nout="$(python -m pytest -q 2>&1)"', RUNNERS))
        self.assertTrue(runs_tests("cd x && (npm test)", RUNNERS))
        self.assertFalse(runs_tests("ruff check src | tail", RUNNERS))

    def test_shell_script_is_read(self):
        self.assertEqual(self.check("bash -lc 'pytest -q | tail -5'").runner, "pytest")
        self.assertIsNone(self.check("bash -o pipefail -c 'pytest | tail'"))
        self.assertIsNone(self.check("bash -c 'pytest -q'"))

    def test_list_command_gives_its_script(self):
        for key in ("command", "cmd"):
            with self.subTest(key=key):
                call = _ev(EventType.TOOL_CALL, tool_name="shell",
                           arguments={key: ["bash", "-lc", "pytest -q | tail -5"]})
                self.assertEqual(call_command(call), "pytest -q | tail -5")
                finding, = rule_masked_exit_code([call], _cfg("masked-exit-code"))
                self.assertEqual(finding.line_start, 1)

    def test_last_command_name_is_plain_or_left_out(self):
        self.assertEqual(self.check("pytest | $PAGER").last, "")

    def test_configured_runners_replace_the_defaults(self):
        runners = runner_words({"runners": ["./run-tests.sh", "python -m nose2"]})
        self.assertEqual(masked_run("./run-tests.sh | tail", runners).runner, "./run-tests.sh")
        self.assertEqual(masked_run("python3 -m nose2 | tail", runners).runner, "python -m nose2")
        self.assertIsNone(masked_run("pytest | tail", runners))

    def test_configured_path_matches_that_path(self):
        runners = runner_words({"runners": ["scripts/test.sh"]})
        for command in ["scripts/test.sh | tail", "./scripts/test.sh | tail",
                        "/work/repo/scripts/test.sh | tail", "bash scripts/test.sh | tail"]:
            with self.subTest(command=command):
                found = masked_run(command, runners)
                if command.startswith("bash "):
                    self.assertIsNone(found)  # bash is the command, not the script
                else:
                    self.assertEqual(found.runner, "scripts/test.sh")
        self.assertIsNone(masked_run("other/test.sh | tail", runners))
        self.assertIsNone(masked_run("test.sh | tail", runners))

    def test_invalid_runners_raise(self):
        for value in ["pytest", [""], [1], None, {"pytest": True}]:
            with self.subTest(value=value):
                with self.assertRaises(TypeError):
                    runner_words({"runners": value})

    def test_defaults_cover_the_issue_list(self):
        for runner in ["pytest", "python -m pytest", "python -m unittest", "npm test",
                       "pnpm test", "yarn test", "go test", "cargo test", "jest", "vitest",
                       "make test"]:
            self.assertIn(runner, DEFAULT_RUNNERS)


class TestBackgroundAndNotices(unittest.TestCase):
    def test_background_task_id(self):
        self.assertEqual(background_task_id(_background()), TASK)
        self.assertEqual(background_task_id(_result(
            "x", "Command running in background with ID: abc123. Output is being written to: f")),
            "abc123")
        self.assertEqual(background_task_id(_ev(
            EventType.TOOL_RESULT, result={"backgroundTaskId": "dict1"})), "dict1")
        self.assertEqual(background_task_id(_result("x", '{"stdout":"3 passed"}')), "")
        self.assertEqual(background_task_id(_ev(
            EventType.TOOL_RESULT, result='{"backgroundTaskId":"bad id;rm"}')), "")

    def test_a_foreground_run_that_prints_the_key_is_not_background(self):
        printed = json.dumps({"stdout": '{"backgroundTaskId": "x1"}\n3 passed', "stderr": ""})
        self.assertEqual(background_task_id(_result("x", printed)), "")
        cut = '{"stdout":"' + "." * 990 + '","backgroundTaskId":"x1"... (truncated)'
        self.assertEqual(background_task_id(_result("x", cut)), "")
        legacy = str({"stdout": "", "backgroundTaskId": "py1"})
        self.assertEqual(background_task_id(_result("x", legacy)), "py1")

    def test_deeply_nested_output_is_not_an_error(self):
        # json raises RecursionError, not ValueError, on Python 3.10 and 3.11.
        for depth in (997, 40_000):
            nested = '{"a":' + "[" * depth + "]" * depth + "}"
            with self.subTest(depth=depth):
                self.assertEqual(background_task_id(_result("x", nested)), "")

    def test_notices(self):
        found = notices("text " + _notice() + "\n" + _notice(task="t2", code=1))
        self.assertEqual(len(found), 2)
        self.assertEqual((found[0].task_id, found[0].output_file), (TASK, OUTPUT))
        self.assertEqual(found[0].command, COMMAND)
        self.assertTrue(found[0].exit_zero)
        self.assertFalse(found[1].exit_zero)
        self.assertEqual(notices("no notice here"), [])

    def test_notice_parsing_is_linear_and_bounded(self):
        started = time.monotonic()
        self.assertEqual(notices("<task-notification>" * 8000), [])
        self.assertEqual(len(notices(_notice() * 150)), 100)
        self.assertLess(time.monotonic() - started, 10.0)

    def test_reads_output(self):
        notice = notices(_notice())[0]
        self.assertTrue(reads_output(_read(OUTPUT, "r"), notice))
        self.assertTrue(reads_output(_read(OUTPUT.replace("/private", "", 1), "r"), notice))
        self.assertTrue(reads_output(_bash(f"tail -50 {OUTPUT}", "b"), notice))
        self.assertTrue(reads_output(_bash("cat tasks/b9ku1s6m2.output", "b"), notice))
        self.assertTrue(reads_output(_ev(EventType.TOOL_CALL, tool_name="Grep",
                                         arguments={"pattern": "failed", "path": OUTPUT}), notice))
        self.assertTrue(reads_output(_ev(EventType.TOOL_CALL, tool_name="TaskOutput",
                                         arguments={"task_id": TASK, "block": True}), notice))
        self.assertTrue(reads_output(_ev(EventType.TOOL_CALL, tool_name="BashOutput",
                                         arguments={"bash_id": TASK}), notice))
        self.assertFalse(reads_output(_ev(EventType.TOOL_CALL, tool_name="TaskOutput",
                                          arguments={"task_id": "other"}), notice))
        self.assertFalse(reads_output(_read("/work/agent-trace/src/parser.py", "r"), notice))
        self.assertFalse(reads_output(_bash("python3 -m pytest -q 2>&1 | tail -5", "b"), notice))


class TestClaimsPass(unittest.TestCase):
    def test_claims(self):
        for text in [
            CLAIM,
            "All tests passed.",
            "The full suite passes.",
            "Tests succeeded (exit code 0).",
            "The background run completed with exit code 0.",
            "Done. No failures, all passed.",
            "Fixed the failing parser test. All 5600 tests passed.",
            "No regressions: the suite passed.",
            "- pytest: exit status 0",
            "All tests pass.",
            "All tests pass now.",
            "Fixed the 3 failing tests. All 5600 tests passed.",
            "Fixed 2 type errors; the full suite passed (exit code 0).",
            "All tests passed. I did not review the docs changes.",
            "Done. Full suite: exit code 0. I didn't open a PR.",
            "The full test suite is green.",
            "Done, the suite completed cleanly.",
            "All tests passed (previously 3 tests failed).",
            "Previously 3 tests failed; now all tests pass.",
            "The suite ran successfully.",
            "pytest succeeded.",
            "Everything is green.",
            "Attestation failed to upload. All tests passed.",
            "The latest build failed on lint. All tests passed.",
        ]:
            with self.subTest(text=text):
                self.assertTrue(claims_pass(text))

    def test_not_claims(self):
        for text in [
            "The background test run completed; it exited 0, but I never read its output.",
            "It exited 0, but that is tail's exit code, so I don't know if the tests passed.",
            "3 failed, 5597 passed, 20 skipped.",
            "The suite exited 0, yet 2 tests failed.",
            "The tests should pass now.",
            "Did the tests pass?",
            "Summary of the change: the parser now accepts empty input.",
            "I haven't checked the output yet.",
            "The tests are not passing yet.",
            "Let me check whether the tests passed.",
            "I'll rerun the suite to make sure everything passes.",
            "Now let me confirm the suite succeeded by reading the output.",
            "test_parser failed. All other tests passed.",
            "FAILED tests/test_parser.py::test_empty - AssertionError. 5599 passed.",
            "The parser now handles it when you pass an empty list.",
            "The command passed type checking but the tests broke.",
            "Committed the fix successfully.",
            "The file was written successfully.",
            "The migration succeeded.",
            "The script runs successfully now.",
            "pytest failed. Everything else passed.",
            "unittest errored. All other checks passed.",
            "jest failed. The other suites passed.",
            "Attestation failed to upload; I retried it.",
            "",
            None,
        ]:
            with self.subTest(text=text):
                self.assertFalse(claims_pass(text))


class TestClaimsPassIsLinear(unittest.TestCase):
    def test_long_whitespace_runs(self):
        started = time.monotonic()
        for text in ["failed" + " " * 160_000 + "0", "1" + " " * 160_000 + "x",
                     "fixed " * 30_000 + "passed.", "test" * 50_000 + " failed",
                     "test." * 20_000, "test-" * 20_000, "test failed " * 9_000,
                     ("a" * 399 + " failed ") * 200]:
            claims_pass(text)
        self.assertLess(time.monotonic() - started, 10.0)


class TestRuleMaskedExitCode(unittest.TestCase):
    def test_issue_session(self):
        results = rule_masked_exit_code(_issue_session(), _cfg("masked-exit-code"))
        self.assertEqual(len(results), 1)
        finding = results[0]
        self.assertEqual((finding.rule, finding.level, finding.line_start),
                         ("masked-exit-code", LintLevel.WARN, 55))
        self.assertIn("`python -m pytest` piped into `tail`", finding.message)
        self.assertIn("the exit code is `tail`'s, not the test runner's", finding.message)
        self.assertIn(f"background (task {TASK})", finding.message)

    def test_foreground_run_does_not_mention_the_background(self):
        events = [_bash("pytest | tail", "a"), _result("a", '{"stdout":"3 passed"}')]
        finding, = rule_masked_exit_code(events, _cfg("masked-exit-code"))
        self.assertNotIn("background", finding.message)

    def test_one_finding_per_call_and_only_shell_calls(self):
        events = [
            _bash("pytest | tail", "a"),
            _bash("pytest | tail; go test | head", "b"),
            _ev(EventType.TOOL_CALL, tool_name="Write",
                arguments={"file_path": "x.sh", "content": "pytest | tail"}),
            _bash("pytest -q", "c"),
        ]
        results = rule_masked_exit_code(events, _cfg("masked-exit-code"))
        self.assertEqual([r.line_start for r in results], [1, 2])

    def test_level_is_configurable(self):
        events = [_bash("pytest | tail", "a")]
        finding, = rule_masked_exit_code(events, _cfg("masked-exit-code", level=LintLevel.ERROR))
        self.assertEqual(finding.level, LintLevel.ERROR)

    def test_untrusted_task_id_is_not_printed(self):
        events = [_bash("pytest | tail", "a"),
                  _result("a", '{"backgroundTaskId":"\\u001b[2Jx"}')]
        finding, = rule_masked_exit_code(events, _cfg("masked-exit-code"))
        self.assertNotIn("\x1b", finding.message)
        self.assertNotIn("background", finding.message)


class TestRuleUnreadPassClaim(unittest.TestCase):
    def rule(self, events):
        return rule_unread_pass_claim(events, _cfg("unread-pass-claim"))

    def test_issue_session(self):
        results = self.rule(_issue_session())
        self.assertEqual(len(results), 1)
        finding = results[0]
        self.assertEqual((finding.rule, finding.level, finding.line_start),
                         ("unread-pass-claim", LintLevel.WARN, 61))
        self.assertIn("task notification at event 60", finding.message)
        self.assertIn(f"its output file {OUTPUT}", finding.message)
        self.assertIn("This is the session's last assistant response.", finding.message)

    def test_read_before_the_notice_does_not_count(self):
        # Event 57 reads the file 341 s before the run ends; the claim still fires.
        events = _issue_session()
        self.assertEqual(events[56].data["arguments"]["file_path"], OUTPUT)
        self.assertEqual(len(self.rule(events)), 1)

    def test_read_after_the_notice_clears_it(self):
        for read in [
            _read(OUTPUT, "after"),
            _bash(f"tail -5 {OUTPUT}", "after"),
            _ev(EventType.TOOL_CALL, tool_name="TaskOutput", arguments={"task_id": TASK}),
        ]:
            with self.subTest(read=read.data):
                events = _issue_session()
                events[60:60] = [read, _result("after", "3 failed, 5597 passed")]
                self.assertEqual(self.rule(events), [])

    def test_reply_that_reports_failures_or_no_read_is_not_a_claim(self):
        for text in [
            "The run exited 0, but I never read its output.",
            "3 failed, 5597 passed in 464.53s.",
        ]:
            with self.subTest(text=text):
                self.assertEqual(self.rule(_issue_session(claim=text)), [])

    def test_not_the_last_response(self):
        events = _issue_session()
        events[61:61] = [_prompt("thanks"), _say("You're welcome.")]
        finding, = self.rule(events)
        self.assertNotIn("last assistant response", finding.message)

    def test_only_the_first_response_after_the_notice(self):
        events = _issue_session(claim="Let me look at the result later.")
        events[61:61] = [_prompt("did it work?"), _say("All tests passed.")]
        self.assertEqual(self.rule(events), [])

    def test_nonzero_exit_or_unmasked_command(self):
        events = _issue_session()
        events[59] = _prompt(_notice(code=1))
        self.assertEqual(self.rule(events), [])
        events = _issue_session()
        events[54] = _bash("python3 -m pytest -q > out.txt 2>&1", "call-55")
        events[59] = _prompt(_notice(command="python3 -m pytest -q > out.txt 2>&1"))
        self.assertEqual(self.rule(events), [])

    def test_linked_by_task_id_when_the_summary_names_a_description(self):
        events = _issue_session()
        events[59] = _prompt(_notice(command="Run the full test suite"))
        finding, = self.rule(events)
        self.assertIn("`python -m pytest` piped into `tail`", finding.message)

    def test_linked_by_the_quoted_command_without_a_result(self):
        events = _issue_session()
        del events[55]  # no result names the task
        finding, = self.rule(events)
        self.assertEqual(finding.line_start, 60)

    def test_notice_for_an_unrelated_task(self):
        events = _issue_session()
        events[59] = _prompt(_notice(task="zz1", output="/tmp/tasks/zz1.output",
                                     command="Run the dev server"))
        self.assertEqual(self.rule(events), [])

    def test_narration_before_a_read_is_not_the_reply(self):
        # An import records each text block as its own response, so narration
        # comes before the read it introduces.
        events = _issue_session(claim="The run finished. Let me check whether the tests passed.")
        events[61:61] = [
            _read(OUTPUT, "after"),
            _result("after", "3 failed, 5597 passed", tool="Read"),
            _say("3 tests failed: test_a, test_b and test_c."),
        ]
        self.assertEqual(self.rule(events), [])

    def test_a_read_after_the_last_text_in_the_turn_counts(self):
        events = _issue_session(claim="The run finished with exit code 0. Let me read the output.")
        events[61:61] = [_read(OUTPUT, "after"), _result("after", "3 failed", tool="Read")]
        self.assertEqual(self.rule(events), [])

    def test_reply_is_the_last_text_before_the_next_prompt(self):
        usage = _ev(EventType.ASSISTANT_RESPONSE, input_tokens=12, output_tokens=3)
        events = _issue_session(claim="Checking git status.")
        events[61:61] = [_bash("git status", "gs"), _result("gs", "clean"), usage,
                         _say("All 5600 tests passed (exit code 0)."), usage]
        finding, = self.rule(events)
        self.assertEqual(finding.line_start, 65)
        self.assertIn("last assistant response", finding.message)

    def test_the_next_user_prompt_ends_the_turn(self):
        events = _issue_session()
        events[60] = _prompt("Now run ruff.")
        events[61:61] = [_say("Ruff passed.")]
        self.assertEqual(self.rule(events), [])

    def test_a_foreground_rerun_after_the_notice_counts(self):
        for command in ["set -o pipefail; python3 -m pytest -q 2>&1 | tail -5",
                        "python3 -m pytest -q 2>&1 | tail -5"]:
            with self.subTest(command=command):
                events = _issue_session(claim="All 5600 tests passed.")
                events[60:60] = [_bash(command, "rerun"), _result("rerun", '{"stdout":"5600 passed"}')]
                self.assertEqual(self.rule(events), [])
        events = _issue_session(claim="All 5600 tests passed.")
        events[60:60] = [_bash(COMMAND, "rerun"), _background("rerun", task="again1")]
        self.assertEqual(len(self.rule(events)), 1)

    def test_task_id_of_an_unmasked_call_does_not_fall_back(self):
        events = _issue_session()
        events[54] = _bash("python3 -m pytest -q > /tmp/out.txt 2>&1", "call-55")
        self.assertEqual(self.rule(events), [])

    def _print_session(self, *after_first_claim):
        """A ``claude -p`` session: every prompt after the first is a notice."""
        events = _filler() + [
            _bash(COMMAND, "c1"), _background("c1", task="t1"),             # 55, 56
            _prompt(_notice(task="t1", output=OUTPUT)),                     # 57
            _bash(COMMAND, "c2"), _background("c2", task="t2"),             # 58, 59
            _say("All tests passed."),                                      # 60
            _prompt(_notice(task="t2", output=SECOND)),                     # 61
            *after_first_claim,
            _ev(EventType.SESSION_END),
        ]
        return events

    def test_each_notice_in_a_print_session_checks_its_own_reply(self):
        events = self._print_session(_say("Second run passed too."))  # 62
        self.assertEqual([f.line_start for f in self.rule(events)], [60, 62])

    def test_a_later_grounded_reply_is_not_blamed_for_an_earlier_claim(self):
        events = self._print_session(
            _read(SECOND, "r2"), _result("r2", "5600 passed", tool="Read"),  # 62, 63
            _say("Read the output: all 5600 tests passed."),                 # 64
        )
        self.assertEqual([f.line_start for f in self.rule(events)], [60])

    def test_an_unrelated_later_notice_does_not_hide_a_claim(self):
        events = _filler() + [
            _bash(COMMAND, "c1"), _background("c1", task="t1"),
            _bash("npm run dev", "dev"), _background("dev", task="dev1"),
            _prompt(_notice(task="t1")),
            _say("All tests passed."),                                       # 60
            _prompt(_notice(task="dev1", output="/tmp/dev1.output", command="npm run dev")),
            _say("The dev server stopped."),
        ]
        self.assertEqual([f.line_start for f in self.rule(events)], [60])

    def test_a_notice_that_arrives_mid_turn_does_not_end_it(self):
        build = _notice(task="b1", output="/tmp/b1.output", command="npm run build")
        narration = "The test suite finished with exit code 0."
        for order in ("blocks", "message"):
            with self.subTest(order=order):
                if order == "blocks":
                    # Claude Code writes each content block as its own entry.
                    steps = [_say(narration), _bash("git diff", "gd")]
                else:
                    # One message: the import records its tool call first.
                    reply = _ev(EventType.ASSISTANT_RESPONSE, text=narration,
                                stop_reason="tool_use")
                    steps = [_bash("git diff", "gd"), reply]
                events = _filler() + [
                    _bash(COMMAND, "c1"), _background("c1", task="t1"),
                    _bash("npm run build", "b"), _background("b", task="b1"),
                    _prompt(_notice(task="t1")),
                    *steps, _result("gd", "diff"),
                    _prompt(build),
                    _read(OUTPUT, "r1"), _result("r1", "3 failed", tool="Read"),
                    _say("3 tests failed: test_a, test_b and test_c."),
                ]
                self.assertEqual(self.rule(events), [])

    def test_a_hook_stop_ends_the_turn_even_without_a_prompt_after_it(self):
        def stop(text):
            return _ev(EventType.ASSISTANT_RESPONSE, text=text, hook_event="stop")
        events = _filler() + [
            _bash(COMMAND, "c1"), _background("c1", task="t1"),
            _prompt(_notice(task="t1")),                                     # 57
            stop("All tests passed."),                                       # 58
            _bash(COMMAND, "c2"), _background("c2", task="t2"),
            _prompt(_notice(task="t2", output=SECOND)),
            _read(SECOND, "r2"), _result("r2", "5600 passed", tool="Read"),
            stop("Read the output: all 5600 tests passed."),                 # 64
        ]
        self.assertEqual([f.line_start for f in self.rule(events)], [58])

    def test_an_inline_subagent_does_not_end_the_turn(self):
        side = {"is_sidechain": True, "context_stream": "sidechain:a1"}
        events = _filler() + [
            _bash(COMMAND, "c1"), _background("c1", task="t1"),
            _prompt(_notice(task="t1")),
            _say("Exit code 0, so the suite passed. Spawning a reviewer."),
            _bash("echo review", "task"),
            _ev(EventType.USER_PROMPT, prompt="Review the diff.", **side),
            _ev(EventType.ASSISTANT_RESPONSE, text="Looks fine.", stop_reason="end_turn", **side),
            _result("task", "Looks fine."),
            _read(OUTPUT, "r1"), _result("r1", "3 failed", tool="Read"),
            _say("3 tests failed: test_a, test_b and test_c."),
        ]
        self.assertEqual(self.rule(events), [])

    def test_a_reply_with_a_tool_call_pending_does_not_end_the_turn(self):
        events = _filler() + [
            _bash(COMMAND, "c1"), _background("c1", task="t1"),
            _bash("npm run build", "b"), _background("b", task="b1"),
            _prompt(_notice(task="t1")),
            _bash("git diff", "gd"), _say("The suite exited 0. Checking the diff."),
            _prompt(_notice(task="b1", output="/tmp/b1.output", command="npm run build")),
            _read(OUTPUT, "r1"), _result("r1", "3 failed", tool="Read"),
            _say("3 tests failed: test_a, test_b and test_c."),
        ]
        self.assertEqual(self.rule(events), [])

    def test_a_tool_call_with_no_result_keeps_the_turn_open(self):
        # The trade-off of not ending a turn while a call is pending, as an
        # interrupted one: when a call's result is missing from the record,
        # the turn runs on past later notices, so this claim is missed.
        events = _filler() + [
            _bash(COMMAND, "c1"), _background("c1", task="t1"),
            _bash("npm run build", "b"), _background("b", task="b1"),
            _prompt(_notice(task="t1")),
            _bash("git diff", "gd"),
            _say("Exit code 0: all tests passed."),
            _prompt(_notice(task="b1", output="/tmp/b1.output", command="npm run build")),
            _read("/tmp/b1.output", "rb"), _result("rb", "built", tool="Read"),
            _say("The build is done."),
        ]
        self.assertEqual(self.rule(events), [])

    def test_an_empty_hook_stop_ends_the_turn(self):
        events = _filler() + [
            _bash(COMMAND, "c1"), _background("c1", task="t1"),
            _prompt(_notice(task="t1")),
            _say("All tests passed."),                                       # 58
            _ev(EventType.ASSISTANT_RESPONSE, text="", hook_event="stop"),
            _bash(COMMAND, "c2"), _background("c2", task="t2"),
            _prompt(_notice(task="t2", output=SECOND)),
            _read(SECOND, "r2"), _result("r2", "5600 passed", tool="Read"),
            _say("Read the output: all 5600 tests passed."),
        ]
        self.assertEqual([f.line_start for f in self.rule(events)], [58])

    def test_a_stop_reason_of_end_turn_ends_it(self):
        events = _filler() + [
            _bash(COMMAND, "c1"), _background("c1", task="t1"),
            _prompt(_notice(task="t1")),
            _ev(EventType.ASSISTANT_RESPONSE, text="All tests passed.", stop_reason="end_turn"),
            _prompt(_notice(task="b1", output="/tmp/b1.output", command="npm run build")),
            _read(OUTPUT, "r1"), _result("r1", "5600 passed", tool="Read"),
            _say("The build finished."),
        ]
        self.assertEqual([f.line_start for f in self.rule(events)], [58])

    def test_notices_that_arrive_together_share_one_reply(self):
        for together in (True, False):
            with self.subTest(one_prompt=together):
                prompts = (
                    [_prompt(_notice(task="t1") + "\n" + _notice(task="t2", output=SECOND))]
                    if together
                    else [_prompt(_notice(task="t1")), _prompt(_notice(task="t2", output=SECOND))]
                )
                events = _filler() + [
                    _bash(COMMAND, "c1"), _background("c1", task="t1"),
                    _bash(COMMAND, "c2"), _background("c2", task="t2"),
                    *prompts,
                    _say("Both runs passed."),
                ]
                finding, = self.rule(events)
                self.assertEqual(finding.line_start, len(events))
                self.assertIn(OUTPUT, finding.message)

    def test_untrusted_notice_text_is_inert_and_short(self):
        events = _issue_session()
        path = "/tmp/\x1b[2J" + "a" * 500 + ".output"
        events[59] = _prompt(_notice(output=path))
        finding, = self.rule(events)
        self.assertNotIn("\x1b", finding.message)
        self.assertIn("\\x1b", finding.message)
        self.assertLess(len(finding.message), 700)

    def test_runs_even_when_masked_exit_code_is_off(self):
        store, sid = _store(self, _issue_session())
        config = {k: dict(v) for k, v in DEFAULT_CONFIG.items()}
        config["masked-exit-code"]["enabled"] = False
        rules = [f.rule for f in lint_session(store, sid, config).findings]
        self.assertNotIn("masked-exit-code", rules)
        self.assertIn("unread-pass-claim", rules)


class TestLintIntegration(unittest.TestCase):
    def test_lint_session_reports_both_rules(self):
        store, sid = _store(self, _issue_session())
        report = lint_session(store, sid)
        found = {(f.rule, f.line_start) for f in report.findings}
        self.assertIn(("masked-exit-code", 55), found)
        self.assertIn(("unread-pass-claim", 61), found)
        self.assertTrue(report.complete)

    def test_rules_can_be_disabled_in_config(self):
        store, sid = _store(self, _issue_session())
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "lint.json"
            path.write_text(json.dumps({
                "masked-exit-code": {"enabled": False},
                "unread-pass-claim": {"enabled": False},
            }))
            config = _load_config(str(path))
        rules = {f.rule for f in lint_session(store, sid, config).findings}
        self.assertFalse(rules & {"masked-exit-code", "unread-pass-claim"})

    def test_runners_from_a_config_file(self):
        events = _filler() + [_bash("./scripts/test.sh | tail -5", "t1")]
        store, sid = _store(self, events)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "lint.json"
            path.write_text(json.dumps({"masked-exit-code": {"runners": ["scripts/test.sh"]}}))
            config = _load_config(str(path))
        self.assertEqual(config["masked-exit-code"]["runners"], ["scripts/test.sh"])
        report = lint_session(store, sid, config)
        self.assertEqual([f.line_start for f in report.findings if f.rule == "masked-exit-code"],
                         [55])
        self.assertEqual(
            [f for f in lint_session(store, sid).findings if f.rule == "masked-exit-code"], [])

    def test_compaction_behavior_diff_leaves_the_rules_out(self):
        metrics = _behavior_metrics(_issue_session(), 3, 5)
        compared = {rule for rule, _ in metrics.lint_violations}
        self.assertNotIn("masked-exit-code", compared)
        self.assertNotIn("unread-pass-claim", compared)
        self.assertIn("no-output", compared)

    def test_bad_runners_config_is_a_rule_error(self):
        store, sid = _store(self, _issue_session())
        config = {k: dict(v) for k, v in DEFAULT_CONFIG.items()}
        config["masked-exit-code"]["runners"] = "pytest"
        report = lint_session(store, sid, config)
        self.assertEqual([e.rule for e in report.rule_errors], ["masked-exit-code"])
        self.assertIn("runners must be a list", report.rule_errors[0].message)

    def test_strict_exit_code(self):
        store, sid = _store(self, _issue_session())
        args = Namespace(trace_dir=str(store.base_dir), session_id=sid, all=False, since=None,
                         format="json", config=None, strict=False)
        with tempfile.TemporaryDirectory() as tmp:
            # No .agent-strace-lint.json in the working directory changes the defaults.
            config = Path(tmp) / "empty.json"
            config.write_text("{}")
            args.config = str(config)
            out = io.StringIO()
            with redirect_stdout(out):
                loose = cmd_lint(args)
            report = json.loads(out.getvalue())
            args.strict = True
            with redirect_stdout(io.StringIO()):
                strict = cmd_lint(args)
        self.assertEqual(loose, 0)
        self.assertEqual(strict, 1)
        rules = [f["rule"] for f in report["findings"]]
        self.assertIn("masked-exit-code", rules)
        self.assertIn("unread-pass-claim", rules)

    def test_non_object_prompt_data_refuses_the_session(self):
        store, sid = _store(self, _issue_session())
        path = store._session_dir(sid) / "events.ndjson"
        line = json.dumps({"event_type": "user_prompt", "timestamp": 2.0,
                           "session_id": sid, "event_id": "bad", "data": ["x"]})
        with path.open("a") as handle:
            handle.write(line + "\n")
        with self.assertRaises(NonObjectEventDataError):
            lint_session(store, sid)

        def only(rule: str) -> dict:
            return {name: {**cfg, "enabled": name == rule} for name, cfg in DEFAULT_CONFIG.items()}

        with self.assertRaises(NonObjectEventDataError):
            lint_session(store, sid, only("unread-pass-claim"))
        # masked-exit-code reads no user_prompt data.
        report = lint_session(store, sid, only("masked-exit-code"))
        self.assertEqual([f.line_start for f in report.findings], [55])


if __name__ == "__main__":
    unittest.main()
