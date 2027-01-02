"""Tests for the dependency changes that review lists (dependency_changes.py)."""

from __future__ import annotations

import io
import json
import os
import subprocess
import tempfile
import time
import unittest
from unittest import mock

from agent_trace import dependency_changes as module
from agent_trace.dependency_changes import dependency_changes, is_dependency_file, package_url
from agent_trace.installed_packages import InstallTarget
from agent_trace.models import EventType, SessionMeta, TraceEvent
from agent_trace.review_gate import _CHANGE_KEYS, build_change_record
from agent_trace.reviewability import (
    LinkedSession,
    Threshold,
    build_report,
    format_text,
    pr_changed_files,
    render_markdown,
)
from agent_trace.store import TraceStore

needs_toml = unittest.skipIf(module._tomllib is None, "tomllib is new in Python 3.11")


class TestReaders(unittest.TestCase):
    def read(self, name, text):
        _, reader = module._reader(name)
        found = reader(text)
        return [
            (entry.target.name, entry.target.version, entry.target.source, entry.target.host)
            for entry in found.entries
        ], found.hosts

    def sections(self, name, text):
        _, reader = module._reader(name)
        return [(entry.target.name, entry.section) for entry in reader(text).entries]

    @needs_toml
    def test_pyproject(self):
        entries, hosts = self.read("pyproject.toml", """
            [build-system]
            requires = ["hatchling>=1.2"]
            [project]
            dependencies = [
                "requests>=2,<3", "Foo_Bar[all]==1.2.0; python_version<'3.12'", "torch",
                "lib @ git+https://user:tok3n@git.corp.example/a/lib.git@main",
            ]
            [project.optional-dependencies]
            dev = ["pytest"]
            [dependency-groups]
            lint = ["ruff==0.9.9", {include-group = "dev"}]
            [tool.uv.sources]
            torch = [{ index = "torch-cpu", marker = "sys_platform == 'linux'" }]
            foo-bar = { path = "../foo" }
            [[tool.uv.index]]
            name = "torch-cpu"
            url = "https://user:tok3n@download.pytorch.org/whl/cpu"
        """)
        self.assertEqual(entries, [
            ("requests", ">=2,<3", "registry", ""),
            ("Foo_Bar", "==1.2.0", "path", ""),
            ("torch", "", "registry", "download.pytorch.org"),
            ("lib", "", "git", "git.corp.example"),
            ("pytest", "", "registry", ""),
            ("ruff", "==0.9.9", "registry", ""),
            ("hatchling", ">=1.2", "registry", ""),
        ])
        self.assertEqual(hosts, ["download.pytorch.org"])

    @needs_toml
    def test_poetry_and_pipfile(self):
        entries, hosts = self.read("pyproject.toml", """
            [tool.poetry.dependencies]
            python = "^3.10"
            httpx = "^0.27"
            private = { version = "1.0", source = "corp" }
            fork = { git = "https://github.com/a/b.git", tag = "v1" }
            [tool.poetry.group.dev.dependencies]
            pytest = "*"
            [[tool.poetry.source]]
            name = "corp"
            url = "https://pypi.corp.example/simple"
        """)
        self.assertEqual(entries, [
            ("httpx", "^0.27", "registry", ""),
            ("private", "1.0", "registry", "pypi.corp.example"),
            ("fork", "", "git", "github.com"),
            ("pytest", "*", "registry", ""),
        ])
        self.assertEqual(hosts, ["pypi.corp.example"])
        entries, hosts = self.read("Pipfile", """
            [[source]]
            name = "pypi"
            url = "https://pypi.org/simple"
            [packages]
            flask = "*"
            [dev-packages]
            tox = { version = "==4.0", index = "pypi" }
        """)
        self.assertEqual(entries, [("flask", "*", "registry", ""), ("tox", "==4.0", "registry", "")])
        self.assertEqual(hosts, [])

    def test_requirements(self):
        entries, hosts = self.read("requirements-dev.txt", "\n".join([
            "# tools",
            "--index-url https://user:tok3n@pypi.corp.example/simple",
            "-r other.txt",
            "flask==3.0.0 \\",
            "    --hash=sha256:abc",
            "gunicorn==23.0.0 \\\r",
            "    --hash=sha256:def",
            "django>=5 ; python_version > '3.9'  # web",
            "-e git+https://github.com/a/tool.git#egg=tool",
            "-e .",
            "./local",
            "a line that is no requirement",
        ]))
        self.assertEqual(entries, [
            ("flask", "==3.0.0", "registry", ""),
            ("gunicorn", "==23.0.0", "registry", ""),
            ("django", ">=5", "registry", ""),
            ("tool", "", "git", "github.com"),
        ])
        self.assertEqual(hosts, ["pypi.corp.example"])

    def test_package_json(self):
        entries, _ = self.read("package.json", json.dumps({
            "dependencies": {
                "left-pad": "1.3.0", "@s/x": "^1", "fork": "github:user/fork#v1", "short": "user/short",
                "alias": "npm:real@2.0.0", "local": "file:../local", "own": "workspace:*",
                "ssh": "git+ssh://git@github.com/user/ssh.git", "file": "https://cdn.example/f-1.0.tgz?token=tok3n",
                "odd": 3,
            },
            "devDependencies": {"jest": "latest"},
        }))
        self.assertEqual(entries, [
            ("left-pad", "1.3.0", "registry", ""),
            ("@s/x", "^1", "registry", ""),
            ("fork", "", "git", "github.com"),
            ("short", "", "git", "github.com"),
            ("real", "2.0.0", "registry", ""),
            ("local", "", "path", ""),
            ("own", "", "path", ""),
            ("ssh", "", "git", "github.com"),
            ("file", "", "url", "cdn.example"),
            ("jest", "latest", "registry", ""),
        ])

    def test_npmrc(self):
        entries, hosts = self.read(".npmrc", (
            "registry=https://registry.npmjs.org/\n"
            "@corp:registry = https://npm.corp.example/\n"
            "//npm.corp.example/:_authToken=tok3n\n"
        ))
        self.assertEqual((entries, hosts), ([], ["npm.corp.example"]))

    @needs_toml
    def test_cargo(self):
        entries, _ = self.read("Cargo.toml", """
            [dependencies]
            serde = { version = "1", features = ["derive"] }
            shared = { workspace = true }
            near = { path = "../near" }
            other = { package = "real-name", version = "=1.2.3" }
            private = { version = "1", registry = "corp" }
            fork = { git = "https://github.com/a/fork" }
            [target.'cfg(unix)'.dependencies]
            libc = "0.2"
            [workspace.dependencies]
            tokio = "1.40"
        """)
        self.assertEqual(entries, [
            ("serde", "1", "registry", ""),
            ("shared", "", "registry", ""),
            ("near", "", "path", ""),
            ("real-name", "=1.2.3", "registry", ""),
            ("private", "1", "registry", "unknown"),
            ("fork", "", "git", "github.com"),
            ("tokio", "1.40", "registry", ""),
            ("libc", "0.2", "registry", ""),
        ])

    def test_go_mod(self):
        entries, _ = self.read("go.mod", (
            "module example.com/app\n\ngo 1.22\n\nrequire github.com/a/b v1.2.3\n\nrequire (\n"
            "\tgithub.com/c/d/v2 v2.0.0 // why\n\tgolang.org/x/net v0.1.0 // indirect\n)\n\n"
            "replace github.com/a/b => ../b\n"
        ))
        self.assertEqual(entries, [
            ("github.com/a/b", "v1.2.3", "registry", ""),
            ("github.com/c/d/v2", "v2.0.0", "registry", ""),
        ])

    def test_gemfile(self):
        entries, hosts = self.read("Gemfile", (
            'source "https://rubygems.org"\nsource "https://user:tok3n@gems.corp.example"\n'
            'gem "rails", "~> 7.1", ">= 7.1.2"\n  gem \'pg\', \'1.5.6\', require: false\n'
            'gem "fork", git: "https://github.com/a/fork.git", branch: "main"\ngem "short", :github => "a/short"\n'
            'gem "near", path: "../near"\ngem("own", source: "https://gems.corp.example")\n# gem "no"\n'
            'gem "listed", ["~> 1.0", "< 1.5"], "require" => "l"\n'
        ))
        self.assertEqual(entries, [
            ("rails", "~> 7.1, >= 7.1.2", "registry", ""),
            ("pg", "1.5.6", "registry", ""),
            ("fork", "", "git", "github.com"),
            ("short", "", "git", "github.com"),
            ("near", "", "path", ""),
            ("own", "", "registry", "gems.corp.example"),
            ("listed", "~> 1.0, < 1.5", "registry", ""),
        ])
        self.assertEqual(hosts, ["gems.corp.example"])

    def test_form_feed_is_read_as_npm_go_ruby_and_pip_read_it(self):
        # str.splitlines() ended a line at the form feed. Ruby reads
        # gem<FF>"evil" as a call, which was lost, and npm, Go and Ruby keep
        # the text after it in the comment, which was read as a line.
        for code in (0x0B, 0x0C, 0x1C, 0x85, 0x2028):
            c = chr(code)
            if code in (0x0B, 0x0C):  # Ruby reads these two as a space.
                with self.subTest("Gemfile call", character=f"U+{code:04X}"):
                    entries, _ = self.read("Gemfile", f'gem{c}"evil", "1.0"\n')
                    self.assertEqual(entries, [("evil", "1.0", "registry", "")])
            with self.subTest("Gemfile comment", character=f"U+{code:04X}"):
                entries, _ = self.read("Gemfile", f'# note{c}gem "hidden"\ngem "rails"\n')
                self.assertEqual([entry[0] for entry in entries], ["rails"])
            with self.subTest("go.mod comment", character=f"U+{code:04X}"):
                entries, _ = self.read("go.mod", (
                    f"module example.com/app\n// note{c}require example.com/hidden v1.0.0\n"
                    "require github.com/a/b v1.2.3\n"
                ))
                self.assertEqual([entry[0] for entry in entries], ["github.com/a/b"])
            with self.subTest(".npmrc comment", character=f"U+{code:04X}"):
                _, hosts = self.read(".npmrc", f"; note{c}registry=https://npm.evil.example/\n")
                self.assertEqual(hosts, [])
        # pip splits a requirements file with str.splitlines(), so it reads two.
        entries, _ = self.read("requirements.txt", "flask==3.0.0\x0cdjango>=5\n")
        self.assertEqual([entry[0] for entry in entries], ["flask", "django"])

    def test_crlf_and_cr_end_lines_in_npmrc_go_mod_and_gemfile(self):
        for end in ("\r\n", "\r"):
            with self.subTest(end=repr(end)):
                _, hosts = self.read(".npmrc", end.join(("; corp", "@corp:registry=https://npm.corp.example/", "")))
                self.assertEqual(hosts, ["npm.corp.example"])
                entries, _ = self.read("go.mod", end.join(("module a", "// x", "require github.com/a/b v1.2.3", "")))
                self.assertEqual([entry[0] for entry in entries], ["github.com/a/b"])
                entries, _ = self.read("Gemfile", end.join(("# x", 'gem "rails"', "")))
                self.assertEqual([entry[0] for entry in entries], ["rails"])

    def test_long_runs_of_spaces_in_a_gemfile(self):
        start = time.process_time()
        for line in ("gem 'a', " + " " * 100_000, "gem 'a', 'b'" + " " * 100_000 + "=>", "gem 'a', ['b'" + " " * 100_000):
            self.assertEqual(self.read("Gemfile", line)[0][0][0], "a")
        # Milliseconds. It was more than 30 seconds when each run was tried at every length.
        self.assertLess(time.process_time() - start, 5)

    def test_pom(self):
        entries, hosts = self.read("pom.xml", """<?xml version="1.0" encoding="UTF-8"?>
            <project xmlns="http://maven.apache.org/POM/4.0.0">
              <parent>
                <groupId>org.example</groupId><artifactId>base</artifactId><version>3.3.0</version>
              </parent>
              <properties><pg.version>42.7.3</pg.version></properties>
              <repositories>
                <repository><id>corp</id><url>https://user:tok3n@nexus.corp.example/m2</url></repository>
                <repository><id>central</id><url>https://repo.maven.apache.org/maven2</url></repository>
              </repositories>
              <dependencies>
                <dependency>
                  <groupId>org.postgresql</groupId><artifactId>postgresql</artifactId><version>${pg.version}</version>
                </dependency>
                <dependency><groupId>junit</groupId><artifactId>junit</artifactId></dependency>
              </dependencies>
            </project>""")
        self.assertEqual(entries, [
            ("org.example:base", "3.3.0", "registry", ""),
            ("org.postgresql:postgresql", "42.7.3", "registry", ""),
            ("junit:junit", "", "registry", ""),
        ])
        self.assertEqual(hosts, ["nexus.corp.example"])

    def test_sections(self):
        self.assertEqual(self.sections("package.json", json.dumps({
            "dependencies": {"a": "1"}, "devDependencies": {"b": "1"}, "peerDependencies": {"c": "1"},
        })), [("a", "dependencies"), ("b", "devDependencies"), ("c", "peerDependencies")])
        self.assertEqual(self.sections("requirements.txt", "a\n"), [("a", "")])
        self.assertEqual(self.sections("Gemfile", """
            gem "a"
            source "https://gems.example" do # ours
              gem "b"
              group :development, :test do
                def ci?
                  ENV["CI"]
                end
                gem "c" # do not upgrade
                if RUBY_VERSION > "3"
                  gem "d"
                end
                if ENV["CI"] then puts "ci" end
                gem "e"
              end
              gem "f"
            end
            gem "g", group: :test
            gem "h", "1", :groups => [:test, "ci"]
            gem "i", require: false
        """), [("a", ""), ("b", ""), ("c", "group"), ("d", "group"), ("e", "group"), ("f", ""), ("g", "group"),
               ("h", "group"), ("i", "")])
        dependency = "<dependency><groupId>g</groupId><artifactId>{}</artifactId>{}</dependency>"
        self.assertEqual(self.sections("pom.xml", (
            "<project><parent><groupId>g</groupId><artifactId>base</artifactId></parent>"
            "<properties><s>runtime</s></properties><dependencyManagement><dependencies>"
            + dependency.format("a", "<scope>test</scope>") + "</dependencies></dependencyManagement><dependencies>"
            + dependency.format("b", "") + dependency.format("c", "<scope>test</scope>")
            + dependency.format("d", "<scope>${s}</scope>") + dependency.format("e", "<scope>my own</scope>")
            + "</dependencies><build><plugins><plugin><groupId>g</groupId><artifactId>x</artifactId><dependencies>"
            + dependency.format("f", "") + "</dependencies></plugin></plugins></build></project>"
        )), [("g:base", "parent"), ("g:a", "dependencyManagement"), ("g:b", ""), ("g:c", "test"), ("g:d", "runtime"),
             ("g:e", ""), ("g:f", "plugin")])

    @needs_toml
    def test_sections_of_toml_files(self):
        self.assertEqual(self.sections("pyproject.toml", """
            build-system.requires = ["a"]
            project.dependencies = ["b"]
            project.optional-dependencies.x = ["c"]
            dependency-groups.x = ["d"]
            tool.uv.dev-dependencies = ["e"]
            tool.pdm.dev-dependencies.x = ["f"]
            tool.poetry.dependencies.g = "1"
            tool.poetry.dev-dependencies.h = "1"
            tool.poetry.group.x.dependencies.i = "1"
        """), [
            ("b", "project.dependencies"), ("c", "project.optional-dependencies"), ("d", "dependency-groups"),
            ("f", "tool.pdm.dev-dependencies"), ("a", "build-system.requires"), ("e", "tool.uv.dev-dependencies"),
            ("g", "tool.poetry.dependencies"), ("h", "tool.poetry.dev-dependencies"), ("i", "tool.poetry.group"),
        ])
        self.assertEqual(self.sections("Pipfile", '[packages]\na = "1"\n[dev-packages]\nb = "1"\n'),
                         [("a", "packages"), ("b", "dev-packages")])
        self.assertEqual(self.sections("Cargo.toml", """
            dependencies.a = "1"
            dev-dependencies.b = "1"
            build-dependencies.c = "1"
            workspace.dependencies.d = "1"
            target.'cfg(unix)'.dev-dependencies.e = "1"
        """), [("a", "dependencies"), ("b", "dev-dependencies"), ("c", "build-dependencies"),
               ("d", "workspace.dependencies"), ("e", "target.dev-dependencies")])

    @needs_toml
    def test_many_entries_that_share_a_long_text(self):
        long = "x" * 10_000
        for name, text in (
            ("pyproject.toml", f'project.optional-dependencies.{long} = ["a", "a"]'),
            ("pyproject.toml", f'project.dependencies = ["a", "a"]\ntool.uv.sources.a.marker = "{long}"'),
            ("Cargo.toml", f'target.{long}.dependencies.a = "1"'),
            ("Gemfile", f'group :{long} do\ngem "a"\ngem "a"\nend'),
            ("pom.xml", f"<project><properties><p>{long}</p></properties><dependency><groupId>g</groupId>"
                        "<artifactId>a</artifactId><version>${p}${p}</version></dependency></project>"),
        ):
            with self.subTest(name=name):
                _, reader = module._reader(name)
                entries = reader(text).entries
                self.assertTrue(entries)
                self.assertLess(max(len(entry.text) for entry in entries), 500)

    def test_which_files_are_read(self):
        for path in ("a/pyproject.toml", "requirements.txt", "dev-requirements.txt", "requirements/ci.txt", "Pipfile",
                     "web/package.json", ".npmrc", "Cargo.toml", "go.mod", "Gemfile", "pom.xml", "x/uv.lock", "go.sum",
                     "pylock.toml", "x/pylock.dev.toml"):
            self.assertTrue(is_dependency_file(path), path)
        for path in ("node_modules/a/package.json", "vendor/x/go.mod", "docs/ci.txt", "package.json.bak", "src/a.py",
                     "pylock.a.b.toml"):
            self.assertFalse(is_dependency_file(path), path)

    def test_files_that_cannot_be_read(self):
        for name, text, reason in (
            ("package.json", "{oops", "not valid JSON"),
            ("package.json", "[" * 200_000, "not valid JSON"),
            ("pom.xml", "<project>", "not valid XML"),
            ("pom.xml", '<!DOCTYPE p [<!ENTITY a "aa">]><p>&a;</p>', "has a document type"),
        ):
            with self.subTest(name=name, reason=reason), self.assertRaisesRegex(module._Unreadable, reason):
                self.read(name, text)
        with mock.patch.object(module, "_tomllib", None), self.assertRaisesRegex(module._Unreadable, "3.11"):
            self.read("Cargo.toml", "")

    @needs_toml
    def test_toml_that_would_take_minutes_is_not_parsed(self):
        with self.assertRaisesRegex(module._Unreadable, "not valid TOML"):
            self.read("pyproject.toml", "[project")
        with self.assertRaisesRegex(module._Unreadable, "more than 500 dots"):
            self.read("pyproject.toml", "a." * 400_000 + "b = 1")

    def test_package_urls(self):
        for target, expected in (
            (InstallTarget("Foo_Bar", "==1.2.0", "pypi", ""), "pkg:pypi/foo-bar@1.2.0"),
            (InstallTarget("requests", ">=2", "pypi", ""), "pkg:pypi/requests"),
            (InstallTarget("@s/x", "1.0.0", "npm", ""), "pkg:npm/%40s/x@1.0.0"),
            (InstallTarget("left-pad", "^1.3.0", "npm", ""), "pkg:npm/left-pad"),
            (InstallTarget("serde", "1.0.0", "cargo", ""), "pkg:cargo/serde"),
            (InstallTarget("github.com/a/b", "v2.0.0+incompatible", "go", ""),
             "pkg:golang/github.com/a/b@v2.0.0%2Bincompatible"),
            (InstallTarget("rails", "7.1.2", "rubygems", ""), "pkg:gem/rails@7.1.2"),
            (InstallTarget("junit:junit", "4.13", "maven", ""), "pkg:maven/junit/junit@4.13"),
            (InstallTarget("lib", "", "pypi", "", "git", "github.com"), None),
            (InstallTarget("lib", "==1", "pypi", "", "registry", "pypi.corp.example"), None),
        ):
            with self.subTest(target=target):
                self.assertEqual(package_url(target), expected)


class Repository(unittest.TestCase):
    """A repository with a base commit on ``main`` and a change on ``feature``."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = directory.name
        self.git("init", "-q", "--template=", "-b", "main")

    def git(self, *args):
        subprocess.run(
            ["git", "-c", "user.name=a", "-c", "user.email=a@example.com", "-c", "commit.gpgsign=false", *args],
            cwd=self.root, check=True, capture_output=True,
        )

    def commit(self, files):
        for path, text in files.items():
            full = os.path.join(self.root, path)
            if text is None:
                os.remove(full)
                continue
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "w", encoding="utf-8") as handle:
                handle.write(text if isinstance(text, str) else json.dumps(text))
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", "change")

    def change(self, before, after):
        self.commit(before)
        self.git("switch", "-q", "-C", "feature")
        self.commit(after)
        return dependency_changes("main...feature", self.root)


def summary(changes):
    return [
        (item["name"], item["change"], item["old_version"], item["new_version"])
        for item in (change.facts() for change in changes.packages)
    ]


class TestChanges(Repository):
    def test_added_removed_and_changed(self):
        changes = self.change(
            {"package.json": {"name": "app", "dependencies": {"lodash": "^4.17.0", "moment": "^2", "same": "1"}}},
            {"package.json": {"name": "app2", "dependencies": {"lodash": "^4.17.21", "left-pad": "1.3.0", "same": "1"}}},
        )
        self.assertEqual(summary(changes), [
            ("left-pad", "added", None, "1.3.0"),
            ("lodash", "changed", "^4.17.0", "^4.17.21"),
            ("moment", "removed", "^2", None),
        ])
        self.assertEqual(changes.packages[0].facts(), {
            "name": "left-pad", "ecosystem": "npm", "change": "added", "old_version": None, "new_version": "1.3.0",
            "old_section": None, "new_section": "dependencies",
            "source": "registry", "host": "", "purl": "pkg:npm/left-pad@1.3.0", "manifest": "package.json",
        })

    def test_what_the_base_branch_did_since_is_not_listed(self):
        self.change({"requirements.txt": "flask\n"}, {"requirements.txt": "flask\nrequests\n"})
        self.git("switch", "-q", "main")
        self.commit({"requirements.txt": "flask\ndjango\n", "Gemfile": 'gem "rails"\n'})
        changes = dependency_changes("main...feature", self.root)
        self.assertEqual(summary(changes), [("requests", "added", None, "")])

    def test_a_new_and_a_deleted_manifest(self):
        changes = self.change(
            {"a/requirements.txt": "flask==3.0.0\n"},
            {"a/requirements.txt": None, "b/requirements.txt": "flask==3.0.0\n"},
        )
        self.assertEqual(
            [(change.manifest, change.facts()["change"]) for change in changes.packages],
            [("a/requirements.txt", "removed"), ("b/requirements.txt", "added")],
        )

    def test_another_spelling_or_order_is_no_change(self):
        changes = self.change(
            {"requirements.txt": "Foo_Bar==1\nflask\n"}, {"requirements.txt": "# sorted\nflask\nfoo-bar == 1\n"},
        )
        self.assertEqual(summary(changes), [])

    def test_extras_and_markers_are_part_of_the_entry(self):
        changes = self.change({"requirements.txt": "uvicorn==1\n"}, {"requirements.txt": "uvicorn[standard]==1\n"})
        self.assertEqual(summary(changes), [("uvicorn", "changed", "==1", "==1")])

    def moves(self, name, before, after):
        facts = [change.facts() for change in self.change({name: before}, {name: after}).packages]
        self.git("switch", "-q", "main")
        return [(item["name"], item["change"], item["old_section"], item["new_section"]) for item in facts]

    def test_a_package_that_moves_to_another_section(self):
        self.assertEqual(self.moves(
            "package.json", {"devDependencies": {"lodash": "^4", "a": "1"}, "dependencies": {"b": "1"}},
            {"devDependencies": {"a": "1"}, "dependencies": {"b": "1", "lodash": "^4"}},
        ), [("lodash", "changed", "devDependencies", "dependencies")])
        self.assertEqual(self.moves(
            "package.json", {"devDependencies": {"react": "19"}},
            {"devDependencies": {"react": "19"}, "peerDependencies": {"react": "19"}},
        ), [("react", "changed", "devDependencies", "devDependencies, peerDependencies")])
        dependency = "<project><dependency><groupId>g</groupId><artifactId>a</artifactId>{}</dependency></project>"
        for before, after, moved in (
            ("<scope>test</scope>", "<scope>compile</scope>", [("g:a", "changed", "test", "")]),
            ("<scope>test</scope>", "", [("g:a", "changed", "test", "")]),
            ("<optional>true</optional>", "", [("g:a", "changed", "", "")]),
            ("", "<scope>compile</scope><optional>false</optional>", []),
        ):
            self.assertEqual(self.moves("pom.xml", dependency.format(before), dependency.format(after)), moved)
        managed = "<project><dependencyManagement>{}</dependencyManagement></project>".format(dependency)
        self.assertEqual(
            self.moves("pom.xml", managed.format("<scope>test</scope>"), managed.format("")),
            [("g:a", "changed", "dependencyManagement", "dependencyManagement")],
        )
        for before, after, moved in (
            ('group :test do\n gem "a"\nend\ngem "b", groups: [:x, :y]', 'gem "a"\ngem "b", groups: [:y, :x]',
             [("a", "changed", "group", "")]),
            ('group :x do\n group :y do\n  gem "a"\n end\nend', 'group :y do\n gem "a"\nend',
             [("a", "changed", "group", "group")]),
            ('gem "a"', 'gem "a"\ngem "a", group: :test', [("a", "changed", "", "group")]),
            ('group :test do\n gem "a"\nend', 'group :test do\n def x\n end\n gem "a"\nend', []),
            ('group :test do\n def x\n end\n gem "a"\nend', 'group :y do\n def x\n end\n gem "a"\nend',
             [("a", "changed", "group", "group")]),
        ):
            self.assertEqual(self.moves("Gemfile", before, after), moved)

    @needs_toml
    def test_a_package_that_moves_in_a_toml_file(self):
        self.assertEqual(self.moves(
            "Cargo.toml", '[dev-dependencies]\nserde = "1"\n', '[dependencies]\nserde = "1"\n',
        ), [("serde", "changed", "dev-dependencies", "dependencies")])
        self.assertEqual(self.moves(
            "Cargo.toml", "[target.'cfg(unix)'.dependencies]\na = \"1\"\n", "[target.'cfg(windows)'.dependencies]\na = \"1\"\n",
        ), [("a", "changed", "target.dependencies", "target.dependencies")])
        self.assertEqual(self.moves(
            "pyproject.toml", '[project]\ndependencies = []\noptional-dependencies.http = ["requests>=2"]\n',
            '[project]\ndependencies = ["requests>=2"]\noptional-dependencies.http = []\n',
        ), [("requests", "changed", "project.optional-dependencies", "project.dependencies")])
        source = 'project.dependencies = ["a"]\ntool.uv.sources.a = { git = "https://git.example/a", tag = "%s" }\n'
        self.assertEqual(
            self.moves("pyproject.toml", source % "v1", source % "v2"),
            [("a", "changed", "project.dependencies", "project.dependencies")],
        )
        self.assertEqual(self.moves(
            "Cargo.toml", '[dependencies]\nserde_json = "1"\n', '[dependencies]\nserde-json = "1"\n',
        ), [])

    def test_a_byte_order_mark(self):
        changes = self.change({"requirements.txt": ""}, {"requirements.txt": "\ufeffflask==3\n"})
        self.assertEqual(summary(changes), [("flask", "added", None, "==3")])

    def test_a_hash_in_a_url_starts_no_comment(self):
        line = "lib @ git+https://git.example/a/lib.git#subdirectory="
        changes = self.change({"requirements.txt": f"{line}one\n"}, {"requirements.txt": f"{line}two\n"})
        self.assertEqual(summary(changes), [("lib", "changed", "", "")])

    def test_a_new_tag_of_a_git_dependency(self):
        changes = self.change(
            {"package.json": {"dependencies": {"lib": "git+https://user:tok3n@git.example/a/lib.git#v1"}}},
            {"package.json": {"dependencies": {"lib": "git+https://user:tok3n@git.example/a/lib.git#v2"}}},
        )
        facts = changes.packages[0].facts()
        self.assertEqual((facts["change"], facts["source"], facts["host"]), ("changed", "git", "git.example"))
        self.assertNotIn("tok3n", json.dumps(facts))

    def test_a_package_listed_twice_has_both_versions(self):
        changes = self.change(
            {"requirements.txt": ""},
            {"requirements.txt": "numpy<2; python_version < '3.10'\nnumpy>=2.1; python_version >= '3.10'\n"},
        )
        self.assertEqual(summary(changes), [("numpy", "added", None, "<2 or >=2.1")])

    def test_a_package_listed_many_times_shows_five_versions(self):
        changes = self.change({"requirements.txt": ""}, {"requirements.txt": "".join(f"a=={i}\n" for i in range(9))})
        self.assertEqual(summary(changes), [("a", "added", None, "==0 or ==1 or ==2 or ==3 or ==4")])

    def test_a_lockfile_without_its_manifest(self):
        changes = self.change(
            {
                "package.json": {"dependencies": {"a": "1"}}, "yarn.lock": "1", "api/go.mod": "module a\n",
                "api/go.sum": "1", "crates/x/Cargo.toml": "[package]\n", "Cargo.lock": "1",
            },
            {"yarn.lock": "2", "api/go.mod": "module b\n", "api/go.sum": "2", "crates/x/Cargo.toml": "[lib]\n",
             "Cargo.lock": "2"},
        )
        self.assertEqual(
            [(lock["path"], lock["manager"], lock["change"], lock["manifest_changed"]) for lock in changes.lockfiles],
            [("Cargo.lock", "cargo", "changed", True), ("api/go.sum", "go", "changed", True),
             ("yarn.lock", "yarn", "changed", False)],
        )

    def test_a_lockfile_covers_the_manifests_in_its_folder_and_below(self):
        for path, covered in (
            ("web/package.json", True), ("web/packages/a/package.json", True), ("web2/package.json", False),
            ("package.json", False), ("web/requirements.txt", False),
        ):
            with self.subTest(path=path):
                changes = self.change({"web/yarn.lock": "1"}, {"web/yarn.lock": "2", path: "{}"})
                self.git("switch", "-q", "main")
                self.assertEqual([lock["manifest_changed"] for lock in changes.lockfiles], [covered])

    def test_two_lockfiles_of_one_manager(self):
        changes = self.change({"bun.lockb": "1", "package-lock.json": "1"}, {"bun.lockb": None, "bun.lock": "1"})
        self.assertEqual({lock["path"]: lock["replaces"] for lock in changes.lockfiles},
                         {"bun.lock": ["package-lock.json"], "bun.lockb": []})

    def test_the_standard_python_lockfile(self):
        changes = self.change({"uv.lock": "1", "a/pylock.dev.toml": "1"}, {"pylock.toml": "1", "a/pylock.dev.toml": "2"})
        self.assertEqual(
            [(lock["path"], lock["ecosystem"], lock["manager"], lock["change"], lock["replaces"])
             for lock in changes.lockfiles],
            [("a/pylock.dev.toml", "pypi", "pylock", "changed", []), ("pylock.toml", "pypi", "pylock", "added", ["uv.lock"])],
        )

    def test_a_new_kind_of_lockfile(self):
        changes = self.change(
            {"package-lock.json": "1", "py/poetry.lock": "1", "other/yarn.lock": "1"},
            {"package-lock.json": None, "pnpm-lock.yaml": "1", "py/uv.lock": "1", "new/yarn.lock": "1"},
        )
        replaced = {lock["path"]: lock["replaces"] for lock in changes.lockfiles}
        # Poetry's lockfile is still there, and the project now has two.
        self.assertEqual(replaced, {
            "new/yarn.lock": [], "package-lock.json": [], "pnpm-lock.yaml": ["package-lock.json"],
            "py/uv.lock": ["poetry.lock"],
        })

    def test_new_sources_only(self):
        changes = self.change(
            {"requirements.txt": "--index-url https://old.example/simple\n"},
            {
                "requirements.txt": "--index-url https://old.example/simple\n"
                                    "--extra-index-url https://user:tok3n@new.example/simple\n",
                ".npmrc": "registry=https://registry.npmjs.org\n",
            },
        )
        self.assertEqual(changes.sources, ({"path": "requirements.txt", "ecosystem": "pypi", "host": "new.example"},))

    def test_unread_manifests_are_listed(self):
        with mock.patch.object(module, "MAX_MANIFEST_BYTES", 100), mock.patch.object(module, "MAX_MANIFESTS", 3):
            changes = self.change(
                {"a/package.json": {"dependencies": {"x": "1"}}, "b/package.json": {"dependencies": {"x": "1"}}},
                {
                    "a/package.json": "{oops", "b/package.json": {"dependencies": {"x": "1"}, "pad": "y" * 100},
                    "c/package.json": {"dependencies": {"z": "1"}}, "d/package.json": "{}",
                },
            )
        # Nothing is said about a package of a file that only one end could be read of.
        self.assertEqual(summary(changes), [("z", "added", None, "1")])
        self.assertEqual({item["path"]: item["reason"] for item in changes.unread}, {
            "a/package.json": "not valid JSON", "b/package.json": "larger than 100 bytes",
            "d/package.json": "only 3 manifests are read",
        })

    def test_manifests_are_read_up_to_a_total_size(self):
        with mock.patch.object(module, "MAX_TOTAL_BYTES", 80), mock.patch.object(module, "MAX_LISTED", 3):
            changes = self.change(
                {"a/requirements.txt": "x\n" * 20},
                {
                    "a/requirements.txt": "x\ny\nz\n", "b/requirements.txt": "y\n" * 30,
                    # A copy of another manifest counts too.
                    "c/requirements.txt": "x\n" * 20, "d/requirements.txt": "a\nb\n",
                },
            )
        self.assertEqual(changes.unread, tuple(
            {"path": f"{name}/requirements.txt", "reason": "only 80 bytes of manifests are read"} for name in "bc"
        ))
        # y and z of the first one, and a of the last.
        self.assertEqual([change.target.name for change in changes.packages], ["y", "z", "a"])
        self.assertEqual(changes.packages_count, 4)

    @unittest.skipIf(os.name == "nt", "needs symbolic links")
    def test_a_symbolic_link_is_not_read(self):
        self.commit({"real.txt": "flask\n"})
        self.git("switch", "-q", "-c", "feature")
        os.symlink("real.txt", os.path.join(self.root, "requirements.txt"))
        self.commit({})
        self.assertEqual(dependency_changes("main...feature", self.root).packages, ())

    def test_a_range_git_does_not_know(self):
        self.commit({})
        self.assertIsNone(dependency_changes("nope...main", self.root))


class TestReview(Repository):
    def setUp(self):
        super().setUp()
        previous = os.getcwd()
        self.addCleanup(os.chdir, previous)
        os.chdir(self.root)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = TraceStore(directory.name)

    def session(self, *steps):
        """*steps* are prompts, or ``(command, exit code)`` pairs."""
        self.store.create_session(SessionMeta(session_id="s", started_at=1.0))
        for index, step in enumerate(steps):
            time = float(index * 10 + 1)
            if isinstance(step, str):
                self.event(EventType.USER_PROMPT, time, {"prompt": step})
                continue
            call = {"tool_name": "Bash", "tool_use_id": str(index)}
            event = self.event(EventType.TOOL_CALL, time, {**call, "arguments": {"command": step[0]}})
            self.event(EventType.TOOL_RESULT, time + 1, {**call, "exit_code": step[1]}, parent=event.event_id)

    def event(self, kind, time, data, parent=""):
        event = TraceEvent(event_type=kind, timestamp=time, session_id="s", data=data, parent_id=parent)
        self.store.append_event("s", event)
        return event

    def review(self, linked=True):
        report = build_report(
            self.store, [LinkedSession("s", "branch")] if linked else [], Threshold(), branch="feature",
            changed_files=pr_changed_files("main..feature"),
        )
        return report, next(finding for finding in report.findings if finding.name == "scope")

    def test_who_asked_and_what_installed_it(self):
        self.change(
            {"requirements.txt": "", "go.mod": "module app\n"},
            {"requirements.txt": "requests==2.32.0\nleft_pad==1\nPyYAML==6\n",
             "go.mod": "module app\nrequire github.com/a/tool v1.0.0\n"},
        )
        self.session(
            "Call the API with requests", ("pip install left-pad", 0), "Lint too",
            ("go get github.com/a/tool/cmd/lint", 0), ("pip install pyyaml", 1),
        )
        _, scope = self.review()
        facts = scope.facts["dependencies"]
        self.assertEqual(
            {item["name"]: (item["named_in_prompt"], (item["installed"] or {}).get("turn")) for item in facts["packages"]},
            {"requests": (True, None), "left_pad": (False, 1), "github.com/a/tool": (False, 2),
             # Only a failed command installed it.
             "PyYAML": (False, None)},
        )
        self.assertEqual(facts["packages_count"], 4)

    def test_a_maven_package_named_in_a_prompt(self):
        dependency = "<dependency><groupId>g.example</groupId><artifactId>{}</artifactId></dependency>"
        self.change({"a.py": ""}, {
            "pom.xml": f"<project>{dependency.format('one')}{dependency.format('two')}</project>",
        })
        self.session("Add g.example:one to the build")
        _, scope = self.review()
        self.assertEqual(
            {item["name"]: item["named_in_prompt"] for item in scope.facts["dependencies"]["packages"]},
            {"g.example:one": True, "g.example:two": False},
        )

    def test_a_move_in_the_output(self):
        self.change(
            {"package.json": {"devDependencies": {"a": "1", "b": "1"}}},
            {"package.json": {"dependencies": {"a": "1", "b": "2"}}},
        )
        report, _ = self.review(linked=False)
        self.assertIn(
            "Dependencies changed: `a` `1` changed (in `dependencies`, was in `devDependencies`), "
            "`b` `1` to `2` (in `dependencies`, was in `devDependencies`)", render_markdown(report),
        )

    def test_output(self):
        self.change(
            {"package.json": {"dependencies": {"lodash": "^4.17.0", "moment": "^2"}}, "package-lock.json": "1",
             "api/requirements.txt": "", "api/uv.lock": "1"},
            {"package.json": {"dependencies": {
                "lodash": "^4.17.21", "left-pad": "1.3.0", "lib": "git+https://user:tok3n@git.example/a/lib.git",
            }}, "package-lock.json": None, "pnpm-lock.yaml": "1", "api/uv.lock": "2", "svc/package.json": "{oops",
             ".npmrc": "registry=https://npm.example/\n"},
        )
        self.session("Add lib")
        report, _ = self.review()
        out = io.StringIO()
        format_text(report, out)
        lines = [line.strip() for line in out.getvalue().splitlines()]
        for expected in (
            "Dependencies changed: left-pad 1.3.0 added (not named in a prompt), lib added (from git.example), "
            "lodash ^4.17.0 to ^4.17.21, moment removed",
            "Lockfiles changed without a manifest: api/uv.lock",
            "New kind of lockfile: pnpm-lock.yaml (the base has package-lock.json)",
            "New package sources: npm.example in .npmrc",
            "Manifests not compared: svc/package.json (not valid JSON)",
        ):
            self.assertIn(expected, lines)
        markdown = render_markdown(report)
        self.assertIn(
            "Dependencies changed: `left-pad` `1.3.0` added (not named in a prompt), `lib` added (from `git.example`), "
            "`lodash` `^4.17.0` to `^4.17.21`, `moment` removed", markdown,
        )
        self.assertNotIn("tok3n", out.getvalue() + markdown + json.dumps(report.to_dict()))

    def test_markdown_shows_names_and_versions_as_recorded(self):
        # A code span shows its text as it is, so >=, < and @ are not
        # written as entities such as &gt; and &#64;.
        self.change(
            {"requirements.txt": "", "package.json": {"devDependencies": {}}},
            {"requirements.txt": "requests>=2.32\nurllib3<3\n",
             "package.json": {"devDependencies": {"@types/node": ">=20 <23 || 24"}}},
        )
        report, _ = self.review(linked=False)
        self.assertIn(
            "Dependencies changed: `@types/node` `>=20 <23 \\|\\| 24` added, `requests` `>=2.32` added, "
            "`urllib3` `<3` added Changed in the PR", render_markdown(report),
        )

    def test_the_change_record_has_a_block(self):
        self.change({"requirements.txt": ""}, {"requirements.txt": "flask==3.0.0\n"})
        self.session("Add flask")
        report, scope = self.review()
        record = build_change_record(report, [], change=dict.fromkeys(_CHANGE_KEYS))
        self.assertEqual(record["dependencies"], scope.facts["dependencies"])
        self.assertEqual(record["dependencies"]["packages"], [{
            "name": "flask", "ecosystem": "pypi", "change": "added", "old_version": None, "new_version": "==3.0.0",
            "old_section": None, "new_section": "",
            "source": "registry", "host": "", "purl": "pkg:pypi/flask@3.0.0", "manifest": "requirements.txt",
            "named_in_prompt": True, "installed": None,
        }])
        # Once in the record is enough.
        self.assertNotIn("dependencies", record["evidence"]["scope"]["facts"])

    def test_nothing_changed_and_nothing_read(self):
        self.change({"a.py": "1"}, {"a.py": "2"})
        self.session("Go")
        report, scope = self.review()
        self.assertEqual(scope.facts["dependencies"], {
            "packages": [], "packages_count": 0, "lockfiles": [], "sources": [], "unread": [], "unread_count": 0,
        })
        self.assertNotIn("Dependencies changed", render_markdown(report))
        report = build_report(self.store, [LinkedSession("s", "branch")], Threshold(), branch="feature")
        record = build_change_record(report, [], change=dict.fromkeys(_CHANGE_KEYS))
        self.assertIsNone(record["dependencies"])

    def test_without_a_session_nobody_knows_who_asked(self):
        self.change({"requirements.txt": ""}, {"requirements.txt": "flask\n"})
        report, scope = self.review(linked=False)
        self.assertIsNone(scope.facts["dependencies"]["packages"][0]["named_in_prompt"])
        self.assertIn("Dependencies changed: `flask` added", render_markdown(report))
        self.assertNotIn("not named in a prompt", render_markdown(report))

    def test_the_status_stays(self):
        self.change({"requirements.txt": ""}, {"requirements.txt": "flask\n"})
        self.session("Go")
        _, scope = self.review()
        with mock.patch("agent_trace.reviewability.dependency_changes", return_value=None):
            _, without = self.review()
        self.assertEqual((scope.status, scope.confidence, scope.detail),
                         (without.status, without.confidence, without.detail))
        self.assertNotIn("dependencies", without.facts)

    def test_long_lists_are_cut_and_counted(self):
        self.change({}, {
            "0/requirements.txt": "".join(f"p{i}\n" for i in range(305)),
            **{f"{i:03}/package.json": "{oops" for i in range(210)},
        })
        report, scope = self.review(linked=False)
        facts = scope.facts["dependencies"]
        self.assertEqual((len(facts["packages"]), facts["packages_count"]), (200, 305))
        self.assertEqual((len(facts["unread"]), facts["unread_count"]), (200, 210))
        out = io.StringIO()
        format_text(report, out)
        lines = [line.strip() for line in out.getvalue().splitlines()]
        self.assertIn("Dependencies changed: p0 added, p1 added, p10 added, p100 added, p101 added (+300 more)", lines)
        self.assertTrue(any(line.endswith("(+205 more)") for line in lines if line.startswith("Manifests not")), lines)
        self.assertIn("`p101` added +300 more", render_markdown(report))


if __name__ == "__main__":
    unittest.main()
