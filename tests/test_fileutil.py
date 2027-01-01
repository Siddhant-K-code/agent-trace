"""Tests for the cross-process file lock, atomic write, and symlink trust helpers."""

from __future__ import annotations

import errno
import json
import os
import stat
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_trace import fileutil
from agent_trace.fileutil import (
    MAX_TRUSTED_SYMLINKS,
    file_lock,
    has_untrusted_symlink,
    lock_descriptor,
    lock_path_for,
    trusted_symlink_target,
    unlock_descriptor,
    write_atomic,
)
from agent_trace.models import EventType, TraceEvent

try:
    from _concurrency import run_concurrently
except ImportError:
    from tests._concurrency import run_concurrently

_COUNTER_SCRIPT = """
import json
from pathlib import Path
from agent_trace.fileutil import file_lock, write_atomic
path = Path(sys.argv[2])
wait_for_start()
for _ in range(int(sys.argv[3])):
    with file_lock(path):
        data = json.loads(path.read_text()) if path.exists() else {"count": 0}
        data["count"] += 1
        write_atomic(path, json.dumps(data))
"""


class TestWriteAtomic(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_writes_content_and_leaves_no_temp_files(self):
        path = self.dir / "config.json"
        write_atomic(path, "one")
        write_atomic(path, "two")
        self.assertEqual(path.read_text(), "two")
        self.assertEqual([p.name for p in self.dir.iterdir()], ["config.json"])

    @unittest.skipIf(os.name == "nt", "POSIX file modes")
    def test_explicit_mode_overrides_existing_mode(self):
        path = self.dir / "auth.json"
        path.write_text("{}")
        path.chmod(0o644)
        write_atomic(path, "{}", mode=0o600)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    @unittest.skipIf(os.name == "nt", "POSIX file modes")
    def test_existing_mode_is_kept_without_explicit_mode(self):
        path = self.dir / "data.json"
        path.write_text("{}")
        path.chmod(0o640)
        write_atomic(path, "[]")
        self.assertEqual(path.stat().st_mode & 0o777, 0o640)

    @unittest.skipIf(not hasattr(os, "symlink"), "symlinks unavailable")
    def test_symlinks_refused_unless_allowed(self):
        target = self.dir / "target.json"
        target.write_text("{}")
        link = self.dir / "link.json"
        try:
            link.symlink_to(target)
        except OSError:
            self.skipTest("cannot create symlinks")
        with self.assertRaises(ValueError):
            write_atomic(link, "x")
        write_atomic(link, "x", allow_symlinks=True)
        self.assertFalse(link.is_symlink())
        self.assertEqual(link.read_text(), "x")

    def test_replace_waits_for_reader_to_close_target(self):
        path = self.dir / "config.json"
        path.write_text("old")
        reader = open(path, encoding="utf-8")
        closer = threading.Timer(0.1, reader.close)
        closer.start()
        try:
            write_atomic(path, "new")
        finally:
            closer.join()
            reader.close()
        self.assertEqual(path.read_text(), "new")
        self.assertEqual([p.name for p in self.dir.iterdir()], ["config.json"])

    @unittest.skipUnless(os.name == "nt", "Windows sharing violations")
    def test_replace_gives_up_and_cleans_up_when_target_stays_open(self):
        path = self.dir / "config.json"
        path.write_text("old")
        with open(path, encoding="utf-8"):
            with self.assertRaises(PermissionError):
                write_atomic(path, "new")
        self.assertEqual(path.read_text(), "old")
        self.assertEqual([p.name for p in self.dir.iterdir()], ["config.json"])


class TestPrivateDirectory(unittest.TestCase):
    """private_directory gives a folder that holds a key mode 0700."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(os.umask, os.umask(0o022))

    def test_creates_missing_folders(self):
        folder = self.dir / "a" / "b"
        fileutil.private_directory(folder)
        self.assertTrue(folder.is_dir())

    @unittest.skipIf(os.name != "posix", "POSIX file modes")
    def test_new_folder_is_0700(self):
        folder = self.dir / "keys"
        fileutil.private_directory(folder)
        self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700)

    @unittest.skipIf(os.name != "posix", "POSIX file modes")
    def test_folder_others_can_use_is_set_to_0700(self):
        for loose in (0o755, 0o750, 0o701, 0o777):
            with self.subTest(mode=oct(loose)):
                folder = self.dir / f"keys-{loose:o}"
                folder.mkdir()
                folder.chmod(loose)
                fileutil.private_directory(folder)
                self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700)

    @unittest.skipIf(os.name != "posix", "POSIX file modes")
    def test_private_folder_is_left_as_it_is(self):
        folder = self.dir / "keys"
        folder.mkdir()
        folder.chmod(0o500)
        self.addCleanup(folder.chmod, 0o700)
        fileutil.private_directory(folder)
        self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o500)


def _release_a_reader(path):
    """Let go a reader that waits in its open of the pipe at *path*."""
    try:
        os.close(os.open(path, os.O_WRONLY | os.O_NONBLOCK))
    except OSError:  # nothing waits on it, or it is gone
        pass


class TestFsyncDirectory(unittest.TestCase):
    """fsync_directory opens only a folder, and does not wait on a pipe."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def _returns_at_once(self, call, pipe):
        """Run *call*; fail, after letting it go, when it waits on *pipe*."""
        done = threading.Event()
        errors = []

        def run():
            try:
                call()
            except BaseException as exc:  # raised in the test's thread
                errors.append(exc)
            finally:
                done.set()

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        # The call takes milliseconds; one that waited would still be
        # waiting after 5 seconds. Opening the other end then lets it go, so
        # the test fails instead of hanging.
        waited = not done.wait(5.0)
        deadline = time.monotonic() + 10
        while not done.is_set() and time.monotonic() < deadline:
            _release_a_reader(pipe)
            done.wait(0.05)
        thread.join(timeout=5)
        self.assertFalse(waited, "the call waited on the pipe")
        if errors:
            raise errors[0]

    @unittest.skipIf(os.name == "nt", "Windows does not open a folder")
    def test_a_folder_is_synced(self):
        with patch("agent_trace.fileutil.os.fsync") as fsync:
            fileutil.fsync_directory(self.dir)
        fsync.assert_called_once()

    @unittest.skipUnless(hasattr(os, "O_DIRECTORY"), "needs O_DIRECTORY")
    def test_a_file_that_is_not_a_folder_is_not_opened(self):
        path = self.dir / "file.txt"
        path.write_text("x")
        with patch("agent_trace.fileutil.os.fsync") as fsync:
            fileutil.fsync_directory(path)
        fsync.assert_not_called()

    def test_without_the_flags_the_open_is_a_plain_one(self):
        # Windows has neither O_DIRECTORY nor O_NONBLOCK.
        opened = []

        def plain_open(path, flags):
            opened.append(flags)
            raise PermissionError(errno.EACCES, "Permission denied", str(path))

        bare = types.SimpleNamespace(O_RDONLY=os.O_RDONLY, open=plain_open)
        with patch.object(fileutil, "os", bare):
            fileutil.fsync_directory(self.dir)
        self.assertEqual(opened, [os.O_RDONLY])

    @unittest.skipUnless(hasattr(os, "mkfifo"), "needs named pipes")
    def test_a_pipe_is_not_waited_on(self):
        pipe = self.dir / "p.fifo"
        os.mkfifo(pipe)
        self._returns_at_once(lambda: fileutil.fsync_directory(pipe), pipe)

    @unittest.skipUnless(hasattr(os, "mkfifo"), "needs named pipes")
    def test_write_atomic_does_not_wait_when_its_folder_becomes_a_pipe(self):
        # The folder is checked and written before the rename. Here it is a
        # pipe by the time write_atomic syncs it.
        folder = self.dir / "session"
        folder.mkdir()
        aside = self.dir / "aside"
        real = fileutil._replace

        def replace_then_change(source, target, real=real):
            real(source, target)
            folder.rename(aside)
            os.mkfifo(folder)

        with patch("agent_trace.fileutil._replace", replace_then_change):
            self._returns_at_once(lambda: write_atomic(folder / "heartbeat", "x"), folder)
        self.assertEqual((aside / "heartbeat").read_text(), "x")


class TestFileLock(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "nested" / "config.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_lock_uses_sidecar_file_and_creates_parent(self):
        with file_lock(self.path):
            self.assertTrue(lock_path_for(self.path).exists())
        self.assertFalse(self.path.exists())

    def test_held_lock_times_out_second_holder(self):
        with file_lock(self.path):
            started = time.monotonic()
            with self.assertRaises(TimeoutError):
                with file_lock(self.path, timeout=0.2):
                    pass
            self.assertGreaterEqual(time.monotonic() - started, 0.15)

    def test_lock_is_released_after_exception(self):
        with self.assertRaises(RuntimeError):
            with file_lock(self.path):
                raise RuntimeError("boom")
        with file_lock(self.path, timeout=0.5):
            pass

    def test_concurrent_processes_do_not_lose_updates(self):
        workers, rounds = 6, 25
        run_concurrently(
            _COUNTER_SCRIPT,
            [[str(self.path), str(rounds)] for _ in range(workers)],
        )
        self.assertEqual(json.loads(self.path.read_text())["count"], workers * rounds)


class TestLockDescriptor(unittest.TestCase):
    def setUp(self):
        # Registered first so it runs after the descriptors close: Windows
        # cannot delete a file that is still open.
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "store.lock"

    def _open(self) -> int:
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, fd)
        return fd

    def test_second_descriptor_waits_until_unlock(self):
        first, second = self._open(), self._open()
        lock_descriptor(first)
        with self.assertRaises(TimeoutError):
            lock_descriptor(second, timeout=0.1)
        unlock_descriptor(first)
        lock_descriptor(second, timeout=1.0)
        unlock_descriptor(second)

    def test_lock_leaves_lock_file_empty(self):
        fd = self._open()
        lock_descriptor(fd)
        unlock_descriptor(fd)
        self.assertEqual(self.path.stat().st_size, 0)

    def test_closing_descriptor_releases_lock(self):
        first = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        lock_descriptor(first)
        os.close(first)
        second = self._open()
        lock_descriptor(second, timeout=1.0)
        unlock_descriptor(second)

    def test_unlock_without_lock_is_ignored(self):
        unlock_descriptor(self._open())


def _stat_result(kind: int, mode: int, uid: int) -> os.stat_result:
    return os.stat_result((kind | mode, 0, 0, 1, uid, 0, 0, 0, 0, 0))


_ROOT_LINK = _stat_result(stat.S_IFLNK, 0o755, 0)
_ROOT_DIR = _stat_result(stat.S_IFDIR, 0o755, 0)


def _system_root_owned_link() -> str | None:
    """Return an OS symlink in / that root owns, such as /tmp on macOS."""
    if os.name == "nt" or not hasattr(os, "geteuid") or os.geteuid() == 0:
        return None
    root = os.stat("/")
    if root.st_uid != 0 or root.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        return None
    for candidate in ("/tmp", "/var", "/etc", "/bin", "/sbin", "/lib"):
        try:
            info = os.lstat(candidate)
        except OSError:
            continue
        if stat.S_ISLNK(info.st_mode) and info.st_uid == 0:
            return candidate
    return None


class TestSymlinkTrustPolicy(unittest.TestCase):
    def setUp(self):
        for patcher in (
            patch.object(fileutil, "_WINDOWS", False),
            patch.object(fileutil.os, "geteuid", create=True, return_value=1000),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_root_owned_link_in_root_owned_directory_is_trusted(self):
        self.assertTrue(fileutil._symlink_is_trusted(_ROOT_LINK, _ROOT_DIR))

    def test_link_owned_by_current_user_is_refused(self):
        link = _stat_result(stat.S_IFLNK, 0o755, 1000)
        self.assertFalse(fileutil._symlink_is_trusted(link, _ROOT_DIR))

    def test_directory_owned_by_current_user_is_refused(self):
        directory = _stat_result(stat.S_IFDIR, 0o755, 1000)
        self.assertFalse(fileutil._symlink_is_trusted(_ROOT_LINK, directory))

    def test_writable_directory_is_refused_unless_sticky(self):
        for mode, expected in (
            (0o775, False), (0o757, False), (0o777, False), (0o1777, True), (0o1775, True),
        ):
            with self.subTest(mode=oct(mode)):
                directory = _stat_result(stat.S_IFDIR, mode, 0)
                self.assertIs(fileutil._symlink_is_trusted(_ROOT_LINK, directory), expected)

    def test_non_link_or_non_directory_is_refused(self):
        self.assertFalse(fileutil._symlink_is_trusted(_ROOT_DIR, _ROOT_DIR))
        regular = _stat_result(stat.S_IFREG, 0o644, 0)
        self.assertFalse(fileutil._symlink_is_trusted(_ROOT_LINK, regular))

    def test_windows_never_trusts_a_link(self):
        with patch.object(fileutil, "_WINDOWS", True):
            self.assertFalse(fileutil._symlink_is_trusted(_ROOT_LINK, _ROOT_DIR))
            self.assertIsNone(trusted_symlink_target("/tmp"))

    def test_root_process_never_trusts_a_link(self):
        with patch.object(fileutil.os, "geteuid", create=True, return_value=0):
            self.assertFalse(fileutil._symlink_is_trusted(_ROOT_LINK, _ROOT_DIR))
            self.assertIsNone(trusted_symlink_target("/tmp"))


@unittest.skipIf(os.name == "nt" or not hasattr(os, "symlink"), "POSIX symlink resolution")
class TestHasUntrustedSymlink(unittest.TestCase):
    """Walk tests that trust only the links each test marks as trusted."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        # Resolve first so the walk meets only the links each test makes.
        self.root = Path(os.path.realpath(tmp.name))
        (self.root / "real" / "sub").mkdir(parents=True)
        self.trusted: set[tuple[int, int]] = set()
        for patcher in (
            patch.object(fileutil, "_trusts_root_owned_symlinks", return_value=True),
            patch.object(fileutil, "_symlink_is_trusted", side_effect=self._is_trusted),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _is_trusted(self, link_stat, dir_stat):
        return (link_stat.st_dev, link_stat.st_ino) in self.trusted

    def _link(self, name: str, target: str, *, trusted: bool) -> Path:
        path = self.root / name
        path.symlink_to(target, target_is_directory=True)
        if trusted:
            info = os.lstat(path)
            self.trusted.add((info.st_dev, info.st_ino))
        return path

    def test_real_directories_and_missing_components_are_clean(self):
        self.assertFalse(has_untrusted_symlink(self.root / "real" / "sub"))
        self.assertFalse(has_untrusted_symlink(self.root / "missing" / "child"))
        (self.root / "file").write_text("not a directory")
        self.assertFalse(has_untrusted_symlink(self.root / "file" / "child"))

    def test_untrusted_link_is_found_as_last_or_middle_component(self):
        self._link("plain", "real", trusted=False)
        self.assertTrue(has_untrusted_symlink(self.root / "plain"))
        self.assertTrue(has_untrusted_symlink(self.root / "plain" / "sub"))

    def test_trusted_relative_absolute_and_parent_targets_are_followed(self):
        (self.root / "nested").mkdir()
        self._link("relative", "real", trusted=True)
        self._link("absolute", str(self.root / "real"), trusted=True)
        self._link("nested/up", "../real", trusted=True)
        for name in ("relative", "absolute", "nested/up"):
            with self.subTest(name=name):
                self.assertFalse(has_untrusted_symlink(self.root / name / "sub"))

    def test_untrusted_link_inside_trusted_target_is_found(self):
        (self.root / "other").mkdir()
        self._link("real/inner", "../other", trusted=False)
        self._link("outer", "real", trusted=True)
        self._link("direct", "real/inner", trusted=True)
        self.assertTrue(has_untrusted_symlink(self.root / "outer" / "inner"))
        self.assertTrue(has_untrusted_symlink(self.root / "direct"))
        self.assertFalse(has_untrusted_symlink(self.root / "outer" / "sub"))

    def test_trusted_link_loop_and_long_chain_are_refused(self):
        self._link("loop", "loop", trusted=True)
        self.assertTrue(has_untrusted_symlink(self.root / "loop"))
        previous = "real"
        for index in range(MAX_TRUSTED_SYMLINKS):
            previous = self._link(f"hop{index}", previous, trusted=True).name
        self.assertFalse(has_untrusted_symlink(self.root / previous))
        self._link("one-more", previous, trusted=True)
        self.assertTrue(has_untrusted_symlink(self.root / "one-more"))

    def test_dangling_trusted_link_ends_the_walk(self):
        self._link("dangling", "missing", trusted=True)
        self.assertFalse(has_untrusted_symlink(self.root / "dangling" / "child"))

    def test_relative_path_starts_at_the_working_directory(self):
        self._link("plain", "real", trusted=False)
        self._link("relative", "real", trusted=True)
        previous = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, previous)
        self.assertTrue(has_untrusted_symlink(Path("plain") / "sub"))
        self.assertFalse(has_untrusted_symlink(Path("relative") / ".." / "real" / "sub"))

    def test_dotdot_onto_untrusted_link_is_found(self):
        self._link("plain", "real", trusted=False)
        path = self.root / "real" / "sub" / ".." / ".." / "plain" / "sub"
        self.assertTrue(has_untrusted_symlink(path))

    def test_dotdot_above_working_directory_onto_untrusted_link_is_found(self):
        self._link("plain", "real", trusted=False)
        previous = os.getcwd()
        os.chdir(self.root / "real")
        self.addCleanup(os.chdir, previous)
        # Path(".").parent is ".", so a lexical ".." would stay in "real".
        self.assertTrue(has_untrusted_symlink(Path("..") / "plain" / "sub"))

    def test_windows_refuses_any_symlink_among_lexical_ancestors(self):
        self._link("relative", "real", trusted=True)
        with patch.object(fileutil, "_WINDOWS", True):
            self.assertTrue(has_untrusted_symlink(self.root / "relative" / "sub"))
            self.assertFalse(has_untrusted_symlink(self.root / "real" / "sub"))


class TestSystemSymlinks(unittest.TestCase):
    def test_root_owned_system_link_is_trusted(self):
        link = _system_root_owned_link()
        if link is None:
            self.skipTest("no root-owned symlink in /, or running as root")
        target = os.readlink(link)
        self.assertEqual(trusted_symlink_target(link), target)
        root_fd = os.open("/", os.O_RDONLY)
        try:
            self.assertEqual(trusted_symlink_target(link[1:], dir_fd=root_fd), target)
        finally:
            os.close(root_fd)
        self.assertFalse(has_untrusted_symlink(link))

    @unittest.skipIf(os.name == "nt" or not hasattr(os, "symlink"), "POSIX symlinks")
    def test_link_made_by_current_user_is_not_trusted(self):
        with tempfile.TemporaryDirectory() as directory:
            link = Path(directory) / "link"
            link.symlink_to(directory, target_is_directory=True)
            self.assertIsNone(trusted_symlink_target(link))
            self.assertTrue(has_untrusted_symlink(link))


# JSON allows these raw inside a string. str.splitlines() splits at all three.
RAW_SEPARATORS = ("\u2028", "\u2029", "\u0085")


class TestSplitLfLines(unittest.TestCase):
    def test_splits_at_lf_and_drops_one_cr_per_line(self):
        for text, expected in (
            ("", []),
            ("\n", [""]),
            ("a\n", ["a"]),
            ("a", ["a"]),
            ("a\n\n", ["a", ""]),
            ("a\r\nb\r\n", ["a", "b"]),
            ("a\r\r\n", ["a\r"]),
            ("a\rb\n", ["a\rb"]),
        ):
            with self.subTest(text=text):
                self.assertEqual(fileutil.split_lf_lines(text), expected)

    def test_keeps_raw_separators_inside_a_line(self):
        for separator in RAW_SEPARATORS:
            with self.subTest(separator=hex(ord(separator))):
                first = json.dumps({"text": f"a{separator}b"}, ensure_ascii=False)
                text = f"{first}\n" + '{"n": 2}\n'
                self.assertEqual(fileutil.split_lf_lines(text), [first, '{"n": 2}'])
                self.assertEqual(json.loads(fileutil.split_lf_lines(text)[0])["text"],
                                 f"a{separator}b")

    def test_matches_splitlines_on_lines_our_writers_produce(self):
        lines = [
            TraceEvent(EventType.TOOL_CALL, timestamp=1.0 + index,
                       data={"text": f"a{separator}b"}).to_json()
            for index, separator in enumerate(RAW_SEPARATORS)
        ]
        for newline in ("\n", "\r\n"):
            with self.subTest(newline=repr(newline)):
                text = "".join(line + newline for line in lines)
                self.assertEqual(fileutil.split_lf_lines(text), text.splitlines())
                self.assertEqual(fileutil.split_lf_lines(text), lines)


class TestOpenRegularFile(unittest.TestCase):
    """open_regular_file opens without waiting for a writer, and refuses
    anything but a regular file, checked on the open descriptor."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def _read(self, path):
        with open(fileutil.open_regular_file(path), "rb") as f:
            return f.read()

    def test_a_regular_file_is_opened_for_reading(self):
        path = self.root / "a.json"
        path.write_bytes(b'{"a": 1}\r\n')
        self.assertEqual(self._read(path), b'{"a": 1}\r\n')
        self.assertEqual(self._read(str(path)), b'{"a": 1}\r\n')
        link = self.root / "link.json"
        try:
            link.symlink_to(path)
        except (OSError, NotImplementedError):
            return  # Windows without the symlink privilege
        self.assertEqual(self._read(link), b'{"a": 1}\r\n')

    def test_a_missing_file_or_a_folder_raises_as_a_plain_read_does(self):
        with self.assertRaises(FileNotFoundError):
            fileutil.open_regular_file(self.root / "missing.json")
        folder = self.root / "folder"
        folder.mkdir()
        with self.assertRaises(OSError) as expected:
            folder.read_bytes()
        with self.assertRaises(OSError) as ctx:
            fileutil.open_regular_file(folder)
        self.assertIs(type(ctx.exception), type(expected.exception))
        self.assertEqual(ctx.exception.strerror, expected.exception.strerror)

    @unittest.skipUnless(hasattr(os, "mkfifo"), "needs named pipes")
    def test_a_pipe_is_refused_without_waiting_for_a_writer(self):
        fifo = self.root / "p.fifo"
        os.mkfifo(fifo)
        done, waited = threading.Event(), threading.Event()

        def release():
            # An open that waited would still be waiting after 2 seconds.
            # Opening the other end then lets it go, so the test fails
            # instead of hanging.
            if done.wait(2.0):
                return
            while not done.is_set():
                try:
                    os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))
                except OSError:
                    done.wait(0.02)
                    continue
                waited.set()

        thread = threading.Thread(target=release, daemon=True)
        thread.start()
        try:
            with self.assertRaises(fileutil.NotRegularFileError) as ctx:
                fileutil.open_regular_file(fifo)
        finally:
            done.set()
            thread.join(timeout=10)
        self.assertFalse(waited.is_set(), "the open waited for a writer")
        self.assertIsInstance(ctx.exception, OSError)
        self.assertEqual(str(ctx.exception), "not a regular file")

    @unittest.skipUnless(os.name == "posix", "needs a POSIX device file")
    def test_a_device_is_refused(self):
        with self.assertRaises(fileutil.NotRegularFileError):
            fileutil.open_regular_file(os.devnull)

    def test_a_refused_descriptor_is_closed(self):
        folder = self.root / "folder"
        folder.mkdir()
        real_open = os.open
        for target in (folder, *([os.devnull] if os.name == "posix" else [])):
            with self.subTest(target=str(target)):
                opened = []

                def recording_open(*args, **kwargs):
                    descriptor = real_open(*args, **kwargs)
                    opened.append(descriptor)
                    return descriptor

                with patch("agent_trace.fileutil.os.open", side_effect=recording_open), \
                        patch("agent_trace.fileutil.os.close", wraps=os.close) as close:
                    with self.assertRaises(OSError):
                        fileutil.open_regular_file(target)
                # Opening a folder fails on Windows, so nothing is left to close.
                self.assertEqual([entry.args[0] for entry in close.call_args_list], opened)


class TestOpenRegularFileForAppend(unittest.TestCase):
    """open_regular_file_for_append appends without waiting for a reader,
    and refuses anything but a regular file, checked on the open descriptor."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def _append(self, path, data, **kwargs):
        with open(fileutil.open_regular_file_for_append(path, **kwargs), "ab") as f:
            f.write(data)

    def test_a_regular_file_is_created_then_appended_to(self):
        path = self.root / "a.log"
        self._append(path, b"one\n", mode=0o600)
        self._append(str(path), b"two\n")
        self.assertEqual(path.read_bytes(), b"one\ntwo\n")
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(path.stat().st_mode) & 0o077, 0)

    @unittest.skipUnless(hasattr(os, "link"), "needs hard links")
    def test_a_file_with_another_name_is_refused_unless_links_are_followed(self):
        other = self.root / "elsewhere.txt"
        other.write_bytes(b"kept\n")
        path = self.root / "a.log"
        try:
            os.link(other, path)
        except OSError:
            self.skipTest("cannot create a hard link here")
        with self.assertRaises(OSError) as ctx:
            self._append(path, b"x\n", follow_symlinks=False)
        self.assertEqual(ctx.exception.errno, errno.EMLINK)
        self.assertEqual(other.read_bytes(), b"kept\n")
        self._append(path, b"x\n")
        self.assertEqual(other.read_bytes(), b"kept\nx\n")

    def test_a_link_count_other_than_1_is_refused_unless_links_are_followed(self):
        # A count of 0 means the file lost its name after the open.
        real_fstat = os.fstat

        def with_links(count):
            def fstat(descriptor):
                fields = list(real_fstat(descriptor)[:10])
                fields[3] = count  # st_nlink
                return os.stat_result(fields)
            return fstat

        real_open = os.open
        for count in (0, 2):
            with self.subTest(links=count):
                path = self.root / f"links-{count}.log"
                opened = []

                def recording_open(*args, **kwargs):
                    descriptor = real_open(*args, **kwargs)
                    opened.append(descriptor)
                    return descriptor

                with patch.object(fileutil.os, "fstat", with_links(count)), \
                        patch("agent_trace.fileutil.os.open", side_effect=recording_open), \
                        patch("agent_trace.fileutil.os.close", wraps=os.close) as close:
                    with self.assertRaises(OSError) as ctx:
                        fileutil.open_regular_file_for_append(path, follow_symlinks=False)
                    self.assertEqual(ctx.exception.errno, errno.EMLINK)
                    # The refused descriptor is closed.
                    self.assertEqual([entry.args[0] for entry in close.call_args_list], opened)
                    os.close(fileutil.open_regular_file_for_append(path))

    def test_a_folder_raises_as_a_plain_open_does(self):
        folder = self.root / "folder"
        folder.mkdir()
        with self.assertRaises(OSError) as expected:
            open(folder, "ab")
        with self.assertRaises(OSError) as ctx:
            fileutil.open_regular_file_for_append(folder)
        self.assertIs(type(ctx.exception), type(expected.exception))

    @unittest.skipUnless(hasattr(os, "mkfifo"), "needs named pipes")
    def test_a_pipe_is_refused_without_waiting_for_a_reader(self):
        fifo = self.root / "p.fifo"
        os.mkfifo(fifo)
        done, waited = threading.Event(), threading.Event()

        def release():
            # An open that waited would still be waiting after 2 seconds.
            # Opening the other end then lets it go, so the test fails
            # instead of hanging.
            if done.wait(2.0):
                return
            waited.set()
            while not done.is_set():
                descriptor = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
                try:
                    done.wait(0.1)
                finally:
                    os.close(descriptor)

        thread = threading.Thread(target=release, daemon=True)
        thread.start()
        try:
            with self.assertRaises(fileutil.NotRegularFileError) as ctx:
                self._append(fifo, b"x")
        finally:
            done.set()
            thread.join(timeout=10)
        self.assertFalse(waited.is_set(), "the open waited for a reader")
        self.assertEqual(str(ctx.exception), "not a regular file")

    @unittest.skipUnless(hasattr(os, "mkfifo"), "needs named pipes")
    def test_a_pipe_that_something_reads_is_refused_and_gets_nothing(self):
        fifo = self.root / "p.fifo"
        os.mkfifo(fifo)
        reader = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
        self.addCleanup(os.close, reader)
        with self.assertRaises(fileutil.NotRegularFileError):
            self._append(fifo, b"x")
        try:
            data = os.read(reader, 1024)
        except BlockingIOError:
            data = b""
        self.assertEqual(data, b"")

    @unittest.skipUnless(os.name == "posix", "needs a POSIX device file")
    def test_a_device_is_refused(self):
        with self.assertRaises(fileutil.NotRegularFileError):
            fileutil.open_regular_file_for_append(os.devnull)

    def _link(self):
        target = self.root / "target.log"
        target.write_bytes(b"kept\n")
        link = self.root / "link.log"
        try:
            link.symlink_to(target)
        except (OSError, NotImplementedError):
            self.skipTest("cannot create a symbolic link here")
        return target, link

    def test_a_symbolic_link_is_followed_only_when_asked(self):
        target, link = self._link()
        self._append(link, b"more\n")
        self.assertEqual(target.read_bytes(), b"kept\nmore\n")
        with self.assertRaises(OSError):
            self._append(link, b"refused\n", follow_symlinks=False)
        self.assertEqual(target.read_bytes(), b"kept\nmore\n")

    def test_a_symbolic_link_is_refused_where_there_is_no_o_nofollow(self):
        target, link = self._link()
        without = types.ModuleType("os")
        without.__dict__.update({k: v for k, v in vars(os).items() if k != "O_NOFOLLOW"})
        with patch.object(fileutil, "os", without):
            with self.assertRaises(OSError) as ctx:
                self._append(link, b"refused\n", follow_symlinks=False)
            self._append(self.root / "plain.log", b"ok\n", follow_symlinks=False)
        self.assertEqual(ctx.exception.errno, errno.ELOOP)
        self.assertEqual(target.read_bytes(), b"kept\n")
        self.assertEqual((self.root / "plain.log").read_bytes(), b"ok\n")

    def test_a_refused_descriptor_is_closed(self):
        targets = []
        if hasattr(os, "mkfifo"):
            fifo = self.root / "p.fifo"
            os.mkfifo(fifo)
            reader = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
            self.addCleanup(os.close, reader)
            targets.append(fifo)
        if os.name == "posix":
            targets.append(os.devnull)
        if not targets:
            self.skipTest("needs a pipe or a device file")
        real_open = os.open
        for target in targets:
            with self.subTest(target=str(target)):
                opened = []

                def recording_open(*args, **kwargs):
                    descriptor = real_open(*args, **kwargs)
                    opened.append(descriptor)
                    return descriptor

                with patch("agent_trace.fileutil.os.open", side_effect=recording_open), \
                        patch("agent_trace.fileutil.os.close", wraps=os.close) as close:
                    with self.assertRaises(fileutil.NotRegularFileError):
                        fileutil.open_regular_file_for_append(target)
                self.assertEqual(len(opened), 1)
                self.assertEqual([entry.args[0] for entry in close.call_args_list], opened)


if __name__ == "__main__":
    unittest.main()
