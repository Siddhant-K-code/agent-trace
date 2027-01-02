"""Tests for iac.py — config parsing, apply, and config-diff."""

from __future__ import annotations

import argparse
import json
import os
import re
import socket
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
from pathlib import Path
from typing import Any
from unittest import mock

sys.path.insert(0, "src")

from agent_trace import iac
from agent_trace.iac import (
    ConfigError,
    _parse_yaml,
    _coerce,
    load_config,
    config_diff,
    _apply_workspaces,
    _apply_rbac,
    _apply_identities,
    _apply_team_budgets,
    _http_get,
    cmd_apply,
    cmd_config_diff,
)
from agent_trace.workspace import list_workspaces, create_workspace
from agent_trace.rbac import RBACStore

try:
    from _concurrency import run_concurrently
except ImportError:
    from tests._concurrency import run_concurrently

try:
    from _redirect_servers import ALL_REDIRECTS, ORIGIN_NOTE, REDIRECT_NOTE, RedirectServers
except ImportError:
    from tests._redirect_servers import (
        ALL_REDIRECTS, ORIGIN_NOTE, REDIRECT_NOTE, RedirectServers,
    )


def _run(cmd_fn, argv_dict: dict) -> tuple[int, str]:
    ns = argparse.Namespace(**argv_dict)
    buf = StringIO()
    old = sys.stdout
    sys.stdout = buf
    try:
        rc = cmd_fn(ns)
    finally:
        sys.stdout = old
    return rc, buf.getvalue()


class TestParseYaml(unittest.TestCase):
    def test_empty(self):
        self.assertEqual(_parse_yaml(""), {})

    def test_simple_key_value(self):
        self.assertEqual(_parse_yaml("foo: bar\n")["foo"], "bar")

    def test_int_coercion(self):
        self.assertEqual(_parse_yaml("count: 42\n")["count"], 42)

    def test_float_coercion(self):
        self.assertAlmostEqual(_parse_yaml("amount: 3.14\n")["amount"], 3.14)

    def test_bool_coercion(self):
        self.assertIs(_parse_yaml("flag: true\n")["flag"], True)

    def test_list_of_dicts(self):
        yaml = "workspaces:\n  - name: production\n  - name: staging\n"
        result = _parse_yaml(yaml)
        self.assertEqual(result["workspaces"],
                         [{"name": "production"}, {"name": "staging"}])

    def test_nested_list_item(self):
        yaml = ("team_budgets:\n"
                "  - team: backend\n"
                "    monthly: 500.0\n"
                "    alert_threshold: 0.8\n")
        result = _parse_yaml(yaml)
        self.assertEqual(result["team_budgets"][0]["team"], "backend")
        self.assertAlmostEqual(result["team_budgets"][0]["monthly"], 500.0)
        self.assertAlmostEqual(result["team_budgets"][0]["alert_threshold"], 0.8)

    def test_inline_comment_stripped(self):
        self.assertEqual(_parse_yaml("foo: bar  # comment\n")["foo"], "bar")

    def test_hash_inside_a_value_is_kept(self):
        yaml = ("rbac:\n"
                '  - user: "svc #1"  # quoted\n'
                "    role: admin  # comment\n"
                "  - user: svc#2\n"
                "    role: member\n")
        self.assertEqual(_parse_yaml(yaml)["rbac"], [
            {"user": "svc #1", "role": "admin"},
            {"user": "svc#2", "role": "member"},
        ])

    def test_list_at_any_indent(self):
        expected = {
            "workspaces": [{"name": "prod"}, {"name": "staging"}],
            "rbac": [{"user": "alice@example.com", "role": "admin"}],
        }
        for indent in ("", " ", "  ", "    "):
            with self.subTest(indent=len(indent)):
                yaml = ("workspaces:\n"
                        f"{indent}- name: prod\n"
                        f"{indent}- name: staging\n"
                        "rbac:\n"
                        f"{indent}- user: alice@example.com\n"
                        f"{indent}  role: admin\n")
                self.assertEqual(_parse_yaml(yaml), expected)

    def test_full_config(self):
        yaml = ("workspaces:\n  - name: prod\n"
                "identities:\n  - name: billing-agent\n    team: backend\n"
                "rbac:\n  - user: alice@example.com\n    role: admin\n"
                "  - group: eng@example.com\n    role: member\n")
        self.assertEqual(_parse_yaml(yaml), {
            "workspaces": [{"name": "prod"}],
            "identities": [{"name": "billing-agent", "team": "backend"}],
            "rbac": [
                {"user": "alice@example.com", "role": "admin"},
                {"group": "eng@example.com", "role": "member"},
            ],
        })

    def test_each_list_sets_its_own_indent(self):
        yaml = ("workspaces:\n    - name: prod\n"
                "identities:\n- name: billing-agent\n  team: backend\n"
                "rbac:\n  -   user: alice\n      role: admin\n"
                "  -\n     user: bob\n     role: member\n"
                "  - # note\n    user: carol\n    role: viewer\n")
        self.assertEqual(_parse_yaml(yaml), {
            "workspaces": [{"name": "prod"}],
            "identities": [{"name": "billing-agent", "team": "backend"}],
            "rbac": [
                {"user": "alice", "role": "admin"},
                {"user": "bob", "role": "member"},
                {"user": "carol", "role": "viewer"},
            ],
        })

    def test_line_outside_a_plain_list_is_refused(self):
        cases = {
            "map before the list": (2, "  disabled:\n    - user: bob\n      role: admin\n"),
            "tab before the dash": (2, "\t- user: alice\n\t  role: admin\n"),
            "tab after the dash": (2, "  -\tuser: alice\n    role: admin\n"),
            "tab before a key": (3, "  - user: alice\n\t\trole: admin\n"),
            "key left of the first key": (3, "  - user: alice\n   role: admin\n"),
            "key right of the first key": (3, "  - user: alice\n     role: admin\n"),
            "key level with the dash": (3, "  - user: alice\n  role: admin\n"),
            "key level with a bare dash": (3, "  -\n  user: alice\n"),
            "nested list": (5, "    - user: alice\n      role: viewer\n      groups:\n"
                               "        - user: bob\n          role: admin\n"),
            "nested map": (4, "  - user: alice\n    meta:\n      role: admin\n"),
            "dash left of the list": (3, "    - user: alice\n  - user: bob\n"),
            "dash at the margin": (3, "  - user: alice\n- user: bob\n"),
            "list in a list": (2, "  - - user: alice\n"),
            "item without a key": (2, "  - alice\n"),
            "flow item": (2, "  - {user: alice, role: admin}\n"),
            "quoted key": (2, '  - "user": alice\n    role: admin\n'),
            "anchor on an item": (2, "  - &a user: alice\n    role: admin\n"),
            "no space after the colon": (3, "  - user: alice\n    role:admin\n"),
            "text at the margin": (3, "  - user: alice\nrole\n"),
        }
        for name, (number, block) in cases.items():
            with self.subTest(name):
                with self.assertRaisesRegex(ConfigError, f"^line {number}: .* rbac$"):
                    _parse_yaml("rbac:\n" + block)

    def test_section_line_with_a_value_or_quotes_is_refused(self):
        for line in ("rbac: []", "rbac: ~", "rbac: [{user: alice, role: admin}]",
                     "rbac: &a", "rbac: # note\nrbac: []", '"rbac":', "'rbac' :",
                     "&a rbac:", "!!str rbac:", '!!str &a "rbac":'):
            with self.subTest(line):
                number = 3 + line.count("\n")
                with self.assertRaisesRegex(ConfigError, f"^line {number}: write 'rbac:' alone"):
                    _parse_yaml(f"workspaces:\n  - name: prod\n{line}\n"
                                "  - user: alice\n    role: admin\n")

    def _assert_refused(self, message: str, cases: dict[str, tuple[int, str]],
                        section: str = "rbac") -> None:
        for name, (number, block) in cases.items():
            with self.subTest(name):
                with self.assertRaisesRegex(ConfigError,
                                            f"^line {number}: {message} in {section}$"):
                    _parse_yaml(f"{section}:\n" + block)

    def test_value_without_its_closing_quote_is_refused(self):
        self._assert_refused("expected the closing quote at the end of the value", {
            "string over three lines": (3, '  - user: alice\n    note: "multi\n'
                                           '    role: admin\n    by: ops"\n'),
            "double quote": (2, '  - user: "alice\n    role: admin\n'),
            "single quote": (3, "  - user: alice\n    role: 'admin\n"),
            "other quote at the end": (2, "  - user: \"alice'\n    role: admin\n"),
            "only a quote": (2, '  - user: "\n    role: admin\n'),
            "escaped quote at the end": (2, '  - user: "alice\\"\n    role: admin\n'),
            "text after the quote": (2, '  - user: "alice" bob\n    role: admin\n'),
        })
        self._assert_refused("expected the closing quote at the end of the value", {
            "double quote": (3, '  - name: ci\n    team: "backend\n'),
        }, section="identities")

    def test_anchor_or_alias_value_is_refused(self):
        self._assert_refused("anchors, aliases, tags and '<<' are not supported", {
            "alias": (2, "  - group: *ops\n    role: admin\n"),
            "anchor": (3, "  - user: alice\n    role: &r admin\n"),
            "merged alias": (3, "  - user: alice\n    <<: *defaults\n"),
            "merged map": (3, "  - user: alice\n    <<: {role: admin}\n"),
            "space before the colon": (3, "  - user: alice\n    << : {role: admin}\n"),
        })
        self._assert_refused("anchors, aliases, tags and '<<' are not supported", {
            "anchor": (2, "  - name: &w prod\n"),
        }, section="workspaces")

    def test_tag_value_is_refused(self):
        self._assert_refused("anchors, aliases, tags and '<<' are not supported", {
            "core tag": (2, "  - user: !!str alice\n    role: admin\n"),
            "local tag": (3, "  - user: alice\n    role: !role admin\n"),
        })
        self._assert_refused("anchors, aliases, tags and '<<' are not supported", {
            "core tag": (3, "  - team: backend\n    monthly: !!float 500\n"),
        }, section="team_budgets")

    def test_quotes_and_indicators_in_a_valid_value_are_kept(self):
        for value, expected in (
            ('"*ops"', "*ops"), ("'&ops'", "&ops"), ('"!ops"  # note', "!ops"),
            ("a*b&c!", "a*b&c!"), ("ops *", "ops *"), ("o'brien", "o'brien"), ('5"', '5"'),
            ("<<", "<<"), ('""', ""), ("''", ""), ("'C:\\'", "C:\\"),
            # Escaped quotes are not supported, but do not end the value.
            ("'it''s'", "it''s"), ('"a\\"b"', 'a\\"b'),
        ):
            with self.subTest(value):
                self.assertEqual(_parse_yaml(f"rbac:\n  - user: {value}\n    role: admin\n"),
                                 {"rbac": [{"user": expected, "role": "admin"}]})

    def test_top_level_value_without_its_closing_quote_is_refused(self):
        rbac = "rbac:\n  - user: bob\n    role: admin\n"
        for name, (number, yaml) in {
            "closed in a later block": (1, f'note: "see\n{rbac}retention: "\n'),
            "never closed": (1, f'version: "1\n{rbac}'),
            "single quote": (1, f"note: 'see\n{rbac}retention: '\n"),
            "after a section": (4, f'{rbac}note: "see\n'),
            "closed on the next line": (1, f'note: "see\n  docs"\n{rbac}'),
            "text after the quote": (1, f'note: "see" docs\n{rbac}'),
            "escaped quote at the end": (1, f'note: "see\\"\n{rbac}end: x"\n'),
        }.items():
            with self.subTest(name):
                with self.assertRaisesRegex(
                    ConfigError,
                    f"^line {number}: expected the closing quote at the end of the value$",
                ):
                    _parse_yaml(yaml)

    def test_valid_top_level_values_are_kept(self):
        for value, expected in (
            ('"1"', "1"), ("'see #2'  # note", "see #2"), ('""', ""), ("o'brien", "o'brien"),
            ("&defaults", "&defaults"), ("'it''s'", "it''s"),
        ):
            with self.subTest(value):
                self.assertEqual(
                    _parse_yaml(f"note: {value}\nrbac:\n  - user: bob\n    role: viewer\n"),
                    {"note": expected, "rbac": [{"user": "bob", "role": "viewer"}]},
                )

    def test_top_level_key_without_its_closing_quote_is_refused(self):
        rbac = "rbac:\n  - user: bob\n    role: admin\n"
        for name, (number, yaml) in {
            "single quote": (1, f"'note: x\n{rbac}"),
            "double quote": (1, f'"note: x\n{rbac}'),
            "closed in a later block": (1, f"'note: x\n{rbac}end': y\n"),
            "escaped quote before the colon": (1, f'"note\\": x\n{rbac}'),
            "escaped single quote": (1, f"'it''s: x\n{rbac}"),
            "escaped single quote before the colon": (1, f"'note'': x\n{rbac}"),
            "# after an escaped quote": (1, f"'it''s #1': x\n{rbac}"),
            "after a section": (4, f"{rbac}'note: x\n"),
            "no colon": (1, f'"note\n{rbac}'),
        }.items():
            with self.subTest(name):
                with self.assertRaisesRegex(
                    ConfigError,
                    f"^line {number}: expected the closing quote at the end of the key$",
                ):
                    _parse_yaml(yaml)

    def test_value_after_a_quoted_key_with_a_colon_must_close_its_quote(self):
        for line in ('"a:b": "see', "'a:b': 'see", '"a\\":b": "see', "'it''s:b': \"see"):
            with self.subTest(line):
                with self.assertRaisesRegex(
                    ConfigError, "^line 1: expected the closing quote at the end of the value$"
                ):
                    _parse_yaml(f"{line}\nrbac:\n  - user: bob\n    role: admin\n")

    def test_valid_quoted_top_level_keys_are_kept(self):
        for key in ('"http:"', '"a:b"', "'a: b'", "'it''s: b'", '"a\\": b"', '"a #b"', '"rbac: x"'):
            with self.subTest(key):
                self.assertEqual(
                    _parse_yaml(f"{key}: x\nrbac:\n  - user: bob\n    role: viewer\n"),
                    {key: "x", "rbac": [{"user": "bob", "role": "viewer"}]},
                )

    def test_bare_dash_starts_a_new_item(self):
        yaml = "rbac:\n  - user: alice\n    role: admin\n  -\n    user: bob\n"
        self.assertEqual(_parse_yaml(yaml)["rbac"],
                         [{"user": "alice", "role": "admin"}, {"user": "bob"}])

    def test_line_break_yaml_does_not_have_is_refused(self):
        # str.splitlines() also ends a line at each of these, so the role in
        # the comment was applied: bob became admin, and YAML reads viewer.
        cases = {
            "in a comment": (3, "rbac:\n  - user: bob\n    role: viewer # x{c}    role: admin\n"),
            "in a value": (2, "rbac:\n  - user: bob{c}    role: admin\n"),
            "before a key": (3, "rbac:\n  - user: bob\n{c}    role: admin\n"),
            "after the section key": (1, "rbac:{c}  - user: bob\n    role: admin\n"),
            "in another block": (2, "review:\n  fail_on: missing # {c}rbac:\n"
                                    "rbac:\n  - user: bob\n    role: viewer\n"),
            "in a later line": (4, "rbac:\n  - user: bob\n    role: viewer\n# {c}\n"),
            "with no final line end": (3, "rbac:\n  - user: bob\n"
                                          "    role: viewer # x{c}    role: admin"),
        }
        for code in (0x0B, 0x0C, 0x1C, 0x1D, 0x1E, 0x85, 0x2028, 0x2029):
            why = ("YAML does not allow it" if code < 0x20
                   else "YAML 1.1 ends a line at it and YAML 1.2 does not")
            for name, (number, yaml) in cases.items():
                with self.subTest(name, character=f"U+{code:04X}"):
                    with self.assertRaises(ConfigError) as caught:
                        _parse_yaml(yaml.format(c=chr(code)))
                    self.assertEqual(
                        str(caught.exception),
                        f"line {number}: remove the U+{code:04X} character; {why}",
                    )

    def test_crlf_cr_and_lf_each_end_a_line(self):
        for end in ("\r\n", "\r", "\n"):
            with self.subTest(end=repr(end)):
                yaml = end.join(("rbac:", "  - user: bob", "    role: viewer # x", "", ""))
                self.assertEqual(_parse_yaml(yaml), {"rbac": [{"user": "bob", "role": "viewer"}]})

    def test_tab_in_a_comment_is_not_a_line_break(self):
        yaml = "rbac:\n  - user: bob\n    role: viewer # x\t    role: admin\n"
        self.assertEqual(_parse_yaml(yaml), {"rbac": [{"user": "bob", "role": "viewer"}]})

    def test_lines_in_other_blocks_are_skipped(self):
        yaml = ("review:\n  paths:\n    - src\n   odd\n\t- tab: 1\n"
                "capture:\n- rbac:\n  - user: bob\n    role: admin\n"
                "rbac:\n  - user: alice\n    role: viewer\n"
                "retention:\n  rules:\n      - days: 30\n")
        self.assertEqual(_parse_yaml(yaml), {
            "review": [], "capture": [], "retention": [],
            "rbac": [{"user": "alice", "role": "viewer"}],
        })


class TestCoerce(unittest.TestCase):
    def test_true(self):
        self.assertIs(_coerce("true"), True)

    def test_false(self):
        self.assertIs(_coerce("false"), False)

    def test_int(self):
        self.assertEqual(_coerce("42"), 42)

    def test_float(self):
        self.assertAlmostEqual(_coerce("3.14"), 3.14)

    def test_string(self):
        self.assertEqual(_coerce("hello"), "hello")

    def test_quoted_string(self):
        self.assertEqual(_coerce('"hello world"'), "hello world")


class TestLoadConfig(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.mkdtemp()

    def test_missing_file_returns_empty(self):
        self.assertEqual(load_config(Path(self._tmp) / "nope.yaml"), {})

    def test_loads_yaml(self):
        f = Path(self._tmp) / ".agent-strace.yaml"
        f.write_text("workspaces:\n  - name: prod\n")
        self.assertEqual(load_config(f)["workspaces"], [{"name": "prod"}])

    def test_byte_order_mark_is_dropped(self):
        f = Path(self._tmp) / ".agent-strace.yaml"
        f.write_bytes(b"\xef\xbb\xbfrbac:\r\n  - user: jos\xc3\xa9\r\n    role: admin\r\n")
        self.assertEqual(load_config(f), {"rbac": [{"user": "jos\u00e9", "role": "admin"}]})

    def test_crlf_and_cr_files_read_as_before(self):
        f = Path(self._tmp) / ".agent-strace.yaml"
        for end in (b"\r\n", b"\r"):
            for bom in (b"", b"\xef\xbb\xbf"):
                with self.subTest(end=end, bom=bom):
                    f.write_bytes(bom + end.join((b"rbac:", b"  - user: bob # x",
                                                  b"    role: viewer", b"")))
                    self.assertEqual(load_config(f), {"rbac": [{"user": "bob", "role": "viewer"}]})

    def test_form_feed_in_a_file_is_refused(self):
        f = Path(self._tmp) / ".agent-strace.yaml"
        f.write_bytes(b"rbac:\r\n  - user: bob\r\n    role: viewer # x\x0c    role: admin\r\n")
        with self.assertRaisesRegex(ConfigError, "^line 3: remove the U\\+000C character; "):
            load_config(f)

    def test_config_that_is_not_utf8_is_refused(self):
        f = Path(self._tmp) / ".agent-strace.yaml"
        f.write_text("rbac:\n  - user: alice\n    role: admin\n", encoding="utf-16")
        with self.assertRaisesRegex(ConfigError, "^it is not valid UTF-8$"):
            load_config(f)


class TestApplyWorkspaces(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.mkdtemp()

    def test_creates_new_workspace(self):
        changes = _apply_workspaces({"workspaces": [{"name": "prod"}]},
                                    self._tmp, dry_run=False)
        self.assertTrue(any("+ workspace: prod" in c for c in changes))
        self.assertIn("prod", list_workspaces(self._tmp))

    def test_dry_run_does_not_create(self):
        _apply_workspaces({"workspaces": [{"name": "prod"}]}, self._tmp, dry_run=True)
        self.assertNotIn("prod", list_workspaces(self._tmp))

    def test_existing_workspace_no_change(self):
        create_workspace("prod", self._tmp)
        changes = _apply_workspaces({"workspaces": [{"name": "prod"}]},
                                    self._tmp, dry_run=False)
        self.assertTrue(any("exists" in c for c in changes))

    def test_empty_workspaces(self):
        self.assertEqual(_apply_workspaces({}, self._tmp, dry_run=False), [])


class TestApplyRbac(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.mkdtemp()

    def test_assigns_new_role(self):
        changes = _apply_rbac({"rbac": [{"user": "alice@example.com", "role": "admin"}]},
                               self._tmp, dry_run=False)
        self.assertTrue(any("+ rbac" in c for c in changes))
        self.assertEqual(RBACStore(self._tmp).get_role("alice@example.com"), "admin")

    def test_dry_run_does_not_assign(self):
        _apply_rbac({"rbac": [{"user": "alice@example.com", "role": "admin"}]},
                    self._tmp, dry_run=True)
        self.assertIsNone(RBACStore(self._tmp).get_role("alice@example.com"))

    def test_no_change_when_role_matches(self):
        RBACStore(self._tmp).assign("alice@example.com", "user", "admin")
        changes = _apply_rbac({"rbac": [{"user": "alice@example.com", "role": "admin"}]},
                               self._tmp, dry_run=False)
        self.assertTrue(any("no change" in c for c in changes))

    def test_workspace_role(self):
        changes = _apply_rbac(
            {"rbac": [{"user": "bob@example.com", "role": "workspace:member",
                       "workspace": "prod"}]},
            self._tmp, dry_run=False)
        self.assertTrue(any("workspace:member" in c for c in changes))


class TestApplyIdentities(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.mkdtemp()

    def test_creates_identity(self):
        changes = _apply_identities(
            {"identities": [{"name": "billing-agent", "team": "backend"}]},
            self._tmp, dry_run=False)
        self.assertTrue(any("+ identity: billing-agent" in c for c in changes))
        data = json.loads((Path(self._tmp) / "identities.json").read_text())
        self.assertIn("billing-agent", data)

    def test_dry_run_no_file(self):
        _apply_identities({"identities": [{"name": "billing-agent", "team": "backend"}]},
                          self._tmp, dry_run=True)
        self.assertFalse((Path(self._tmp) / "identities.json").exists())
        self.assertFalse((Path(self._tmp) / "identities.json.lock").exists())

    def test_concurrent_applies_keep_every_identity(self):
        script = """
from agent_trace.iac import _apply_identities
wait_for_start()
for name in sys.argv[3:]:
    _apply_identities({"identities": [{"name": name}]}, sys.argv[2], dry_run=False)
"""
        groups = [[f"agent-{i}-{n}" for n in range(10)] for i in range(5)]
        run_concurrently(script, [[self._tmp, *group] for group in groups])
        data = json.loads((Path(self._tmp) / "identities.json").read_text())
        self.assertEqual(set(data), {name for group in groups for name in group})


class TestApplyTeamBudgets(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.mkdtemp()

    def test_creates_budget(self):
        changes = _apply_team_budgets(
            {"team_budgets": [{"team": "backend", "monthly": 500.0}]},
            self._tmp, dry_run=False)
        self.assertTrue(any("+ team_budget" in c for c in changes))
        data = json.loads((Path(self._tmp) / "team_budgets.json").read_text())
        self.assertIn("backend/", data)

    def test_dry_run_no_file(self):
        _apply_team_budgets({"team_budgets": [{"team": "backend", "monthly": 500.0}]},
                            self._tmp, dry_run=True)
        self.assertFalse((Path(self._tmp) / "team_budgets.json").exists())


class TestConfigDiff(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.mkdtemp()

    def test_no_drift(self):
        create_workspace("prod", self._tmp)
        RBACStore(self._tmp).assign("alice@example.com", "user", "admin")
        cfg = {"workspaces": [{"name": "prod"}],
               "rbac": [{"user": "alice@example.com", "role": "admin"}]}
        self.assertEqual(config_diff(cfg, self._tmp), ["No drift detected."])

    def test_missing_workspace(self):
        lines = config_diff({"workspaces": [{"name": "prod"}]}, self._tmp)
        self.assertTrue(any("+ workspace: prod" in l for l in lines))

    def test_extra_workspace(self):
        create_workspace("orphan", self._tmp)
        lines = config_diff({}, self._tmp)
        self.assertTrue(any("- workspace: orphan" in l for l in lines))

    def test_missing_rbac(self):
        lines = config_diff({"rbac": [{"user": "alice@example.com", "role": "admin"}]},
                            self._tmp)
        self.assertTrue(any("+ rbac: alice@example.com" in l for l in lines))

    def test_changed_rbac(self):
        RBACStore(self._tmp).assign("alice@example.com", "user", "viewer")
        lines = config_diff({"rbac": [{"user": "alice@example.com", "role": "admin"}]},
                            self._tmp)
        self.assertTrue(any("~ rbac" in l and "viewer" in l and "admin" in l
                            for l in lines))


class TestCLIApply(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.mkdtemp()

    def test_apply_creates_workspace(self):
        cfg_file = Path(self._tmp) / ".agent-strace.yaml"
        cfg_file.write_text("workspaces:\n  - name: prod\n")
        rc, out = _run(cmd_apply, {"config": str(cfg_file), "dry_run": False,
                                   "server": "", "auth_key": "", "dir": self._tmp})
        self.assertEqual(rc, 0)
        self.assertIn("+ workspace: prod", out)

    def test_apply_reads_a_list_level_with_its_key(self):
        cfg_file = Path(self._tmp) / ".agent-strace.yaml"
        cfg_file.write_text("workspaces:\n- name: prod\n"
                            "rbac:\n- user: alice@example.com\n  role: admin\n")
        rc, out = _run(cmd_apply, {"config": str(cfg_file), "dry_run": False,
                                   "server": "", "auth_key": "", "dir": self._tmp})
        self.assertEqual(rc, 0)
        self.assertIn("+2 added", out)
        self.assertIn("prod", list_workspaces(self._tmp))
        self.assertEqual(RBACStore(self._tmp).get_role("alice@example.com"), "admin")

    def test_unclosed_top_level_quote_applies_nothing_and_exits_1(self):
        # YAML reads the first config as one note string without an rbac key,
        # and refuses the others, but apply made bob an admin and exited 0.
        cfg_file = Path(self._tmp) / "config.yaml"
        store = Path(self._tmp) / "store"
        store.mkdir()
        args = {"config": str(cfg_file), "server": "", "auth_key": "",
                "dry_run": False, "dir": str(store)}
        rbac = "rbac:\n  - user: bob\n    role: admin\n"
        for text in (f'note: "see\n{rbac}retention: "\n', f'version: "1\n{rbac}',
                     f"'note: x\n{rbac}", f'"a:b": "see\n{rbac}'):
            cfg_file.write_text(text)
            for cmd in (cmd_apply, cmd_config_diff):
                with self.subTest(cmd.__name__, text=text):
                    with mock.patch("sys.stderr", new_callable=StringIO) as err:
                        rc, out = _run(cmd, args)
                    self.assertEqual((rc, out), (1, ""))
                    self.assertIn(f"Invalid config {cfg_file}: line 1: ", err.getvalue())
                    self.assertEqual(list(store.iterdir()), [])

    def test_refused_line_applies_nothing_and_exits_1(self):
        cfg_file = Path(self._tmp) / "config.yaml"
        store = Path(self._tmp) / "store"
        store.mkdir()
        args = {"config": str(cfg_file), "server": "", "auth_key": "",
                "dry_run": False, "dir": str(store)}
        for number, rbac in ((5, "rbac:\n  - user: alice\n   role: admin\n"),
                             (3, "rbac: []\n"),
                             (4, 'rbac:\n  - user: "alice\n    role: admin\n'),
                             (4, "rbac:\n  - group: *ops\n    role: admin\n"),
                             (4, "rbac:\n  - user: !!str alice\n    role: admin\n")):
            cfg_file.write_text("workspaces:\n  - name: prod\n" + rbac)
            for cmd in (cmd_apply, cmd_config_diff):
                with self.subTest(cmd.__name__, rbac=rbac):
                    with mock.patch("sys.stderr", new_callable=StringIO) as err:
                        rc, out = _run(cmd, args)
                    self.assertEqual((rc, out), (1, ""))
                    self.assertIn(f"Invalid config {cfg_file}: line {number}: ", err.getvalue())
                    self.assertEqual(list(store.iterdir()), [])

    def test_line_break_yaml_does_not_have_applies_nothing_and_exits_1(self):
        # Before, apply split the comment at the form feed, made bob an admin
        # and exited 0, while YAML reads role: viewer and a comment.
        cfg_file = Path(self._tmp) / "config.yaml"
        store = Path(self._tmp) / "store"
        store.mkdir()
        args = {"config": str(cfg_file), "server": "", "auth_key": "",
                "dry_run": False, "dir": str(store)}
        for code in (0x0C, 0x0B, 0x1C, 0x85, 0x2028):
            cfg_file.write_text(
                "workspaces:\n  - name: prod\n"
                f"rbac:\n  - user: bob\n    role: viewer # x{chr(code)}    role: admin\n",
                encoding="utf-8",
            )
            for cmd in (cmd_apply, cmd_config_diff):
                with self.subTest(cmd.__name__, character=f"U+{code:04X}"):
                    with mock.patch("sys.stderr", new_callable=StringIO) as err:
                        rc, out = _run(cmd, args)
                    self.assertEqual((rc, out), (1, ""))
                    self.assertRegex(
                        err.getvalue(),
                        f"^Invalid config {re.escape(str(cfg_file))}: "
                        f"line 5: remove the U\\+{code:04X} character; YAML [^\n]*\n$",
                    )
                    self.assertNotIn("admin", err.getvalue())
                    self.assertEqual(list(store.iterdir()), [])

    def test_apply_dry_run(self):
        cfg_file = Path(self._tmp) / ".agent-strace.yaml"
        cfg_file.write_text("workspaces:\n  - name: prod\n")
        rc, out = _run(cmd_apply, {"config": str(cfg_file), "dry_run": True,
                                   "server": "", "auth_key": "", "dir": self._tmp})
        self.assertEqual(rc, 0)
        self.assertIn("dry-run", out)
        self.assertNotIn("prod", list_workspaces(self._tmp))

    def test_apply_missing_config(self):
        rc, _ = _run(cmd_apply, {"config": str(Path(self._tmp) / "missing.yaml"),
                                 "dry_run": False, "server": "", "auth_key": "",
                                 "dir": self._tmp})
        self.assertEqual(rc, 1)

    def test_apply_server_post_redirect_is_an_error(self):
        # urlopen re-sent the POST as a GET with no body and the key, and the
        # workspace was reported as added.
        servers = RedirectServers(self, a_reply=[])
        cfg_file = Path(self._tmp) / ".agent-strace.yaml"
        cfg_file.write_text("workspaces:\n  - name: prod\n")
        for status in ALL_REDIRECTS:
            with self.subTest(status=status):
                servers.redirect(status)
                rc, out = _run(cmd_apply, {"config": str(cfg_file), "dry_run": False,
                                           "server": servers.url, "auth_key": "iac-key",
                                           "dir": self._tmp})
                self.assertEqual(rc, 1)
                self.assertIn(
                    f"  ! workspace: prod: POST {servers.url}/api/workspaces → "
                    f"{status}{REDIRECT_NOTE}\n",
                    out,
                )
                self.assertNotIn("+ workspace: prod", out)
                self.assertEqual(servers.a.methods(), ["GET", "POST"])
                self.assertEqual(servers.b.received(), [])

    def test_apply_server_get_redirect_to_another_origin_is_refused(self):
        # urlopen sent the key to B and read B's list, so prod was reported
        # as already on the server. Then the refusal counted as an empty
        # list, and prod was POSTed to A.
        servers = RedirectServers(
            self, methods=("GET",), reply=[{"name": "prod"}], a_reply=[]
        )
        cfg_file = Path(self._tmp) / ".agent-strace.yaml"
        cfg_file.write_text("workspaces:\n  - name: prod\n")
        for status in ALL_REDIRECTS:
            with self.subTest(status=status):
                servers.redirect(status)
                rc, out = _run(cmd_apply, {"config": str(cfg_file), "dry_run": False,
                                           "server": servers.url, "auth_key": "iac-key",
                                           "dir": self._tmp})
                self.assertEqual(rc, 1)
                self.assertIn(
                    f"  {_LIST_FAILED}GET {servers.url}/api/workspaces → "
                    f"{status}{ORIGIN_NOTE}\n",
                    out,
                )
                self.assertNotIn("exists on server", out)
                self.assertEqual(servers.a.methods(), ["GET"])
                self.assertEqual(servers.b.received(), [])


# A server's raw status line. Shown raw, it erases the line, writes to the
# clipboard (OSC 52), rings the bell and moves the cursor back.
_BAD_STATUS_LINE = "\x1b[2K\x1b]52;c;aWQK\x07EVIL 200 OK\r\n"
_BAD_STATUS_LINE_SHOWN = "\\x1b[2K\\x1b]52;c;aWQK\\x07EVIL 200 OK\\r\\n"
_LIST_FAILED = "! workspaces: could not list them on the server, so nothing was applied: "
_NOT_A_LIST = "the reply is not a list of workspaces with names"
_RBAC = "rbac:\n  - user: alice@example.com\n    role: admin\n"
_PROD_AND_RBAC = "workspaces:\n  - name: prod\n" + _RBAC
_PROD_AND_STAGING = "workspaces:\n  - name: prod\n  - name: staging\n"
_ALICE = "alice@example.com → admin"
_ALICE_POST = {
    "principal": "alice@example.com", "principal_type": "user",
    "role": "admin", "workspace_id": "",
}


def _http_reply(status: str, body: bytes = b"") -> bytes:
    """Return a whole HTTP/1.0 response with *status* and *body*."""
    return f"HTTP/1.0 {status}\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body


def _json_reply(value: Any) -> bytes:
    return _http_reply("200 OK", json.dumps(value).encode())


class _ScriptedServer(ThreadingHTTPServer):
    """Answer each request with the bytes scripted for its method and path.

    An entry in *script* is the whole response, status line included, so it
    can be a bad status line or a body that is not JSON. Empty bytes close
    the connection with no reply. A request with no entry gets 200 and {}.
    """

    daemon_threads = True
    block_on_close = False

    def __init__(self, script: dict[str, bytes]) -> None:
        super().__init__(("127.0.0.1", 0), _ScriptedHandler)
        self.url = f"http://127.0.0.1:{self.server_address[1]}"
        self.script = script
        self.lock = threading.Lock()
        self._received: list[tuple[str, str, Any]] = []

    def handle_error(self, request, client_address) -> None:
        pass  # the client gave up and closed the connection

    def record(self, method: str, path: str, body: bytes) -> None:
        with self.lock:
            self._received.append((method, path, json.loads(body) if body else None))

    def requests(self) -> list[tuple[str, str, Any]]:
        """Return the method, path and JSON body of each request, in order."""
        with self.lock:
            return list(self._received)

    def clear(self) -> None:
        with self.lock:
            self._received.clear()


class _ScriptedHandler(BaseHTTPRequestHandler):
    def log_message(self, *args: Any) -> None:
        pass

    def _answer(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        self.server.record(self.command, self.path, self.rfile.read(length))
        key = f"{self.command} {self.path}"
        self.wfile.write(self.server.script.get(key, _json_reply({})))

    do_GET = do_POST = _answer


class TestApplyServerListing(unittest.TestCase):
    """apply --server lists the server's workspaces before it sends anything."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self._tmp = tmp.name
        self._config = Path(self._tmp) / ".agent-strace.yaml"
        # A proxy from the environment or the system must not see these.
        environ = mock.patch.dict(os.environ, {"no_proxy": "*"})
        environ.start()
        self.addCleanup(environ.stop)

    def _serve(self, script: dict[str, bytes]) -> _ScriptedServer:
        server = _ScriptedServer(script)
        thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True,
        )
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def _apply(self, config: str, server: str, dry_run: bool) -> tuple[int, str]:
        self._config.write_text(config)
        return _run(cmd_apply, {"config": str(self._config), "dry_run": dry_run,
                                "server": server, "auth_key": "iac-key", "dir": self._tmp})

    def _assert_output(
        self, out: str, dry_run: bool, *changes: str, added: int = 0, errors: int = 0,
    ) -> None:
        """Check that apply printed its header, *changes* and the summary, and nothing else."""
        prefix = "[dry-run] " if dry_run else ""
        header, _, rest = out.partition("\n")
        self.assertEqual(header.rstrip("."), f"{prefix}Applying {self._config}")
        lines = "".join(f"  {change}\n" for change in changes)
        self.assertEqual(
            rest, f"{lines}\n{prefix}Done. +{added} added, ~0 updated, !{errors} errors\n"
        )

    def _assert_no_raw_controls(self, out: str) -> None:
        for char in ("\x1b", "\x07", "\r"):
            self.assertNotIn(char, out)

    def test_unsendable_auth_key_is_refused_before_any_request(self):
        # http.client refused the header with a ValueError that repeated the
        # key, and apply printed it as why the listing failed.
        server = self._serve({})
        self._config.write_text(_PROD_AND_RBAC)
        for dry_run in (False, True):
            stderr = StringIO()
            with self.subTest(dry_run=dry_run), mock.patch("sys.stderr", stderr):
                rc, out = _run(cmd_apply, {"config": str(self._config), "dry_run": dry_run,
                                           "server": server.url, "auth_key": "top-secret\nX: y",
                                           "dir": self._tmp})
                self.assertEqual(rc, 1)
                self.assertEqual(out, "")
                self.assertEqual(
                    stderr.getvalue(),
                    "--auth-key holds a character that is not printable ASCII, such as a newline\n",
                )
                self.assertEqual(server.requests(), [])

    def test_failed_listing_sends_nothing_and_exits_1(self):
        # Each failure counted as a server with no workspaces. --dry-run
        # showed prod as new and exited 0, and a real run POSTed prod and
        # the RBAC entry.
        server = self._serve({})
        url = f"{server.url}/api/workspaces"
        replies = [
            ("500", _http_reply("500 Internal Server Error"), f"GET {url} → 500"),
            ("no reply", b"", "Remote end closed connection without response"),
            ("bad status line", b"NOT HTTP\r\n", "NOT HTTP\\r\\n"),
            ("invalid JSON", _http_reply("200 OK", b"not json"),
             "Expecting value: line 1 column 1 (char 0)"),
        ]
        for shape in ({}, {"name": "prod"}, None, ["prod"], [{"id": 1}], [{"name": 5}],
                      [{"name": "prod"}, {"id": 1}]):
            replies.append((json.dumps(shape), _json_reply(shape), _NOT_A_LIST))
        for label, reply, reason in replies:
            for dry_run in (False, True):
                with self.subTest(reply=label, dry_run=dry_run):
                    server.script["GET /api/workspaces"] = reply
                    server.clear()
                    rc, out = self._apply(_PROD_AND_RBAC, server.url, dry_run)
                    self._assert_output(out, dry_run, _LIST_FAILED + reason, errors=1)
                    self.assertEqual(rc, 1)
                    self.assertEqual(server.requests(), [("GET", "/api/workspaces", None)])

    def test_refused_connection_sends_nothing_and_exits_1(self):
        # A port that was listening a moment ago and is now closed. A bound
        # socket that never listens is not enough: macOS drops the SYN.
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            url = f"http://127.0.0.1:{listener.getsockname()[1]}"
        for dry_run in (False, True):
            with self.subTest(dry_run=dry_run), \
                    mock.patch.object(iac, "_http_get", wraps=iac._http_get) as get, \
                    mock.patch.object(iac, "_http_post", wraps=iac._http_post) as post:
                rc, out = self._apply(_PROD_AND_RBAC, url, dry_run)
                reason = re.search(r"<urlopen error [^\n]+>", out)
                self.assertIsNotNone(reason, out)
                self._assert_output(out, dry_run, _LIST_FAILED + reason.group(), errors=1)
                self.assertEqual(rc, 1)
                get.assert_called_once_with(f"{url}/api/workspaces", "iac-key")
                post.assert_not_called()

    def test_failed_listing_shows_the_reason_as_escapes(self):
        # http.client gives the server's raw status line as the error text.
        server = self._serve({"GET /api/workspaces": _BAD_STATUS_LINE.encode("latin-1")})
        for dry_run in (False, True):
            with self.subTest(dry_run=dry_run):
                server.clear()
                rc, out = self._apply(_PROD_AND_RBAC, server.url, dry_run)
                self._assert_output(out, dry_run, _LIST_FAILED + _BAD_STATUS_LINE_SHOWN, errors=1)
                self._assert_no_raw_controls(out)
                self.assertEqual(rc, 1)
                self.assertEqual(server.requests(), [("GET", "/api/workspaces", None)])

    def test_failed_workspace_post_shows_the_reason_as_escapes(self):
        server = self._serve({
            "GET /api/workspaces": _json_reply([]),
            "POST /api/workspaces": _BAD_STATUS_LINE.encode("latin-1"),
        })
        rc, out = self._apply("workspaces:\n  - name: prod\n", server.url, False)
        self._assert_output(out, False, f"! workspace: prod: {_BAD_STATUS_LINE_SHOWN}", errors=1)
        self._assert_no_raw_controls(out)
        self.assertEqual(rc, 1)
        self.assertEqual(server.requests(), [
            ("GET", "/api/workspaces", None),
            ("POST", "/api/workspaces", {"name": "prod"}),
        ])

    def test_failed_rbac_post_shows_the_reason_as_escapes(self):
        server = self._serve({
            "GET /api/workspaces": _json_reply([{"name": "prod"}]),
            "POST /api/rbac": _BAD_STATUS_LINE.encode("latin-1"),
        })
        rc, out = self._apply(_PROD_AND_RBAC, server.url, False)
        self._assert_output(
            out,
            False,
            "  workspace: prod (exists on server)",
            f"! rbac: {_ALICE}: {_BAD_STATUS_LINE_SHOWN}",
            errors=1,
        )
        self._assert_no_raw_controls(out)
        self.assertEqual(rc, 1)
        self.assertEqual(server.requests(), [
            ("GET", "/api/workspaces", None),
            ("POST", "/api/rbac", _ALICE_POST),
        ])

    def test_rbac_only_config_makes_no_get(self):
        # The listing only matters for workspaces with names, so an apply
        # without them does not depend on it.
        server = self._serve({"GET /api/workspaces": _http_reply("500 Internal Server Error")})
        configs = {"rbac only": _RBAC, "no workspace name": "workspaces:\n  - team: a\n" + _RBAC}
        for label, config in configs.items():
            for dry_run in (False, True):
                with self.subTest(config=label, dry_run=dry_run):
                    server.clear()
                    rc, out = self._apply(config, server.url, dry_run)
                    self._assert_output(out, dry_run, f"+ rbac: {_ALICE}", added=1)
                    self.assertEqual(rc, 0)
                    posts = [] if dry_run else [("POST", "/api/rbac", _ALICE_POST)]
                    self.assertEqual(server.requests(), posts)

    def test_get_is_made_when_a_later_workspace_has_a_name(self):
        # The first workspace has no name. The GET must still be made for prod.
        server = self._serve({"GET /api/workspaces": _json_reply([{"name": "prod"}])})
        for dry_run in (False, True):
            with self.subTest(dry_run=dry_run):
                server.clear()
                rc, out = self._apply(
                    "workspaces:\n  - team: a\n  - name: prod\n", server.url, dry_run,
                )
                self._assert_output(out, dry_run, "  workspace: prod (exists on server)")
                self.assertEqual(rc, 0)
                self.assertEqual(server.requests(), [("GET", "/api/workspaces", None)])

    def test_listed_workspace_exists_and_the_others_are_posted(self):
        server = self._serve({"GET /api/workspaces": _json_reply([{"name": "prod"}])})
        for dry_run in (False, True):
            with self.subTest(dry_run=dry_run):
                server.clear()
                rc, out = self._apply(_PROD_AND_STAGING + _RBAC, server.url, dry_run)
                self._assert_output(
                    out,
                    dry_run,
                    "  workspace: prod (exists on server)",
                    "+ workspace: staging",
                    f"+ rbac: {_ALICE}",
                    added=2,
                )
                self.assertEqual(rc, 0)
                posts = [] if dry_run else [
                    ("POST", "/api/workspaces", {"name": "staging"}),
                    ("POST", "/api/rbac", _ALICE_POST),
                ]
                self.assertEqual(server.requests(), [("GET", "/api/workspaces", None)] + posts)

    def test_empty_listing_posts_every_workspace(self):
        server = self._serve({"GET /api/workspaces": _json_reply([])})
        for dry_run in (False, True):
            with self.subTest(dry_run=dry_run):
                server.clear()
                rc, out = self._apply(_PROD_AND_STAGING, server.url, dry_run)
                self._assert_output(
                    out, dry_run, "+ workspace: prod", "+ workspace: staging", added=2,
                )
                self.assertEqual(rc, 0)
                posts = [] if dry_run else [
                    ("POST", "/api/workspaces", {"name": "prod"}),
                    ("POST", "/api/workspaces", {"name": "staging"}),
                ]
                self.assertEqual(server.requests(), [("GET", "/api/workspaces", None)] + posts)


class TestHTTPGet(unittest.TestCase):
    def setUp(self):
        self.servers = RedirectServers(self, methods=("GET",), reply=[{"name": "prod"}])
        self.url = self.servers.url + "/api/workspaces"

    def test_redirect_to_another_origin_is_an_error(self):
        # urlopen sent the key to the host in Location.
        servers = self.servers
        for status in ALL_REDIRECTS:
            with self.subTest(status=status):
                servers.redirect(status)
                with self.assertRaises(RuntimeError) as caught:
                    _http_get(self.url, "iac-key")
                self.assertEqual(
                    str(caught.exception), f"GET {self.url} → {status}{ORIGIN_NOTE}"
                )
                # Closed, so Python 3.14 prints no ResourceWarning for it.
                self.assertTrue(caught.exception.__cause__.fp.closed)
                self.assertEqual(servers.a.methods(), ["GET"])
                self.assertEqual(servers.b.received(), [])

    def test_redirect_to_the_same_origin_is_followed(self):
        servers = self.servers
        servers.redirect(301, servers.moved)
        self.assertEqual(_http_get(self.url, "iac-key"), [{"name": "prod"}])
        self.assertEqual(
            [(r.path, r.headers["Authorization"]) for r in servers.a.received()],
            [
                ("/api/workspaces", "Bearer iac-key"),
                ("/moved/api/workspaces", "Bearer iac-key"),
            ],
        )
        self.assertEqual(servers.b.received(), [])


class TestCLIConfigDiff(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.mkdtemp()

    def test_config_diff_no_drift(self):
        create_workspace("prod", self._tmp)
        cfg_file = Path(self._tmp) / ".agent-strace.yaml"
        cfg_file.write_text("workspaces:\n  - name: prod\n")
        rc, out = _run(cmd_config_diff, {"config": str(cfg_file), "dir": self._tmp})
        self.assertEqual(rc, 0)
        self.assertIn("No drift", out)

    def test_config_diff_shows_missing(self):
        cfg_file = Path(self._tmp) / ".agent-strace.yaml"
        cfg_file.write_text("workspaces:\n  - name: prod\n")
        rc, out = _run(cmd_config_diff, {"config": str(cfg_file), "dir": self._tmp})
        self.assertEqual(rc, 0)
        self.assertIn("prod", out)


if __name__ == "__main__":
    unittest.main()
