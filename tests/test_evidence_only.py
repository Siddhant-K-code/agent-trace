"""End-to-end boundaries of manual evidence-only reporting."""

import contextlib
import io
import json
import os
from pathlib import Path
import sys
import unittest
from unittest import mock

try:
    import _no_telemetry  # noqa: F401
    from test_push import PushCase, forward, http_answer, no_network
    from test_verification import pair
except ImportError:
    from tests import _no_telemetry  # noqa: F401
    from tests.test_push import PushCase, forward, http_answer, no_network
    from tests.test_verification import pair

from agent_trace import cli, push
from agent_trace.evidence_only import envelope, project, review_notes
from agent_trace.models import EventType, TraceEvent

SID = "example-0001"
FLAG = ("--evidence-only", SID)


def summarize(events, intact=True):
    return project(events, range(1, len(events) + 1), chain_ok=intact)


def ending():
    return TraceEvent(event_type=EventType.SESSION_END, timestamp=1700000090,
                      session_id=SID, event_id="last", data={})


def edit():
    return TraceEvent(event_type=EventType.FILE_WRITE, timestamp=1700000004,
                      session_id=SID, event_id="edit", data={"path": "secret-path"})


def cases():
    return pair(exit_code=1) + pair(1, exit_code=0)


class TestSummary(unittest.TestCase):
    def test_same_direct_retry_and_a_later_or_overlapping_edit(self):
        events = cases()
        for seq in (events + [edit()], events[:3] + [edit(), events[-1]]):
            summary = summarize(seq + [ending()])
            self.assertEqual((summary["failed"], summary["passed"], summary["matched_retries"]), (1, 1, 1))
            self.assertEqual((summary["later_edits"], summary["stale_passes"], summary["ended"]), (1, 1, True))
            self.assertEqual(summary["clean_retries"], 0)
            self.assertNotIn("secret", json.dumps(summary))

    def test_a_test_edited_before_its_retry_earns_no_credit(self):
        for path, matched in (("tests/test_secret.py", 0), ("src/secret.py", 1)):
            between = edit()
            between.data = {"path": path}
            events = cases()
            summary = summarize(events[:2] + [between] + events[2:])
            self.assertEqual((summary["failed"], summary["passed"], summary["matched_retries"]), (1, 1, matched))

    def test_a_runner_behind_a_wrapper_or_in_bash_c_is_counted(self):
        # The runs review reads. The same wrapper both times can earn retry
        # credit. A bash -c script cannot: it is one quoted word, so its
        # arguments are not compared.
        for command, matched in (
            ("timeout 600 pytest private.py", 1),
            ("sudo -u ci env CI=1 pytest private.py", 1),
            ("bash -c 'pytest private.py'", 0),
        ):
            with self.subTest(command=command):
                events = pair(command=command, exit_code=1) + pair(1, command, exit_code=0)
                summary = summarize(events)
                self.assertEqual((summary["failed"], summary["passed"], summary["matched_retries"]), (1, 1, matched))
                self.assertEqual(summary["unclassified"], 0)
        # pytest behind env is a second pytest run in the call, as is one in a script.
        for command in ("pytest a.py && env pytest b.py", "bash -c 'pytest a.py && pytest b.py'"):
            with self.subTest(command=command):
                summary = summarize(pair(command=command, exit_code=0))
                self.assertEqual((summary["passed"], summary["unclassified"]), (0, 1))

    def test_local_snapshot_diagnostics_do_not_change_the_report(self):
        clean = dict(version=1, duration_ms=5, base="a" * 40, tree="b" * 40, files=[])
        baseline = summarize(pair(exit_code=0))
        for before, after, reason in (
            (dict(clean, files=["private.py"]), clean, "Uncommitted changes"),
            (clean, dict(clean, tree="c" * 40), "Revision changed"),
            (dict(unavailable=True), clean, "Snapshot unavailable"),
        ):
            with self.subTest(reason=reason):
                events = pair(exit_code=0)
                events[0].data["code_state"] = before
                events[1].data["code_state"] = after
                lines = {}
                report = project(events, [3, 5], chain_ok=True, review=lines)
                self.assertEqual(report, baseline)
                text = review_notes(report, lines)
                self.assertIn(f"{reason} (line 5).", text)
                for private in ("private.py", clean["base"], clean["tree"]):
                    self.assertNotIn(private, text)
                untrusted = {}
                project(events, [3, 5], chain_ok=False, review=untrusted)
                self.assertNotIn(reason, untrusted)

    def test_explain_preserves_hook_error_and_retry_rules(self):
        for command, matched in (("pytest private.py", True), ("ruff check . ; pytest private.py", False)):
            with self.subTest(command=command):
                events = (pair(command=command, result="Exit code 1\n1 failed in 0.1s", failure=True)
                          + pair(1, command=command, result="1 passed in 0.1s", exit_code=0))
                lines = {}
                report = project(events, [1, 2, 3, 4], chain_ok=True, review=lines)
                self.assertEqual(report, summarize(events))
                self.assertEqual(report["matched_retries"], int(matched))
                self.assertEqual(lines["Recorded error"], [2])
                self.assertNotIn("Missing or ambiguous reply", lines)
                if matched:
                    self.assertNotIn("Outstanding failure", lines)
                    self.assertNotIn("Incomplete check", lines)
                else:
                    self.assertEqual(lines["Incomplete check"], [2, 4])

    def test_fixture_and_no_transitive_credit(self):
        events = cases() + [edit(), ending()]
        fixture = Path(__file__).parent / "fixtures" / "evidence-only.json"
        doc = json.loads(fixture.read_text(encoding="utf-8"))
        self.assertEqual(doc, {**envelope(summarize(events)), "session_id": doc["session_id"]})
        fail_twice = pair(exit_code=1) + pair(1, exit_code=1) + pair(2, exit_code=0)
        summary = summarize(fail_twice)
        self.assertEqual((summary["failed"], summary["matched_retries"]), (2, 1))

    def test_changed_target_missing_reply_and_injected_fields(self):
        events = pair(exit_code=1) + pair(1, command="pytest different.py", exit_code=0) + pair(2)[:1]
        events[1].data["verification"] = {"outcome": "passed"}
        events[1].data["verification_revision"] = {"state": "local"}
        events[1].data["evidence"] = {"failed": 0}
        summary = summarize(events)
        self.assertEqual((summary["gaps"], summary["failed"], summary["matched_retries"]), (1, 1, 0))
        self.assertFalse(summary["ended"])
        self.assertEqual(summary["clean_passes"], 0)

    def test_snapshot_counts_withhold_ids_and_never_override_a_later_edit(self):
        events = cases()
        state = {"version": 1, "duration_ms": 123, "base": "a" * 40, "tree": "b" * 40}
        events[2].data["code_state"] = dict(state, files=[])
        events[3].data["code_state"] = state
        for intact in (True, False):
            summary = summarize(events + [edit()], intact)
            self.assertEqual((summary["clean_passes"], summary["clean_retries"]), (int(intact), int(intact)))
            self.assertEqual(summary["later_edits"], 1)
            self.assertNotIn(state["base"], json.dumps(summary))
        events[2].data["code_state"]["files"] = [{"path": "a"}]
        self.assertEqual(summarize(events)["clean_passes"], 0)

    def test_compound_result_cannot_clear_a_failure_on_one_runner_summary(self):
        for command, code in (("pytest && ruff check .", 1), ("pytest && ruff check .", 0),
                              ("pytest && ./next-step", 1)):
            with self.subTest(command=command, code=code):
                events = pair(command=command, result="1 failed in 0.1s", exit_code=1)
                retry = pair(1, command=command, result="1 passed in 0.1s", exit_code=code)
                report = summarize(events + retry + [ending()])
                self.assertEqual(report["passed"], 1)
                self.assertGreaterEqual(report["unclassified"], 1)
                self.assertEqual(report["matched_retries"], 0)

    def test_unclassified_errors_and_unknown_are_visible(self):
        events = pair(exit_code=0) + pair(1) + pair(2)
        events[0].redacted = True
        events[-1].event_type = EventType.ERROR
        summary = summarize(events)
        # The error is its call's outcome, unknown without an exit code.
        self.assertEqual((summary["unclassified"], summary["unknown"], summary["errors"]), (1, 2, 1))

    def test_a_hooked_failure_is_a_failed_check_and_its_retry_can_match(self):
        # Hooks record a failed call, such as a Claude Code PostToolUseFailure, as an error event.
        events = pair(result="Exit code 1\n1 failed in 0.1s", failure=True) + pair(1, exit_code=0)
        summary = summarize(events)
        self.assertEqual((summary["errors"], summary["failed"], summary["passed"]), (1, 1, 1))
        self.assertEqual(summary["matched_retries"], 1)

    def test_a_cut_pass_counts_only_with_its_saved_counts(self):
        cut = "private output... (truncated)"
        counts = {"found": 1, "summaries": [{"runner": "pytest", "counts": {"passed": 212}}]}
        for saved, passed, unknown in ((counts, 1, 0), (None, 0, 1)):
            extra = {"output_counts": saved} if saved else {}
            summary = summarize(pair(exit_code=1) + pair(1, result=cut, **extra))
            self.assertEqual((summary["failed"], summary["passed"], summary["unknown"]), (1, passed, unknown))
            self.assertEqual(summary["matched_retries"], passed)

    def test_a_hooked_failure_with_two_checks_is_unclassified_like_a_result(self):
        command = "ruff check . ; pytest private.py"
        retry = pair(1, command=command, result="1 passed in 0.1s", exit_code=0)
        for hooked in (True, False):
            with self.subTest(hooked=hooked):
                first = (pair(command=command, result="Exit code 1\n1 failed in 0.1s", failure=True) if hooked
                         else pair(command=command, result="1 failed in 0.1s", exit_code=1))
                summary = summarize(first + retry)
                self.assertEqual((summary["unclassified"], summary["matched_retries"]), (2, 0))

    def test_no_credit_where_the_shell_can_differ(self):
        failed = pair(result="1 failed in 0.1s", exit_code=1)
        for between in ("source .venv/bin/activate", "export ENV=stage", "alias pytest='pytest -x'"):
            with self.subTest(between=between):
                summary = summarize(failed + pair(1, between, exit_code=0) + pair(2, exit_code=0))
                self.assertEqual((summary["failed"], summary["passed"], summary["matched_retries"]), (1, 1, 0))
        # The same command reads the same, but cannot vouch for what export or source set.
        for command in ("source .venv/bin/activate && pytest private.py", "export ENV=stage && pytest private.py"):
            with self.subTest(command=command):
                summary = summarize(pair(command=command, result="1 failed in 0.1s", exit_code=1)
                                    + pair(1, command=command, exit_code=0))
                self.assertEqual((summary["failed"], summary["matched_retries"]), (1, 0))
        summary = summarize(failed + pair(1, "ls", exit_code=0) + pair(2, exit_code=0))
        self.assertEqual(summary["matched_retries"], 1)
        # A tool that names each call's directory starts it in a fresh shell.
        fresh = {"workdir": "/private/project"}
        events = (pair(result="1 failed in 0.1s", exit_code=1, call_extra=fresh)
                  + pair(1, "export ENV=stage", exit_code=0, call_extra=fresh) + pair(2, exit_code=0, call_extra=fresh))
        self.assertEqual(summarize(events)["matched_retries"], 1)

    def test_an_untrusted_negative_hint_cannot_hide_a_check(self):
        for command in ("pytest private.py", "ruff check ."):
            events = pair(command=command, exit_code=0)
            events[0].data["is_test"] = False
            events[0].redacted = True
            self.assertEqual(summarize(events)["unclassified"], 1)

    def test_do_not_credit_the_same_test_in_another_setup(self):
        events = cases()
        events[0].data["workdir"] = "/private/project"
        self.assertEqual(summarize(events)["matched_retries"], 0)
        setup = pair(command="export ENV=stage && pytest private.py", result="1 failed in 0.1s", exit_code=1)
        summary = summarize(setup + pair(1, exit_code=0))
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(summary["matched_retries"], 0)

    def test_refuse_empty_mixed_and_disordered_inputs(self):
        events = cases()
        with self.assertRaises(ValueError):
            summarize([])
        with self.assertRaises(ValueError):
            project(events, [1, 2, 2, 4], chain_ok=True)
        events[2].session_id = "other"
        with self.assertRaises(ValueError):
            summarize(events)


class TestEvidenceOnlyPush(PushCase):
    def record(self):
        self.make_session(SID)
        self.store.append_events(SID, cases() + [edit(), ending()])

    def test_main_bypasses_product_telemetry_for_previews_refusals_and_uploads(self):
        self.record()
        argv = ["agent-strace", "--trace-dir", str(self.traces), "push", *FLAG]
        with mock.patch.object(cli, "_product_telemetry") as telemetry, \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            with no_network():
                for flags, succeeds in [(["--dry-run", "--show"], True), ([], False)]:
                    with mock.patch.object(sys, "argv", argv + flags), self.assertRaises(SystemExit) as stop:
                        cli.main()
                    self.assertEqual(stop.exception.code == 0, succeeds)
            proxy, _, _ = self.proxied(forward)
            with mock.patch.object(sys, "argv", argv), self.assertRaises(SystemExit) as stop:
                cli.main()
            self.assertEqual(stop.exception.code, 0)
            self.assertEqual([s.path for s in proxy.seen], ["/evidence"])
            self.assertFalse(telemetry.mock_calls)

    def test_explain_is_local_even_when_refused(self):
        self.record()
        self.save_login("http://127.0.0.1:9")
        argv = ["agent-strace", "--trace-dir", str(self.traces), "push", "--explain"]
        with mock.patch.object(cli, "_product_telemetry") as telemetry, no_network(), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            for flags in ([], ["--dry-run"], [*FLAG], [*FLAG, "--dry-run", "--github-run", "invalid"], ["on"]):
                with mock.patch.object(sys, "argv", argv + flags), self.assertRaises(SystemExit) as stop:
                    cli.main()
                self.assertEqual(stop.exception.code, push.EXIT_USAGE)
            with mock.patch.object(sys, "argv", argv + [*FLAG, "--dry-run"]), self.assertRaises(SystemExit) as stop:
                cli.main()
            self.assertEqual(stop.exception.code, 0)
            self.assertFalse(telemetry.mock_calls)

    def test_explain_does_not_print_config_values_or_paths_on_refusal(self):
        self.record()
        self.save_login("http://127.0.0.1:9")
        self.push_json.write_text('{"version":"private-version"}')
        with no_network():
            code, out, err = self.run_push(*FLAG, "--dry-run", "--explain")
            self.assertNotEqual(code, 0)
            self.assertNotIn(str(self.home), out + err)
            self.assertNotIn("private-version", out + err)
            self.assertIn("push settings", err)
            self.save_login("http://127.0.0.1:9")
            with mock.patch.dict(os.environ, AGENT_STRACE_WORKSPACE="../private-workspace"):
                code, out, err = self.run_push(*FLAG, "--dry-run", "--explain")
            self.assertNotEqual(code, 0)
            self.assertNotIn(str(self.traces), out + err)
            self.assertNotIn("private-workspace", out + err)
            self.assertIn("trace store", err)

    def test_explain_uses_physical_lines_and_keeps_the_same_json_preview(self):
        self.make_session(SID)
        events = pair(exit_code=1) + pair(1, exit_code=1) + pair(2, exit_code=0) + [edit(), ending()]
        self.store.append_events(SID, events)
        path = self.events_path(SID)
        path.write_bytes(b"\n" + path.read_bytes())
        self.save_login("http://127.0.0.1:9")
        before = self.local_files()
        with no_network(), mock.patch("agent_trace.evidence_only.secrets.token_hex", return_value="a" * 32):
            plain = self.run_push(*FLAG, "--dry-run", "--show")
            code, out, review = self.run_push(*FLAG, "--dry-run", "--show", "--explain")
        self.assertEqual((code, plain), (0, (0, out, "")))
        self.assertEqual(json.loads(out.splitlines()[-1])["evidence"]["matched_retries"], 1)
        self.assertIn("Outstanding failure (line 3)", review)
        self.assertIn("Stale pass (line 7)", review)
        self.assertIn("Snapshot not recorded (line 7). If supported, enable --code-state", review)
        self.assertIn("Some passes lack verified clean revision snapshots.", review)
        self.assertIn("approval separately", review)
        for value in (SID, "ev1_", "private", "Bash", "pytest", "secret-path", "1700000", events[0].event_id):
            self.assertNotIn(value, review)
        self.assertEqual(self.local_files(), before)
        self.assertFalse(self.ledger_file.exists())

    def test_explain_bounds_examples_and_distinguishes_missing_and_uncertain(self):
        self.make_session(SID)
        events = pair() + pair(1)[:1] + pair(2)[1:] + pair(3) + pair(4)
        events[4].redacted = True
        events[-1].event_type = EventType.ERROR
        self.store.append_events(SID, events)
        self.save_login("http://127.0.0.1:9")
        with no_network():
            code, out, review = self.run_push(*FLAG, "--dry-run", "--explain")
        self.assertEqual(code, 0)
        self.assertNotIn("ev1_", out + review)
        # The ordinary result and the hooked error both lack an exit status.
        for reason in ("Unknown outcome (lines 2, 8)", "Missing or ambiguous reply (line 3)",
                       "Unpaired result (line 4)", "Incomplete check (line 6)", "Recorded error (line 8)",
                       "No session end"):
            self.assertIn(reason, review)
        self.assertNotIn("private", out + review)
        self.add_events(SID, 5)
        with no_network():
            code, _, review = self.run_push(*FLAG, "--dry-run", "--explain")
        self.assertEqual(code, 0)
        self.assertIn("Missing or ambiguous reply (lines 11, 12, 13). Latest 3 of 6.", review)

    def test_explain_without_checks_gives_a_next_step(self):
        self.make_session(SID)
        self.store.append_events(SID, [edit(), ending()])
        self.save_login("http://127.0.0.1:9")
        with no_network():
            code, _, review = self.run_push(*FLAG, "--dry-run", "--explain")
        self.assertEqual(code, 0)
        self.assertIn("No check outcome captured. Confirm which checks were required and record their results.", review)

    def test_preview_and_wire_differ_only_by_fresh_code(self):
        self.record()
        self.make_session("unrelated", events=3)
        proxy, _, _ = self.proxied(forward)
        before = self.local_files()
        with no_network():
            code, out, err = self.run_push(*FLAG, "--dry-run", "--show")
        self.assertEqual(code, 0, err)
        preview = json.loads(out.splitlines()[-1])
        code, out, err = self.run_push(*FLAG)
        self.assertEqual(code, 0, err)
        self.assertEqual([(s.method, s.path) for s in proxy.seen], [("POST", "/evidence")])
        raw = proxy.seen[0].body.decode()
        body = json.loads(raw)
        self.assertIn(body["session_id"], out)
        self.assertNotEqual(preview["session_id"], body["session_id"])
        self.assertEqual(preview, {**body, "session_id": preview["session_id"]})
        self.assertEqual(body["evidence"]["failed"], 1)
        for secret in (SID, "private", "secret-path", "pytest", "Bash", "timestamp", "tenant_id",
                       "event_id", "unrelated", "working_dir", "claude-code", "result"):
            self.assertNotIn(secret, raw)
        self.assertNotIn("1700000", json.dumps(body["evidence"]))
        self.assertEqual(self.local_files(), before)
        self.assertFalse(self.ledger_file.exists())

    def test_no_metadata_fallback_on_refusal_or_wrong_receipt(self):
        self.record()
        for status in (200, 404):
            proxy, _, _ = self.proxied(lambda *_: ("answer", http_answer(status, {
                "status": "ok", "session_id": "private-response",
            })))
            code, out, err = self.run_push(*FLAG)
            self.assertNotEqual(code, 0)
            self.assertNotIn("private-response", out + err)
            self.assertEqual([s.path for s in proxy.seen], ["/evidence"])

    def test_interrupt_has_no_ordinary_ledger_claim(self):
        self.record()
        with mock.patch.object(push, "evidence_body", side_effect=KeyboardInterrupt):
            for flags in (["--dry-run"], ["--dry-run", "--explain"]):
                code, out, err = self.run_push(*FLAG, *flags)
                self.assertEqual(code, push.EXIT_INTERRUPTED)
                self.assertNotIn("ledger", out + err)
                self.assertNotIn("collector", err)
                self.assertIn("local preview", err)
            self.save_login("http://127.0.0.1:9")
            code, out, err = self.run_push(*FLAG)
            self.assertEqual(code, push.EXIT_INTERRUPTED)
            self.assertNotIn("ledger", out + err)
            self.assertIn("case code", err)

    def test_no_evidence_from_a_different_event_tenant(self):
        self.record()
        path = self.events_path(SID)
        rows = [json.loads(line) for line in path.read_text().splitlines()]
        rows[-1]["tenant_id"] = "private-other-tenant"
        path.write_text("".join(json.dumps(r) + "\n" for r in rows))
        with no_network():
            code, out, err = self.run_push(*FLAG, "--dry-run", "--show")
        self.assertNotEqual(code, 0)
        self.assertNotIn("private-other-tenant", out + err)

    def test_retry_reuses_the_same_body(self):
        self.record()
        proxy, _, _ = self.proxied(lambda req, _: "forward_then_cut" if req.number == 1 else "forward")
        self.assertEqual(self.run_push(*FLAG)[0], 0)
        self.assertEqual(len(proxy.seen), 2)
        self.assertEqual(proxy.seen[0].body, proxy.seen[1].body)

    def test_local_preview_needs_no_key_and_never_ignores_partial_line(self):
        self.record()
        with no_network():
            # The preview is printed without a key, and says the upload would stop.
            code, out, err = self.run_push(*FLAG, "--dry-run")
            self.assertEqual(code, 0, err)
            self.assertIn("An upload would stop: not logged in: this machine has no saved key.", out)
            self.assertIn("Dry run: one evidence summary, zero events.", out)
            self.assertEqual(self.run_push(*FLAG)[0], 1)
            with self.events_path(SID).open("ab") as f:
                f.write(b'{"private-pending"')
            code, out, err = self.run_push(*FLAG, "--dry-run", "--show")
            self.assertNotEqual(code, 0)
            self.assertNotIn("private-pending", out + err)
            # The preview names the login stop, then says what it found itself.
            self.assertIn("An upload would stop: not logged in", out)
            self.assertIn("Error: cannot summarize this recording", err)

    def test_respect_project_and_global_gates(self):
        self.record()
        with no_network():
            for choices in ({}, {self.project: {"upload": False}}):
                self.save_login("http://127.0.0.1:9", projects=choices)
                self.assertNotEqual(self.run_push(*FLAG)[0], 0)
            self.save_login("http://127.0.0.1:9")
            with mock.patch.dict(os.environ, AGENT_STRACE_PUSH="0"):
                self.assertNotEqual(self.run_push(*FLAG)[0], 0)
            login = json.loads(self.push_json.read_text())
            login["auto_push"] = {"id": "a" * 32, "since": 100}
            self.push_json.write_text(json.dumps(login))
            self.assertIn("automatic", self.run_push(*FLAG)[2])

    def test_a_preview_says_what_stops_the_upload(self):
        self.record()
        not_enabled = "the recorded project is not enabled for this collector"
        auto = "automatic metadata uploads are enabled separately, stop them with agent-strace push off --all"
        with no_network():
            for choices in ({}, {self.project: {"upload": False}}):
                with self.subTest(choices=choices):
                    self.save_login("http://127.0.0.1:9", projects=choices)
                    code, _, err = self.run_push(*FLAG)
                    self.assertEqual((code, err), (1, f"Error: {not_enabled}.\n"))
                    code, out, _ = self.run_push(*FLAG, "--dry-run")
                    self.assertEqual(code, 0)
                    self.assertIn(f"An upload would stop: {not_enabled}.\n", out)
                    self.assertIn("Dry run: one evidence summary, zero events.", out)
            self.save_login("http://127.0.0.1:9")
            with mock.patch.dict(os.environ, AGENT_STRACE_PUSH="0"):
                self.assertEqual(self.run_push(*FLAG, "--dry-run"), self.run_push(*FLAG))
                self.assertEqual(self.run_push(*FLAG)[2], "Error: uploads disabled by AGENT_STRACE_PUSH.\n")
            login = json.loads(self.push_json.read_text())
            login["auto_push"] = {"id": "a" * 32, "since": 100}
            self.push_json.write_text(json.dumps(login))
            self.assertEqual(self.run_push(*FLAG)[2], f"Error: {auto}.\n")
            code, out, _ = self.run_push(*FLAG, "--dry-run")
            self.assertEqual(code, 0)
            self.assertIn(f"An upload would stop: {auto}.\n", out)
            # The recorded project names another collector: a plain preview
            # says which, and --explain prints fixed text.
            self.save_login("http://127.0.0.1:9")
            Path(self.project).mkdir(parents=True)
            (Path(self.project) / ".agent-strace.yaml").write_text(
                "push:\n  endpoint: https://private-collector.example\n", encoding="utf-8")
            code, _, err = self.run_push(*FLAG)
            self.assertEqual(code, push.EXIT_USAGE)
            self.assertIn(f"project {self.project} is configured for another collector", err)
            self.assertEqual(self.run_push(*FLAG, "--dry-run"), (code, "", err))
            code, out, err = self.run_push(*FLAG, "--dry-run", "--explain")
            self.assertEqual((code, out), (push.EXIT_USAGE, ""))
            self.assertEqual(err, "Error: the recorded project's configuration does not allow this upload.\n")

    def test_no_abbreviation_discovery_ordinary_modes_or_github_lookup(self):
        with no_network(), contextlib.redirect_stderr(io.StringIO()):
            for args in (("--evid", SID), (*FLAG, "--all"), (*FLAG, "--discover", ".")):
                with self.assertRaises(SystemExit):
                    self.run_push(*args)
            for args in (("--revision",), ("--verification",), ("--github-run", "https://invalid"), ("on",)):
                self.assertEqual(self.run_push(*FLAG, *args)[0], push.EXIT_USAGE)
