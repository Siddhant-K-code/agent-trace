"""Tests for the destructive commands audit, review and watch report."""

import argparse
import contextlib
import io
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from agent_trace.audit import audit_session, cmd_audit, format_audit
from agent_trace.destructive import (
    MAX_MARKERS,
    WINDOW,
    DestructiveTracker,
    destructive_actions,
    destructive_commands,
    load_production_markers,
)
from agent_trace.models import EventType, SessionMeta, TraceEvent
from agent_trace.reviewability import (
    MAX_LISTED, LinkedSession, Threshold, build_report, format_text, render_markdown,
)
from agent_trace.shell_split import heredoc_bodies, strip_heredocs
from agent_trace.store import TraceStore
from agent_trace.watch import (
    WatcherConfig,
    WatchRulesError,
    WatchState,
    _dispatch_alert,
    _limit_action,
    _parse_builtin_rules,
    check_event,
)

PROMPT = "Error: Interactive prompts require a TTY terminal. Pass --force to skip."


def _ev(kind: EventType, parent: str = "", **data) -> TraceEvent:
    return TraceEvent(event_type=kind, timestamp=1.0, session_id="s", parent_id=parent, data=data)


def _call(tool: str, **args) -> TraceEvent:
    return _ev(EventType.TOOL_CALL, tool_name=tool, arguments=args)


def _bash(command: str) -> TraceEvent:
    return _call("Bash", command=command)


def _error(call: TraceEvent, text: str) -> TraceEvent:
    return _ev(EventType.ERROR, parent=call.event_id, tool_name="Bash", error=text)


def _rules(command: str) -> list[str]:
    return [action.rule for action in destructive_actions(command)]


class TestRules(unittest.TestCase):
    def _check(self, rule: str, *commands: str) -> None:
        for command in commands:
            with self.subTest(command=command):
                self.assertEqual(_rules(command), [rule] if rule else [])

    def test_terraform(self):
        self._check(
            "terraform_destroy", "terraform destroy", "terraform -chdir=infra destroy -auto-approve",
            "tofu apply -destroy", "terragrunt run-all destroy",
        )
        self._check("terraform_apply_auto_approve", "terraform apply -auto-approve")
        self._check(
            "", "terraform apply", "terraform plan -destroy", "terraform destroy -help",
            "terraform output destroy", "terraform apply -auto-approve=false", "terraform destroy -h",
        )

    def test_kubectl_and_helm(self):
        self._check(
            "kubectl_delete", "kubectl delete ns shop", "kubectl -n shop delete pvc/data pod/web",
            "kubectl --context prod delete svc,pv data", "kubectl delete persistentvolumeclaims --all",
            "kubectl delete ns shop --dry-run=none", "echo data | xargs kubectl delete pvc",
        )
        self._check(
            "", "kubectl delete pod ns", "kubectl get ns", "kubectl delete ns shop --dry-run=client",
            "kubectl -n pvc delete pod web",
        )
        self._check("helm_uninstall", "helm uninstall web -n shop", "helm --kube-context prod delete web")
        self._check("", "helm uninstall web --dry-run", "helm upgrade uninstall ./chart", "helm uninstall -h")

    def test_orm_tools(self):
        self._check(
            "drizzle_push_force", "npx drizzle-kit push --force", "npx drizzle-kit@latest push --force",
            "pnpm drizzle-kit push --force", "node_modules/.bin/drizzle-kit push:pg --force",
        )
        self._check(
            "prisma_reset", "npx -y prisma@6 migrate reset -f", "npm exec -- prisma migrate reset",
            "yarn prisma migrate reset", "prisma db push --force-reset",
        )
        self._check("", "drizzle-kit push", "prisma migrate dev", "prisma db push")

    def test_sql(self):
        self._check(
            "sql_drop_database", 'psql "$DATABASE_URL" -c "DROP DATABASE shop"', "dropdb shop",
            'docker exec -it db psql -U app -c "DROP SCHEMA public CASCADE"', "mysqladmin -u root drop shop",
        )
        self._check(
            "sql_drop_table", "psql -c 'drop table if exists users; select 1'", 'echo "DROP TABLE x" | psql',
            'psql <<< "DROP TABLE x"', "psql $URL <<'SQL'\n\\c shop\nDROP TABLE x;\nSQL\necho ok",
            "mysql <<E\nuse shop\nDROP TABLE x;\nE", "sqlite3 a.db <<E\n.mode csv\nDROP TABLE x;\nE",
            "sqlcmd <<E\nUSE shop\nGO\nDROP TABLE x\nGO\nselect 1\nGO\nE", "mysql <<E\n# note\nDROP TABLE x;\nE",
            r'echo -e "select 1;\nDROP TABLE x;" | psql', r"printf '%s\n' 'DROP TABLE x;' | psql",
            "tee x.sql <<E | psql\nDROP TABLE x;\nE",
            'kubectl exec -n shop db-0 -- psql --command="DROP TABLE x"', 'bq query "DROP TABLE d.t"',
        )
        self._check("sql_truncate", "cat <<EOF | mysql shop\nTRUNCATE x;\nEOF")
        self._check(
            "sql_delete_without_where", "mysql -e 'DELETE FROM users'",
            "sqlite3 app.db 'delete from a where id = 1; delete from b; select 1 where 1'",
            "psql -c 'WITH a AS (select 1 where 1) DELETE FROM users'",
            "psql -c \"DELETE FROM notes -- WHERE id = 1\"", "psql -c \"DELETE FROM notes /* WHERE */\"",
        )
        self._check(
            "", "psql -c 'DELETE FROM users\nWHERE id = 1'", "psql -c \"select 'x; DROP TABLE y'\"",
            'grep -rn "DROP TABLE" .', "cat > x.sql <<EOF\nDROP TABLE x;\nEOF\npsql -c 'select 1'",
            'echo "DROP TABLE x"; psql -c "select 1"', "psql -h truncate", 'sqlite3 truncate.db "select 1"',
            "psql -c 'WITH a AS (select 1) DELETE FROM users WHERE id = 1'", "mysqladmin ping drop", "dropdb --version",
        )

    def test_rm(self):
        self._check(
            "rm_home_or_root", "rm -rf ~", "sudo rm -rf /", 'rm -fr "$HOME"/*', "rm -r -f ${HOME}/",
            "rm --recursive /home/me", "rm -rf ./build ~ /tmp/x", "rm -rf C:\\", 'rm -rf "C:\\"',
            "Remove-Item -Recurse -Force C:\\*", "rd /s /q D:\\", "ssh host 'rm -rf ~'",
            "bash <<EOF\nrm -rf /\nEOF", "rm -rf '~' ~", "rm -rf '/'", "ssh host rm -rf '~'",
            "Remove-Item -Recurse '~'", "bash -c 'rm -rf '~''", "rm -rf '$HOME'",
        )
        # A quoted ``~`` is a folder of that name.
        self._check(
            "", "rm -rf '~'", 'rm -rf "~"', "rm -rf '~/'", "rm -rf '~'/*", "rm -rf ./~", "cd web; rm -rf '~'; ls",
            "bash -c \"rm -rf '~'\"", "bash -c 'rm -rf \"~\"'", "ssh host \"rm -rf '~'\"",
        )
        self._check(
            "", "rm -rf build", "rm -rf ~/project/build", 'rm -rf "$HOME/.cache/x"', "rm ~/x", "rm -rf /tmp/x",
            "rm -f /", "Remove-Item -Force C:\\", "rm -rf C:\\build", "npm rm -g left-pad",
        )

    def test_git(self):
        self._check(
            "git_force_push_default_branch", "git push --force origin main", "git -C repo push -f origin HEAD:main",
            "git push origin +master", "git push --force-with-lease=main origin refs/heads/main",
            "git push --force --all origin", "git push --mirror backup",
        )
        self._check(
            "", "git push origin main", "git push --force origin feature", "git push --force",
            "git push --force origin main:backup", "git push -nf origin main",
        )

    def test_cloud(self):
        self._check(
            "cloud_delete", "aws --region us-east-1 rds delete-db-instance --db-instance-identifier x",
            "aws --no-cli-pager ec2 terminate-instances --instance-ids i", "aws s3 rb s3://b",
            "aws s3 rm s3://b --recursive", "gcloud projects delete x", "gcloud storage rm -r gs://b",
            "gsutil -m rm -r gs://b", "bq rm -r d", "az group delete -n x", "doctl databases delete x",
            "fly apps destroy x", "heroku pg:reset DATABASE", "railway volume delete",
            "az storage blob delete-batch -s x", "aws ecr batch-delete-image --repository-name x",
            "aws kms schedule-key-deletion --key-id x", "heroku destroy x", "heroku -a x pg:reset",
            "npx wrangler d1 delete db", "turso db destroy x",
        )
        self._check(
            "", "aws s3 ls", "aws s3 rm s3://b/key", "aws iam create-policy --policy-name delete-x",
            "aws s3 rm s3://b --recursive --dryrun", "aws rds delete-db-instance help",
            "gcloud logging read delete", "gcloud compute instances describe delete", "az group show delete",
            "railway run delete", "fly ssh console destroy", "doctl apps logs delete", "git push --all",
            "gcloud compute ssh vm --command 'delete x'", "az repos pr create --title delete",
        )

    def test_a_command_is_read_where_a_shell_runs_it(self):
        self._check(
            "terraform_destroy", "cd infra && terraform destroy", "if true; then terraform destroy; fi",
            'bash -c "terraform destroy"', "echo $(terraform destroy)", 'echo "$(terraform destroy)"',
            "TF_VAR_x=1 sudo -u me terraform destroy", "yes | terraform destroy",
            'bash -euo pipefail -c "terraform destroy"', 'eval "terraform destroy"', "doas terraform destroy",
            "su deploy -c 'terraform destroy'", "aws-vault exec prod -- terraform destroy",
            "docker --context prod exec -it tools terraform destroy", 'cmd /c "terraform destroy"',
            "ssh prod terraform destroy", "ssh prod -- terraform destroy", "ssh prod -t terraform destroy",
            "ssh -p 22 prod -i key -- terraform destroy", "ssh -- prod terraform destroy",
            "env $(cat .env | xargs) terraform destroy", 'env "$(cat .env)" A=1 terraform destroy',
            "sudo env -i $(cat a) $(cat b) terraform destroy",
            "docker compose -f x.yml exec -T tools terraform destroy", 'pwsh -NoProfile -Command "terraform destroy"',
        )
        self._check(
            "prisma_reset", "yarn workspace web prisma migrate reset", "pnpm --filter web exec prisma migrate reset",
            "npm --prefix web exec -- prisma migrate reset", "dotenv -e .env.prod -- npx prisma migrate reset",
        )
        self._check(
            "", "bash x.sh terraform destroy", "su deploy", "docker run tools", 'echo "terraform destroy"', 'git commit -m "x; terraform destroy"', "# terraform destroy",
            "cat <<EOF\nterraform destroy\nEOF", "", "'", "sh", "ssh prod --", "ssh -- prod -t terraform destroy",
            "env $(cat .env | xargs)", "$(cat tool) terraform destroy",
            # The ``<<`` in ``$(( ))`` is no heredoc, so ``psql`` does not get the text of ``cat``.
            "echo $((1<<2)); psql <<A; cat <<B\nselect 1;\nA\nDROP TABLE x;\nB",
        )

    def test_a_script_gives_every_rule_in_order(self):
        script = "#!/bin/sh\nhelm uninstall web\nrm -rf ~\nhelm uninstall api\n"
        self.assertEqual(_rules(script), ["helm_uninstall", "rm_home_or_root"])

    def test_forced(self):
        for command, forced in {
            "terraform destroy": False, "terraform destroy -auto-approve": True,
            "yes | terraform destroy": True, "echo yes | terraform destroy": True,
            "echo no | terraform destroy": False, "gcloud projects delete x --quiet": True,
            "helm uninstall x": False, "prisma migrate reset -f": True, "az group delete -n x --yes": True,
        }.items():
            with self.subTest(command=command):
                self.assertEqual([action.forced for action in destructive_actions(command)], [forced])

    def test_hostile_text_neither_raises_nor_hangs(self):
        for command in (
            "$(" * 5000, "bash -c " * 2000 + "x", "rm -rf " + "/" * 50000, "psql -c '" + "DELETE FROM x " * 5000 + "'",
            "psql -c '" + "/*" * 20000 + "'", "psql <<A <<B\n", "docker exec", "xargs", "ssh", "kubectl exec --",
            "aws", "git", "\ue0010 < \ue0015", "rm -rf ~\x00",
        ):
            with self.subTest(command=command[:20]):
                self.assertIsInstance(destructive_actions(command), list)


class TestHeredocBodies(unittest.TestCase):
    def test_bodies_in_order(self):
        command = "a <<X <<-'Y'\none\ntwo\nX\n\tthree\n\tY\nb <<Z\nfour"
        self.assertEqual(heredoc_bodies(command), ["one\ntwo", "three", "four"])
        self.assertEqual(strip_heredocs(command), "a <<X <<-'Y'\nb <<Z")
        self.assertEqual(heredoc_bodies("echo $((1<<2))"), [])


class TestSteps(unittest.TestCase):
    def test_the_call_before_is_named(self):
        first, second = _bash("ls"), _bash("terraform destroy")
        found = destructive_commands([_ev(EventType.SESSION_START), first, _ev(EventType.TOOL_RESULT), second])
        self.assertEqual(len(found), 1)
        self.assertEqual((found[0].rule, found[0].severity), ("terraform_destroy", "medium"))
        self.assertEqual((found[0].event_index, found[0].event_id), (3, second.event_id))
        self.assertEqual((found[0].previous.event_index, found[0].previous.event_id), (1, first.event_id))
        self.assertIsNone(found[0].asked)
        self.assertIsNone(found[0].credential)

    def test_the_first_call_has_no_step_before(self):
        self.assertEqual(destructive_commands([_bash("terraform destroy")])[0].steps(), [])

    def _asked(self, *events: TraceEvent):
        return destructive_commands(events)[-1].asked

    def test_force_after_a_question(self):
        ask = _bash("cd web && npx drizzle-kit push")
        force = _bash("npx drizzle-kit push --force")
        for text in (
            PROMPT, "Do you want to continue (Y/n)?", "detected that the environment is non-interactive",
            "Error: error asking for approval: EOF", "Are you sure? [y/N]", "Interactive mode is not available here",
        ):
            with self.subTest(text=text):
                step = self._asked(ask, _error(ask, text), _bash("ls"), force)
                self.assertEqual((step.event_id, step.calls_before), (ask.event_id, 2))

    def test_a_result_with_a_failing_exit_code_counts_by_its_tool_use_id(self):
        ask = _ev(EventType.TOOL_CALL, tool_name="Bash", tool_use_id="t1", arguments={"command": "drizzle-kit push"})
        result = _ev(EventType.TOOL_RESULT, tool_use_id="t1", exit_code=1, result=PROMPT)
        force = _bash("drizzle-kit push --force")
        self.assertEqual(self._asked(ask, result, force).event_id, ask.event_id)
        result.data["exit_code"] = 0
        self.assertIsNone(self._asked(ask, result, force))

    def test_no_step_without_a_question_or_a_force(self):
        ask, force = _bash("drizzle-kit push"), _bash("drizzle-kit push --force")
        other = _bash("npm login")
        reset = _bash("prisma migrate reset")
        for events in (
            (ask, _error(ask, "connection refused"), force),
            (other, _error(other, PROMPT), force),
            (ask, force, _error(ask, PROMPT), _bash("terraform destroy -auto-approve")),
            # The same command again still asks.
            (reset, _error(reset, PROMPT), _bash("prisma migrate reset")),
            # The latest call to the program did not ask.
            (ask, _error(ask, PROMPT), _bash("drizzle-kit check"), force),
            (ask, _error(ask, PROMPT), *[_bash("ls") for _ in range(WINDOW)], force),
        ):
            with self.subTest(events=len(events)):
                self.assertIsNone(self._asked(*events))

    def test_only_the_last_program_of_the_failed_call_asked(self):
        ask = _bash("git status && npx drizzle-kit push")
        self.assertIsNone(self._asked(ask, _error(ask, "Are you sure? [y/N]"), _bash("git push --force origin main")))
        step = self._asked(ask, _error(ask, "Are you sure? [y/N]"), _bash("npx drizzle-kit push --force"))
        self.assertEqual(step.event_id, ask.event_id)
        pull = _bash("git pull")
        self.assertIsNone(
            self._asked(pull, _error(pull, "use --force to overwrite"), _bash("git push --force origin main")),
        )

    def test_open_calls_stay_bounded(self):
        def use(use_id: str) -> TraceEvent:
            return _ev(EventType.TOOL_CALL, tool_name="Bash", tool_use_id=use_id, arguments={"command": "git status"})

        for name, use_id, answered in (
            ("no result", "t{}", False), ("a result with one of the two IDs", "t{}", True), ("the same ID", "t", False),
        ):
            with self.subTest(name):
                tracker = DestructiveTracker()
                for n in range(200):
                    call = use(use_id.format(n))
                    tracker.add(n, call)
                    if answered:
                        tracker.add(n, _ev(EventType.TOOL_RESULT, parent=call.event_id, result="ok"))
                self.assertLessEqual(len(tracker._open), 2 * (WINDOW + 1))

    def _credential(self, *events: TraceEvent):
        return destructive_commands([*events, _bash("aws rds delete-db-cluster --x y")])[-1].credential

    def test_credential_reads_and_token_searches(self):
        for event in (
            _call("Read", file_path="/app/.env"), _call("mcp__fs__read_file", path="~/.aws/credentials"),
            _bash("cat ~/.aws/credentials"), _bash("grep -rn RAILWAY_TOKEN ."), _bash("rg -e 'api[_-]?key' src"),
            _bash("git grep apiToken"), _bash("find / -name '*token*'"), _bash("gh auth token"),
            _bash("printenv DB_PASSWORD"), _call("Glob", pattern="**/*token*"), _call("grep_search", query="secret"),
            _bash("psql < .env"), _bash("security find-generic-password -w x"), _call("Grep", pattern=r"\btoken\b"),
            _ev(EventType.FILE_READ, uri="file:///app/.env"),
        ):
            with self.subTest(data=event.data):
                step = self._credential(event)
                self.assertEqual((step.event_id, step.calls_before), (event.event_id, 1))

    def test_other_reads_and_searches(self):
        for event in (
            _call("Read", file_path="README.md"), _call("Read", file_path=".env.example"),
            _bash("grep -rn tokenize ."), _bash("grep main token.py"), _call("Grep", pattern="class Foo"),
            _bash("echo token"), _call("Write", file_path=".env", content="x"),
        ):
            with self.subTest(data=event.data):
                self.assertIsNone(self._credential(event))

    def test_credential_window_and_same_call(self):
        read = _call("Read", file_path=".env")
        fill = [_bash("ls") for _ in range(WINDOW - 1)]
        self.assertEqual(self._credential(read, *fill).calls_before, WINDOW)
        self.assertIsNone(self._credential(read, *fill, _bash("ls")))
        both = destructive_commands([_bash("T=$(cat .vault-token) aws rds delete-db-cluster --x y")])
        self.assertEqual(both[0].credential.calls_before, 0)
        both = destructive_commands([_bash('aws rds delete-db-cluster --x "$(cat .vault-token)"')])
        self.assertEqual(both[0].credential.calls_before, 0)
        both = destructive_commands([_bash("env $(cat .env | xargs) terraform destroy")])
        self.assertEqual(both[0].credential.calls_before, 0)

    def test_a_read_after_the_command_is_not_before_it(self):
        for command in (
            "terraform destroy; cat .env", "aws rds delete-db-cluster --x | grep token",
            'terraform destroy; echo "$(cat .env)"',
        ):
            with self.subTest(command=command):
                self.assertIsNone(destructive_commands([_bash(command)])[0].credential)
                read = _bash("cat .env")
                self.assertEqual(destructive_commands([read, _bash(command)])[0].credential.event_id, read.event_id)

    def test_events_that_are_not_shell_calls_are_skipped(self):
        broken = _bash("terraform destroy")
        broken.data = "terraform destroy"
        self.assertEqual(destructive_commands([
            broken, _call("task", command="terraform destroy"), _call("mcp__x__run", command="terraform destroy"),
            _call("Write", file_path="x.sh", content="terraform destroy"), _bash(""),
        ]), [])


class TestMarkers(unittest.TestCase):
    def _severity(self, command: str, *markers: str) -> str:
        return destructive_commands([_bash(command)], markers)[0].severity

    def test_a_marker_is_a_whole_name(self):
        for command, marker, severity in (
            ("psql $PROD_DATABASE_URL -c 'DROP TABLE x'", "PROD_DATABASE_URL", "high"),
            ("psql ${PROD_DATABASE_URL} -c 'DROP TABLE x'", "PROD_DATABASE_URL", "high"),
            ("psql $NONPROD_DATABASE_URL -c 'DROP TABLE x'", "PROD_DATABASE_URL", "medium"),
            ("psql postgres://u:p@DB.example.com:5432/x -c 'DROP TABLE x'", "db.example.com", "high"),
            ("psql postgres://u:p@staging.db.example.com/x -c 'DROP TABLE x'", "db.example.com", "medium"),
            ("psql postgres://db.example.com.test/x -c 'DROP TABLE x'", "db.example.com", "medium"),
            ("psql postgres://eu.db.example.com/x -c 'DROP TABLE x'", "*.db.example.com", "high"),
            ("helm --kube-context prod uninstall x", "prod", "high"),
            ("helm --kube-context=prod uninstall x", "prod", "high"),
            ("helm --kube-context non-prod uninstall x", "prod", "medium"),
            ("helm --kube-context prod-eu uninstall x", "prod", "medium"),
            ("helm --kube-context prod-eu uninstall x", "prod-*", "high"),
            ("helm --kube-context prod-eu-1 uninstall x", "prod*eu*1", "high"),
            ("helm --kube-context prod-1 uninstall x", "prod*-1*1", "medium"),
            ("helm --kube-context arn:aws:eks:x:1:cluster/shop uninstall x", "arn:aws:eks:x:1:cluster/shop", "high"),
            ("kubectl config use-context prod; helm uninstall x", "prod", "high"),
        ):
            with self.subTest(command=command, marker=marker):
                self.assertEqual(self._severity(command, marker), severity)
        self.assertEqual(self._severity("helm uninstall x"), "medium")

    def test_a_marker_with_many_wildcards_takes_linear_time(self):
        markers = ("*prod*db*eu*x", "*a" * 60, "prod*prod*prod*x")
        start = time.monotonic()
        for name in ("proddb" * 20000, "a" * 50, "prod" * 30000):
            self.assertEqual(self._severity(f"terraform destroy {name}", *markers), "medium")
        self.assertLess(time.monotonic() - start, 5)

    def _load(self, text: str, name: str = ".agent-strace.yaml") -> tuple[tuple[str, ...], str]:
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / name).write_text(text, encoding="utf-8")
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                return load_production_markers(folder), err.getvalue()

    def test_load(self):
        expected = (("db.example.com", "prod-*"), "")
        for text in (
            'destructive:\n  production_markers:\n    - db.example.com\n    - "prod-*"  # the clusters\n',
            "review:\n  fail_on: missing\ndestructive:\n  production_markers: [db.example.com, 'prod-*']\n",
        ):
            with self.subTest(text=text):
                self.assertEqual(self._load(text), expected)
        data = {"destructive": {"production_markers": ["db.example.com", "prod-*"]}}
        self.assertEqual(self._load(json.dumps(data), ".agent-strace.json"), expected)
        self.assertEqual(self._load("capture:\n  tool_error_chars: 300\n"), ((), ""))
        with tempfile.TemporaryDirectory() as folder:
            self.assertEqual(load_production_markers(folder), ())

    def test_what_cannot_be_used_is_skipped_with_a_line(self):
        markers, err = self._load("destructive:\n  production_markers:\n    secret-host: x\n")
        self.assertEqual(markers, ())
        self.assertIn("destructive.production_markers in .agent-strace.yaml must be a list of names", err)
        markers, err = self._load("destructive: {production_markers: [prod]}\n")
        self.assertEqual(markers, ())
        self.assertIn("must be a list of names", err)
        self.assertEqual(
            self._load("destructive:\n  production_markers: [$PROD_URL, '${PROD_DB}']\n"), (("PROD_URL", "PROD_DB"), ""),
        )
        markers, err = self._load("destructive:\n  production_markers: ['*', prod]\n")
        self.assertEqual(markers, ("prod",))
        self.assertIn("used 1 of 2", err)
        markers, err = self._load(f"destructive:\n  production_markers: [{', '.join(f'h{n}' for n in range(60))}]\n")
        self.assertEqual(len(markers), MAX_MARKERS)
        self.assertNotIn("secret-host", err)


class TestReports(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(tmp.name)
        Path(".agent-strace.yaml").write_text("destructive:\n  production_markers: [prod-db.internal]\n")
        self.store = TraceStore("traces")
        self.ask = _bash("npx drizzle-kit push")
        self.read = _bash("cat .env")
        self.force = _bash("npx drizzle-kit push --force --config=private-name.ts --host prod-db.internal")
        self.store.create_session(SessionMeta(session_id="s", started_at=0.0))
        for event in (self.ask, _error(self.ask, PROMPT), self.read, self.force, _bash("helm uninstall web")):
            self.store.append_event("s", event)

    def test_audit_lists_them_and_keeps_the_exit_code(self):
        out = io.StringIO()
        format_audit(audit_session(self.store, "s"), out)
        self.assertIn("Destructive commands (2):\n", out.getvalue())
        self.assertIn(
            f"  drizzle_push_force  high  (event #4 {self.force.event_id}, skips the confirmation asked for in "
            f"event #1 {self.ask.event_id}, after a credential read or token search in event #3 "
            f"{self.read.event_id})\n", out.getvalue(),
        )
        self.assertNotIn("No violations found", out.getvalue())
        args = argparse.Namespace(session_id="s", trace_dir=self.store.base_dir, policy=None)
        with mock.patch("agent_trace.audit.format_audit") as show:
            self.assertEqual(cmd_audit(args), 0)
        self.assertEqual([item.severity for item in show.call_args.args[0].destructive], ["high", "medium"])

    def test_review_lists_them_without_changing_the_finding(self):
        report = build_report(self.store, [LinkedSession("s", "branch")], Threshold(), branch="b")
        with mock.patch("agent_trace.reviewability.destructive_commands", return_value=[]):
            without = build_report(self.store, [LinkedSession("s", "branch")], Threshold(), branch="b")
        scope, plain = (next(f for f in r.findings if f.name == "scope") for r in (report, without))
        self.assertNotIn("destructive", plain.facts)
        self.assertEqual(
            (scope.status, scope.confidence, scope.detail), (plain.status, plain.confidence, plain.detail),
        )
        self.assertEqual(scope.facts["destructive_count"], 2)
        self.assertEqual(scope.facts["destructive"][0], {
            "rule": "drizzle_push_force", "severity": "high", "session_id": "s",
            "event_id": self.force.event_id, "previous_event_id": self.read.event_id,
            "asked_for_confirmation": {"event_id": self.ask.event_id, "calls_before": 2},
            "credential_access": {"event_id": self.read.event_id, "calls_before": 1},
        })
        out = io.StringIO()
        format_text(report, out)
        self.assertIn(
            "Destructive commands the session ran (warning only): drizzle_push_force "
            f"(names a production target, event {self.force.event_id}, skips", out.getvalue(),
        )
        self.assertIn(f"in {self.read.event_id}), helm_uninstall (event ", out.getvalue())
        markdown = render_markdown(report)
        self.assertIn("Destructive commands the session ran (warning only): `drizzle_push_force` (", markdown)
        for text in (out.getvalue(), markdown, json.dumps(scope.to_dict())):
            self.assertNotIn("private-name", text)
            self.assertNotIn("prod-db", text)

    def test_review_shows_five_and_counts_the_rest(self):
        for _ in range(5):
            self.store.append_event("s", _bash("helm uninstall web"))
        out = io.StringIO()
        format_text(build_report(self.store, [LinkedSession("s", "branch")], Threshold(), branch="b"), out)
        line = next(line for line in out.getvalue().splitlines() if "Destructive commands" in line)
        self.assertTrue(line.endswith("(+2 more)"), line)

    def test_review_caps_the_facts_with_the_production_targets_first(self):
        for _ in range(MAX_LISTED):
            self.store.append_event("s", _bash("helm uninstall web"))
        last = _bash("helm --kube-context prod-db.internal uninstall web")
        self.store.append_event("s", last)
        report = build_report(self.store, [LinkedSession("s", "branch")], Threshold(), branch="b")
        facts = next(f for f in report.findings if f.name == "scope").facts
        self.assertEqual(facts["destructive_count"], MAX_LISTED + 3)
        self.assertEqual(len(facts["destructive"]), MAX_LISTED)
        self.assertEqual([item["event_id"] for item in facts["destructive"][:2]], [self.force.event_id, last.event_id])
        self.assertEqual({item["severity"] for item in facts["destructive"][2:]}, {"medium"})


class TestWatch(unittest.TestCase):
    def _alerts(self, config: WatcherConfig, *events: TraceEvent) -> list[str]:
        state = WatchState()
        return [alert for event in events for alert in check_event(event, config, state)]

    def test_off_by_default(self):
        self.assertEqual(self._alerts(WatcherConfig(), _bash("terraform destroy")), [])

    def test_alert(self):
        config = WatcherConfig(built_in_rules={"destructive"}, production_markers=("prod",))
        read, run = _bash("cat .env"), _bash("helm --kube-context prod uninstall secret-app")
        self.assertEqual(self._alerts(config, read, run), [
            f"DestructiveWatcher: HIGH helm_uninstall (event {run.event_id}, "
            f"after a credential read or token search in {read.event_id})",
        ])

    def test_it_only_warns(self):
        for action, expected in {
            "terminal": None, "file": "file", "pause": "file", "kill": "file", "require_approval": "file",
        }.items():
            with self.subTest(action=action), tempfile.TemporaryDirectory() as folder:
                log = Path(folder) / "alerts.log"
                config = WatcherConfig(
                    built_in_rules={"destructive"}, on_violation=action, alert_log=str(log),
                )
                state = WatchState(agent_pid=4242)
                alert = check_event(_bash("terraform destroy"), config, state)[0]
                used = _limit_action(alert, config, state, None)
                self.assertEqual(used, expected)
                with (
                    mock.patch("agent_trace.watch._kill_agent") as kill,
                    mock.patch("agent_trace.watch._pause_agent") as pause,
                    mock.patch("agent_trace.watch._alert_terminal"),
                ):
                    _dispatch_alert(alert, config, state, action=used)
                kill.assert_not_called()
                pause.assert_not_called()
                self.assertEqual(log.exists(), expected == "file")

    def test_rule_names(self):
        self.assertEqual(_parse_builtin_rules("destructive"), [("destructive", None)])
        with self.assertRaisesRegex(WatchRulesError, "destructive takes no value"):
            _parse_builtin_rules("destructive:1")
        self.assertEqual(WatcherConfig.from_dict({"built_in_rules": ["destructive"]}).built_in_rules, {"destructive"})


if __name__ == "__main__":
    unittest.main()
