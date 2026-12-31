"""Tests for shell command splitting used by validation classifiers."""

import os
import random
import shlex
import sys
import time
import tracemalloc
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from agent_trace import shell_split
from agent_trace.review import is_test_argv, is_test_command
from agent_trace.shell_split import (
    changed_paths,
    command_segments,
    is_break,
    is_literal_word,
    is_operator,
    simple_commands,
    split_tokens,
    strip_comments,
    read_targets,
    strip_heredocs,
    write_targets,
)


def _peak(function) -> int:
    """Return the most memory *function* held at once, in bytes, as tracemalloc counts it."""
    tracing = tracemalloc.is_tracing()
    if not tracing:
        tracemalloc.start()
    try:
        tracemalloc.reset_peak()
        before = tracemalloc.get_traced_memory()[0]
        function()
        return tracemalloc.get_traced_memory()[1] - before
    finally:
        if not tracing:
            tracemalloc.stop()


class TestShellSplit(unittest.TestCase):
    def test_quoted_operator_is_an_argument(self):
        for command in ("echo '|' pytest", 'echo "&&" go test', r"echo \; pytest",
                        r"echo $'\x3b' pytest", "echo '&''&' npm test", "echo '\n' pytest"):
            with self.subTest(command=command):
                self.assertTrue(shell_split.has_quoted_operator(command))
        for command in ("pytest", "echo 'a;b'; go test", "echo ok && pytest -k 'a or b'",
                        "cat <<'EOF'\n';'\nEOF\npytest", "pytest # '|'"):
            with self.subTest(command=command):
                self.assertFalse(shell_split.has_quoted_operator(command))

    def test_strip_heredocs_all_forms(self):
        cases = (
            ("<<EOF", "EOF"),
            ("<<'EOF'", "EOF"),
            ('<<"EOF"', "EOF"),
            ("<< EOF", "EOF"),
            ("<<-EOF", "\tEOF"),
        )
        for opener, terminator in cases:
            with self.subTest(opener=opener):
                text = f"cat > f {opener}\n\tpytest\n{terminator}\nls"
                self.assertEqual(strip_heredocs(text), f"cat > f {opener}\nls")

    def test_numeric_delimiters_and_shell_terminator_indentation(self):
        numeric = "cat <<123\npytest > body.txt\n123\n"
        self.assertEqual(command_segments(numeric), [["cat", "<<", "123"]])
        self.assertFalse(is_test_command(numeric))

        indented = "cat <<EOF\n EOF\npytest\nEOF\n"
        self.assertEqual(command_segments(indented), [["cat", "<<", "EOF"]])
        self.assertFalse(is_test_command(indented))

        tabs_only = "cat <<-EOF\n EOF\npytest\n\tEOF\n"
        self.assertEqual(command_segments(tabs_only), [["cat", "<<", "-EOF"]])
        self.assertFalse(is_test_command(tabs_only))

    def test_heredoc_detection_respects_quotes_and_comments(self):
        quoted = "echo '<<123'\npytest"
        self.assertEqual(
            command_segments(quoted), [["echo", "<<123"], ["pytest"]]
        )
        self.assertTrue(is_test_command(quoted))

        commented = "# <<123\npytest"
        self.assertEqual(command_segments(commented), [["pytest"]])
        self.assertTrue(is_test_command(commented))

        multiline_quoted = "echo '\n<<123\n'\npytest"
        self.assertEqual(strip_heredocs(multiline_quoted), multiline_quoted)
        self.assertTrue(is_test_command(multiline_quoted))

    def test_arithmetic_shifts_are_not_heredocs(self):
        for command in ("(( value << 2 ))\npytest", "echo $((1 << 2))\npytest"):
            with self.subTest(command=command):
                self.assertTrue(is_test_command(command))

    def test_heredoc_delimiter_is_the_complete_shell_word(self):
        for opener in ("<<123.txt", "<<'123'.txt", r"<<123\.txt"):
            with self.subTest(opener=opener):
                command = f"cat {opener}\npytest\n123.txt\nnpm test"
                self.assertEqual(command_segments(command)[-1], ["npm", "test"])

    def test_heredoc_delimiter_can_continue_on_the_next_line(self):
        for opener in ("<<E\\\nOF", "<<\\\nEOF", '<<"E\\\nOF"', "<<'E'\\\nOF"):
            with self.subTest(opener=opener):
                command = f"cat {opener}\npytest > body.txt\nEOF\nnpm test"
                self.assertEqual(
                    command_segments(command),
                    [["cat", "<<", "EOF"], ["npm", "test"]],
                )

    def test_continued_heredoc_delimiter_body_is_not_a_write_target(self):
        command = "cat > real.txt <<E\\\nOF\npytest > body.txt\nEOF\n"
        self.assertEqual(write_targets(command), ["real.txt"])

    def test_continued_heredoc_delimiter_body_is_not_a_test_command(self):
        command = "cat <<E\\\nOF\npytest\nEOF\necho done"
        self.assertFalse(is_test_command(command))

    def test_quoted_heredoc_body_does_not_fold_backslash_newline(self):
        command = "cat <<'EOF'\nbody \\\nEOF\npytest"
        self.assertEqual(command_segments(command)[-1], ["pytest"])

    def test_unquoted_heredoc_body_folds_backslash_newline(self):
        command = "cat <<EOF\nbody \\\nEOF\nnot-a-command\nEOF\npytest"
        self.assertEqual(command_segments(command)[-1], ["pytest"])

    def test_strip_heredocs_keeps_here_strings(self):
        self.assertEqual(strip_heredocs("grep x <<< 'EOF'\npytest"), "grep x <<< 'EOF'\npytest")

    def test_two_heredocs_on_one_line(self):
        text = "paste <<A <<B\na body\nA\nb body\nB\nnpm test"
        self.assertEqual(command_segments(text)[-1], ["npm", "test"])

    def test_unterminated_heredoc_drops_the_rest(self):
        self.assertEqual(command_segments("cat <<EOF\npytest\n"), [["cat", "<<", "EOF"]])

    def test_strip_comments_respects_quotes(self):
        self.assertEqual(strip_comments("echo '#x' # y\nls"), "echo '#x' \nls")
        self.assertEqual(strip_comments("echo a#b"), "echo a#b")
        self.assertEqual(strip_comments("echo a\\ #b"), "echo a\\ #b")
        self.assertEqual(strip_comments("echo $'\\' #' # c"), "echo $'\\' #' ")

    def test_comment_ending_in_backslash_does_not_join_the_next_line(self):
        command = "ls # note \\\ncat > notes.md <<EOF\npytest > results.txt\nEOF\n"
        self.assertEqual(
            split_tokens(command),
            (["ls", "\n", "cat", ">", "notes.md", "<<", "EOF", "\n"], True),
        )
        self.assertEqual(write_targets(command), ["notes.md"])
        self.assertEqual(command_segments("ls # note \\\npytest"), [["ls"], ["pytest"]])
        self.assertTrue(is_test_command("ls # note \\\npytest"))

    def test_escaped_backslash_before_newline_does_not_join(self):
        self.assertEqual(
            command_segments("echo done \\\\\npytest"), [["echo", "done", "\\"], ["pytest"]]
        )

    def test_ansi_c_quoting(self):
        self.assertEqual(
            split_tokens("echo $'a\\' #' ; pytest"), (["echo", "a' #", ";", "pytest"], True)
        )
        self.assertEqual(split_tokens("echo $'\\x41\\101\\t'$''")[0], ["echo", "AA\t"])
        self.assertEqual(command_segments("echo $'a\\\nb'"), [["echo", "a\\\nb"]])
        self.assertFalse(split_tokens("echo $'open")[1])
        command = "printf $'it\\'s\\n'; cat > notes.txt <<EOF\npytest -x > report.txt\nEOF\n"
        self.assertEqual(write_targets(command), ["notes.txt"])
        self.assertFalse(is_test_command(command))

    def test_newline_is_a_separator(self):
        self.assertEqual(command_segments("cd repo\npytest -q"), [["cd", "repo"], ["pytest", "-q"]])
        self.assertEqual(command_segments("a &&\nb"), [["a"], ["b"]])

    def test_quoted_newline_is_not_a_separator(self):
        self.assertEqual(command_segments("git commit -m 'a\nb'"), [["git", "commit", "-m", "a\nb"]])

    def test_line_continuation_joins(self):
        self.assertEqual(command_segments("python -m \\\n pytest"), [["python", "-m", "pytest"]])

    def test_heredoc_detection_across_continued_lines(self):
        # Each case is "<command>\npytest\nEOF\nls"; True means the command
        # opens a heredoc, so the pytest and EOF lines are dropped.
        cases = (
            ("echo $'a\\\n' <<EOF", True),  # $'...' spans the line
            ('echo "a\\\nb" <<EOF', True),  # "..." spans the line
            ("echo 'a\\\n' <<EOF", True),  # '...' spans the line
            ("echo $\\\n'\\'y\\\n<<EOF", False),  # $ and ' joined make $'
            ("echo \\'y\\\n<<EOF", True),
            ("echo a\\\n#b <<EOF", True),  # # joined mid-word is not a comment
            ("echo a \\\n#b <<EOF", False),  # # after a space is
            ("echo a \\\n# c \\\n<<EOF", True),  # a comment does not continue
            ("echo a\\\n# c \\\n<<EOF", True),
            ("cat <\\\n<EOF", True),  # << split by a continuation
            ("cat <\\\n<-EOF", True),
            ("cat <<\\\n\\\nEOF", True),
            ("echo a\\\\\n<<EOF", True),  # even backslashes do not continue
            ("echo a\\\\\\\n<<EOF", True),  # odd ones do
            ("echo a\\\n\\\\\\\n<<EOF", True),  # lines of only backslashes
            ("echo a\\\n\\\\\n<<EOF", True),
            ("echo a\\\n\\\n\\\n<<EOF", True),
            ("echo 'a\\\n\\\\\\\n' <<EOF", True),
        )
        for command, opens in cases:
            with self.subTest(command=command):
                text = f"{command}\npytest\nEOF\nls"
                expected = f"{command}\nls" if opens else text
                self.assertEqual(strip_heredocs(text), expected)

    def test_continued_line_tokens(self):
        self.assertEqual(
            split_tokens("echo $\\\n'x' <<EOF\npytest\nEOF\nls"),
            (["echo", "$x", "<<", "EOF", "\n", "ls"], True),
        )
        self.assertEqual(
            split_tokens("echo a \\\n# c \\\n<<EOF\npytest\nEOF\nls"),
            (["echo", "a", "\n<<", "EOF", "\n", "ls"], True),
        )
        self.assertEqual(
            split_tokens("echo a\\\n\\\\\\\n<<EOF\npytest\nEOF\nls"),
            (["echo", "a\\", "<<", "EOF", "\n", "ls"], True),
        )

    def test_cost_is_linear_in_the_command(self):
        # A recorded command is untrusted, so splitting it must not take
        # quadratic time. Each case took seconds before this was fixed.
        cases = (
            ("continued lines", write_targets, "x\\\n" * 10000),
            ("continued backslash lines", write_targets, "x\\\n" + "\\\\\\\n" * 10000 + "y"),
            ("failing heredoc words", strip_heredocs, "cat <<$'\\'x'" * 5000),
            ("closing groups", write_targets, "{ " * 20000 + ")" * 20000),
            ("prefix words", write_targets, "! " * 100000 + "A=1 " * 100000 + "echo"),
        )
        for label, function, command in cases:
            with self.subTest(label):
                started = time.perf_counter()
                function(command)
                self.assertLess(time.perf_counter() - started, 2.0)

    def test_unbalanced_quote_falls_back(self):
        tokens, parsed = split_tokens("pytest -k 'oops")
        self.assertFalse(parsed)
        self.assertEqual(tokens[0], "pytest")

    def test_a_long_word_does_not_hide_the_rest_of_the_command(self):
        pad = "x" * (130 * 1024)
        command = f"echo '{pad}' > out.txt && rm -f .claude/settings.json"
        started = time.perf_counter()
        self.assertEqual(write_targets(command), ["out.txt"])
        self.assertEqual([change.path for change in changed_paths(command)],
                         ["out.txt", ".claude/settings.json"])
        tokens, parsed = split_tokens(command)
        self.assertTrue(parsed)
        self.assertEqual(tokens, ["echo", pad, ">", "out.txt", "&&", "rm", "-f", ".claude/settings.json"])
        # One word of a megabyte, plain or built from many quoted parts.
        for word in ("y" * 1_000_000, "a'b'\"c\"\\d" * 100_000):
            self.assertEqual(write_targets(f"cat {word} > o.txt && tee -a log"), ["o.txt", "log"])
        self.assertLess(time.perf_counter() - started, 2.0)

    def test_a_long_word_keeps_its_value(self):
        long = "b" * 5000
        command = f"echo a'{long}'\"c\\\"d\\e\"\\ f; ls"
        # As in the shell, the escaped space joins f to the word.
        self.assertEqual(split_tokens(command), (["echo", f"a{long}c\"d\\e f", ";", "ls"], True))
        # A quote that never closes still falls back, without running shlex.
        started = time.perf_counter()
        tokens, parsed = split_tokens("echo '" + "x" * 1_000_000)
        self.assertFalse(parsed)
        self.assertEqual(tokens[0], "echo")
        self.assertLess(time.perf_counter() - started, 2.0)

    def test_a_long_word_is_read_in_linear_memory(self):
        # A repeated group in a regex keeps state for each character or part
        # it repeats over: about 300 bytes a character inside "...". So the
        # pass steps over quotes and escapes itself. Each word is 1 MB, or a
        # quarter of that where tracing every part is slow.
        size = 1_000_000
        for label, command in (
            ("quoted", f'cat "{"x" * size}" > o'),
            ("quoted escapes", 'cat "' + "\\a" * (size // 8) + '" > o'),
            ("escapes", "cat " + "\\x" * (size // 2) + " > o"),
            ("parts", "cat " + "a'b'\"c\"\\d" * (size // 40) + " > o"),
        ):
            with self.subTest(label):
                text = shell_split._rewrite(command, fold=True)
                self.assertLess(_peak(lambda: shell_split._shorten(text, "\ue001")), 4 * len(command))
        # The whole split: rewriting the text first takes about 9 bytes a
        # character here, as on main.
        shell_split._last_lexed = None
        command = f'cat "{"x" * size}" > o'
        self.assertLess(_peak(lambda: split_tokens(command)), 16 * len(command))
        shell_split._last_lexed = None

    def test_a_long_word_with_private_use_characters(self):
        # A stand-in is marked with a private-use character the command does
        # not hold, from U+E001 to U+F8FF, so holding some does not slow it.
        word = "x" * 500_000 + "\ue001" + "x" * 500_000
        all_but_last = "".join(map(chr, range(0xE001, 0xF8FF)))
        for label, command, value in (
            ("U+E001 in the word", f'cat "{word}" > o', word),
            ("every mark but U+F8FF, in the word", f'cat "{all_but_last}{word}" > o',
             all_but_last + word),
            ("every mark but U+F8FF, elsewhere", f'echo {all_but_last}; cat "{word}" > o', word),
        ):
            with self.subTest(label):
                shell_split._last_lexed = None
                started = time.perf_counter()
                tokens, parsed = split_tokens(command)
                self.assertLess(time.perf_counter() - started, 2.0)
                self.assertEqual((tokens[-4:], parsed), (["cat", value, ">", "o"], True))
        self.assertEqual(shell_split._free_mark(all_but_last), "\uf8ff")
        self.assertEqual(shell_split._free_mark("x" * 10 + "\ue000"), "\ue001")
        # A command that holds all 6,399 is split without the pass, to the same words.
        every = all_but_last + "\uf8ff"
        self.assertIsNone(shell_split._free_mark(every))
        command = f'echo {every}; cat "{"y" * 5000}" > o'
        shell_split._last_lexed = None
        with patch.object(shell_split, "_shorten", side_effect=AssertionError("shortened")):
            self.assertEqual(split_tokens(command),
                             (["echo", every, ";", "cat", "y" * 5000, ">", "o"], True))
        shell_split._last_lexed = None

    def test_long_words_split_as_shlex_does(self):
        # With every word over 2 characters shortened first, the tokens are
        # what shlex gives for the whole text.
        rng = random.Random(944)
        pieces = ["a", "b", " ", "'", '"', "\\", ";", ">", "&", "|", "(", "\n", "\t", "$", "x y",
                  "''", '""', "\\'", '\\"', "\\\\", "\x0b", "#", "2>", "$'\\''", "<<"]
        with patch.object(shell_split, "_LONG_WORD", 2):
            for _ in range(3000):
                command = "".join(rng.choice(pieces) for _ in range(rng.randint(1, 14)))
                text = shell_split._rewrite(shell_split.strip_heredocs(command), fold=True)
                lexer = shlex.shlex(text, posix=True, punctuation_chars=shell_split.PUNCTUATION)
                lexer.whitespace = " \t\r"
                lexer.whitespace_split = True
                lexer.commenters = ""
                try:
                    expected = (list(lexer), True)
                except ValueError:
                    expected = (shell_split._plain_split(text), False)
                shell_split._last_lexed = None
                with self.subTest(command=command):
                    self.assertEqual(shell_split._lex(command), expected)

    def test_a_long_command_of_short_words_is_read(self):
        # shlex is quadratic in one word's length, not the command's.
        started = time.perf_counter()
        command = ": " + "pad " * 33_000 + "; rm .claude/settings.json"
        self.assertEqual([change.path for change in changed_paths(command)], [".claude/settings.json"])
        command = "a " * 500_000 + "> o.txt"
        self.assertTrue(split_tokens(command)[1])
        self.assertEqual(write_targets(command), ["o.txt"])
        self.assertLess(time.perf_counter() - started, 5.0)

    def test_operator_and_break(self):
        self.assertTrue(is_operator(">"))
        self.assertFalse(is_break(">"))
        self.assertTrue(is_break("&&\n"))
        self.assertFalse(is_operator("pytest"))


class TestSimpleCommands(unittest.TestCase):
    def test_words_and_the_separator_after_each_command(self):
        cases = {
            "": [],
            "pytest tests/a.py": [(["pytest", "tests/a.py"], "")],
            "cd app && pytest; ls": [(["cd", "app"], "&&"), (["pytest"], ";"), (["ls"], "")],
            "pytest || true": [(["pytest"], "||"), (["true"], "")],
            "pytest &": [(["pytest"], "&")],
            "cd app\npytest": [(["cd", "app"], "\n"), (["pytest"], "")],
            "pytest 'tests/my file.py'": [(["pytest", "tests/my file.py"], "")],
        }
        for command, expected in cases.items():
            with self.subTest(command=command):
                self.assertEqual(simple_commands(command), expected)

    def test_redirects_and_fd_words_are_dropped(self):
        cases = {
            "pytest a.py 2>&1 | tail -3": [(["pytest", "a.py"], "|"), (["tail", "-3"], "")],
            "pytest a.py > out.txt 2> err.txt": [(["pytest", "a.py"], "")],
            "pytest < in.txt a.py": [(["pytest", "a.py"], "")],
            "pytest a.py &> all.txt && ls": [(["pytest", "a.py"], "&&"), (["ls"], "")],
        }
        for command, expected in cases.items():
            with self.subTest(command=command):
                self.assertEqual(simple_commands(command), expected)

    def test_uncertain_commands_give_none(self):
        for command in (
            "(cd app && pytest)",
            "pytest $(cat targets)",
            "pytest `cat targets`",
            "if true; then pytest; fi",
            "for t in a b; do pytest $t; done",
            "{ pytest; ls; }",
            "! pytest",
            "ls && { pytest; }",
            "pytest 'tests/a.py",
        ):
            with self.subTest(command=command):
                self.assertIsNone(simple_commands(command))

    def test_compound_words_are_plain_arguments_after_the_first_word(self):
        self.assertEqual(simple_commands("echo if done"), [(["echo", "if", "done"], "")])


class TestIsLiteralWord(unittest.TestCase):
    def test_only_words_the_shell_leaves_alone(self):
        for word in ("tests/a.py", "tests.test_a", "my file.py", "a~b", "@args"):
            with self.subTest(word=word):
                self.assertTrue(is_literal_word(word))
        for word in ("", "-k", "~/a.py", "$DIR/a.py", "`x`", "test_*.py", "test_?.py", "[ab].py", "{a,b}.py"):
            with self.subTest(word=word):
                self.assertFalse(is_literal_word(word))


class TestIsTestCommand(unittest.TestCase):
    def test_single_commands(self):
        self.assertTrue(is_test_command("python -m pytest -q"))
        self.assertTrue(is_test_command("PYTHONPATH=src python3 -m unittest discover -s tests"))
        self.assertFalse(is_test_command("git status"))
        self.assertFalse(is_test_command(""))

    def test_compound_and_multi_line(self):
        self.assertTrue(is_test_command("cd repo && pytest"))
        self.assertTrue(is_test_command("cd repo\nnpm test 2>&1 | tail -4"))
        script = (
            "cd /work && cat > tests/test_a.py <<'EOF'\n"
            "import unittest\n"
            "EOF\n"
            "PYTHONPATH=src python3 -m unittest discover -s tests 2>&1 | tail -4"
        )
        self.assertTrue(is_test_command(script))

    def test_heredoc_body_is_not_a_test_run(self):
        self.assertFalse(is_test_command("cat > run.sh <<'EOF'\npytest -q\nEOF"))
        self.assertFalse(is_test_command("# pytest\nls"))

    def test_is_test_argv(self):
        self.assertTrue(is_test_argv(["CI=1", "pytest"]))
        self.assertFalse(is_test_argv(["echo", "pytest"]))
        self.assertFalse(is_test_argv([]))


if __name__ == "__main__":
    unittest.main()


class TestWriteTargets(unittest.TestCase):
    def test_heredoc_writes_after_absolute_cd(self):
        command = (
            "cd /work/demo && cat > src/pkg/a.py <<'EOF'\n"
            "x = 1 > 0\n"
            "print('>', file=out)\n"
            "EOF\n"
            "cat >> tests/test_a.py <<EOF\n"
            "EOF\n"
            "python3 -m unittest 2>&1 | tail -4"
        )
        self.assertEqual(
            write_targets(command), ["/work/demo/src/pkg/a.py", "/work/demo/tests/test_a.py"]
        )

    def test_numeric_heredoc_body_does_not_add_false_write_targets(self):
        command = (
            "cat > real.txt <<123\n"
            "not a command > false-positive.txt\n"
            "123\n"
        )
        self.assertEqual(write_targets(command), ["real.txt"])

    def test_redirect_forms(self):
        cases = {
            "echo hi > out.txt": ["out.txt"],
            "echo hi >> log.txt": ["log.txt"],
            "echo hi 1>one.txt": ["one.txt"],
            "make &> all.log": ["all.log"],
            "make &>> all.log": ["all.log"],
            "echo hi >| clobber.txt": ["clobber.txt"],
            "echo a>b": ["b"],
            "cat < in.txt > out.txt": ["out.txt"],
            "echo > './my file.txt'": ["my file.txt"],
            'echo > "/abs/dir/x.md"': ["/abs/dir/x.md"],
        }
        for command, expected in cases.items():
            with self.subTest(command=command):
                self.assertEqual(write_targets(command), expected)

    def test_tee(self):
        self.assertEqual(write_targets("echo x | tee a.txt"), ["a.txt"])
        self.assertEqual(
            write_targets("echo x | tee -a a.txt b.txt > /dev/null"), ["a.txt", "b.txt"]
        )
        self.assertEqual(write_targets("echo x | sudo tee --append /etc/hosts"), ["/etc/hosts"])
        self.assertEqual(write_targets("echo x | tee"), [])

    def test_ignored_targets(self):
        for command in (
            "pytest 2>&1",
            "echo hi >&2",
            "ls > /dev/null 2>&1",
            "ls &> /dev/null",
            "echo > /dev/stdout; echo > /dev/stderr",
            "echo > $OUT",
            'echo > "$DIR/x"',
            "echo > `mktemp`",
            "echo > *.txt",
            "echo > file{1,2}",
            "echo > ~/x",
            "(( a > b ))",
            "[[ a > b ]]",
            "python -c 'print(1 > 0)'",
            "awk '$1 > 5' data.txt",
            "sed -i s/a/b/ f.txt && cp a b && mv c d",
            "echo 'unbalanced > out.txt",
        ):
            with self.subTest(command=command):
                self.assertEqual(write_targets(command), [])

    def test_fd_duplication_does_not_hide_a_file_target(self):
        self.assertEqual(write_targets("pytest > out.txt 2>&1"), ["out.txt"])
        self.assertEqual(write_targets("pytest 2>&1 > out.txt"), ["out.txt"])

    def test_cd_prefix(self):
        self.assertEqual(write_targets("cd sub && echo > a.txt"), ["sub/a.txt"])
        self.assertEqual(
            write_targets("cd /a/b && cd ../c && echo > ../d.txt"), ["/a/d.txt"]
        )
        self.assertEqual(write_targets("cd $X && echo > a.txt; echo > /abs/b.txt"), ["/abs/b.txt"])
        self.assertEqual(write_targets("cd - && echo > a.txt"), [])
        self.assertEqual(write_targets("echo > a.txt; cd /x"), ["a.txt"])

    def test_cd_scope_follows_the_shell(self):
        cases = {
            "(cd build && true) && echo ok > status.txt": ["status.txt"],
            "x=$(cd sub; pwd); echo hi > out.txt": ["out.txt"],
            "cd sub | true; echo hi > out.txt": ["out.txt"],
            "true | cd sub; echo hi > out.txt": ["out.txt"],
            "cd sub & echo hi > out.txt": ["out.txt"],
            "{ cd sub; echo hi > out.txt; }": ["sub/out.txt"],
            "{ cd sub; } > o.txt; echo > b.txt": ["o.txt", "sub/b.txt"],
            "{ cd sub; } | cat; echo > b.txt": ["b.txt"],
            "! cd sub; echo > b.txt": ["sub/b.txt"],
            "if cd sub; then echo hi > out.txt; fi": ["sub/out.txt"],
            "if cd sub; then echo > a; else echo > b; fi; echo > c": ["sub/a", "b"],
            "case $x in a) cd sub; echo > a;; *) echo > b;; esac": ["sub/a", "b"],
            "for d in a; do cd sub; echo > a; done; echo > b": ["sub/a"],
            "while true; do echo > a; done; echo > b": ["a", "b"],
        }
        for command, expected in cases.items():
            with self.subTest(command=command):
                self.assertEqual(write_targets(command), expected)

    def test_fd_number_is_not_a_file(self):
        self.assertEqual(write_targets("echo x | tee out.txt 2>/dev/null"), ["out.txt"])
        self.assertEqual(split_tokens("cat a 2>/dev/null")[0], ["cat", "a", "2", ">", "/dev/null"])


class TestReadTargets(unittest.TestCase):
    def test_demo_inspect_command(self):
        command = (
            "cd /work/demo && ls -R src tests | head -30 && cat src/pkg/__init__.py"
            " && cat README.md && head -20 tests/*.py | head -60"
        )
        self.assertEqual(
            read_targets(command), ["/work/demo/src/pkg/__init__.py", "/work/demo/README.md"]
        )
        self.assertEqual(write_targets(command), [])

    def test_viewer_operands_and_option_values(self):
        cases = {
            "cat a.py b.py": ["a.py", "b.py"],
            "head -n 20 a.py": ["a.py"],
            "head -20 a.py": ["a.py"],
            "head -c 100 a.py": ["a.py"],
            "tail -n20 -f app.log": ["app.log"],
            "tail +5 a.txt": ["a.txt"],
            "nl -b a -w 3 a.py": ["a.py"],
            "wc -l a.py": ["a.py"],
            "less -N a.py": ["a.py"],
            "more a.py": ["a.py"],
            "cat -- -odd.txt": ["-odd.txt"],
            "cat - a.txt": ["a.txt"],
            "/bin/cat 'my file.txt'": ["my file.txt"],
            "wc -l < in.txt": ["in.txt"],
            "sort < in.txt > out.txt": ["in.txt"],
            "cd sub && cat a.py": ["sub/a.py"],
            "cat notes.txt 2>/dev/null": ["notes.txt"],
            "head -n 5 log.txt 2>&1": ["log.txt"],
            "wc -l 0<in.txt": ["in.txt"],
            "cat a.txt 2 >/dev/null": ["a.txt", "2"],
        }
        for command, expected in cases.items():
            with self.subTest(command=command):
                self.assertEqual(read_targets(command), expected)

    def test_ignored_reads(self):
        for command in (
            "head -20 tests/*.py",
            "cat $FILE",
            "cat `ls`",
            "cat ~/notes.txt",
            "cat /dev/null",
            "cat <<EOF\nhello.txt\nEOF",
            "cat <<< hello.txt",
            "grep foo a.py",
            "sed -n 1,5p a.py",
            "awk '{print}' a.py",
            "cd $X && cat a.py",
            "cat 'unbalanced",
        ):
            with self.subTest(command=command):
                self.assertEqual(read_targets(command), [])
