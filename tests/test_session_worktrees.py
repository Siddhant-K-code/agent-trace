"""Tests for the working trees and branches that recorded git commands name."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from agent_trace import external_evidence
from agent_trace.session_worktrees import (
    GitStep,
    Located,
    RepoTrees,
    SessionPlace,
    git_steps,
    listed_worktrees,
    path_key,
    relative_inside,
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
        # A plain checkout may restore a file of that name.
        self.assertEqual(git_steps("git checkout README.md"), [])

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


class TestRepoTrees(unittest.TestCase):
    def trees(self, steps, listed=(), root="/review/checkout") -> RepoTrees:
        trees = RepoTrees(root, {REMOTE}, listed)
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
            # Without -z (git before 2.36), the line form is read.
            original = external_evidence._git

            def old_git(args, cwd):
                return None if "-z" in args else original(args, cwd)

            with patch.object(external_evidence, "_git", old_git):
                self.assertEqual(len(listed_worktrees(str(repo))), 3)
            self.assertEqual(listed_worktrees(tmp), [])


if __name__ == "__main__":
    unittest.main()
