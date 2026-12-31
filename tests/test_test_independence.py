"""Review test authorship separately from the result of a run."""

from unittest.mock import patch

try:
    import _no_telemetry  # noqa: F401
    from test_reviewability import _Builder, _StoreCase, CWD
except ImportError:
    from tests import _no_telemetry  # noqa: F401
    from tests.test_reviewability import _Builder, _StoreCase, CWD

from agent_trace import reviewability
from agent_trace.external_evidence import ExternalEvidence
from agent_trace.line_attribution import Attribution, AttributionSet
from agent_trace.review_gate import build_change_record
from agent_trace.reviewability import LinkedSession, Threshold, build_report


class TestIndependence(_StoreCase):
    def review(self, *builders, changed=None, external=None):
        links = [LinkedSession(b.save(), "explicit") for b in builders]
        report = build_report(self.store, links, Threshold(), changed_files=changed, external=external)
        finding = self.finding(report, "validation")
        record = build_change_record(report, [], change=None)
        fact = finding.facts["independence"]
        self.assertEqual(record["evidence"]["testing"]["facts"]["independence"], fact)
        return finding, fact

    def test_test_first_and_typescript(self):
        b = _Builder(self.store, "origin000001")
        b.tool("Edit", file_path=CWD + "/tests/test_x.py")
        b.tool("Edit", file_path="src/x.py")
        b.tool("Edit", file_path="ui/x.test.ts")
        b.tool("Edit", file_path="ui/x.ts")
        b.tool("Bash", command="pytest tests/test_x.py", result="exit_code: 0")
        b.tool("Bash", command="jest", result="PASS ui/x.test.ts\nexit_code: 0")
        finding, fact = self.review(b)
        self.assertEqual(finding.status, "present")
        self.assertEqual(fact["same_session"], 2)
        self.assertIn("2 same session", finding.detail)

    def test_package_and_separate_writer(self):
        a = _Builder(self.store, "origin000002")
        a.tool("Edit", file_path="network/codec.go")
        b = _Builder(self.store, "origin000003", start=2000)
        b.tool("Edit", file_path="network/roundtrip_test.go")
        b.tool("Edit", file_path="unrelated/codec_test.go")
        _, fact = self.review(a, b)
        self.assertEqual(fact["separate_session"], 1)
        self.assertEqual(fact["unknown"], 1)

    def test_cypress_component_spec_pairs_with_its_source(self):
        a = _Builder(self.store, "origin000020")
        a.tool("Edit", file_path="ui/Button.tsx")
        b = _Builder(self.store, "origin000021", start=2000)
        b.tool("Edit", file_path="ui/Card.tsx")
        b.tool("Edit", file_path="ui/Button.cy.tsx")
        _, fact = self.review(a, b)
        self.assertEqual(fact["separate_session"], 1)
        self.assertEqual(fact["unknown"], 0)

    def test_no_guess_from_broad_run_or_missing_writer(self):
        b = _Builder(self.store, "origin000004")
        b.tool("Edit", file_path="src/x.py")
        b.tool("Bash", command="pytest", result="exit_code: 0")
        _, fact = self.review(b, changed=["src/x.py", "tests/test_x.py"])
        self.assertEqual(fact["unknown"], 1)
        self.assertEqual(fact["existing"], 0)

    def test_unchanged_named_test_and_human_edit(self):
        b = _Builder(self.store, "origin000005")
        b.tool("Edit", file_path="x.py")
        b.tool("Bash", command="pytest -v", result=(
            "tests/test_old.py::test_private PASSED [100%]\nexit_code: 0"))
        item = Attribution("rev", "tests/test_x.py", "human", "", "", "", ((1, 3),))
        evidence = ExternalEvidence("", "", (), attributions=(AttributionSet("git_ai", "", (item,)),))
        _, fact = self.review(b, changed=["x.py", "tests/test_x.py"], external=evidence)
        self.assertEqual(fact["existing"], 1)
        self.assertEqual(fact["separate_session"], 1)
        self.assertNotIn("private", str(fact))
        self.assertNotIn("test_old.py", str(fact))

    def test_late_edit_and_unlinked_test(self):
        b = _Builder(self.store, "origin000006")
        b.tool("Edit", file_path="x.py")
        b.tool("Bash", command="pytest tests/test_x.py", result="exit_code: 0")
        b.tool("Edit", file_path="tests/test_x.py")
        b.tool("Edit", file_path="tests/test_unrelated.py")
        _, fact = self.review(b)
        self.assertEqual(fact["unknown"], 2)

    def test_unknown_without_diff_and_no_workstation_paths(self):
        b = _Builder(self.store, "origin000007")
        b.tool("Bash", command="pytest -v", result=(
            "/Users/stranger/test_z.py::test_z PASSED\ntest_x.py::test_x PASSED\nexit_code: 0"))
        _, fact = self.review(b)
        self.assertEqual(fact["unknown"], 1)
        self.assertNotIn("stranger", str(fact))
        self.assertNotIn("test_x.py", str(fact))

    def test_collection_alone_is_not_execution(self):
        b = _Builder(self.store, "origin000008")
        b.tool("Bash", command="pytest --collect-only", result="test_x.py::test_x\nexit_code: 0")
        finding = self.finding(self.report(b.save()), "validation")
        self.assertNotIn("independence", finding.facts)

    def test_multiple_writers_are_not_independent(self):
        a = _Builder(self.store, "origin000009")
        a.tool("Edit", file_path="x.py")
        a.tool("Edit", file_path="tests/test_x.py")
        b = _Builder(self.store, "origin000010", start=2000)
        b.tool("Edit", file_path="tests/test_x.py")
        b.tool("Bash", command="pytest tests/test_x.py", result="exit_code: 0")
        _, fact = self.review(a, b)
        self.assertEqual(fact["unknown"], 1)

    def test_run_in_another_session_is_not_a_same_session_run(self):
        a = _Builder(self.store, "origin000011")
        a.tool("Edit", file_path="x.py")
        a.tool("Edit", file_path="test_x.py")
        b = _Builder(self.store, "origin000012", start=2000)
        b.tool("Bash", command="pytest test_x.py", result="exit_code: 0")
        _, fact = self.review(a, b)
        self.assertEqual(fact["unknown"], 1)
        self.assertEqual(fact["same_session"], 0)

    def test_top_level_tests_match_unique_source_in_package(self):
        b = _Builder(self.store, "nested000001")
        b.tool("Edit", file_path="src/pkg/x.py")
        b.tool("Edit", file_path="tests/test_x.py")
        b.tool("Bash", command="pytest tests/test_x.py", result="exit_code: 0")
        _, fact = self.review(b, changed=["src/pkg/x.py", "tests/test_x.py"])
        self.assertEqual(fact["same_session"], 1)

    def test_ambiguous_source_stem_stays_unknown(self):
        b = _Builder(self.store, "nested000002")
        b.tool("Edit", file_path="src/pkg/x.py")
        b.tool("Edit", file_path="tests/test_x.py")
        b.tool("Bash", command="pytest tests/test_x.py", result="exit_code: 0")
        _, fact = self.review(b, changed=["src/pkg/x.py", "other/x.py", "tests/test_x.py"])
        self.assertEqual(fact["unknown"], 1)

    def test_session_below_root_counts_one_test(self):
        b = _Builder(self.store, "nested000003")
        b.events[0].data["cwd"] = CWD + "/packages/api"
        b.tool("Edit", file_path="src/x.ts")
        b.tool("Edit", file_path="src/x.test.ts")
        b.tool("Bash", command="jest", result="PASS src/x.test.ts\nexit_code: 0")
        _, fact = self.review(b, changed=["packages/api/src/x.ts", "packages/api/src/x.test.ts"])
        self.assertEqual(fact["same_session"], 1)
        self.assertEqual(sum(fact.values()), 1)

    def shared_names(self, cwd, root=CWD):
        b = _Builder(self.store, "shared000001")
        b.events[0].data["cwd"] = cwd
        b.tool("Edit", file_path="src/x.ts")
        b.tool("Edit", file_path="src/x.test.ts")
        b.tool("Bash", command="jest", result="PASS src/x.test.ts\nexit_code: 0")
        changed = [
            f"packages/{package}/src/{file}"
            for package in ("web", "api") for file in ("x.ts", "x.test.ts")
        ]
        checkout = reviewability._Checkout(root, frozenset())
        with patch.object(reviewability, "_checkout", return_value=checkout):
            return self.review(b, changed=changed)[1]

    def test_shared_suffix_uses_the_session_package_for_edits_and_runs(self):
        fact = self.shared_names(CWD + "/packages/api")
        self.assertEqual(fact["same_session"], 1)
        self.assertEqual(fact["unknown"], 1)
        self.assertEqual(sum(fact.values()), 2)

    def test_shared_suffix_does_not_credit_an_unrelated_package(self):
        fact = self.shared_names(CWD + "/packages/other")
        self.assertEqual(fact["unknown"], 2)
        self.assertEqual(sum(fact.values()), 2)

    def test_shared_suffix_under_windows_checkout(self):
        fact = self.shared_names(r"c:\Repo\packages\api", r"C:\repo")
        self.assertEqual(fact["same_session"], 1)
        self.assertEqual(sum(fact.values()), 2)

    def test_shared_suffix_outside_checkout_keeps_the_recorded_path(self):
        fact = self.shared_names(CWD + "-elsewhere/packages/api")
        self.assertEqual(fact["unknown"], 2)
        self.assertEqual(fact["same_session"], 1)

    def test_shared_suffix_without_recorded_directory_keeps_the_recorded_path(self):
        fact = self.shared_names("")
        self.assertEqual(fact["unknown"], 2)
        self.assertEqual(fact["same_session"], 1)
