"""Tests for machine identity and session signing (issue #141)."""

import argparse
import errno
import io
import json
import os
import stat
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from agent_trace import identity as identity_module
from agent_trace.identity import (
    AgentIdentity,
    load_or_create_identity,
    load_identity,
    sign_session,
    verify_session,
    _sign_payload,
    _IDENTITY_FILE_ENV,
)
from agent_trace.models import SessionMeta, TraceEvent
from agent_trace.models import EventType
from agent_trace.store import TraceStore


def _make_store_with_session(tmpdir: str) -> tuple[TraceStore, str]:
    store = TraceStore(tmpdir)
    meta = SessionMeta(agent_name="test-agent")
    meta.started_at = time.time() - 60
    meta.ended_at = time.time()
    meta.tool_calls = 3
    meta.errors = 0
    store.create_session(meta)
    store.update_meta(meta)
    return store, meta.session_id


class TestAgentIdentity(unittest.TestCase):
    def test_new_identity_has_unique_id(self):
        a = AgentIdentity()
        b = AgentIdentity()
        self.assertNotEqual(a.identity_id, b.identity_id)

    def test_key_bytes_is_32_bytes(self):
        identity = AgentIdentity()
        self.assertEqual(len(identity.key_bytes), 32)

    def test_to_public_dict_excludes_key(self):
        identity = AgentIdentity(agent_name="my-agent")
        pub = identity.to_public_dict()
        self.assertIn("identity_id", pub)
        self.assertIn("agent_name", pub)
        self.assertNotIn("_key_hex", pub)
        self.assertNotIn("key_hex", pub)

    def test_json_roundtrip(self):
        identity = AgentIdentity(agent_name="roundtrip-agent")
        loaded = AgentIdentity.from_json(identity.to_json())
        self.assertEqual(loaded.identity_id, identity.identity_id)
        self.assertEqual(loaded.agent_name, identity.agent_name)
        self.assertEqual(loaded._key_hex, identity._key_hex)


class TestIdentityPersistence(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self._orig_env = os.environ.get(_IDENTITY_FILE_ENV)
        os.environ[_IDENTITY_FILE_ENV] = os.path.join(self.tmpdir, "identity.json")

    def tearDown(self):
        if self._orig_env is None:
            os.environ.pop(_IDENTITY_FILE_ENV, None)
        else:
            os.environ[_IDENTITY_FILE_ENV] = self._orig_env

    def test_creates_identity_on_first_call(self):
        identity = load_or_create_identity("my-agent")
        self.assertIsNotNone(identity)
        self.assertEqual(identity.agent_name, "my-agent")
        path = os.environ[_IDENTITY_FILE_ENV]
        self.assertTrue(os.path.exists(path))

    def test_loads_same_identity_on_second_call(self):
        first = load_or_create_identity("agent-a")
        second = load_or_create_identity("agent-a")
        self.assertEqual(first.identity_id, second.identity_id)
        self.assertEqual(first._key_hex, second._key_hex)

    def test_load_identity_returns_none_when_missing(self):
        result = load_identity()
        self.assertIsNone(result)


def _mode(path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


class _IdentityFileCase(unittest.TestCase):
    """Each test gets its own home for the default ~/.agent-trace folder, a
    trace store with one session, and a umask that gives new files 0644."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.default_dir = self.root / "home" / ".agent-trace"
        self.default_file = self.default_dir / "identity.json"
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop(_IDENTITY_FILE_ENV, None)
        default = patch.object(identity_module, "DEFAULT_IDENTITY_DIR", self.default_dir)
        default.start()
        self.addCleanup(default.stop)
        self.addCleanup(os.umask, os.umask(0o022))
        self.store, self.session_id = _make_store_with_session(str(self.root / "traces"))

    def use_file(self, path: Path) -> Path:
        os.environ[_IDENTITY_FILE_ENV] = str(path)
        return path

    def run_cli(self, command, **extra):
        args = argparse.Namespace(
            trace_dir=str(self.store.base_dir), identity_cmd=command, session_id=None, **extra
        )
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            status = identity_module.cmd_identity(args)
        return status, out.getvalue(), err.getvalue()


@unittest.skipIf(os.name != "posix", "POSIX file modes")
class TestIdentityFileModes(_IdentityFileCase):
    def test_new_key_file_is_0600_in_a_0700_folder(self):
        load_or_create_identity()
        self.assertEqual(_mode(self.default_file), 0o600)
        self.assertEqual(_mode(self.default_dir), 0o700)

    def test_show_creates_the_key_file_with_mode_0600(self):
        status, _, _ = self.run_cli("show")
        self.assertEqual(status, 0)
        self.assertEqual(_mode(self.default_file), 0o600)
        self.assertEqual(_mode(self.default_dir), 0o700)

    def test_default_folder_others_can_read_is_set_to_0700_on_write(self):
        self.default_dir.mkdir(parents=True)
        self.default_dir.chmod(0o755)
        load_or_create_identity()
        self.assertEqual(_mode(self.default_dir), 0o700)

    def test_readable_key_file_is_set_to_0600_when_read(self):
        self.default_dir.mkdir(parents=True)
        self.default_file.write_text(AgentIdentity().to_json(), encoding="utf-8")
        self.default_file.chmod(0o644)
        self.assertIsNotNone(load_identity())
        self.assertEqual(_mode(self.default_file), 0o600)
        for mode in (0o640, 0o604):
            with self.subTest(mode=oct(mode)):
                self.default_file.chmod(mode)
                status, _, _ = self.run_cli("verify")
                self.assertEqual(status, 1)  # unsigned, but the key file was read
                self.assertEqual(_mode(self.default_file), 0o600)

    def test_owner_only_key_file_is_left_as_it_is(self):
        self.default_dir.mkdir(parents=True)
        self.default_file.write_text(AgentIdentity().to_json(), encoding="utf-8")
        self.default_file.chmod(0o400)
        self.assertIsNotNone(load_identity())
        self.assertEqual(_mode(self.default_file), 0o400)

    def test_missing_folder_of_a_custom_file_is_0700(self):
        path = self.use_file(self.root / "keys" / "nested" / "identity.json")
        load_or_create_identity()
        self.assertEqual(_mode(path), 0o600)
        self.assertEqual(_mode(path.parent), 0o700)

    def test_existing_folder_of_a_custom_file_is_left_as_it_is(self):
        folder = self.root / "shared"
        folder.mkdir()
        folder.chmod(0o755)
        path = self.use_file(folder / "identity.json")
        load_or_create_identity()
        self.assertEqual(_mode(path), 0o600)
        self.assertEqual(_mode(folder), 0o755)

    def test_key_is_written_to_a_0600_temp_file_then_renamed(self):
        renames = []
        real_replace = os.replace

        def replace(source, target):
            renames.append((Path(source), Path(target), _mode(source)))
            return real_replace(source, target)

        with patch("agent_trace.fileutil.os.replace", side_effect=replace):
            load_or_create_identity()
        self.assertEqual(len(renames), 1)
        source, target, mode = renames[0]
        self.assertEqual(target, Path(os.path.realpath(self.default_file)))
        self.assertEqual(source.parent, target.parent)
        self.assertEqual(mode, 0o600)
        self.assertEqual(sorted(p.name for p in self.default_dir.iterdir()), ["identity.json"])

    @unittest.skipIf(not hasattr(os, "symlink"), "symlinks unavailable")
    def test_symlinked_key_file_stays_a_link(self):
        target = self.root / "dotfiles" / "identity.json"
        target.parent.mkdir()
        link = self.use_file(self.root / "identity.json")
        link.symlink_to(target)
        created = load_or_create_identity()
        load_or_create_identity("named")
        self.assertTrue(link.is_symlink())
        self.assertEqual(_mode(target), 0o600)
        saved = json.loads(target.read_text(encoding="utf-8"))
        self.assertEqual(saved["identity_id"], created.identity_id)
        self.assertEqual(saved["agent_name"], "named")

    @unittest.skipIf(not hasattr(os, "symlink"), "symlinks unavailable")
    def test_folder_a_symlinked_default_key_file_points_into_is_left_as_it_is(self):
        dotfiles = self.root / "dotfiles"
        dotfiles.mkdir()
        dotfiles.chmod(0o755)
        self.default_dir.mkdir(parents=True)
        self.default_file.symlink_to(dotfiles / "identity.json")
        load_or_create_identity()
        self.assertTrue(self.default_file.is_symlink())
        self.assertEqual(_mode(dotfiles / "identity.json"), 0o600)
        self.assertEqual(_mode(dotfiles), 0o755)

    @unittest.skipIf(not hasattr(os, "symlink"), "symlinks unavailable")
    def test_folder_a_symlinked_default_folder_points_to_is_set_to_0700(self):
        real = self.root / "sync" / "agent-trace"
        real.mkdir(parents=True)
        real.chmod(0o755)
        self.default_dir.parent.mkdir(parents=True)
        self.default_dir.symlink_to(real, target_is_directory=True)
        load_or_create_identity()
        self.assertTrue(self.default_dir.is_symlink())
        self.assertEqual(_mode(real / "identity.json"), 0o600)
        self.assertEqual(_mode(real), 0o700)

    def test_key_file_that_cannot_be_set_to_0600_is_read_with_a_warning(self):
        self.default_dir.mkdir(parents=True)
        self.default_file.write_text(AgentIdentity().to_json(), encoding="utf-8")
        self.default_file.chmod(0o644)
        err = io.StringIO()
        denied = PermissionError(errno.EPERM, "Operation not permitted")
        with patch.object(identity_module.os, "chmod", side_effect=denied), redirect_stderr(err):
            self.assertIsNotNone(load_identity())
        self.assertEqual(
            err.getvalue(),
            f"Warning: could not set {self.default_file} to mode 0600, so other users may "
            "read its signing key: Operation not permitted\n",
        )
        self.assertEqual(_mode(self.default_file), 0o644)


class TestUnusableIdentityFile(_IdentityFileCase):
    """A file that is not a usable identity is refused and kept: a new key
    would stop every earlier signature from verifying."""

    CASES = {
        "not JSON": (b"{not json", "is not valid JSON"),
        "too deep": (b"[" * 1_000_000, "is not valid JSON"),  # RecursionError
        "empty": (b"", "is not valid JSON"),
        "not UTF-8": (b"\xff\xfe{}", "is not UTF-8 text"),
        "a list": (b"[]", "is not a JSON object"),
        "no key": (b'{"identity_id": "abc", "agent_name": ""}', "has no key_hex"),
        "bad key": (b'{"identity_id": "abc", "key_hex": "zz"}', "has a key_hex that is not hex"),
        "no ID": (b'{"key_hex": "00ff"}', "has no identity_id"),
        "bad name": (b'{"identity_id": "a", "key_hex": "00", "agent_name": 5}', "agent_name"),
        "bad time": (b'{"identity_id": "a", "key_hex": "00", "created_at": "x"}', "created_at"),
        "NaN time": (b'{"identity_id": "a", "key_hex": "00", "created_at": NaN}', "created_at"),
        "bool time": (b'{"identity_id": "a", "key_hex": "00", "created_at": true}', "created_at"),
    }

    def write(self, raw: bytes) -> Path:
        self.default_dir.mkdir(parents=True, exist_ok=True)
        self.default_file.write_bytes(raw)
        return self.default_file

    def test_load_functions_raise_and_keep_the_file(self):
        for label, (raw, problem) in self.CASES.items():
            for load in (load_identity, load_or_create_identity, lambda: load_or_create_identity("x")):
                with self.subTest(case=label, load=load):
                    path = self.write(raw)
                    with self.assertRaises(identity_module.IdentityFileError) as caught:
                        load()
                    self.assertIn(str(path), str(caught.exception))
                    self.assertIn(problem, str(caught.exception))
                    self.assertEqual(path.read_bytes(), raw)
                    self.assertEqual(sorted(p.name for p in self.default_dir.iterdir()), ["identity.json"])

    def test_each_command_refuses_with_one_line_and_exit_1(self):
        for label, (raw, problem) in self.CASES.items():
            for command, extra in (("show", {}), ("sign", {"agent_name": "x"}), ("verify", {})):
                with self.subTest(case=label, command=command):
                    path = self.write(raw)
                    status, out, err = self.run_cli(command, **extra)
                    self.assertEqual(status, 1)
                    self.assertEqual(out, "")
                    self.assertEqual(len(err.splitlines()), 1, err)
                    self.assertTrue(err.startswith("Error: the identity file "), err)
                    self.assertIn(str(path), err)
                    self.assertIn(problem, err)
                    self.assertIn("left unchanged", err)
                    self.assertEqual(path.read_bytes(), raw)
        self.assertIsNone(identity_module._load_sig(self.store, self.session_id))

    def test_signature_keeps_verifying_after_a_refusal(self):
        self.assertEqual(self.run_cli("sign", agent_name="")[0], 0)
        good = self.default_file.read_bytes()
        self.default_file.write_bytes(good[:-5])
        self.assertEqual(self.run_cli("sign", agent_name="")[0], 1)
        self.assertEqual(self.default_file.read_bytes(), good[:-5])
        self.default_file.write_bytes(good)
        status, out, _ = self.run_cli("verify")
        self.assertEqual(status, 0)
        self.assertIn("signature verified", out)

    def test_unreadable_path_is_refused(self):
        self.default_file.mkdir(parents=True)  # a folder where the file should be
        status, out, err = self.run_cli("show")
        self.assertEqual(status, 1)
        self.assertEqual(out, "")
        self.assertEqual(len(err.splitlines()), 1, err)
        self.assertIn(f"cannot read the identity file {self.default_file}", err)
        self.assertTrue(self.default_file.is_dir())

    def test_file_in_the_old_layout_still_loads(self):
        old = AgentIdentity(agent_name="legacy")
        data = json.loads(old.to_json())
        data["_key_hex"] = data.pop("key_hex")
        del data["created_at"]
        path = self.write(json.dumps(data).encode())
        loaded = load_identity()
        self.assertEqual(loaded.identity_id, old.identity_id)
        self.assertEqual(loaded._key_hex, old._key_hex)
        self.assertEqual(path.read_text(encoding="utf-8"), json.dumps(data))


class TestIdentityCommands(_IdentityFileCase):
    def test_show_without_identity_says_where_it_created_one(self):
        status, out, err = self.run_cli("show")
        self.assertEqual(status, 0, err)
        self.assertIn(f"No identity found, so created one at {self.default_file}\n", out)
        self.assertNotIn("Run: agent-strace identity show", out)
        self.assertTrue(self.default_file.is_file())
        status, out, _ = self.run_cli("show")
        self.assertEqual(status, 0)
        self.assertNotIn("No identity found", out)

    def test_show_prints_a_created_at_the_clock_cannot_format_as_a_number(self):
        self.default_dir.mkdir(parents=True)
        self.default_file.write_text(
            json.dumps({"identity_id": "a", "key_hex": "00", "created_at": 1e300}), encoding="utf-8"
        )
        status, out, err = self.run_cli("show")
        self.assertEqual(status, 0, err)
        self.assertIn("  Created:    1e+300\n", out)

    def test_key_file_that_cannot_be_written_is_refused_with_one_line(self):
        full = OSError(errno.ENOSPC, "No space left on device")
        with patch.object(identity_module, "write_atomic", side_effect=full):
            status, out, err = self.run_cli("show")
        self.assertEqual(status, 1)
        self.assertEqual(out, "")
        self.assertEqual(
            err, f"Error: cannot write the identity file {self.default_file}: No space left on device\n"
        )
        self.assertFalse(self.default_file.exists())

    def test_sign_saves_agent_name_on_an_unnamed_identity(self):
        created = load_or_create_identity()
        self.assertEqual(created.agent_name, "")
        status, _, err = self.run_cli("sign", agent_name="builder")
        self.assertEqual(status, 0, err)
        saved = load_identity()
        self.assertEqual(saved.agent_name, "builder")
        self.assertEqual(saved.identity_id, created.identity_id)
        self.assertEqual(saved._key_hex, created._key_hex)
        self.assertEqual(identity_module._load_sig(self.store, self.session_id)["agent_name"], "builder")
        self.assertIn("builder", self.run_cli("show")[1])

    def test_sign_keeps_the_name_of_a_named_identity(self):
        load_or_create_identity("first")
        before = self.default_file.read_bytes()
        status, _, _ = self.run_cli("sign", agent_name="second")
        self.assertEqual(status, 0)
        self.assertEqual(load_identity().agent_name, "first")
        self.assertEqual(self.default_file.read_bytes(), before)
        self.assertEqual(identity_module._load_sig(self.store, self.session_id)["agent_name"], "first")

    def test_sign_then_verify(self):
        self.assertEqual(self.run_cli("sign", agent_name="a")[0], 0)
        status, out, _ = self.run_cli("verify")
        self.assertEqual(status, 0)
        self.assertIn("signature verified", out)

    def test_verify_without_identity_points_to_show(self):
        status, _, err = self.run_cli("verify")
        self.assertEqual(status, 1)
        self.assertEqual(err, "No identity found. Run: agent-strace identity show\n")
        self.assertFalse(self.default_file.exists())


class TestSignAndVerify(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()

    def test_sign_and_verify_succeeds(self):
        store, sid = _make_store_with_session(self.tmpdir)
        identity = AgentIdentity(agent_name="signer")
        ok = sign_session(store, sid, identity)
        self.assertTrue(ok)
        verified, reason = verify_session(store, sid, identity)
        self.assertTrue(verified)
        self.assertEqual(reason, "ok")

    def test_verify_fails_with_wrong_identity(self):
        store, sid = _make_store_with_session(self.tmpdir)
        signer = AgentIdentity(agent_name="signer")
        verifier = AgentIdentity(agent_name="other")
        sign_session(store, sid, signer)
        ok, reason = verify_session(store, sid, verifier)
        self.assertFalse(ok)
        self.assertIn("identity mismatch", reason)

    def test_verify_fails_on_unsigned_session(self):
        store, sid = _make_store_with_session(self.tmpdir)
        identity = AgentIdentity()
        ok, reason = verify_session(store, sid, identity)
        self.assertFalse(ok)
        self.assertIn("no signature", reason)

    def test_verify_fails_after_metadata_tampered(self):
        store, sid = _make_store_with_session(self.tmpdir)
        identity = AgentIdentity(agent_name="signer")
        sign_session(store, sid, identity)

        # Tamper: change tool_calls after signing
        meta = store.load_meta(sid)
        meta.tool_calls = 999
        store.update_meta(meta)

        ok, reason = verify_session(store, sid, identity)
        self.assertFalse(ok)
        self.assertIn("signature mismatch", reason)

    def test_sign_nonexistent_session_returns_false(self):
        store = TraceStore(self.tmpdir)
        identity = AgentIdentity()
        # Use a valid hex session_id format that simply doesn't exist on disk
        ok = sign_session(store, "deadbeefdeadbeef", identity)
        self.assertFalse(ok)

    def test_hmac_is_deterministic(self):
        identity = AgentIdentity()
        payload = {"session_id": "abc", "tool_calls": 5}
        sig1 = _sign_payload(identity, payload)
        sig2 = _sign_payload(identity, payload)
        self.assertEqual(sig1, sig2)

    def test_hmac_differs_for_different_payloads(self):
        identity = AgentIdentity()
        sig1 = _sign_payload(identity, {"tool_calls": 5})
        sig2 = _sign_payload(identity, {"tool_calls": 6})
        self.assertNotEqual(sig1, sig2)


if __name__ == "__main__":
    unittest.main()
