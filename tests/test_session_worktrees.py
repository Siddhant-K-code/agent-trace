"""Tests for the working trees and branches that recorded git commands name."""

from __future__ import annotations

import contextlib
import errno
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

try:
    import _no_telemetry  # noqa: F401
except ImportError:  # pragma: no cover - run as a package module
    from tests import _no_telemetry  # noqa: F401

from agent_trace import external_evidence, session_worktrees, shell_split
from agent_trace.session_worktrees import (
    GitStep,
    Located,
    RepoTrees,
    SessionPlace,
    git_steps,
    listed_worktrees,
    path_key,
    real_path,
    relative_inside,
    tracked_directories,
)

REMOTE = "github.com/owner/repo"


def _place(cwd: str = "/work/repo", start: str = "main", in_repository: bool = True,
           session_id: str = "s1") -> SessionPlace:
    return SessionPlace(session_id, cwd, start, in_repository)


class TestGitSteps(unittest.TestCase):
    def test_worktree_add_names_the_tree_and_its_branch(self):
        cases = {
            "git worktree add -b fix/x /tmp/wt-x origin/main": ("/tmp/wt-x", "fix/x"),
            "git worktree add -q -B fix/y ../wt-y": ("/work/wt-y", "fix/y"),
            "git worktree add -qb fix/z /abs/wt-z": ("/abs/wt-z", "fix/z"),
            "git worktree add --detach /abs/scratch HEAD": ("/abs/scratch", ""),
            # Git names the new branch after the path.
            "git worktree add ../feature-q": ("/work/feature-q", "feature-q"),
            # The commit may or may not be a branch.
            "git worktree add /abs/pr pr-34": ("/abs/pr", None),
            "git worktree add -b refs/heads/fix/r /abs/r": ("/abs/r", "fix/r"),
        }
        for command, (root, branch) in cases.items():
            with self.subTest(command=command):
                self.assertEqual(git_steps(command, "/work/repo"),
                                 [GitStep("worktree", "/work/repo", root, branch)])

    def test_cd_variables_and_git_c_move_the_directory(self):
        command = (
            "cd /r && W=/private/var/T/wt-12 && rm -rf $W && "
            "git worktree add -q -b pr12-merge \"$W\" refs/tmp/pr12 && cd ${W} && git log -1"
        )
        self.assertEqual(git_steps(command, "/elsewhere"),
                         [GitStep("worktree", "/r", "/private/var/T/wt-12", "pr12-merge")])
        command = (
            "W=/t/work; cd $W && git clone --quiet --reference /r --dissociate "
            "https://github.com/owner/repo.git at-x && git -C at-x switch --quiet -c feat/x origin/main"
        )
        self.assertEqual(git_steps(command, "/r"), [
            GitStep("clone", "/t/work", "/t/work/at-x", None, "https://github.com/owner/repo.git"),
            GitStep("branch", "/t/work/at-x", branch="feat/x"),
        ])
        self.assertEqual(git_steps("timeout 30 git -C /r worktree add /w -b b2 || echo no"),
                         [GitStep("worktree", "/r", "/w", "b2")])
        self.assertEqual(git_steps("cd C:/Users/me/repo && git worktree add -b win C:/Users/me/wt"),
                         [GitStep("worktree", "C:/Users/me/repo", "C:/Users/me/wt", "win")])

    def test_branch_changes(self):
        cases = {
            "git checkout -q -b release/1.0 origin/main": "release/1.0",
            "git checkout --orphan pages": "pages",
            "git checkout --detach": "",
            "git checkout -": None,
            "git switch --quiet -c feat/x origin/main": "feat/x",
            "git switch --create=feat/y": "feat/y",
            "git switch main": "main",
            "git switch -": None,
            "git switch -t origin/feat": None,
            "git switch --detach v1": "",
            "gh pr checkout 12": None,
            "gh pr checkout 13 --branch mine": "mine",
            'git switch -c "bad name"': None,
        }
        for command, branch in cases.items():
            with self.subTest(command=command):
                self.assertEqual(git_steps(command, "/r"), [GitStep("branch", "/r", branch=branch)])
        # A plain checkout may restore a file of that name: the branch is the
        # PR branch when NAME is it, and unknown otherwise.
        for command, branch in {
            "git checkout fix/auth": "fix/auth",
            "git checkout -q fix/auth": "fix/auth",
            "B=fix/auth; git checkout $B": "fix/auth",
            "git checkout README.md": None,
            "git checkout main": None,
            "git checkout HEAD~2": None,
            "git checkout origin/fix/auth": None,
        }.items():
            with self.subTest(command=command):
                self.assertEqual(git_steps(command, "/r", branch="fix/auth")[-1:],
                                 [GitStep("branch", "/r", branch=branch)])
        self.assertEqual(git_steps("git checkout fix/auth", "/r"), [GitStep("branch", "/r")])
        # Paths, and a checkout with more than one operand, restore files.
        for command in ("git checkout .", "git checkout ./src", "git checkout -- fix/auth",
                        "git checkout main -- a.py", "git checkout main a.py", "git checkout '*.py'",
                        "git checkout /r/a.py", "git checkout .github", "git checkout -p fix/auth",
                        "git checkout --pathspec-from-file=list main"):
            with self.subTest(command=command):
                self.assertEqual(git_steps(command, "/r", branch="fix/auth"), [])

    def test_unknown_places_are_skipped(self):
        for command in (
            "git worktree add -q --detach $D pr-34",
            "for d in a b; do git -C $d switch -c x; done",
            "if true; then cd /q; fi; git switch -c after",
            "cd $(mktemp -d) && git worktree add -b x wt",
            "git --git-dir=/x worktree add /y -b z",
            "git --work-tree /x switch -c z",
            "git -C",
            "git worktree add",
            "git worktree add -b only-a-branch",
            "git clone --bare https://github.com/owner/repo.git /abs/bare",
            "git switch -c 'unbalanced",
            "",
        ):
            with self.subTest(command=command):
                self.assertEqual(git_steps(command, "/r"), [])
        # A relative path needs a known directory.
        self.assertEqual(git_steps("git worktree add -b x ../wt", ""), [])
        self.assertEqual(git_steps("git switch -c x", ""), [GitStep("branch", "", branch="x")])

    def test_subshells_and_pipelines_keep_their_directory(self):
        self.assertEqual(git_steps("(cd /elsewhere && git switch -c inner); git switch -c outer", "/r"),
                         [GitStep("branch", "/elsewhere", branch="inner"),
                          GitStep("branch", "/r", branch="outer")])
        self.assertEqual(git_steps("cd /a | cat; W=/x | cat; git worktree add $W", "/r"), [])
        self.assertEqual(git_steps("cd /a | cat; git switch -c p", "/r"),
                         [GitStep("branch", "/r", branch="p")])
        # A heredoc body is not a command.
        self.assertEqual(git_steps("python3 - <<'EOF'\ngit switch -c inside\nEOF\n", "/r"), [])


    def test_directory_changes_that_are_not_followed(self):
        for command in (
            "pushd /x && git switch -c a",
            "cd /x && popd && git switch -c b",
            "cd - && git switch -c c",
            "cd /x; cd -; git switch -c c2",
            'eval "$SETUP" && git switch -c d',
            "source env.sh && git switch -c e",
            ". ./env.sh && git switch -c f",
            "builtin pushd /x >/dev/null; git switch -c g",
        ):
            with self.subTest(command=command):
                self.assertEqual(git_steps(command, "/r"), [])
        # source and eval may also set any variable.
        self.assertEqual(git_steps("W=/a/wt; source env.sh; cd /r && git worktree add -b x $W"), [])
        # A later cd to an absolute directory is known again.
        self.assertEqual(git_steps("pushd /x; cd /r && git switch -c h", "/q"),
                         [GitStep("branch", "/r", branch="h")])


class TestHostileCommands(unittest.TestCase):
    def test_doubling_variables_give_up(self):
        # In a child with a time limit, and a memory limit where the system
        # has one, so a missing cap fails the test instead of hanging it.
        code = (
            "import sys\n"
            "try:\n"
            "    import resource\n"
            "    resource.setrlimit(resource.RLIMIT_AS, (1 << 30, 1 << 30))\n"
            "except (ImportError, ValueError, OSError):\n"
            "    pass\n"
            "from agent_trace.session_worktrees import git_steps\n"
            "command = 'X=a; ' + 'X=$X$X; ' * 40 + 'git worktree add -b b /t/$X'\n"
            "print(git_steps(command, '/r'))\n"
        )
        source = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src")
        done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                              timeout=10, env=dict(os.environ, PYTHONPATH=source))
        self.assertEqual((done.returncode, done.stdout.strip()), (0, "[]"), done.stderr[-2000:])
        # A value of up to 4,096 characters still expands.
        command = "X=" + "a" * 4000 + "; git worktree add -b b /t/$X"
        self.assertEqual(git_steps(command, "/r")[0].root, "/t/" + "a" * 4000)
        # Many references to a long value give up too.
        command = "X=" + "a" * 4000 + "; git worktree add -b b /t/" + "$X" * 5000
        self.assertEqual(git_steps(command, "/r"), [])

    def test_a_long_unc_directory_is_read_at_once(self):
        # A session directory, or a call's workdir, is not bound by the
        # 4,096-character limit on a value.
        long = "//" + "h" * 64_000 + "/x"
        place = _place(cwd=long)
        started = time.monotonic()
        trees = RepoTrees("/review/checkout", {REMOTE})
        for step in (GitStep("clone", long, f"{long}/b", None, "https://github.com/owner/repo"),
                     GitStep("worktree", "/review/checkout", f"{long}/w/c", "x")):
            trees.record(100.0, step, place)
        trees.resolve()
        self.assertEqual(len(trees.added), 2)
        self.assertLess(time.monotonic() - started, 1.0)

    def test_a_very_long_command_is_not_read(self):
        started = time.monotonic()
        self.assertEqual(git_steps("git switch -c x " + "y" * 2_000_000, "/r"), [])
        # A long word in a shorter command does not hide the command.
        self.assertEqual(git_steps("git switch -c x '" + "y " * 100_000 + "'", "/r"),
                         [GitStep("branch", "/r", branch="x")])
        self.assertLess(time.monotonic() - started, 2.0)
        # A long heredoc body does not count against the limit.
        body = "print('x')\n" * 20_000
        command = f"git switch -c ok && python3 - <<'EOF'\n{body}EOF\n"
        self.assertEqual(git_steps(command, "/r"), [GitStep("branch", "/r", branch="ok")])

    def test_one_command_is_lexed_once_for_its_writes_and_git_steps(self):
        calls: list[str] = []
        real = shell_split._lex_text

        def counting(command: str):
            calls.append(command)
            return real(command)

        # A command no other test lexed, so the one cached result is not this one.
        name = f"notes-{uuid.uuid4().hex}.txt"
        command = f"git switch -c x > {name}"
        with patch.object(shell_split, "_lex_text", counting):
            self.assertEqual(shell_split.write_targets(command), [name])
            self.assertEqual(git_steps(command, "/r"), [GitStep("branch", "/r", branch="x")])
        self.assertEqual(len(calls), 1)


class TestPaths(unittest.TestCase):
    def test_macos_private_alias_and_windows_case(self):
        self.assertEqual(path_key("/private/var/folders/x/wt"), path_key("/var/folders/x/wt"))
        self.assertEqual(relative_inside("/private/var/folders/x/wt/src/a.py", "/var/folders/x/wt"),
                         "src/a.py")
        self.assertEqual(relative_inside("c:\\Users\\ME\\wt\\src\\Auth.py", "C:/Users/me/wt"),
                         "src/Auth.py")
        self.assertEqual(relative_inside("//server/share/wt/a.py", "//SERVER/share/wt"), "a.py")
        self.assertEqual(relative_inside("/work/repo", "/work/repo"), "")
        for path, root in (("/work/repo2/a.py", "/work/repo"), ("relative/a.py", "/work"),
                           ("C:/other/a.py", "C:/Users"), ("/a\0b", "/a")):
            with self.subTest(path=path):
                self.assertIsNone(relative_inside(path, root))

    def test_symlinked_directories_resolve(self):
        with tempfile.TemporaryDirectory() as tmp:
            real = Path(tmp) / "real"
            (real / "src").mkdir(parents=True)
            link = Path(tmp) / "link"
            try:
                link.symlink_to(real, target_is_directory=True)
            except OSError:
                self.skipTest("symlinks are not available")
            # A file that no longer exists under a symlinked directory still resolves.
            self.assertEqual(relative_inside(str(link / "src" / "gone.py"), str(real)), "src/gone.py")


# The forms that name another host or a device: realpath must never see them.
_REMOTE_FORMS = (
    "\\\\host\\share\\repo",
    "//host/share/repo",
    "\\\\?\\UNC\\host\\share\\repo",
    "\\??\\UNC\\host\\share\\repo",
    "\\\\?\\C:\\repo",
    "\\\\.\\C:\\repo",
    "\\??\\C:\\repo",
    "/net/host/repo",
    "/Network/Servers/host/repo",
)


@contextlib.contextmanager
def _never_remote(windows: bool):
    """Patch os.path.realpath and os.readlink to fail on a remote or device
    form, and on Windows on anything but a drive path."""
    def guard(real, name):
        def checked(path, *args, **kwargs):
            text = os.fspath(path).replace("\\", "/")
            if text.startswith(("//", "/??/")) or re.match(r"^/(?:net|Network)(?:/|$)", text, re.I):
                raise AssertionError(f"{name} was called with {path!r}")
            if windows and not re.match(r"^[A-Za-z]:/", text):
                raise AssertionError(f"{name} was called on Windows with {path!r}")
            return real(path, *args, **kwargs)
        return checked

    with patch("os.path.realpath", guard(os.path.realpath, "realpath")), \
            patch("os.readlink", guard(os.readlink, "readlink")):
        yield


class TestNeverResolved(unittest.TestCase):
    def test_remote_and_device_paths_never_reach_realpath(self):
        for windows in (False, True):
            root = "C:/work/repo" if windows else "/work/repo"
            with self.subTest(windows=windows), _never_remote(windows), \
                    patch.object(session_worktrees, "_ON_WINDOWS", windows):
                for form in _REMOTE_FORMS:
                    path_key(form)
                    relative_inside(form + "/src/a.py", form)
                    relative_inside(form, root)
                    place = SessionPlace("s", form, "main", True, 1.0)
                    trees = RepoTrees(root, {REMOTE}, [(form, "x"), (form + "/wt2", "y")])
                    trees.record(2.0, GitStep("worktree", form, form + "/wt", "b"), place)
                    trees.record(3.0, GitStep("branch", form, branch="c"), place)
                    trees.record(4.0, GitStep("clone", form, form + "/c", None,
                                              "https://github.com/owner/repo"), place)
                    trees.resolve()
                    trees.locate(form + "/src/a.py", 5.0, place)
                    trees.locate("src/a.py", 5.0, place)
                    trees.branch_at(trees.own_tree(place), 5.0, place)
                    git_steps(f"cd {form} && git worktree add -b x {form}/wt3", form)

    def test_a_link_to_a_remote_place_is_not_followed(self):
        with tempfile.TemporaryDirectory() as tmp:
            for number, target in enumerate(("/net/host/share", "/NET/host", "//host/share",
                                             "/Network/Servers/host")):
                link = Path(tmp) / f"link{number}"
                try:
                    link.symlink_to(target)
                except OSError:
                    self.skipTest("symlinks are not available")
                with self.subTest(target=target), _never_remote(windows=False):
                    # Kept as written below the link, which is not followed.
                    self.assertEqual(real_path(f"{link}/src/a.py"),
                                     f"{real_path(tmp)}/link{number}/src/a.py")
            # A link to a local directory is followed.
            (Path(tmp) / "real").mkdir()
            (Path(tmp) / "local").symlink_to(Path(tmp) / "real")
            self.assertEqual(real_path(f"{tmp}/local/a.py"), f"{real_path(tmp)}/real/a.py")
            self.assertEqual(real_path(f"{tmp}/local/../local/x"), f"{real_path(tmp)}/real/x")

    def test_real_path_matches_realpath_for_local_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "a" / "b").mkdir(parents=True)
            (Path(tmp) / "up").symlink_to("a/b")
            (Path(tmp) / "loop").symlink_to("loop")
            for path in (tmp, f"{tmp}/a/b", f"{tmp}/up/c.py", f"{tmp}/up/../b", f"{tmp}/missing/x/y",
                         f"{tmp}/a/./b/../b/z", "/", "/tmp", "/var/folders"):
                with self.subTest(path=path):
                    self.assertEqual(real_path(path), os.path.realpath(path))
            # (a) A missing component, then .. back into a directory that
            # exists: the walk goes on, through c3 -> c2 -> c1 -> d.
            (Path(tmp) / "d").mkdir()
            (Path(tmp) / "c1").symlink_to("d")
            (Path(tmp) / "c2").symlink_to("c1")
            (Path(tmp) / "c3").symlink_to(f"{tmp}/c2")
            # (b) An absolute target with link/.. in it: .. is the parent of
            # the link's target, not of the link.
            (Path(tmp) / "abs").symlink_to(f"{tmp}/up/..")
            for path in (f"{tmp}/nope/../c3/f", f"{tmp}/nope/x/../../c3/f", f"{tmp}/abs/f",
                         f"{tmp}/abs/../d", f"{tmp}/c3/../up/../../a"):
                with self.subTest(path=path):
                    self.assertEqual(real_path(path), os.path.realpath(path))
            # A link in a loop is kept as written, and the rest is resolved,
            # as realpath does on Python 3.14 (3.10 stops at the loop).
            self.assertTrue(real_path(f"{tmp}/loop/x").endswith("/loop/x"))
            self.assertEqual(real_path(f"{tmp}/loop/../up"), os.path.realpath(f"{tmp}/a/b"))
        self.assertEqual(real_path("relative/a.py"), "")
        self.assertEqual(real_path("/a" * 3000), ("/a" * 3000))

    def test_real_path_matches_realpath_on_a_random_symlink_graph(self):
        # Two seeded graphs of directories and symlinks, 300 paths each. A
        # target names only earlier links, so no path holds a loop, after
        # which realpath differs between Python versions.
        for seed in (944, 945):
            rng = random.Random(seed)
            with tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                dirs = ["d0", "d0/d1", "d0/d1/d2", "e0", "e0/e1"]
                for name in dirs:
                    (base / name).mkdir(parents=True)
                (base / "d0" / "file").write_text("x")
                names = ["d0", "d1", "d2", "e0", "e1", "file"]
                links: list[str] = []
                for number in range(24):
                    link = f"{rng.choice(['', *dirs])}/l{number}".lstrip("/")
                    earlier = [name.rsplit("/", 1)[-1] for name in links]
                    words = names + earlier * 3 + ["..", ".."] * 2 + ["nope"]
                    target = "/".join(rng.choice(words) for _ in range(rng.randint(1, 4)))
                    if rng.random() < 0.5:
                        start = rng.choice([*dirs, *links, ""])
                        target = f"{tmp}/{start}/{target}".replace("//", "/")
                    (base / link).symlink_to(target)
                    links.append(link)
                words = names + [name.rsplit("/", 1)[-1] for name in links] * 2 + \
                    ["nope"] * 8 + [".."] * 12
                for _ in range(300):
                    path = "/".join([tmp, *(rng.choice(words) for _ in range(rng.randint(3, 8)))])
                    with self.subTest(seed=seed, path=path):
                        self.assertEqual(real_path(path), os.path.realpath(path))

    def test_windows_reads_dot_dot_as_text(self):
        links = {"C:/w/lnk": "..\\x\\..\\y", "C:/w/abs": "C:\\w\\sub\\..\\z"}
        present = {"C:/w", "C:/y", "C:/w/z", "C:/w/sub", "C:/w/q"}

        def fake_readlink(path):
            path = os.fspath(path)
            if path in links:
                return links[path]
            raise OSError(errno.EINVAL if path in present else errno.ENOENT, "fake", path)

        with patch.object(session_worktrees, "_ON_WINDOWS", True), \
                patch("os.readlink", fake_readlink):
            # A relative target joins the link's directory, with .. as text.
            self.assertEqual(real_path("C:\\w\\lnk\\f"), "C:/y/f")
            self.assertEqual(real_path("C:/w/abs/f"), "C:/w/z/f")
            # .. in the path is text too: lnk is never looked up.
            self.assertEqual(real_path("C:/w/lnk/../q"), "C:/w/q")
            self.assertEqual(real_path("C:/w/sub/../lnk/f"), "C:/y/f")

    def test_device_prefixes_name_the_same_place(self):
        self.assertEqual(path_key("\\\\?\\C:\\Repo\\src"), path_key("c:/repo/src"))
        self.assertEqual(path_key("\\??\\C:\\Repo"), path_key("C:/repo"))
        self.assertEqual(path_key("\\\\.\\C:\\Repo"), path_key("C:/repo"))
        unc = path_key("//host/share/repo")
        for form in ("\\\\host\\share\\repo", "\\\\?\\UNC\\host\\share\\repo",
                     "\\??\\UNC\\host\\share\\repo", "//HOST/Share/repo"):
            with self.subTest(form=form):
                self.assertEqual(path_key(form), unc)
        self.assertEqual(relative_inside("\\\\?\\UNC\\host\\share\\repo\\a.py", "//host/share/repo"),
                         "a.py")
        # A device that is not a drive or a share is not a path.
        self.assertEqual(path_key("\\\\.\\pipe\\x"), "")
        self.assertEqual(path_key("\\\\?\\Volume{1}\\x"), "")


class TestRepoTrees(unittest.TestCase):
    def trees(self, steps, listed=(), root="/review/checkout", tracked=()) -> RepoTrees:
        trees = RepoTrees(root, {REMOTE}, listed, tracked)
        for when, step, place in steps:
            trees.record(when, step, place)
        trees.resolve()
        return trees

    def test_a_worktree_counts_from_when_it_was_added(self):
        place = _place()
        add = GitStep("worktree", "/work/repo", "/private/var/T/wt-a", "fix/a")
        trees = self.trees([(100.0, add, place)])
        write = "/var/T/wt-a/src/auth.py"
        self.assertIsNone(trees.locate(write, 99.0, place))
        located = trees.locate(write, 100.0, place)
        self.assertEqual(located, Located("src/auth.py", path_key("/var/T/wt-a")))
        self.assertEqual(trees.branch_at(located.tree, 150.0, place), ("fix/a", True))
        # The same path added again on another branch.
        again = GitStep("worktree", "/work/repo", "/var/T/wt-a", "release/2")
        trees = self.trees([(100.0, add, place), (200.0, again, place)])
        self.assertEqual(trees.branch_at(located.tree, 150.0, place), ("fix/a", True))
        self.assertEqual(trees.branch_at(located.tree, 250.0, place), ("release/2", True))

    def test_only_this_repository_trees_count(self):
        # Added from a directory outside every tree of this repository.
        other = _place(cwd="/elsewhere/other", in_repository=False)
        add = GitStep("worktree", "/elsewhere/other", "/t/wt", "fix/a")
        trees = self.trees([(1.0, add, other)])
        self.assertIsNone(trees.locate("/t/wt/src/auth.py", 5.0, other))
        self.assertEqual(trees.accepted, set())
        # A clone of another remote is another repository; one of this one counts.
        foreign = GitStep("clone", "/t", "/t/foreign", None, "https://github.com/other/repo.git")
        mine = GitStep("clone", "/t", "/t/mine", "feat/m", "git@github.com:Owner/repo.git")
        trees = self.trees([(1.0, foreign, other), (2.0, mine, other)])
        self.assertIsNone(trees.locate("/t/foreign/src/auth.py", 5.0, other))
        self.assertEqual(trees.locate("/t/mine/src/auth.py", 5.0, other).path, "src/auth.py")
        self.assertEqual(trees.accepted, {1})

    def test_a_root_above_a_known_tree_is_refused(self):
        place = _place()
        for root in ("/", "/review", "/work", "C:/"):
            with self.subTest(root=root):
                trees = self.trees([(1.0, GitStep("worktree", "/work/repo", root, "x"), place)])
                self.assertEqual(trees.added, [])
        # A clone into the directory git ran in is fine.
        clone = GitStep("clone", "/t/new", "/t/new", None, "https://github.com/owner/repo")
        self.assertEqual(len(self.trees([(1.0, clone, place)]).added), 1)

    def test_branch_steps_and_the_start_branch(self):
        place = _place(cwd="/work/repo", start="main")
        own = RepoTrees().own_tree(place)
        switch = GitStep("branch", "", branch="feat/b")
        trees = self.trees([(100.0, switch, place)])
        self.assertEqual(trees.branch_at(own, 50.0, place), ("main", False))
        self.assertEqual(trees.branch_at(own, 100.0, place), ("feat/b", True))
        # A relative write stays a suffix match in the session's own tree.
        self.assertEqual(trees.locate("src/a.py", 120.0, place), Located("src/a.py", own, True))
        # A session not known to be in this repository changes nothing.
        stranger = _place(in_repository=False, session_id="s2")
        trees = self.trees([(100.0, switch, stranger)])
        self.assertEqual(trees.branches, [])

    def test_another_session_step_before_this_one_started(self):
        older = SessionPlace("old", "/work/repo", "feature/old", True, 10.0)
        author = SessionPlace("author", "/work/repo", "fix/pr", True, 500.0)
        switch = GitStep("branch", "", branch="main")
        trees = self.trees([(20.0, switch, older)])
        own = trees.own_tree(author)
        self.assertEqual(trees.branch_at(own, 600.0, author), ("fix/pr", False))
        # The older session still sees its own step.
        self.assertEqual(trees.branch_at(own, 30.0, older), ("main", True))
        # A step after the author started counts: the checkout is shared.
        trees = self.trees([(20.0, switch, older),
                            (550.0, GitStep("branch", "", branch="release"), older)])
        self.assertEqual(trees.branch_at(own, 600.0, author), ("release", True))
        # The author's own step counts even a little before its start time.
        trees = self.trees([(499.0, GitStep("branch", "", branch="mine"), author)])
        self.assertEqual(trees.branch_at(own, 600.0, author), ("mine", True))
        # In another tree, the older history stands.
        add = GitStep("worktree", "/work/repo", "/t/wt", "fix/wt")
        trees = self.trees([(20.0, add, older)])
        self.assertEqual(trees.branch_at(path_key("/t/wt"), 600.0, author), ("fix/wt", True))

    def test_steps_outside_a_tree_root_do_not_move_it(self):
        place = _place(cwd="/work/repo", start="main")
        for step in (
            GitStep("branch", "/work/repo/vendor/lib", branch="x"),  # a submodule
            GitStep("branch", "/work", branch="y"),  # cd ..
            GitStep("branch", "/", branch="z"),  # git -C /
        ):
            with self.subTest(step=step):
                trees = self.trees([(100.0, step, place)])
                self.assertEqual(trees.branch_at(trees.own_tree(place), 150.0, place),
                                 ("main", False))
        # In the session's own directory the step counts.
        trees = self.trees([(100.0, GitStep("branch", "/work/repo", branch="feat"), place)])
        self.assertEqual(trees.branch_at(trees.own_tree(place), 150.0, place), ("feat", True))
        # Nor does a submodule move a worktree git lists.
        place = _place(cwd="/review/checkout", start="main")
        step = GitStep("branch", "/review/checkout/vendor/lib", branch="x")
        trees = self.trees([(100.0, step, place)], listed=[("/review/checkout", "main")])
        self.assertEqual(trees.branch_at(path_key("/review/checkout"), 150.0, place),
                         ("main", False))
        self.assertEqual(trees.accepted, set())

    def test_tracked_directories_are_read_when_a_step_needs_them(self):
        calls: list[int] = []

        def tracked():
            calls.append(1)
            return {"src"}

        place = _place(cwd="/review/checkout", start="main")
        # At a tree's root, in the session's own directory, and outside the tree.
        trees = self.trees([(100.0, GitStep("branch", "/review/checkout", branch="a"), place),
                            (101.0, GitStep("branch", "", branch="b"), place),
                            (102.0, GitStep("branch", "/review", branch="c"), place),
                            (103.0, GitStep("branch", "/elsewhere", branch="d"), place)],
                           tracked=tracked)
        self.assertEqual(trees.branch_at(trees.own_tree(place), 150.0, place), ("b", True))
        self.assertEqual(calls, [])
        # Two steps inside the tree: read once, and both count.
        trees = self.trees([(100.0, GitStep("branch", "/review/checkout/src", branch="e"), place),
                            (101.0, GitStep("branch", "/review/checkout/src", branch="f"), place)],
                           tracked=tracked)
        self.assertEqual(trees.branch_at(trees.own_tree(place), 150.0, place), ("f", True))
        self.assertEqual(calls, [1])

    def test_a_step_in_a_tracked_directory_counts(self):
        tracked = tracked_directories(["src/a.py", "src/pkg/b.py", "vendor/lib", "README.md"])
        # vendor/lib is a submodule: one tracked path, so not a directory here.
        self.assertEqual(tracked, {"src", "src/pkg", "vendor"})

        def branch(directory, place=_place(cwd="/review/checkout", start="main"),
                   root="/review/checkout", known=tracked):
            trees = self.trees([(100.0, GitStep("branch", directory, branch="feat"), place)],
                               root=root, tracked=known)
            return trees.branch_at(trees.own_tree(place), 150.0, place)

        # cd src && git checkout -b feat, from the root or from inside the tree.
        self.assertEqual(branch("/review/checkout/src"), ("feat", True))
        self.assertEqual(branch("/review/checkout/src/pkg"), ("feat", True))
        self.assertEqual(branch("/review/checkout/vendor"), ("feat", True))
        self.assertEqual(branch("/review/checkout/src/pkg",
                                _place(cwd="/review/checkout/src", start="main")), ("feat", True))
        for directory in (
            "/review/checkout/vendor/lib",  # a submodule
            "/review/checkout/nested",  # a clone nobody tracks
            "/review/checkout/src/nested",
            "/review",  # cd ..
            "/",  # git -C /
            "/review/checkout/.git",
        ):
            with self.subTest(directory=directory):
                self.assertEqual(branch(directory), ("main", False))
        # Not without the tracked files, nor for a session not known to be here.
        self.assertEqual(branch("/review/checkout/src", known=()), ("main", False))
        self.assertEqual(branch("/review/checkout/src", _place(
            cwd="/review/checkout", start="main", in_repository=False)), ("main", False))
        # Nor in a tree the session did not start in.
        trees = self.trees([(100.0, GitStep("branch", "/t/wt/src", branch="feat"),
                             _place(cwd="/review/checkout"))],
                           listed=[("/review/checkout", None), ("/t/wt", "x")], tracked=tracked)
        self.assertEqual(trees.accepted, set())
        # Windows paths compare without case.
        self.assertEqual(branch("c:/repo/SRC/pkg", _place(cwd="C:/Repo", start="main"),
                                root="C:/Repo"), ("feat", True))

    def test_a_tracked_directory_linked_outward_does_not_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            tree = Path(tmp) / "wt"
            (tree / "lib").mkdir(parents=True)
            (Path(tmp) / "outside").mkdir()
            (tree / "src").symlink_to(Path(tmp) / "outside", target_is_directory=True)
            # lib links to a tracked directory of the same tree.
            (tree / "alias").symlink_to(tree / "lib", target_is_directory=True)
            place = _place(cwd=str(tree), start="main")
            for directory, expected in ((f"{tree}/src", ("main", False)),
                                        (f"{tree}/alias", ("feat", True))):
                with self.subTest(directory=directory):
                    trees = self.trees(
                        [(100.0, GitStep("branch", directory, branch="feat"), place)],
                        root=str(tree), tracked={"src", "lib"},
                    )
                    self.assertEqual(trees.branch_at(trees.own_tree(place), 150.0, place),
                                     expected)

    def test_listed_worktrees(self):
        place = _place(cwd="/review/checkout", start="")
        listed = [("/review/checkout", "feat/pr"), ("/t/wt-other", "fix/other"), ("/t/det", "")]
        trees = self.trees([], listed=listed)
        located = trees.locate("/t/wt-other/README.md", None, place)
        self.assertEqual(located.path, "README.md")
        self.assertEqual(trees.branch_at(located.tree, None, place), ("fix/other", True))
        self.assertEqual(trees.branch_at(path_key("/t/det"), None, place), ("", True))
        # The review checkout's own branch now says nothing about an old write.
        checkout = trees.locate("/review/checkout/src/a.py", None, place)
        self.assertEqual(checkout.path, "src/a.py")
        self.assertEqual(trees.branch_at(checkout.tree, None, place), (None, False))
        # The deepest tree wins: a worktree inside the checkout.
        nested = self.trees([], listed=[("/review/checkout", None),
                                        ("/review/checkout/.worktrees/x", "x")])
        self.assertEqual(nested.locate("/review/checkout/.worktrees/x/a.py", None, place).path,
                         "a.py")

    def test_windows_worktrees(self):
        place = _place(cwd="C:/Users/me/repo", start="main")
        add = GitStep("worktree", "C:/Users/me/repo", "C:/Users/me/wt", "fix/w")
        trees = self.trees([(1.0, add, place)], root="C:/Users/me/repo")
        located = trees.locate("c:\\users\\ME\\WT\\src\\Auth.py".replace("\\", "/"), 2.0, place)
        self.assertEqual(located.path, "src/Auth.py")
        self.assertEqual(trees.branch_at(located.tree, 2.0, place), ("fix/w", True))
        self.assertEqual(trees.locate("README.md", 2.0, place).path, "README.md")


@unittest.skipUnless(shutil.which("git"), "git is required")
class TestListedWorktrees(unittest.TestCase):
    def test_reads_git_worktree_list(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            env = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
                   "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
                   "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}

            def git(*args: str) -> None:
                subprocess.run(["git", "-c", "commit.gpgsign=false", *args], cwd=repo, env=env,
                               check=True, capture_output=True)

            git("init", "-q", "-b", "main")
            git("commit", "-q", "--allow-empty", "-m", "base")
            git("worktree", "add", "-q", "-b", "fix/one", str(Path(tmp) / "wt one"))
            git("worktree", "add", "-q", "--detach", str(Path(tmp) / "wt-two"))
            with patch.dict(os.environ, {"GIT_CONFIG_NOSYSTEM": "1",
                                         "GIT_CONFIG_GLOBAL": os.devnull}):
                found = listed_worktrees(str(repo))
            self.assertEqual([(path_key(path), branch) for path, branch in found], [
                (path_key(str(repo)), "main"),
                (path_key(str(Path(tmp) / "wt one")), "fix/one"),
                (path_key(str(Path(tmp) / "wt-two")), ""),
            ])
            # Without -z (git before 2.36) nothing is read: in the line form a
            # newline in a path could forge a record.
            original = external_evidence._git
            asked: list[list[str]] = []

            def old_git(args, cwd):
                asked.append(list(args))
                if "-z" in args:
                    return None
                return original(args, cwd) if args[:2] != ["worktree", "list"] else (
                    "worktree /tmp/x\nworktree /forged/root\nbranch refs/heads/fix/auth\n\n"
                )

            with patch.object(external_evidence, "_git", old_git):
                self.assertEqual(listed_worktrees(str(repo)), [])
            self.assertEqual(asked, [["worktree", "list", "--porcelain", "-z"]])
            self.assertEqual(listed_worktrees(tmp), [])


if __name__ == "__main__":
    unittest.main()
