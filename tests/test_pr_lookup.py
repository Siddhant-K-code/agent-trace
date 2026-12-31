"""Read-only PR lookup never treats repository guesses or console output as actions."""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

try:
    import _no_telemetry  # noqa: F401
except ImportError:
    from tests import _no_telemetry  # noqa: F401

from agent_trace.cli import main
from agent_trace.models import EventType as E, SessionMeta, TraceEvent
from agent_trace.pr_lookup import Target, lookup, parse_target
from agent_trace.store import TraceStore

URL = "https://github.com/Acme/API/pull/17"
META = {"url": URL, "headRefOid": "abcd123" + "e" * 33, "mergedAt": "2026-01-01T00:00:00Z",
        "mergeCommit": {"oid": "b" * 40}}
SECRET = "sensitive_command_body"


def event(kind, name, parent="", at=10, **data):
    return TraceEvent(kind, timestamp=at, event_id=name, parent_id=parent, data=data)


def shell(name, command):
    return event(E.TOOL_CALL, name, tool_name="Bash", arguments={"command": command})


def result(name, output, **fields):
    return event(E.TOOL_RESULT, name + "-reply", name, tool_name="Bash", result=output, **fields)


class LookupTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.a = self.base / "author"
        self.b = self.base / "operator"
        env = patch.dict(os.environ, {"AGENT_STRACE_WORKSPACE": ""})
        env.start()
        self.addCleanup(env.stop)

    def save(self, root, session, *events, parent=""):
        store = TraceStore(root, redact=False)
        store.create_session(SessionMeta(session_id=session, started_at=1, parent_session_id=parent,
                                         attribution={"git_remote": "https://github.com/other/repo"}))
        for e in events:
            e.session_id = session
            store.append_event(session, e)

    def run_cli(self, *args, stdin="", code=0):
        out, err = io.StringIO(), io.StringIO()
        with patch.object(sys, "argv", ["agent-strace", "--trace-dir", str(self.a), "review", *args]), \
                patch.object(sys, "stdin", io.StringIO(stdin)), redirect_stdout(out), redirect_stderr(err), \
                patch("agent_trace.cli._product_telemetry.maybe_show_telemetry_notice",
                      side_effect=AssertionError), patch("socket.socket", side_effect=AssertionError), \
                patch("subprocess.Popen", side_effect=AssertionError), self.assertRaises(SystemExit) as exc:
            main()
        self.assertEqual(exc.exception.code, code, err.getvalue())
        for value in (SECRET, "{truncated", str(self.base)):
            self.assertNotIn(value, out.getvalue() + err.getvalue())
        return out.getvalue()

    def test_target(self):
        for value in (URL, URL + "/files?x=1#diff", "ACME/api#17"):
            self.assertEqual(parse_target(value), ("acme/api", "17"))
        for value in ("acme/api#0", "17", "a/..#2", URL + "bad", URL.replace("github", "other"),
                      URL.replace("github", "token@github"), URL + "0x", "org/repo #1"):
            with self.assertRaises(ValueError):
                parse_target(value)

    def test_selected_stores_only_and_distinct_calls(self):
        self.save(self.a, "author", shell("other", "gh pr merge 17 -R wrong/repo"),
                  event(E.USER_PROMPT, "prompt", text="gh pr merge 17 -R acme/api"))
        self.save(self.b, "lead")
        self.save(self.b, "operator",
                  shell("first", f"gh pr merge 17 -R acme/api --body {SECRET}"),
                  result("first", SECRET, exit_code=1),
                  shell("again", "gh pr merge --auto " + URL), result("again", SECRET, exit_code=0),
                  event(E.TOOL_CALL, "mcp", tool_name="mcp__github__create_pull_request_review",
                        arguments={"repository_full_name": "ACME/API", "pr_number": 17,
                                   "event": "APPROVE", "body": SECRET}),
                  parent="lead")
        self.assertEqual(json.loads(self.run_cli("--pr", URL, "--format", "json"))["actions"], [])
        args = ("--pr", "acme/api#17", "--pr-store", str(self.a), "--pr-store", str(self.b))
        record = json.loads(self.run_cli(*args, "--format", "json"))
        rows = record["actions"]
        self.assertEqual([r["event_id"] for r in rows], ["first", "again", "mcp"])
        self.assertEqual([r["result"] for r in rows], ["failed", "passed", "unknown"])
        self.assertEqual([r["action"] for r in rows], ["merge", "merge", "approve"])
        self.assertTrue(rows[1]["auto"])
        self.assertTrue(all(r["store"] == 2 and r["parent_session_id"] == "lead" for r in rows))
        self.assertEqual(rows[0]["result_event_id"], "first-reply")
        self.assertIn("first-reply", self.run_cli(*args))

    def test_github_com_does_not_claim_enterprise_or_dynamic_targets(self):
        self.save(self.a, "actor",
                  shell("url", "gh pr merge https://ghe.example.com/acme/api/pull/17"),
                  shell("host", "gh pr merge 17 --repo ghe.example.com/acme/api"),
                  shell("dynamic", "gh pr merge 17 -R $HOST/acme/api"),
                  shell("env", "GH_HOST=ghe.example.com gh pr merge 17 -R acme/api"),
                  shell("api", "gh api --hostname ghe.example.com -XPUT repos/acme/api/pulls/17/merge"),
                  shell("endpoint", "gh api -XPUT https://ghe.example.com/api/v3/repos/acme/api/pulls/17/merge"),
                  shell("mixed", "gh pr merge 17 -R ghe.example.com/acme/api; gh pr review 17 -R acme/api -a"),
                  shell("public", "gh pr merge 17 --repo github.com/acme/api"),
                  shell("rest", "gh api -XPUT https://api.github.com/repos/acme/api/pulls/17/merge"))
        report = lookup(Target("acme/api", "17"), [str(self.a)])
        self.assertEqual([(r["event_id"], r["action"]) for r in report["actions"]], [
            ("mixed", "approve"), ("public", "merge"), ("rest", "merge"),
        ])

    def test_never_credit_unresolved_target_or_output(self):
        self.save(self.a, "actor",
                  shell("var", "gh pr merge 17 -R $R; gh pr view 17 -R $R"),
                  result("var", "MERGED bbbbbbb", exit_code=0),
                  shell("literal", "R=acme/api; gh pr merge 17 -R $R"),
                  shell("batch", "./batch"), result("batch", "#17 MERGED 2026-01-01T00:00:00Z"),
                  shell("unrelated", "gh pr merge 17 -R other/api"),
                  result("unrelated", "#17 MERGED"), shell("unknown", "gh pr merge $N -R acme/api"),
                  event(E.ASSISTANT_RESPONSE, "said", text="#17 MERGED"))
        record = json.loads(self.run_cli("--pr", URL, "--format", "json", "--pr-metadata", "-",
                                         stdin=json.dumps(META)))
        self.assertEqual(record["actions"], [])
        rows = record["leads"]
        self.assertEqual([r["reason"] for r in rows], [
            "repository_unresolved", "same_script_assignment", "number_in_output_only",
        ])
        self.assertEqual(rows[0]["result"], "unknown")
        self.assertIn("merge_prefix", rows[0]["signals"])
        self.assertIsNone(rows[-1]["action"])
        self.assertIn("merge_time", rows[-1]["signals"])
        self.assertEqual(rows[-1]["result"], "unknown")

    def test_legacy_responses_stay_separate_from_explicit_verdicts(self):
        self.save(self.a, "parent", event(E.SUBAGENT_START, "start", child_session_id="child"))
        self.save(self.a, "child",
                  event(E.ASSISTANT_RESPONSE, "legacy", at=12, text="MERGE-READY abcd123 " + SECRET),
                  event(E.ASSISTANT_RESPONSE, "other", at=13, text="MERGE-READY abcd1234567"),
                  event(E.ASSISTANT_RESPONSE, "structured", at=14, delegated_review={
                      "repository": "acme/api", "number": 17, "revision": META["headRefOid"],
                      "verdict": "request_changes", "body": SECRET,
                  }), parent="parent")
        args = ("--pr", URL, "--format", "json")
        self.assertFalse(json.loads(self.run_cli(*args))["head_mentions"])
        record = json.loads(self.run_cli(*args, "--pr-metadata", "-", stdin=json.dumps(META)))
        self.assertEqual([r["event_id"] for r in record["head_mentions"]], ["legacy"])
        self.assertEqual(record["head_mentions"][0]["timing"], "before_merge")
        self.assertEqual(record["delegated_reviews"][0]["verdict"], "request_changes")
        self.assertEqual(record["delegated_reviews"][0]["revision_match"], "exact")
        self.assertFalse(record["actions"])

    def test_reject_bad_metadata_and_mixed_modes(self):
        for bad in ({"url": URL+"1"}, {"headRefOid": "short"}, {"mergedAt": "today"}):
            self.run_cli("--pr", URL, "--pr-metadata", "-", stdin=json.dumps({**META, **bad}), code=2)
        for args in (("--pr", URL, "--pr-artifact"), ("--pr", URL, "--approvals"),
                     ("--pr-store", str(self.a)), ("--pr", URL, "actor"), ("--pr", URL, "--strict-links")):
            self.run_cli(*args, code=2)

    def test_empty_partial_and_read_only(self):
        self.assertIn("missing", self.run_cli("--pr", URL, code=1))
        self.assertFalse(self.a.exists())
        self.a.mkdir()
        self.assertIn("0 sessions read", self.run_cli("--pr", URL))
        self.assertEqual(list(self.a.iterdir()), [])
        self.save(self.a, "invalid")
        (self.a / "invalid/events.ndjson").write_text("{truncated\n", encoding="utf-8")
        self.save(self.a, "valid", shell("ok", "gh pr merge 17 -R acme/api"))
        record = json.loads(self.run_cli("--pr", URL, "--format", "json", code=1))
        self.assertEqual(record["coverage"], [{"store": 1, "status": "partial", "read": 1, "skipped": 1}])
        self.assertEqual(record["actions"][0]["event_id"], "ok")

    def test_symlinked_root_is_refused(self):
        self.save(self.b, "outside", shell("outside", "gh pr merge 17 -R acme/api"))
        self.a.symlink_to(self.b, target_is_directory=True)
        record = lookup(Target("acme/api", "17"), [str(self.a)])
        self.assertFalse(record["actions"])
        self.assertEqual(record["coverage"][0]["status"], "unreadable")

    def test_later_status_lookup_never_claims_the_merge(self):
        self.save(self.a, "late",
                  event(E.TOOL_CALL, "late", at=30, tool_name="Bash", arguments={"command": "./status"}),
                  result("late", "#17 MERGED bbbbbbb", at=35))
        self.save(self.a, "early", shell("maybe", "./batch"), result("maybe", "#17 MERGED", at=25))
        report = lookup(Target("acme/api", "17", merged_at=21, merge_oid="b"*40), [str(self.a)])
        self.assertFalse(report["actions"])
        self.assertEqual([r["timing"] for r in report["leads"]], ["overlaps_merge", "started_after_merge"])
        self.assertEqual(report["leads"][1]["signals"], ["merge_prefix", "numbered_marker"])

    def test_no_credit_for_late_shell_success(self):
        ref = "1" * 24
        self.save(self.a, "job",
                  event(E.TOOL_CALL, "a"*12, tool_name="shell", arguments={"command": "gh pr merge 17 -R acme/api"}),
                  event(E.TOOL_RESULT, "b"*12, "a"*12, at=11, tool_name="shell", provider="opencode",
                        background_shell=True, opencode_shell_ref=ref, result="Exit code 0"),
                  event(E.SHELL_COMPLETION, "c"*12, "a"*12, at=25, provider="opencode", status="completed",
                        opencode_shell_ref=ref, completed_at=20, exit_code=0))
        for cutoff, expected in [(15, "unknown"), (20, "unknown"), (21, "passed")]:
            report = lookup(Target("acme/api", "17", merged_at=cutoff), [str(self.a)])
            row, = report["actions"]
            self.assertEqual(row["background"]["ack_event_id"], "b" * 12)
            self.assertEqual(row["background"]["completion_event_id"], "c" * 12)
            self.assertEqual(row["result"], expected)
            self.assertEqual(row["result_timestamp"], 20)
            self.assertEqual(row["timing"], "ended_before_merge" if cutoff > 20 else "overlaps_merge")

    def test_inspect_just_one_event_or_fail_closed(self):
        self.save(self.a, "actor", event(E.ASSISTANT_RESPONSE, "first", text=SECRET),
                  event(E.ASSISTANT_RESPONSE, "wanted", text="the verdict"),
                  event(E.ASSISTANT_RESPONSE, "first", text="duplicate"))
        for name, expected in (("wanted", 0), ("first", 1), ("want", 1)):
            args = ["agent-strace", "--trace-dir", str(self.a), "inspect", "actor", "--event", name]
            out = io.StringIO()
            with patch.object(sys, "argv", args), redirect_stdout(out), redirect_stderr(io.StringIO()), \
                    patch("agent_trace.cli._product_telemetry.maybe_show_telemetry_notice",
                          side_effect=AssertionError), self.assertRaises(SystemExit) as exc:
                main()
            self.assertEqual(exc.exception.code, expected)
            if expected:
                self.assertEqual(out.getvalue(), "")
            else:
                self.assertNotIn(SECRET, out.getvalue())
                self.assertEqual(json.loads(out.getvalue())["event_id"], "wanted")
