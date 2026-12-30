"""Number repeated identifiers only in explicitly requested local JSON exports."""

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from agent_trace import cli
from agent_trace.anonymize import cmd_anonymize_export
from agent_trace.models import EventType, SessionMeta, TraceEvent
from agent_trace.store import TraceStore

try:  # keep product telemetry off in this process and its children
    import _no_telemetry  # noqa: F401
except ImportError:
    from tests import _no_telemetry  # noqa: F401


INVOICE = {"tag": "INVOICE", "pattern": r"\bINV-[0-9]+\b"}
RECEIPT = {"tag": "RECEIPT", "pattern": r"\bREC-[0-9]+\b"}


class TestRelativeTags(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.parser = cli.build_parser()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(tmp.name)
        self.store = TraceStore(Path(tmp.name) / "store", redact=False)
        self.meta = SessionMeta(command="review INV-81 and INV-44", attribution={"os_user": "INV-60"})
        self.store.create_session(self.meta)
        self.config = Path("private-rules.json")
        self.config.write_text(json.dumps([INVOICE, RECEIPT]))
        self.output = Path("result.json")

    def record(self, kind, **data):
        sid = self.meta.session_id
        self.store.append_event(sid, TraceEvent(event_type=kind, session_id=sid, data=data))

    def argv(self, *extra):
        return [
            "--trace-dir", str(self.store.base_dir), "export", self.meta.session_id,
            "--output", str(self.output), "--relative-tags", str(self.config), *extra,
        ]

    def export(self, *extra, code=0):
        args = self.parser.parse_args(self.argv(*extra))
        out, err = io.StringIO(), io.StringIO()
        # The default output stream of the anonymizer is bound at import time.
        with redirect_stdout(out), redirect_stderr(err), patch.object(
            cli, "cmd_anonymize_export", lambda args: cmd_anonymize_export(args, out)
        ):
            self.assertEqual(cli.cmd_export(args), code, err.getvalue())
        if code:
            self.assertEqual(out.getvalue(), "")
            self.assertEqual(len(err.getvalue().splitlines()), 1)
        else:
            self.assertEqual(err.getvalue(), "")
        return out.getvalue() + err.getvalue()

    def test_one_map_across_decision_and_metadata_then_reset(self):
        self.record(EventType.USER_PROMPT, prompt="Compare INV-44 with INV-81")
        self.record(EventType.TOOL_CALL, arguments={"ids": ["INV-81", "INV-44"], "limit": 2})
        self.record(EventType.TOOL_RESULT, result="REC-18 covers INV-81")
        self.record(EventType.ASSISTANT_RESPONSE, text="Pay INV-81 against REC-18")
        summary = self.export("--anonymize", "--format", "json")
        self.assertIn("Relative tag matches\t10\nDistinct values\t3\n", summary)
        text = self.output.read_text()
        self.assertNotIn("INV-", text + summary)
        self.assertNotIn("REC-", text + summary)
        doc = json.loads(text)
        self.assertTrue(doc["anonymized"])
        prompt, call, result, reply = [ev["data"] for ev in doc["events"]]
        self.assertEqual(prompt["prompt"], "Compare <INVOICE_1> with <INVOICE_2>")
        self.assertEqual(call["arguments"], {"ids": ["<INVOICE_2>", "<INVOICE_1>"], "limit": 2})
        self.assertEqual(result["result"], "<RECEIPT_1> covers <INVOICE_2>")
        self.assertEqual(reply["text"], "Pay <INVOICE_2> against <RECEIPT_1>")
        self.assertEqual(doc["meta"]["command"], "review <INVOICE_2> and <INVOICE_1>")
        self.assertEqual(self.store.load_meta(self.meta.session_id).command, self.meta.command)
        self.assertIn("INV-44", self.store.load_events(self.meta.session_id)[0].data["prompt"])

        self.meta = SessionMeta(command="review INV-81")
        self.store.create_session(self.meta)
        self.export("--anonymize")
        self.assertEqual(json.loads(self.output.read_text())["meta"]["command"], "review <INVOICE_1>")

    def test_secret_and_identity_rules_take_priority_even_when_capture_was_unredacted(self):
        self.config.write_text(json.dumps([INVOICE, {
            "tag": "OTHER", "pattern": r"sk-\w+|REDACTED|sensitive|user|email|hostname|~|MASKED|INVOICE",
        }]))
        self.record(
            EventType.TOOL_CALL, arguments={"password": ["INV-83", {"also": "INV-84"}]},
            note="INV-60 INV-90@example.com /home/INV-60/test [MASKED] [REDACTED] INV-44",
            secret_in_text="sk-" + "z" * 40, code_state={"tree": "INV-42"},
        )
        self.export("--anonymize")
        text = self.output.read_text()
        self.assertNotIn("INV-", text)
        self.assertNotIn("zzzz", text)
        self.assertNotIn("<OTHER", text)
        doc = json.loads(text)
        self.assertEqual(doc["meta"]["attribution"]["os_user"], "<user>")
        event = doc["events"][0]["data"]
        self.assertEqual(event["arguments"]["password"], [
            "[REDACTED:sensitive]", {"also": "[REDACTED:sensitive]"},
        ])
        self.assertEqual(event["note"], "<user> <email> ~/test [MASKED] [REDACTED] <INVOICE_1>")
        self.assertTrue(event["secret_in_text"].startswith("[REDACTED:"))
        self.assertNotIn("code_state", event)

    def test_preview_only_counts_after_project_rules_and_writes_nothing(self):
        Path(".agent-strace").mkdir()
        Path(".agent-strace/anonymize.yaml").write_text(
            'rules:\n  - pattern: "INV-81"\n    replacement: "<company>"\n'
        )
        self.record(EventType.USER_PROMPT, prompt="INV-81 INV-44")
        self.assertEqual(self.export("--anonymize", "--dry-run"),
                         "Relative tag matches\t2\nDistinct values\t1\n")
        self.assertFalse(self.output.exists())
        self.export("--anonymize")
        doc = json.loads(self.output.read_text())
        self.assertEqual(doc["meta"]["command"], "review <company> and <INVOICE_1>")

    def test_omit_markers_survive_and_marker_lookalikes_are_tagged(self):
        self.config.write_text(json.dumps([
            {"tag": "DOC", "pattern": "INV[-~][0-9]+|OMITTED"},
        ]))
        self.record(EventType.TOOL_RESULT, result="[OMITTED] INV~44 [REDACTED:INV-81]")
        self.export("--anonymize")
        event = json.loads(self.output.read_text())["events"][0]
        self.assertEqual(event["data"]["result"], "[OMITTED] <DOC_1> [REDACTED:<DOC_2>]")

    def test_project_replacement_errors_do_not_print_group_names(self):
        Path(".agent-strace").mkdir()
        Path(".agent-strace/anonymize.yaml").write_text(
            'rules:\n  - pattern: "INV-81"\n    replacement: "\\g<PRIVATE>"\n'
        )
        self.assertNotIn("PRIVATE", self.export("--anonymize", "--dry-run", code=1))
        self.assertFalse(self.output.exists())

    def test_cover_event_extensions_and_tenant_but_keep_evidence_digests(self):
        self.meta = SessionMeta(tenant_id="INV-44")
        self.store.create_session(self.meta)
        event = TraceEvent.from_record({
            "event_type": "tool_result", "session_id": self.meta.session_id,
            "data": {"output_sha256": "a" * 64, "text": "INV-44"},
            "future": {"note": "INV-44", "password": "INV-90"},
        })
        self.store.append_event(self.meta.session_id, event)
        self.export("--anonymize")
        doc = json.loads(self.output.read_text())
        self.assertEqual(doc["meta"]["tenant_id"], "<INVOICE_1>")
        event = doc["events"][0]
        self.assertEqual(event["tenant_id"], "<INVOICE_1>")
        self.assertEqual(event["future"], {"note": "<INVOICE_1>", "password": "[REDACTED:sensitive]"})
        self.assertEqual(event["data"], {"output_sha256": "a" * 64, "text": "<INVOICE_1>"})

    def test_broad_rules_leave_structural_values_out_of_the_tag_map(self):
        self.meta = SessionMeta(session_id="demo999")
        self.store.create_session(self.meta)
        self.config.write_text(json.dumps([{"tag": "NUMBER", "pattern": "[0-9]+"}]))
        self.record(EventType.TOOL_RESULT, read={"sha256": "c2" * 32},
                    output_sha256="a1" * 32, result="Invoice 11")
        summary = self.export("--anonymize")
        self.assertIn("Relative tag matches\t1\nDistinct values\t1\n", summary)
        doc = json.loads(self.output.read_text())
        self.assertEqual(doc["meta"]["session_id"], doc["session_id"])
        self.assertEqual(doc["events"][0]["data"], {
            "read": {"sha256": "c2" * 32}, "output_sha256": "a1" * 32, "result": "Invoice <NUMBER_1>",
        })

    def test_tagging_keeps_project_masks_on_digests(self):
        Path(".agent-strace").mkdir()
        Path(".agent-strace/anonymize.yaml").write_text(
            'rules:\n  - pattern: "a{64}"\n    replacement: "<digest>"\n'
        )
        self.record(EventType.TOOL_RESULT, output_sha256="a" * 64, result="INV-17")
        self.export("--anonymize")
        data = json.loads(self.output.read_text())["events"][0]["data"]
        self.assertEqual(data, {"output_sha256": "<digest>", "result": "<INVOICE_1>"})

    def test_broad_rules_preserve_authorization_and_parent_links(self):
        from agent_trace.compliance_report import _recorded_authorization

        self.store.create_session(SessionMeta(session_id="p55"))
        self.meta = SessionMeta(session_id="demo999", parent_session_id="p55", parent_event_id="e88")
        self.store.create_session(self.meta)
        self.config.write_text(json.dumps([{"tag": "NUMBER", "pattern": "[0-9]+"}]))
        policy = "sha256:" + "a1" * 32
        record = {
            "schema": "agent-strace-authorization/v1", "decision": "allowed", "mode": "pre_action",
            "evaluated_at": 1, "policy_sha256": policy, "rule_id": "review-33",
        }
        self.record(EventType.TOOL_CALL, agent_trace_authorization=record, note="INV-44")
        self.assertEqual(self.export("--anonymize", "--dry-run"),
                         "Relative tag matches\t2\nDistinct values\t2\n")
        self.export("--anonymize")
        doc = json.loads(self.output.read_text())
        self.assertEqual(doc["meta"]["parent_session_id"], "p55")
        self.assertEqual(doc["meta"]["parent_event_id"], "e88")
        event = TraceEvent.from_record(doc["events"][0])
        self.assertEqual(_recorded_authorization(event), ("recorded_event", "allowed", policy))
        self.assertEqual(event.data["agent_trace_authorization"]["rule_id"], "review-<NUMBER_1>")
        self.assertEqual(event.data["note"], "INV-<NUMBER_2>")

        Path(".agent-strace").mkdir()
        Path(".agent-strace/anonymize.yaml").write_text(
            'rules:\n  - pattern: "sha256:[a-f0-9]{64}"\n    replacement: "<digest>"\n'
        )
        self.export("--anonymize")
        data = json.loads(self.output.read_text())["events"][0]["data"]
        self.assertEqual(data["agent_trace_authorization"]["policy_sha256"], "<digest>")

    def test_malformed_evidence_still_gets_tagged(self):
        self.meta.parent_event_id = "see INV-44"
        self.store.update_meta(self.meta)
        self.record(EventType.TOOL_CALL, agent_trace_authorization={
            "schema": "INV-44", "policy_sha256": "INV-44", "password": "private",
        })
        self.export("--anonymize")
        doc = json.loads(self.output.read_text())
        self.assertEqual(doc["meta"]["parent_event_id"], "see <INVOICE_1>")
        self.assertEqual(doc["events"][0]["data"]["agent_trace_authorization"], {
            "schema": "<INVOICE_1>", "policy_sha256": "<INVOICE_1>", "password": "[REDACTED:sensitive]",
        })

    def test_output_cannot_overwrite_source_session_or_project_rules(self):
        self.record(EventType.USER_PROMPT, prompt="INV-77")
        source = self.store.base_dir / self.meta.session_id
        project = Path(".agent-strace/anonymize.yaml")
        project.parent.mkdir()
        project.write_text("rules:\n")
        for path in (source / "meta.json", source / "events.ndjson", project):
            with self.subTest(path=path):
                original = path.read_bytes()
                self.output = path
                self.assertIn("overwrite", self.export("--anonymize", code=1))
                self.output = Path("linked-" + path.name)
                self.output.hardlink_to(path)
                self.assertIn("overwrite", self.export("--anonymize", code=1))
                self.assertEqual(path.read_bytes(), original)

    def test_output_cannot_overwrite_config_via_another_name(self):
        original = self.config.read_text()
        self.output.hardlink_to(self.config)
        self.assertIn("overwrite", self.export("--anonymize", code=1))
        self.assertEqual(self.config.read_text(), original)

    def test_anonymize_alone_never_loads_tag_rules(self):
        Path(".agent-strace").mkdir()
        self.config.rename(".agent-strace/relative-tags.json")
        args = self.parser.parse_args(self.argv()[:-2] + ["--anonymize"])
        self.assertEqual(cmd_anonymize_export(args, io.StringIO()), 0)
        self.assertEqual(json.loads(self.output.read_text())["meta"]["command"], self.meta.command)

    def test_malformed_rules_and_ambiguous_matches_never_overwrite_output(self):
        self.record(EventType.USER_PROMPT, prompt="INV-81 <OTHER_1> PRIVATE")
        self.output.write_text("keep")
        self.config.unlink()
        self.assertNotIn("private-rules", self.export("--anonymize", code=1))
        for data in (
            b"\xff", b"PRIVATE", b"[]", b"{}", b"[null]",
            b'[{"tag":"A","pattern":"PRIVATE","pattern":"x"}]',
            json.dumps([INVOICE, INVOICE]).encode(),
            json.dumps([INVOICE, RECEIPT | {"extra": "PRIVATE"}]).encode(),
            json.dumps([INVOICE | {"tag": "PRIVATE!"}]).encode(),
            json.dumps([INVOICE | {"tag": "OTHER"}]).encode(),
            json.dumps([INVOICE, RECEIPT | {"pattern": "INV-81"}]).encode(),
            *(json.dumps([INVOICE, RECEIPT | {"pattern": pat}]).encode()
              for pat in (None, 15, "", "[PRIVATE", "(?=PRIVATE)", ".*", "PRIVATE{999999999999}")),
        ):
            with self.subTest(data=data):
                self.config.write_bytes(data)
                error = self.export("--anonymize", code=1)
                self.assertIn("--relative-tags", error)
                self.assertNotIn("PRIVATE", error)
                self.assertNotIn("INV-81", error)
                self.assertEqual(self.output.read_text(), "keep")

    def test_refuse_ignored_rules_and_upload_paths_before_routing(self):
        with patch.object(cli, "cmd_export_scores") as send, patch.object(cli, "TraceStore") as store:
            for flags in (
                (), ("--backend", "otlp"), ("--anonymize", "--metrics"),
                ("--anonymize", "--endpoint", "https://example.test"),
                ("--anonymize", "--relative-tags", "other"),
                ("--anonymize", "--anonymize-config", "other"),
                *(("--anonymize", "--format", fmt) for fmt in ("ocsf", "atif", "csv", "otlp", "ndjson")),
            ):
                with self.subTest(flags=flags):
                    self.export(*flags, code=1)
            send.assert_not_called()
            store.assert_not_called()
        self.assertFalse(self.output.exists())

    def test_cli_skips_product_telemetry_even_on_refusal(self):
        with patch.object(cli, "_product_telemetry") as telemetry, \
                patch.object(sys, "argv", ["agent-strace", *self.argv()]), \
                redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exit_code:
            cli.main()
        self.assertEqual(exit_code.exception.code, 1)
        self.assertFalse(telemetry.mock_calls)
