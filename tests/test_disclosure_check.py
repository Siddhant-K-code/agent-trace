"""Tests for the disclosure-vs-evidence check in agent-strace review."""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from agent_trace.cli import build_parser
from agent_trace.disclosure_check import (
    DEFAULT_PATTERNS,
    MAX_PR_BODY,
    DisclosureConfig,
    DisclosureConfigError,
    assess_disclosure,
    match_patterns,
    parse_config,
    read_pr_body,
)
from agent_trace.external_evidence import (
    SOURCE_AGENT_TRACE,
    SOURCE_CLAUDE_OTEL,
    SOURCE_COPILOT,
    SOURCE_GIT_AI,
    ExternalEvidence,
    ExternalSignal,
    collect_external_evidence,
)
from agent_trace.models import EventType, SessionMeta, TraceEvent
from agent_trace.pr_comment import cmd_pr_comment
from agent_trace.reviewability import (
    LinkedSession,
    ReviewConfigError,
    cmd_review,
    load_disclosure,
    load_threshold,
)
from agent_trace.store import TraceStore

HAS_GIT = shutil.which("git") is not None
BRANCH = "feature/disclose"
AGENT_EMAIL = "198982749+Copilot@users.noreply.github.com"
AGENT_COAUTHOR = f"Co-authored-by: copilot-swe-agent[bot] <{AGENT_EMAIL}>"
SESSION_URL = "https://github.com/octo-org/sheet/sessions/7f6a2b1c-1d2e-4f3a-9b8c-0d1e2f3a4b5c"
PR_ENV = ("GITHUB_EVENT_PATH", "CI_MERGE_REQUEST_IID", "CI_MERGE_REQUEST_DESCRIPTION",
          "CI_MERGE_REQUEST_DESCRIPTION_IS_TRUNCATED")


def _no_pr_env():
    env = patch.dict(os.environ)
    env.start()
    for name in PR_ENV:
        os.environ.pop(name, None)
    return env


def _config(mode="check", body=None, sources=("pr_body",), patterns=DEFAULT_PATTERNS):
    return DisclosureConfig(mode, tuple(patterns), tuple(sources), "flags", body,
                            "file" if body is not None else "")


def _signal(source=SOURCE_COPILOT, status="present", **facts):
    return ExternalSignal(source, status, "medium", "detail", facts=facts)


class TestPatterns(unittest.TestCase):
    def test_ticked_box_counts_and_unticked_does_not(self):
        pattern = ["This PR used AI assistance"]
        for line, found in (
            ("- [x] This PR used AI assistance", True),
            ("* [X] this pr used ai ASSISTANCE", True),
            ("1. [x] This PR used AI assistance", True),
            ("- [ ] This PR used AI assistance", False),
            ("  + [ ] This PR used AI assistance", False),
            ("This PR used AI assistance: yes", True),
        ):
            with self.subTest(line=line):
                self.assertEqual(bool(match_patterns(line, pattern)), found)

    def test_comments_and_code_fences_are_not_read(self):
        hidden = [
            "<!-- Assisted-by: Claude -->",
            "<!--\nAssisted-by: Claude\n-->",
            "intro\n<!-- unclosed\nAssisted-by: Claude",
            "```\nAssisted-by: Claude\n```",
            "~~~~text\nAssisted-by: Claude\n~~~~",
        ]
        for body in hidden:
            with self.subTest(body=body):
                self.assertEqual(match_patterns(body, DEFAULT_PATTERNS), [])
        shown = "<!-- a -->\r\n```\nx\n```\r\nassisted-BY: Claude\r\n"
        self.assertEqual(match_patterns(shown, DEFAULT_PATTERNS), ["Assisted-by:"])

    def test_text_that_only_looks_like_a_comment_or_fence_is_read(self):
        shown = [
            "Fixes parsing of the `<!--` marker.\n\nAssisted-by: Claude",
            "```make test``` passes locally.\n\nAssisted-by: Claude",
            "Replaces `<!--` and `-->` Assisted-by: Claude",
            "<!-- note --> Assisted-by: Claude",
            "```\n<!-- in code\n```\nAssisted-by: Claude",
        ]
        for body in shown:
            with self.subTest(body=body):
                self.assertEqual(match_patterns(body, DEFAULT_PATTERNS), ["Assisted-by:"])
        hidden = ["x <!-- Assisted-by: Claude --> y", "<!--\n```\n-->\nGenerated-by: X\n"]
        self.assertEqual(match_patterns(hidden[0], DEFAULT_PATTERNS), [])
        self.assertEqual(match_patterns(hidden[1], DEFAULT_PATTERNS), ["Generated-by:"])

    def test_matches_keep_configured_order(self):
        body = ("Made-with: Cursor\nGenerated with [Claude Code]\nGENERATED-BY: Gemini\n"
                "Assisted-by: Claude\nAssisted-by: Copilot\n"
                "Made with [Cursor](https://cursor.com)")
        self.assertEqual(match_patterns(body, DEFAULT_PATTERNS), list(DEFAULT_PATTERNS))

    def test_grok_build_pr_footer_matches_by_default(self):
        # The footer Grok Build (formerly Cursor) writes into PR descriptions.
        body = "## Summary\n\nFixes the parser.\n\nMade with [Cursor](https://cursor.com)\n"
        self.assertEqual(match_patterns(body, DEFAULT_PATTERNS), ["Made with [Cursor]"])

    def test_pattern_is_a_substring_not_a_regex(self):
        self.assertEqual(match_patterns("Generated with C", ["Generated with [Claude Code]"]), [])
        self.assertEqual(match_patterns("a.b", ["a*b"]), [])


class TestConfig(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cwd = os.getcwd()
        os.chdir(tmp.name)
        self.addCleanup(os.chdir, cwd)
        self.addCleanup(_no_pr_env().stop)

    def test_defaults_are_off(self):
        config = load_disclosure()
        self.assertEqual((config.mode, config.patterns, config.sources, config.source),
                         ("off", DEFAULT_PATTERNS, ("pr_body", "commits"), "default"))
        self.assertFalse(config.enabled)

    def test_yaml_block_then_flag(self):
        Path(".agent-strace.yaml").write_text(
            "review:\n"
            "  fail_on: none\n"
            "  disclosure: report\n"
            "  disclosure_patterns:\n"
            "    - \"- [x] AI was used\"\n"
            "    - Assisted-by:  # trailer\n"
            "    - 'AI use: #ai-assisted'  # tag\n"
            "  disclosure_sources: pr_body\n"
        )
        config = load_disclosure()
        self.assertEqual(config.mode, "report")
        self.assertEqual(config.patterns,
                         ("- [x] AI was used", "Assisted-by:", "AI use: #ai-assisted"))
        self.assertEqual(config.sources, ("pr_body",))
        self.assertEqual(config.source, ".agent-strace.yaml")
        self.assertEqual(load_disclosure(mode="check").source, ".agent-strace.yaml + flags")
        self.assertEqual(load_threshold().fail_on, ())

    def test_invalid_settings_are_refused(self):
        cases = [
            ({"disclosure": "strict"}, "invalid disclosure"),
            ({"disclosure": False}, "invalid disclosure"),
            ({"disclosure_patterns": []}, "empty"),
            ({"disclosure_patterns": None}, "empty"),
            ({"disclosure_patterns": ["  "]}, "empty pattern"),
            ({"disclosure_patterns": ["a\tb"]}, "control character"),
            ({"disclosure_patterns": ["x" * 201]}, "longer than"),
            ({"disclosure_patterns": [1]}, "must be strings"),
            ({"disclosure_patterns": [f"p{i}" for i in range(51)]}, "more than 50"),
            ({"disclosure_sources": "pr_body,issue"}, "invalid disclosure source"),
            ({"disclosure_sources": "pr_body,"}, "empty value"),
            ({"disclosure_sources": 3}, "pr_body, commits, or both"),
        ]
        for values, message in cases:
            with self.subTest(values=values):
                with self.assertRaises(DisclosureConfigError) as ctx:
                    parse_config(values)
                self.assertIn(message, str(ctx.exception))
        with self.assertRaises(DisclosureConfigError):
            parse_config({}, mode="always")

    def test_config_errors_and_unknown_keys_are_review_errors(self):
        Path("bad.json").write_text(json.dumps({"review": {"disclosure": "maybe"}}))
        with self.assertRaisesRegex(ReviewConfigError, "invalid disclosure"):
            load_disclosure("bad.json")
        Path("typo.json").write_text(json.dumps({"review": {"disclosure_mode": "check"}}))
        for load in (load_disclosure, load_threshold):
            with self.subTest(load=load.__name__):
                with self.assertRaisesRegex(ReviewConfigError, "'disclosure_mode'"):
                    load("typo.json")

    def test_pr_body_flag_needs_the_check_on(self):
        Path("body.md").write_text("x")
        with self.assertRaisesRegex(ReviewConfigError, "--pr-body needs"):
            load_disclosure(pr_body="body.md")
        Path("c.json").write_text(json.dumps({"review": {"disclosure_sources": "commits"}}))
        with self.assertRaisesRegex(ReviewConfigError, "--pr-body needs"):
            load_disclosure("c.json", mode="check", pr_body="body.md")
        self.assertEqual(load_disclosure(mode="report", pr_body="body.md").pr_body, "x")


class TestReadPrBody(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.addCleanup(_no_pr_env().stop)

    def event(self, payload) -> str:
        path = self.dir / "event.json"
        path.write_text(json.dumps(payload))
        return str(path)

    def test_file_wins_and_is_capped(self):
        path = self.dir / "body.md"
        path.write_text("a" * (MAX_PR_BODY + 5))
        os.environ["GITHUB_EVENT_PATH"] = self.event({"pull_request": {"body": "event"}})
        text, origin, truncated = read_pr_body(str(path))
        self.assertEqual((len(text), origin, truncated), (MAX_PR_BODY, "file", True))
        with self.assertRaisesRegex(DisclosureConfigError, "could not read --pr-body"):
            read_pr_body(str(self.dir / "missing.md"))

    def test_github_event(self):
        os.environ["GITHUB_EVENT_PATH"] = self.event({"pull_request": {"body": "Assisted-by: X"}})
        self.assertEqual(read_pr_body(), ("Assisted-by: X", "github_event", False))
        os.environ["GITHUB_EVENT_PATH"] = self.event({"pull_request": {"body": None}})
        self.assertEqual(read_pr_body(), ("", "github_event", False))
        os.environ["GITHUB_EVENT_PATH"] = self.event({"ref": "refs/heads/main"})
        self.assertEqual(read_pr_body(), (None, "", False))
        os.environ["GITHUB_EVENT_PATH"] = str(self.dir / "missing.json")
        self.assertEqual(read_pr_body(), (None, "", False))

    def test_gitlab_merge_request(self):
        os.environ.update(CI_MERGE_REQUEST_IID="4", CI_MERGE_REQUEST_DESCRIPTION="body",
                          CI_MERGE_REQUEST_DESCRIPTION_IS_TRUNCATED="true")
        self.assertEqual(read_pr_body(), ("body", "gitlab_ci", True))
        del os.environ["CI_MERGE_REQUEST_IID"]
        self.assertEqual(read_pr_body(), (None, "", False))


class TestStates(unittest.TestCase):
    def test_pr_body_states(self):
        session = [LinkedSession("s1", "branch")]
        cases = [
            ("no ai", session, "evidence_not_declared", True),
            ("Assisted-by: Claude", session, "consistent", False),
            ("Assisted-by: Claude", [], "declared_no_evidence", False),
            ("no ai", [], "consistent", False),
            ("no ai", [LinkedSession("s1", "commit_time")], "consistent", False),
            ("no ai", [LinkedSession("s1", "latest")], "consistent", False),
            ("no ai", [LinkedSession("s1", "file_overlap")], "evidence_not_declared", True),
            ("no ai", [LinkedSession("s1", "file_overlap_unverified")], "consistent", False),
            ("no ai", [LinkedSession("s1", "file_overlap_other_branch")], "consistent", False),
            (None, session, "not_compared", False),
        ]
        for body, linked, state, fails in cases:
            with self.subTest(body=body, linked=linked):
                result = assess_disclosure(_config(body=body), linked, None)
                self.assertEqual(result.state, state)
                self.assertEqual(result.fails_check, fails)
                report = assess_disclosure(_config("report", body=body), linked, None)
                self.assertEqual(report.state, state)
                self.assertFalse(report.fails_check)

    def test_weak_links_are_listed_not_counted(self):
        result = assess_disclosure(_config(body=""), [LinkedSession("s1", "latest")], None)
        self.assertEqual(result.to_dict()["observed"]["weak_sessions"], ["s1"])
        self.assertIn("not counted", dict(result.lines())["Observed"])

    def test_external_signals_count_as_evidence(self):
        external = ExternalEvidence("", "logs.json", (_signal(SOURCE_CLAUDE_OTEL),))
        result = assess_disclosure(_config(body=""), [], external)
        self.assertEqual(result.state, "evidence_not_declared")
        missing = ExternalEvidence("", "logs.json", (_signal(SOURCE_CLAUDE_OTEL, "missing"),))
        self.assertEqual(assess_disclosure(_config(body=""), [], missing).state, "consistent")

    def test_review_note_sessions_count_only_on_the_head_commit(self):
        head = assess_disclosure(_config(body=""), [LinkedSession("s1", "note")], None)
        self.assertEqual((head.state, head.sessions, head.from_note),
                         ("evidence_not_declared", ("s1",), True))
        self.assertEqual(dict(head.lines())["Observed"],
                         "1 session in the review note on the head commit")
        weak = assess_disclosure(_config(body=""), [LinkedSession("s1", "note_patch_id")], None)
        self.assertEqual((weak.state, weak.weak_sessions), ("consistent", ("s1",)))
        self.assertIn("review note found by a weak link, not counted",
                      dict(weak.lines())["Observed"])
        self.assertFalse(
            assess_disclosure(_config(body=""), [LinkedSession("s1", "branch")], None).from_note
        )

    def test_line_attribution_is_evidence_and_never_a_declaration(self):
        for source in (SOURCE_GIT_AI, SOURCE_AGENT_TRACE):
            with self.subTest(source=source):
                lines = ExternalEvidence("", "", (_signal(source, ai_lines=3),))
                result = assess_disclosure(_config(body=""), [], lines)
                self.assertEqual(result.state, "evidence_not_declared")
                self.assertEqual(result.declaration_signals, ())
                unread = ExternalEvidence(
                    "", "", (_signal(source, "inconclusive", read_error=True),))
                self.assertEqual(assess_disclosure(_config(body=""), [], unread).state,
                                 "consistent")

    def test_not_compared_names_what_was_not_read(self):
        result = assess_disclosure(_config(sources=("pr_body", "commits")), [], None)
        self.assertEqual(result.state, "not_compared")
        self.assertEqual(result.unread, ("pr_body", "commits"))
        self.assertIn("the PR description and commit messages could not be read.",
                      result.detail)
        result = assess_disclosure(_config(body="", sources=("pr_body", "commits")),
                                   [LinkedSession("s1", "branch")], None)
        self.assertEqual(result.state, "not_compared")
        self.assertIn("commit messages could not be read, and the PR description declares no",
                      result.detail)
        declared = assess_disclosure(_config(body="Assisted-by: X", sources=("pr_body", "commits")),
                                     [LinkedSession("s1", "branch")], None)
        self.assertEqual(declared.state, "consistent")

    def test_truncated_description_without_a_match_is_not_compared(self):
        session = [LinkedSession("s1", "branch")]
        truncated = DisclosureConfig("check", DEFAULT_PATTERNS, ("pr_body",), "flags",
                                     "no ai", "gitlab_ci", True)
        result = assess_disclosure(truncated, session, None)
        self.assertEqual((result.state, result.fails_check), ("not_compared", False))
        self.assertIn("truncated before any pattern matched", result.detail)
        self.assertIn("the full PR description (--pr-body FILE)", result.detail)
        self.assertEqual(dict(result.lines())["Declared"],
                         "PR description (truncated) matches no pattern")
        matched = DisclosureConfig("check", DEFAULT_PATTERNS, ("pr_body",), "flags",
                                   "Assisted-by: X", "gitlab_ci", True)
        self.assertEqual(assess_disclosure(matched, session, None).state, "consistent")

    def test_json_never_holds_the_pr_body(self):
        body = "Secret plan zebra-quartz-77\nAssisted-by: Claude"
        result = assess_disclosure(_config(body=body), [], None)
        payload = json.dumps(result.to_dict())
        self.assertNotIn("zebra-quartz-77", payload)
        self.assertNotIn("zebra-quartz-77", repr(_config(body=body)))
        self.assertEqual(result.to_dict()["declared"]["pr_body"]["matched"], ["Assisted-by:"])


@unittest.skipUnless(HAS_GIT, "git is required")
class TestCommits(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = str(Path(tmp.name).resolve())
        env = patch.dict(os.environ, {
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
        })
        env.start()
        self.addCleanup(env.stop)
        self.git("init", "-q", "-b", "main")
        self.commit("base")
        self.base = self.git("rev-parse", "HEAD")

    def git(self, *args: str, input: str | None = None, env: dict | None = None) -> str:
        proc = subprocess.run(
            ["git", "-c", "commit.gpgsign=false", *args], cwd=self.repo, input=input,
            capture_output=True, text=True, check=True, env={**os.environ, **(env or {})},
        )
        return proc.stdout.strip()

    def commit(self, message: str, *, agent: bool = False, env: dict | None = None) -> str:
        if agent:
            env = {"GIT_AUTHOR_NAME": "Copilot", "GIT_AUTHOR_EMAIL": AGENT_EMAIL, **(env or {})}
        self.git("commit", "-q", "--allow-empty", "-F", "-", input=message, env=env)
        return self.git("rev-parse", "HEAD")

    def assess(self, mode="check", body=None, sources=("commits",), rev_range=None):
        external = collect_external_evidence(rev_range or f"{self.base}..HEAD", cwd=self.repo)
        return assess_disclosure(_config(mode, body, sources), [], external, cwd=self.repo)

    def test_agent_author_is_declared_and_evidence(self):
        sha = self.commit("feat: add helper", agent=True)
        self.commit("docs: human edit")
        result = self.assess()
        self.assertEqual(result.state, "consistent")
        self.assertEqual(result.commits.declaring, (sha,))
        self.assertEqual(result.commits.kinds, {"copilot_author": 1})
        self.assertEqual(result.signals, (SOURCE_COPILOT,))
        self.assertEqual(dict(result.lines())["Declared"],
                         "1 of 2 commits (Copilot cloud agent author)")

    def test_session_trailers_are_declared_and_evidence(self):
        self.commit(f"feat: a\n\nAgent-Logs-Url: {SESSION_URL}\n")
        result = self.assess()
        self.assertEqual(result.state, "consistent")
        self.assertEqual(result.commits.kinds, {"agent_logs_url": 1})
        self.commit("feat: b\n\nEntire-Checkpoint: 01JABCDEFGHJKMNPQRSTVWXYZ0\n")
        self.assertEqual(self.assess().commits.kinds,
                         {"agent_logs_url": 1, "entire_checkpoint": 1})

    def test_claude_session_is_declared_and_evidence(self):
        self.commit("feat: a\n\nClaude-Session: https://claude.ai/code/session_011CUxAbCdEfGh\n")
        result = self.assess()
        self.assertEqual(result.state, "consistent")
        self.assertEqual(result.commits.kinds, {"claude_session": 1})
        self.assertEqual(result.signals, ("claude_session",))
        undeclared = self.assess(body="no ai here", sources=("pr_body",))
        self.assertEqual(undeclared.state, "evidence_not_declared")

    def test_amp_thread_is_declared_and_evidence(self):
        self.commit("feat: a\n\nAmp-Thread-ID: https://ampcode.com/threads/T-01a2bd14-2a4c-743b-ba12-3a71603c262a\n")
        result = self.assess()
        self.assertEqual(result.state, "consistent")
        self.assertEqual(result.commits.kinds, {"amp_thread": 1})
        self.assertEqual(result.signals, ("amp_thread",))

    def test_trailer_declarations_are_not_evidence(self):
        self.commit("feat: a\n\nAssisted-by: Claude Code\n")
        self.commit("feat: b\n\nGenerated-by: Claude Code (Claude Opus 5.5)\n")
        self.commit("feat: c\n\nCo-authored-by: Claude Opus 5.5 <noreply@anthropic.com>\n")
        self.commit("feat: d\n\nCo-authored-by: Claude <claude@example.com>\n")
        result = self.assess()
        self.assertEqual(result.state, "declared_no_evidence")
        self.assertEqual(result.commits.kinds,
                         {"assisted_by": 1, "generated_by": 1, "agent_coauthor": 1})
        self.assertEqual(result.signals, ())
        self.assertEqual(
            dict(result.lines())["Declared"],
            "3 of 4 commits (Assisted-by trailer, Generated-by trailer, agent co-author)",
        )
        pr_only = self.assess(body="no ai here", sources=("pr_body",))
        self.assertEqual(pr_only.state, "evidence_not_declared")
        self.assertEqual(set(pr_only.signals), {"assisted_by", "generated_by", "agent_coauthor"})

    def test_commit_declarations_alone_say_the_commits_declare(self):
        self.commit("feat: a\n\nAssisted-by: Claude Code\n")
        self.commit(f"feat: b\n\n{AGENT_COAUTHOR}\n")
        result = self.assess(body="no ai here", sources=("pr_body",))
        self.assertEqual((result.state, result.fails_check), ("evidence_not_declared", True))
        self.assertTrue(result.detail.startswith(
            "The commits declare agent assistance (Copilot cloud agent co-author and Assisted-by "
            "trailer), and the PR description has no matching declaration."
        ), result.detail)
        self.assertNotIn("evidence was found", result.detail)
        self.assertEqual(dict(result.lines())["Observed"],
                         "commit declaration lines (Copilot cloud agent co-author, Assisted-by trailer)")
        self.assertEqual(result.to_dict()["observed"]["declaration_signals"],
                         [SOURCE_COPILOT, "assisted_by"])
        self.commit(f"feat: c\n\nAgent-Logs-Url: {SESSION_URL}\n")
        mixed = self.assess(body="no ai here", sources=("pr_body",))
        self.assertTrue(mixed.detail.startswith("Agent evidence was found"), mixed.detail)
        self.assertEqual(dict(mixed.lines())["Observed"],
                         "Copilot agent logs; commit declaration lines (Assisted-by trailer)")

    def test_declared_with_only_commit_declarations_does_not_claim_evidence(self):
        self.commit("feat: a\n\nAssisted-by: Claude Code\n")
        result = self.assess(body="Assisted-by: Claude Code", sources=("pr_body",))
        self.assertEqual(result.state, "consistent")
        self.assertEqual(
            result.detail,
            "AI assistance is declared in the PR description, and the commits declare it too "
            "(Assisted-by trailer). No other agent evidence was found in the sources read.",
        )

    def test_co_author_alone_is_a_declaration_not_evidence(self):
        self.commit(f"feat: a\n\n{AGENT_COAUTHOR}\n")
        result = self.assess()
        self.assertEqual(result.state, "declared_no_evidence")
        self.assertFalse(result.fails_check)
        self.assertEqual(result.signals, ())
        undeclared = self.assess(body="no ai here", sources=("pr_body",))
        self.assertEqual(undeclared.state, "evidence_not_declared")
        self.assertTrue(undeclared.fails_check)
        both = self.assess(body="no ai here", sources=("pr_body", "commits"))
        self.assertEqual(both.state, "declared_no_evidence")

    def test_human_commits_declare_nothing(self):
        self.commit("fix: typo\n\nCo-authored-by: Ana <ana@example.com>\n")
        result = self.assess()
        self.assertEqual(result.state, "consistent")
        self.assertEqual(dict(result.lines())["Declared"], "no declaration in 1 commit")

    def test_made_with_aider_and_vscode_lines_are_declarations(self):
        self.commit("feat: a\n\nMade-with: Cursor\n")
        self.commit("feat: b\n\nCo-authored-by: aider (gpt-4o) <aider@aider.chat>\n")
        self.commit("feat: c\n", env={"GIT_AUTHOR_NAME": "Ana (aider)",
                                       "GIT_COMMITTER_NAME": "Ana (aider)"})
        self.commit("feat: d\n\nCo-authored-by: Copilot <copilot@github.com>\n")
        result = self.assess()
        self.assertEqual(result.state, "declared_no_evidence")
        self.assertEqual(result.commits.kinds,
                         {"agent_coauthor": 2, "made_with": 1, "aider_author": 1})
        self.assertEqual(result.signals, ())
        pr_only = self.assess(body="no ai here", sources=("pr_body",))
        self.assertEqual((pr_only.state, pr_only.fails_check), ("evidence_not_declared", True))
        self.assertEqual(set(pr_only.signals), {"made_with", "agent_coauthor", "aider_name"})
        self.assertTrue(pr_only.detail.startswith("The commits declare agent assistance ("),
                        pr_only.detail)
        self.assertIn("aider author name", pr_only.detail)
        self.assertEqual(
            self.assess(body="Made-with: Cursor", sources=("pr_body",)).state, "consistent",
        )

    def test_vscode_copilot_line_alone_fails_a_pr_body_check(self):
        self.commit("fix: a\n\nCo-authored-by: Copilot <copilot@github.com>\n")
        result = self.assess(body="no ai here", sources=("pr_body",))
        self.assertEqual((result.state, result.fails_check), ("evidence_not_declared", True))
        self.assertEqual(dict(result.lines())["Observed"],
                         "commit declaration lines (agent co-author)")
        declared = self.assess(body="Assisted-by: GitHub Copilot", sources=("pr_body",))
        self.assertEqual((declared.state, declared.fails_check), ("consistent", False))

    def test_jules_author_or_committer_is_declared_and_evidence(self):
        jules = {"GIT_AUTHOR_NAME": "google-labs-jules[bot]",
                 "GIT_AUTHOR_EMAIL": "161369871+google-labs-jules[bot]@users.noreply.github.com"}
        self.commit("feat: a\n", env=jules)
        self.commit("feat: b\n", env={"GIT_COMMITTER_NAME": jules["GIT_AUTHOR_NAME"],
                                       "GIT_COMMITTER_EMAIL": jules["GIT_AUTHOR_EMAIL"]})
        result = self.assess()
        self.assertEqual(result.state, "consistent")
        self.assertEqual(result.commits.kinds, {"jules": 2})
        self.assertEqual(result.signals, ("agent_author",))
        self.assertEqual(dict(result.lines())["Declared"],
                         "2 of 2 commits (Google Jules author or committer)")
        pr_only = self.assess(body="no ai here", sources=("pr_body",))
        self.assertEqual(pr_only.state, "evidence_not_declared")
        self.assertTrue(pr_only.detail.startswith("Agent evidence was found"), pr_only.detail)

    def test_aider_committer_alone_is_not_a_declaration(self):
        self.commit("fix: a\n", env={"GIT_COMMITTER_NAME": "Ana (aider)"})
        result = self.assess()
        self.assertEqual(result.state, "consistent")
        self.assertEqual(result.commits.declaring, ())
        self.assertEqual(result.signals, ())
        self.assertEqual(self.assess(body="no ai here", sources=("pr_body",)).state, "consistent")

    def test_agent_signoff_overrides_and_fails_the_check(self):
        self.commit("fix: a\n\nSigned-off-by: Ana <ana@example.com>\n")
        self.assertEqual(self.assess().commits.signoffs, ())
        self.commit("fix: b\n\nSigned-off-by: Copilot <198982749+Copilot@users.noreply.github.com>\n")
        self.commit("fix: c\n\nsigned-off-by: copilot-swe-agent[bot] <bot@example.com>\n")
        result = self.assess(body="Assisted-by: Copilot", sources=("pr_body", "commits"))
        self.assertEqual(result.state, "agent_signoff")
        self.assertEqual(result.comparison, "declared_no_evidence")
        self.assertTrue(result.fails_check)
        self.assertIn("Copilot cloud agent) in 2 commits", result.detail)
        self.assertEqual(dict(result.lines())["Signed-off-by"], "Copilot cloud agent in 2 commits")
        self.assertFalse(self.assess("report").fails_check)
        pr_only = self.assess(body="Assisted-by: Copilot", sources=("pr_body",))
        self.assertEqual((pr_only.state, pr_only.comparison), ("agent_signoff", "declared_no_evidence"))
        self.assertNotIn("commits", pr_only.to_dict()["declared"])
        self.assertEqual(pr_only.to_dict()["agent_signoffs"][0]["agent"], "copilot_cloud_agent")
        self.assertEqual(len(pr_only.to_dict()["agent_signoffs"]), 2)

    def test_signoff_names_an_agent_by_address_not_name(self):
        self.commit("fix: a\n\nSigned-off-by: Claude <claude@example.com>\n")
        self.assertEqual(self.assess().state, "consistent")
        self.commit("fix: b\n\nSigned-off-by: Claude Opus 5.5 <noreply@anthropic.com>\n")
        result = self.assess()
        self.assertEqual(result.state, "agent_signoff")
        self.assertEqual(result.commits.signoffs[0][1], "claude_code")
        self.assertIn("(Claude Code) in 1 commit.", result.detail)

    def test_signoff_outside_the_trailer_block_is_ignored(self):
        self.commit(f"fix: a\n\nSigned-off-by: Copilot <{AGENT_EMAIL}>\n\nMore text.\n")
        self.assertEqual(self.assess().state, "consistent")

    def test_signoff_by_jules_aider_or_vscode_copilot_is_an_agent_signoff(self):
        for trailer, label in (
            ("google-labs-jules[bot] <161369871+google-labs-jules[bot]@users.noreply.github.com>",
             "jules"),
            ("aider <aider@aider.chat>", "aider"),
            ("Copilot <copilot@github.com>", "copilot"),
        ):
            with self.subTest(label=label):
                start = self.git("rev-parse", "HEAD")
                self.commit(f"fix: a\n\nSigned-off-by: {trailer}\n")
                result = self.assess(rev_range=f"{start}..HEAD")
                self.assertEqual(result.state, "agent_signoff")
                self.assertEqual(result.commits.signoffs[0][1], label)

    def test_unreadable_range_is_not_compared(self):
        result = self.assess(rev_range="no-such-ref..HEAD")
        self.assertEqual(result.state, "not_compared")
        self.assertTrue(result.commits.read_error)
        self.assertIn("fetch-depth: 0", result.detail)
        self.assertFalse(result.fails_check)


def _session(store: TraceStore, session_id: str, branch: str = BRANCH) -> None:
    store.create_session(SessionMeta(session_id=session_id, started_at=1000.0, ended_at=1100.0,
                                     agent_name="claude-code",
                                     attribution={"git_branch": branch}))
    for offset, kind, data in (
        (1, EventType.SESSION_START, {"mode": "claude-code-hooks", "cwd": "/w"}),
        (2, EventType.USER_PROMPT, {"prompt": "zebra-quartz-77"}),
        (3, EventType.SESSION_END, {}),
    ):
        store.append_event(session_id, TraceEvent(
            event_type=kind, timestamp=1000.0 + offset, session_id=session_id, data=data))


class TestReviewCommand(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.store = TraceStore(str(self.dir / "traces"))
        cwd = os.getcwd()
        os.chdir(tmp.name)
        self.addCleanup(os.chdir, cwd)
        self.addCleanup(_no_pr_env().stop)
        Path(".agent-strace.yaml").write_text("review:\n  disclosure_sources: pr_body\n")
        Path("body.md").write_text("Fixes a bug. Secret plan zebra-quartz-77.\n")
        Path("declared.md").write_text("- [x] Assisted-by: Claude Code\n")

    def run_cmd(self, *argv: str):
        args = build_parser().parse_args(["--trace-dir", str(self.dir / "traces"), *argv])
        out, err = io.StringIO(), io.StringIO()
        handler = cmd_pr_comment if args.command == "pr-comment" else cmd_review
        with redirect_stdout(out), redirect_stderr(err), \
                patch("agent_trace.pr_comment.current_branch", return_value=BRANCH), \
                patch("agent_trace.reviewability.current_branch", return_value=BRANCH):
            code = handler(args)
        return code, out.getvalue(), err.getvalue()

    def test_off_by_default(self):
        _session(self.store, "sess0001")
        code, out, _ = self.run_cmd("review", "--format", "json")
        self.assertEqual(code, 0)
        self.assertNotIn("disclosure", json.loads(out))
        _, out, _ = self.run_cmd("review")
        self.assertNotIn("Disclosure", out)

    def test_check_fails_on_evidence_not_declared(self):
        _session(self.store, "sess0001")
        code, out, _ = self.run_cmd("review", "--disclosure", "check", "--pr-body", "body.md",
                                    "--format", "json")
        self.assertEqual(code, 1)
        payload = json.loads(out)
        self.assertEqual(payload["result"], "fail")
        self.assertEqual(payload["review_result"], "pass")
        disclosure = payload["disclosure"]
        self.assertEqual((disclosure["state"], disclosure["fails_check"]),
                         ("evidence_not_declared", True))
        self.assertEqual(disclosure["observed"]["sessions"], ["sess0001"])
        self.assertEqual(disclosure["declared"]["pr_body"]["from"], "file")

        code, out, _ = self.run_cmd("review", "--disclosure", "check", "--pr-body", "body.md")
        self.assertEqual(code, 1)
        self.assertIn("Disclosure:      evidence, not declared (check)  FAIL", out)
        self.assertIn("Declared: PR description matches no pattern", out)
        self.assertIn("Observed: 1 linked session", out)

        code, out, _ = self.run_cmd("review", "--disclosure", "check", "--pr-body", "body.md",
                                    "--format", "markdown")
        self.assertIn("**Disclosure** (check): evidence, not declared. **Fails the check.**", out)
        self.assertIn("Check: **fail**", out)

        code, out, _ = self.run_cmd("review", "--disclosure", "check", "--pr-body", "declared.md")
        self.assertEqual(code, 0)
        self.assertIn('Declared: PR description matches "Assisted-by:"', out)

    def test_report_never_changes_the_exit_code(self):
        _session(self.store, "sess0001")
        code, out, _ = self.run_cmd("review", "--disclosure", "report", "--pr-body", "body.md",
                                    "--format", "markdown")
        self.assertEqual(code, 0)
        self.assertIn("**Disclosure** (report): evidence, not declared. Reported, not graded", out)

    def test_external_evidence_footer_names_the_check(self):
        _session(self.store, "sess0001")
        for mode, footer in (("report", "Reported, not graded: never changes a status or the "
                                        "exit code."),
                             ("check", "Never changes a finding's status. Graded only by the "
                                       "disclosure check below.")):
            for fmt in ("text", "markdown"):
                with self.subTest(mode=mode, fmt=fmt):
                    _, out, _ = self.run_cmd("review", "--disclosure", mode, "--pr-body",
                                             "declared.md", "--commits", "HEAD~1..HEAD",
                                             "--format", fmt)
                    external = out[out.index("External evidence"):out.index("Disclosure")]
                    self.assertIn(footer, external)

    def test_pr_body_text_is_never_printed(self):
        _session(self.store, "sess0001")
        for fmt in ("text", "json", "markdown"):
            with self.subTest(fmt=fmt):
                _, out, _ = self.run_cmd("review", "--disclosure", "report", "--pr-body",
                                         "body.md", "--format", fmt)
                self.assertNotIn("Secret plan", out)

    def test_pull_request_event_is_read(self):
        _session(self.store, "sess0001")
        event = self.dir / "event.json"
        event.write_text(json.dumps({"pull_request": {"body": "Assisted-by: Claude"}}))
        with patch.dict(os.environ, {"GITHUB_EVENT_PATH": str(event)}):
            code, out, _ = self.run_cmd("review", "--disclosure", "check", "--format", "json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["disclosure"]["declared"]["pr_body"]["from"],
                         "github_event")

    def test_config_turns_it_on_and_bad_flags_exit_2(self):
        Path(".agent-strace.yaml").write_text(
            "review:\n  disclosure: check\n  disclosure_sources: pr_body\n"
        )
        _session(self.store, "sess0001")
        code, out, _ = self.run_cmd("review", "--pr-body", "body.md", "--format", "json")
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["disclosure"]["source"], ".agent-strace.yaml")
        code, _, _ = self.run_cmd("review", "--disclosure", "off", "--pr-body", "body.md")
        self.assertEqual(code, 2)
        code, _, err = self.run_cmd("review", "--pr-body", "missing.md")
        self.assertEqual(code, 2)
        self.assertIn("could not read --pr-body", err)

    def test_pr_comment_dry_run(self):
        _session(self.store, "sess0001")
        code, out, _ = self.run_cmd("pr-comment", "--dry-run", "--review", "--fail-on", "none",
                                    "--disclosure", "check", "--pr-body", "body.md")
        self.assertEqual(code, 1)
        self.assertIn("**Disclosure** (check): evidence, not declared.", out)
        self.assertNotIn("Secret plan", out)


if __name__ == "__main__":
    unittest.main()
