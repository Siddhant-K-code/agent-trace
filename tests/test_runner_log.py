"""Regression tests for test runs whose only summary is in a later log read."""

import json

try:
    from test_reviewability import CWD, _Builder, _StoreCase
except ImportError:  # pragma: no cover - run as a package module
    from tests.test_reviewability import CWD, _Builder, _StoreCase

from agent_trace.models import EventType
from agent_trace.pr_artifact import check_lines


PASS = "3 passed in 0.12s"
FAIL = "1 failed, 2 passed in 0.12s"
WAIT = "waiting for the command to finish"


class TestRunnerLog(_StoreCase):
    def _validation(self, *sessions):
        report = self.report(*(session.save() for session in sessions))
        return self.finding(report, "validation")

    def assertUnknown(self, *sessions):
        finding = self._validation(*sessions)
        runs = finding.facts["runs"]
        self.assertTrue(runs)
        for run in runs:
            self.assertEqual((run["outcome"], run["outcome_source"]), ("unknown", None))
            self.assertNotIn("summary_from_log", run)

    def test_copilot_delayed_grep_failure_and_privacy(self):
        b = _Builder(self.store, "copilotlog01", agent="github-copilot")
        b.tool("bash", result=WAIT, background=True,
               command="python3 -m unittest discover -s tests > /tmp/private-suite.log 2>&1")
        for i in range(10):
            b.tool("bash", command="git status")
        b.ts += 780
        b.tool("bash", command="grep -E '^(Ran |OK|FAILED)' /tmp/private-suite.log",
               result="Ran 7303 tests in 749.5s\nFAILED (failures=1, skipped=20)\nexit code 0")
        report = self.report(b.save())
        finding = self.finding(report, "validation")
        self.assertEqual((finding.status, finding.confidence), ("partial", "medium"))
        for field in ("latest", "runs"):
            run, = finding.facts[field]
            self.assertEqual((run["label"], run["outcome"]), ("unittest", "failed"))
            self.assertEqual((run["outcome_source"], run["exit_code"]), ("runner_summary", None))
            self.assertTrue(run["summary_from_log"])
        self.assertIn("later log read", finding.detail)
        rows = check_lines(report)
        self.assertIn("later log read", next(row for row in rows if "`unittest`" in row))
        # Scope reports ungrounded file paths separately from Validation.
        rendered = json.dumps(finding.to_dict()) + "\n".join(rows)
        for text in ("private-suite", "grep -E", "Ran 7303", "skipped=20", WAIT):
            self.assertNotIn(text, rendered)

    def test_tee_redirect_and_single_file_viewers(self):
        for i, (command, viewer) in enumerate((
            ("pytest 2>&1 | tee ./suite.log", "tail -n 20 suite.log"),
            ("cd build && pytest | tee results.log", "cat -- build/./results.log"),
            ("pytest &> 'test log' &", "grep passed 'test log'"),
            ("pytest >suite.log", f"tail -30 {CWD}/suite.log"),
            ("pytest |& tee suite.log", "cat suite.log"),
            ("pytest > build/suite.log", "cd build && grep -A 3 'passed' suite.log"),
        )):
            with self.subTest(command=command):
                b = _Builder(self.store, f"viewer{i:06d}")
                b.tool("exec_command", result=None, cmd=command)
                b.tool("exec_command", result=PASS, cmd=viewer)
                finding = self._validation(b)
                self.assertEqual((finding.status, finding.confidence), ("present", "medium"))
                self.assertEqual(finding.facts["latest"][0]["changed_after"], 0)

    def test_claude_read_plain_and_structured(self):
        for i, text in enumerate((PASS, json.dumps({
            "type": "text", "file": {"filePath": f"{CWD}/suite.log", "content": PASS},
        }))):
            b = _Builder(self.store, f"readlog{i:05d}")
            b.tool("Bash", result=WAIT, run_in_background=True, command="pytest > suite.log")
            b.tool("Bash", command="tail suite.log", result="still working")
            b.tool("Read", file_path=f"{CWD}/suite.log", result=text)
            self.assertEqual(self._validation(b).status, "present")

    def test_order_uses_launch_even_when_ack_arrives_after_edit(self):
        b = _Builder(self.store, "editduring01")
        call = b.tool("bash", result=None, command="pytest >suite.log")
        b.tool("Edit", file_path=f"{CWD}/app.py")
        b.add(EventType.TOOL_RESULT, parent=call.event_id, tool_name="bash", result=WAIT)
        b.tool("bash", command="cat suite.log", result=PASS)
        finding = self._validation(b)
        self.assertEqual(finding.status, "partial")
        run, = finding.facts["latest"]
        self.assertEqual((run["outcome"], run["changed_after"]), ("passed", 1))
        self.assertEqual(finding.facts["writes_after_last_run"], 1)

    def test_absolute_workdir_and_unrelated_reads(self):
        b = _Builder(self.store, "logworkdir01")
        b.tool("exec_command", cmd="pytest > suite.log", workdir=f"{CWD}/build")
        b.tool("exec_command", cmd="cat suite.log", result=FAIL)
        b.tool("exec_command", cmd="tail log", workdir={}, result=FAIL)
        b.tool("view", path="./build/suite.log", result=PASS)
        self.assertEqual(self._validation(b).status, "present")
        for i, cwd in enumerate(("/other", "relative", [], {}, False, 123)):
            b = _Builder(self.store, f"badcwd{i:06d}")
            b.tool("exec_command", cmd="pytest > suite.log", workdir=cwd)
            b.tool("exec_command", cmd="cat suite.log", result=PASS)
            self.assertUnknown(b)

    def test_reject_conflicting_read_metadata_and_earlier_acknowledgement(self):
        for i, meta in enumerate((
            {"filePath": "elsewhere"}, {"path": "elsewhere"}, {"file_path": "elsewhere"}, {"truncated": True},
        )):
            b = _Builder(self.store, f"readmeta{i:04d}")
            b.tool("bash", command="pytest > suite.log")
            b.tool("Read", file_path="suite.log", result=json.dumps({
                "type": "text", "file": {"content": PASS, **meta},
            }))
            self.assertUnknown(b)
        b = _Builder(self.store, "earlierack01")
        call = b.tool("bash", command="pytest > suite.log")
        b.events[-1].timestamp = call.timestamp - 1
        b.tool("bash", command="cat suite.log", result=PASS)
        self.assertUnknown(b)

    def test_multiple_distinct_logs_keep_their_own_summaries(self):
        b = _Builder(self.store, "separate0001")
        b.tool("bash", command="npx jest > jest.log")
        b.tool("bash", command="npx vitest | tee vitest.log")
        b.tool("bash", command="cat vitest.log", result="Test Files  1 passed (1)\nTests  3 passed (3)")
        b.tool("bash", command="tail jest.log", result="Test Suites: 1 failed, 1 total\nTests: 0 total")
        runs = self._validation(b).facts["runs"]
        self.assertEqual([(r["label"], r["outcome"]) for r in runs],
                         [("jest", "failed"), ("vitest", "passed")])

    def test_delayed_read_cannot_replace_a_newer_run(self):
        b = _Builder(self.store, "rerunlog0001")
        b.tool("bash", command="pytest >suite.log")
        b.tool("bash", command="pytest", result="exit code 1")
        b.tool("bash", command="cat suite.log", result=PASS)
        finding = self._validation(b)
        self.assertEqual([r["outcome"] for r in finding.facts["runs"]], ["passed", "failed"])
        self.assertEqual(finding.facts["latest"][0]["outcome"], "failed")

    def test_ambiguous_or_absent_summaries(self):
        for i, reads in enumerate(((), ("still waiting",), ("Ran 1 test in 1s\nOK",),
                                   (PASS, FAIL), (PASS, PASS), (PASS + "\n" + FAIL,),
                                   (PASS + "\n...",), (PASS + "\n[REDACTED]",),
                                   ("3 skipped in 0.12s",))):
            with self.subTest(reads=reads):
                b = _Builder(self.store, f"summaries{i:03d}")
                b.tool("bash", command="pytest >suite.log")
                for text in reads:
                    b.tool("bash", command="cat suite.log", result=text)
                self.assertUnknown(b)

    def test_other_writers_disqualify_the_log(self):
        for i, (tool, args) in enumerate((
            ("bash", {"command": f"pytest > {CWD}/suite.log", "workdir": "relative"}),
            ("bash", {"command": f"pytest | tee {CWD}/suite.log"}),
            ("bash", {"command": "echo x > ./suite.log"}),
            ("Write", {"file_path": "build/../suite.log"}),
            ("Write", {"filePath": "suite.log"}),
            ("Edit", {"absolute_path": "suite.log"}),
            ("apply_patch", {"input": "*** Begin Patch\n*** Update File: suite.log\n*** End Patch"}),
        )):
            with self.subTest(args=args):
                b = _Builder(self.store, f"overwrite{i:03d}")
                b.tool("bash", command="pytest >suite.log")
                b.tool(tool, **args)
                b.tool("bash", command="cat suite.log", result=PASS)
                self.assertUnknown(b)

    def test_ungradable_summaries_cannot_be_repaired_by_another_read(self):
        for i, text in enumerate((
            PASS + "\n" + FAIL, "3 skipped in 0.12s", "no tests ran in 0.12s",
            "Required test coverage of 80% not reached",
        )):
            for j, initial in enumerate((text, WAIT)):
                b = _Builder(self.store, f"ungraded{i:03d}{j}")
                b.tool("bash", command="pytest | tee suite.log", result=initial)
                if initial == WAIT:
                    b.tool("bash", command="tail suite.log", result=text)
                b.tool("bash", command="cat suite.log", result=PASS)
                self.assertUnknown(b)

    def test_invalid_file_operands_cannot_alias_a_log(self):
        for i, path in enumerate(("suite.log/", "suite.log/.", "suite.log/tmp/..", "a\x00/../suite.log")):
            for j, (writer, reader) in enumerate(((path, "suite.log"), ("suite.log", path))):
                b = _Builder(self.store, f"badpath{i:04d}{j}")
                b.tool("bash", command=f"pytest > '{writer}'")
                b.tool("bash", command=f"cat '{reader}'", result=PASS)
                self.assertUnknown(b)

    def test_no_cross_session_or_earlier_read(self):
        b = _Builder(self.store, "beforelog001")
        b.tool("bash", command="tail suite.log", result=PASS)
        b.tool("bash", command="pytest >suite.log")
        other = _Builder(self.store, "otherlog0001")
        other.tool("view", path="suite.log", result=PASS)
        self.assertUnknown(b, other)

    def test_ambiguous_commands_and_paths(self):
        for i, (writer, reader) in enumerate((
            ("pytest && echo x > suite.log", "cat suite.log"),
            ("echo x > pytest", "cat pytest"),
            ("pytest 3>suite.log", "cat suite.log"),
            ("pytest -k '>' suite.log", "cat suite.log"),
            ("pytest -k '>' suite.log # > suite.log", "cat suite.log"),
            (["pytest", "-k", ">", "suite.log"], "cat suite.log"),
            ("pytest >> suite.log", "cat suite.log"),
            ("pytest | tee -a suite.log", "cat suite.log"),
            ("pytest >suite.log", "cat else/suite.log"),
            ("pytest >suite.log", "./cat suite.log"),
            ("pytest >suite.log", "cat suite.log other.log"),
            ("pytest >suite.log", "grep passed other.log suite.log"),
            ("pytest >suite.log", "grep -f suite.log other.log"),
            ("pytest >suite.log", "grep -- -E other.log suite.log"),
            ("pytest >suite.log", "tail suite.log; cat other.log"),
            ("pytest >suite.log", "echo cat suite.log"),
            ("pytest >suite.log", "cat $LOG"),
        )):
            with self.subTest(writer=writer, reader=reader):
                b = _Builder(self.store, f"ambiglog{i:04d}")
                b.tool("bash", command=writer)
                b.tool("bash", command=reader, result=PASS)
                self.assertUnknown(b)

    def test_no_repair_of_untrusted_or_failed_reads(self):
        for i, flags in enumerate(({"redacted": True}, {"truncated": True}, {"content_omitted": True},
                                   {"output_truncated": True}, {"exit_code": 1}, {"is_error": True})):
            b = _Builder(self.store, f"badread{i:05d}")
            b.tool("bash", command="pytest > suite.log")
            reader = b.tool("bash", command="cat suite.log", result=None)
            b.add(EventType.TOOL_RESULT, parent=reader.event_id, result=PASS, **flags)
            self.assertUnknown(b)

    def test_no_override_of_own_summary_or_ambiguous_outcome(self):
        b = _Builder(self.store, "ownresult001")
        b.tool("bash", command="pytest | tee suite.log", result=FAIL)
        b.tool("bash", command="cat suite.log", result=PASS)
        run, = self._validation(b).facts["runs"]
        self.assertEqual(run["outcome"], "failed")
        self.assertNotIn("summary_from_log", run)
        for i, flags in enumerate(({"exit_code": 1}, {"exit_code": 0, "is_error": True}, {})):
            b = _Builder(self.store, f"ambigack{i:04d}")
            writer = b.tool("bash", command="pytest >suite.log", result=None)
            b.add(EventType.TOOL_RESULT, parent=writer.event_id, result=WAIT, **flags)
            if not flags:
                b.add(EventType.TOOL_RESULT, parent=writer.event_id, result=WAIT)
            b.tool("bash", command="cat suite.log", result=PASS)
            self.assertUnknown(b)
