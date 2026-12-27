"""Tests for the packages a session's install commands name."""

import io
import json
import tempfile
import time
import unittest

from agent_trace.installed_packages import InstallTarget, first_named, install_targets
from agent_trace.models import EventType, SessionMeta, TraceEvent
from agent_trace.reviewability import (
    LinkedSession, Threshold, build_report, format_text, render_markdown,
)
from agent_trace.store import TraceStore


def named(command):
    return [(target.name, target.version) for target in install_targets(command)]


class TestInstallTargets(unittest.TestCase):
    def test_each_manager(self):
        for command, ecosystem, manager, expected in (
            ("pip install requests", "pypi", "pip", [("requests", "")]),
            ("pip3.12 install -U 'requests>=2.31,<3' flask==3.0.0", "pypi", "pip",
             [("requests", ">=2.31,<3"), ("flask", "==3.0.0")]),
            ("python3 -I -m pip install -q 'uvicorn[standard]~=0.30'", "pypi", "pip", [("uvicorn", "~=0.30")]),
            ("uv add httpx --group dev", "pypi", "uv", [("httpx", "")]),
            ("uv pip install --python .venv ruff==0.6", "pypi", "uv pip", [("ruff", "==0.6")]),
            ("poetry add 'django@^5' --group dev", "pypi", "poetry", [("django", "^5")]),
            ("pdm add -dG test pytest", "pypi", "pdm", [("pytest", "")]),
            ("pipenv install requests", "pypi", "pipenv", [("requests", "")]),
            ("npm i -D @types/node@20 typescript@~5.4", "npm", "npm", [("@types/node", "20"), ("typescript", "~5.4")]),
            ("npm --prefix web install zod", "npm", "npm", [("zod", "")]),
            ("npm i mine@npm:real@1.2.3", "npm", "npm", [("real", "1.2.3")]),
            ("pnpm add --filter web vitest", "npm", "pnpm", [("vitest", "")]),
            ("yarn workspace web add lodash", "npm", "yarn", [("lodash", "")]),
            ("yarn global add serve", "npm", "yarn", [("serve", "")]),
            ("bun add hono", "npm", "bun", [("hono", "")]),
            ("cargo add serde --features derive", "cargo", "cargo", [("serde", "")]),
            ("cargo +nightly install ripgrep --version 14.1.0", "cargo", "cargo", [("ripgrep", "14.1.0")]),
            ("go get github.com/gin-gonic/gin@v1.10.0", "go", "go", [("github.com/gin-gonic/gin", "v1.10.0")]),
            ("gem install rails -v 7.1", "rubygems", "gem", [("rails", "7.1")]),
            ("bundle add rspec --version '~> 3.0' --group test", "rubygems", "bundle", [("rspec", "~> 3.0")]),
        ):
            with self.subTest(command=command):
                targets = install_targets(command)
                self.assertEqual([(target.name, target.version) for target in targets], expected)
                self.assertEqual({(target.ecosystem, target.manager) for target in targets}, {(ecosystem, manager)})
                self.assertEqual({(target.source, target.host) for target in targets}, {("registry", "")})

    def test_another_source_gives_its_host_only(self):
        for command, name, source, host in (
            ("pip install --index-url https://me:pw@pypi.corp.example:8443/simple lib", "lib", "registry",
             "pypi.corp.example"),
            ("PIP_EXTRA_INDEX_URL=https://pypi.corp.example/s pip install lib", "lib", "registry", "pypi.corp.example"),
            ("uv add --index corp=https://pypi.corp.example/simple lib", "lib", "registry", "pypi.corp.example"),
            ("pip install -ihttps://me:pw@pypi.corp.example/simple lib", "lib", "registry", "pypi.corp.example"),
            ("npm i lib --registry=https://npm.corp.example", "lib", "registry", "npm.corp.example"),
            ("GOPROXY=https://go.corp.example,direct go get x.example/lib", "x.example/lib", "registry",
             "go.corp.example"),
            ("pip install -e 'git+https://tok3n@git.example/team/lib.git@main#egg=lib'", "lib", "git", "git.example"),
            ("pip install 'lib @ git+ssh://git@git.example/team/other@v1'", "lib", "git", "git.example"),
            ("pip install 'https://files.example/a/lib.tar.gz?sig=s3cret'", "lib", "url", "files.example"),
            ("pip install https://files.example/lib-1.0-py3-none-any.whl", "lib", "url", "files.example"),
            ("npm i https://files.example/lib/-/lib-1.2.3.tgz", "lib", "url", "files.example"),
            ("npm i team/lib", "team/lib", "git", "github.com"),
            ("npm i gitlab:team/lib#main", "team/lib", "git", "gitlab.com"),
            ("npm i git@git.example:team/lib.git", "lib", "git", "git.example"),
            ("npm i git@git.example:lib.git", "lib", "git", "git.example"),
            ("pip install git+https://git.example/team/lib.git@feature/x", "lib", "git", "git.example"),
            ("pip install git+https://github.com/team/lib@feature/x", "lib", "git", "github.com"),
            ("npm i git+https://proxy.example/https://tok3n@github.com/team/lib", "lib", "git", "proxy.example"),
            ("cargo add --git https://git.example/team/lib", "lib", "git", "git.example"),
            ("cargo add lib --git https://git.example/team/other", "lib", "git", "git.example"),
            ("cargo add --git git@git.example:lib.git", "lib", "git", "git.example"),
            ("cargo add --git HTTPS://tok3n@git.example/team/lib", "lib", "git", "git.example"),
            ("cargo add --git ssh://git@git.example:/lib.git", "lib", "git", "git.example"),
            ("pip install 'git+https://tok3n@git.example:/lib.git'", "lib", "git", "git.example"),
            ("bundle add lib --github team/lib", "lib", "git", "github.com"),
            ("pip install -f https://wheels.example/ lib", "lib", "registry", "wheels.example"),
            ("pip install --index-url HTTPS://pypi.corp.example/simple lib", "lib", "registry", "pypi.corp.example"),
            ("PIP_EXTRA_INDEX_URL='https://pypi.org/simple https://pypi.corp.example/s' pip install lib", "lib",
             "registry", "pypi.corp.example"),
            ("cargo add lib --index https://github.com/team/registry-index", "lib", "registry", "github.com"),
        ):
            with self.subTest(command=command):
                (target,) = install_targets(command)
                self.assertEqual((target.name, target.source, target.host), (name, source, host))
                for secret in ("pw", "tok3n", "s3cret"):
                    self.assertNotIn(secret, repr(target))

    def test_the_default_registry_has_no_host(self):
        for command in (
            "pip install -i https://pypi.org/simple lib",
            "npm i lib --registry https://registry.npmjs.org/",
            "GOPROXY=https://proxy.golang.org,direct go get x.example/lib",
            "GOPROXY=direct go get x.example/lib",
            "PIP_INDEX_URL= pip install lib",
            "cargo add lib --registry crates-io",
            "cargo add lib --index https://github.com/rust-lang/crates.io-index",
        ):
            with self.subTest(command=command):
                self.assertEqual([target.host for target in install_targets(command)], [""])

    def test_a_source_without_a_host_to_read_is_unknown(self):
        for command in (
            'pip install --index-url "$CORP_INDEX" lib', "PIP_INDEX_URL=$CORP_INDEX pip install lib",
            "pip install --index-url 'http://[::1]:8080/simple' lib", "pip install --no-index --find-links ./wheels lib",
            "poetry add lib --source corp", "cargo add lib --registry corp", 'cargo add lib --git "$REPOSITORY"',
        ):
            with self.subTest(command=command):
                self.assertEqual([(target.name, target.host) for target in install_targets(command)], [("lib", "unknown")])

    def test_the_end_of_a_download_link_is_no_name(self):
        # It can be a token. Only a file name, a repository or ``#egg=`` names the package.
        for command in (
            "pip install https://files.example/download/s3cret", "npm i https://files.example/t/s3cret",
            "pip install 'https://files.example/t/s3cret?file=lib.zip'",
            "pip install https://files.example/t/s3cret@lib.whl", "pip install https://files.example/t/s3cret.gitx",
        ):
            with self.subTest(command=command):
                self.assertEqual(install_targets(command), [])
        (target,) = install_targets("pip install 'lib @ https://files.example/t/s3cret'")
        self.assertEqual((target.name, target.source, target.host), ("lib", "url", "files.example"))

    def test_a_host_is_no_name(self):
        # Without a path the last part of the URL is the host, with the credentials in front of it.
        for url in (
            "https://tok3n@git.example", "HTTPS://tok3n@git.example/", "git+HTTPS://tok3n@git.example",
            "https:///tok3n@git.example", "https://proxy.example/https://tok3n@github.com",
            "https://proxy.example/https:/tok3n@github.com",
        ):
            for command in (f"cargo add --git {url}", f"npm i {url}", f"pip install {url}"):
                with self.subTest(command=command):
                    self.assertEqual(install_targets(command), [])

    def test_long_commands_take_linear_time(self):
        # At these lengths each took 5 seconds or more when its cost grew with the square of the length.
        versions, letters = "-1.1" * 25_000, "a" * 100_000
        for command in (
            f"pip install 'a=={versions}'", f"pip install https://files.example/{versions}",
            f"pip install -i {letters} x", f"PIP_INDEX_URL={letters} pip install x",
            "sudo " * 100_000 + "pip install x", "A=1 " * 100_000 + "pip install x",
            f"cargo add --git https://git.example/{letters * 2} " + "x " * 100_000,
            "pip install 'git+https://h/" + "@" * 100_000 + "\nx'",
            "pip install 'https://h/" + "@" * 100_000 + "\nx.whl'",
            f"cargo add --git {letters}", f"cargo add --git 'HTTPS://h/{letters}'", f"npm i 'git@::{letters}'",
            "cargo add --git " + "git@" * 25_000,
        ):
            with self.subTest(command=command[:40]):
                # The time of this process, so that a busy machine does not count.
                started = time.process_time()
                install_targets(command)
                self.assertLess(time.process_time() - started, 4)

    def test_a_long_host_is_no_go_module(self):
        self.assertEqual(install_targets(f"go get {'a.' * 1000}com/x"), [])

    def test_inside_a_longer_command(self):
        for command, expected in (
            ("cd web && npm i a > log 2>&1; npm test", ["a"]),
            ("(cd web && npm i a)", ["a"]),
            ("if ! npm ls a; then npm i a; fi", ["a"]),
            ("npm i a \\\n  b", ["a", "b"]),
            ("npm i a || npm i a --legacy-peer-deps", ["a"]),
            ("sudo env CI=1 pip install a", ["a"]),
            ("sudo -H -u build pip install a", ["a"]),
            ("cd web && bash -lc 'npm i a && npm i b'", ["a", "b"]),
        ):
            with self.subTest(command=command):
                self.assertEqual([name for name, _ in named(command)], expected)

    def test_commands_that_name_no_package(self):
        for command in (
            "pip install -r requirements.txt", "pip install .", "pip install -e '.[dev]'",
            "pip install ./dist/lib-1.0-py3-none-any.whl", "pip install dist/lib-1.0.tar.gz",
            "pip download lib", "pip install --dry-run lib", "pip install --help",
            "npm install", "npm ci", "npm run install", "npm i ./lib ../lib file:../lib lib@file:../lib",
            "pip install file:///tmp/lib-1.0.tar.gz", "pip install 'lib @ file:///tmp/lib'",
            "npm i git+file:///repo/lib.git", "cargo add --git ./local lib",
            "cargo add --path ../lib", "cargo install --path .",
            "go get -u ./...", "go get x.example/lib@none", "go install ./cmd/tool",
            "pip install $PACKAGE", "npm i [REDACTED]",
            "echo 'npm i lib'", "git commit -m 'pip install lib'", "# npm i lib",
            "cat > setup.sh <<'EOF'\nnpm i lib\nEOF", "npm i 'lib",
        ):
            with self.subTest(command=command):
                self.assertEqual(install_targets(command), [])


class TestFirstNamed(unittest.TestCase):
    def test_whole_names(self):
        for name, ecosystem, text, expected in (
            ("requests", "pypi", "Add Requests.", True),
            ("requests", "pypi", "Handle requests-cache errors", False),
            ("typing_extensions", "pypi", "use typing-extensions", True),
            ("left-pad", "npm", "use left_pad", False),
            ("@scope/lib", "npm", "install @scope/lib please", True),
            ("lib", "npm", "install @scope/lib please", False),
            ("github.com/gin-gonic/gin", "go", "build it with gin", True),
            ("github.com/go-chi/chi/v5", "go", "route with chi", True),
            ("lib", "npm", "lib@2, ~lib or other", True),
            ("lib", "npm", "see src/lib and lib-core", False),
            ("lib", "npm", "", False),
        ):
            with self.subTest(name=name, text=text):
                target = InstallTarget(name, "", ecosystem, "x")
                self.assertEqual(first_named([target], [(1.0, text)]), {target: 1.0} if expected else {})

    def test_the_first_of_several_prompts(self):
        lib, other = (InstallTarget(name, "", "npm", "npm") for name in ("lib", "other"))
        self.assertEqual(first_named([lib, other], [(3.0, "lib"), (2.0, "Lib, please"), (1.0, "libs")]), {lib: 2.0})


class TestReview(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = TraceStore(directory.name)

    def session(self, session_id, *steps, parent=""):
        """*steps* are prompts, or ``(command, exit code)`` pairs."""
        meta = SessionMeta(session_id=session_id, started_at=1.0, parent_session_id=parent, depth=1 if parent else 0)
        self.store.create_session(meta)
        for index, step in enumerate(steps):
            if isinstance(step, str):
                self.event(session_id, EventType.USER_PROMPT, index * 10 + 1, {"prompt": step})
                continue
            command, code = step
            call = self.event(
                session_id, EventType.TOOL_CALL, index * 10 + 1,
                {"tool_name": "Bash", "tool_use_id": f"{session_id}{index}", "arguments": {"command": command}},
            )
            self.event(
                session_id, EventType.TOOL_RESULT, index * 10 + 2,
                {"tool_name": "Bash", "tool_use_id": f"{session_id}{index}", "exit_code": code}, parent=call.event_id,
            )

    def event(self, session_id, event_type, time, data, parent=""):
        event = TraceEvent(event_type=event_type, timestamp=float(time), session_id=session_id, data=data,
                           parent_id=parent)
        self.store.append_event(session_id, event)
        return event

    def review(self, *session_ids):
        links = [LinkedSession(session_id, "branch") for session_id in session_ids]
        report = build_report(self.store, links, Threshold(), branch="b")
        return report, next(finding for finding in report.findings if finding.name == "scope")

    def test_facts_and_output(self):
        self.session(
            "s", "Call the API with requests", ("pip install requests", 0), "Now the tests",
            ("npm i left-pad", 1), ("npm i left-pad --registry https://www.corp.example", 1),
        )
        report, scope = self.review("s")
        installed = scope.facts["installed_packages"]
        self.assertEqual(
            [(item["name"], item["named_in_prompt"], item["turn"], item["result"], item["host"]) for item in installed],
            [("requests", True, 1, "passed", ""), ("left-pad", False, 2, "failed", ""),
             ("left-pad", False, 2, "failed", "www.corp.example")],
        )
        calls = [event.event_id for event in self.store.load_events("s") if event.event_type == EventType.TOOL_CALL]
        self.assertEqual([item["event_id"] for item in installed], calls)
        json.dumps(report.to_dict())
        out = io.StringIO()
        format_text(report, out)
        self.assertIn(
            "Packages the session installed: requests, left-pad (not named in a prompt, failed), "
            "left-pad (from www.corp.example, not named in a prompt, failed)\n", out.getvalue(),
        )
        self.assertIn(
            "Packages the session installed: `requests`, `left-pad` (not named in a prompt, failed), "
            "`left-pad` (from `www.corp.example`, not named in a prompt, failed)", render_markdown(report),
        )

    def test_only_an_earlier_prompt_names_a_package(self):
        self.session("s", "Pad the string", ("npm i left-pad", 0), "Why left-pad?")
        _, scope = self.review("s")
        self.assertIs(scope.facts["installed_packages"][0]["named_in_prompt"], False)

    def test_a_retry_that_worked_is_not_shown_as_failed(self):
        self.session("s", "Use zod", ("npm i zod", 1), ("npm i zod", 0))
        report, scope = self.review("s")
        self.assertEqual([item["result"] for item in scope.facts["installed_packages"]], ["failed", "passed"])
        out = io.StringIO()
        format_text(report, out)
        self.assertIn("Packages the session installed: zod\n", out.getvalue())

    def test_the_result_is_that_of_the_install(self):
        for command, code, expected in (
            ("pip install x", 1, "failed"), ("sudo pip install x", 1, "failed"), ("bash -lc 'pip install x'", 1, "failed"),
            ("cd web && npm i x", 0, "passed"), ("bash -lc 'cd web && npm i x'", 0, "passed"),
            ("pip install x && false", 1, "unknown"), ("pip install x || true", 0, "unknown"),
            ("false && pip install x", 1, "unknown"),
            ("bash -lc 'pip install x && false'", 1, "unknown"), ("bash -lc 'pip install x || true'", 0, "unknown"),
            ("! pip install x", 0, "unknown"), ("time ! pip install x", 0, "unknown"),
            ("[ ! -d x ] && npm i x", 0, "passed"), ("pip install x", None, "unknown"),
        ):
            with self.subTest(command=command):
                session_id = f"s{abs(hash((command, code)))}"
                self.session(session_id, (command, code))
                _, scope = self.review(session_id)
                self.assertEqual([item["result"] for item in scope.facts["installed_packages"]], [expected])

    def test_a_subagent_without_its_parent_has_no_prompt_from_a_person(self):
        self.session("root", "Pad the string")
        self.session("child", "Install left-pad please", ("npm i left-pad", 0), parent="root")
        _, scope = self.review("child")
        (item,) = scope.facts["installed_packages"]
        self.assertEqual((item["named_in_prompt"], item["turn"]), (False, None))

    def test_an_unknown_source_is_shown(self):
        self.session("s", "Use zod", ("npm i zod --registry $CORP", 0))
        report, _ = self.review("s")
        out = io.StringIO()
        format_text(report, out)
        self.assertIn("Packages the session installed: zod (from an unknown source)\n", out.getvalue())

    def test_a_subagent_is_read_against_the_prompts_of_a_person(self):
        self.session("root", "Use zod")
        self.session("child", "Install zod and left-pad", ("npm i zod left-pad", 0), parent="root")
        _, scope = self.review("root", "child")
        self.assertEqual(
            [(item["name"], item["named_in_prompt"], item["turn"]) for item in scope.facts["installed_packages"]],
            [("zod", True, None), ("left-pad", False, None)],
        )

    def test_the_status_stays_and_no_install_gives_no_fact(self):
        self.session("a", "Fix it", ("echo x > out.txt", 0), ("npm i left-pad", 0))
        self.session("b", "Fix it", ("echo x > out.txt", 0), ("npm test", 0))
        (_, with_install), (report, without) = self.review("a"), self.review("b")
        self.assertEqual((with_install.status, with_install.detail), (without.status, without.detail))
        self.assertNotIn("installed_packages", without.facts)
        self.assertNotIn("Packages the session installed", render_markdown(report))


if __name__ == "__main__":
    unittest.main()
