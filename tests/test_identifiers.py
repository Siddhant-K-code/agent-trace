"""Tests for identifier masking at capture."""

import argparse
import contextlib
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

try:
    import _no_telemetry  # noqa: F401
except ImportError:
    from tests import _no_telemetry  # noqa: F401

from agent_trace import identifiers, reviewability
from agent_trace.health import assess_session, format_health_text, load_capture_matrix
from agent_trace.hooks import OMITTED, hook_main
from agent_trace.capture_settings import MASK_ENV, MaskingError
from agent_trace.identifiers import (
    PACKS,
    TAG_RE,
    Masker,
    MaskingSettings,
    key_file,
    load_key,
    load_settings,
)
from agent_trace.live_verify import format_live_capture_text, inspect_live_capture
from agent_trace.store import TraceStore

IBAN = "DE89370400440532013000"
CARD = "4111111111111111"
NPI = "1234567893"
NHS = "9434765919"
AADHAAR = "234123412346"
ALL = "masking:\n  identifiers: [finance, health, india]\n"


class _Home(unittest.TestCase):
    """A home folder of its own for the key, and a project folder."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "home"
        self.root = Path(tmp.name) / "project"
        self.home.mkdir()
        self.root.mkdir()
        env = patch.dict(os.environ, {"HOME": str(self.home), "USERPROFILE": str(self.home)})
        env.start()
        self.addCleanup(env.stop)
        for name in (MASK_ENV, "AGENT_TRACE_DIR", "AGENT_STRACE_ENDPOINT", "AGENT_TRACE_NO_REDACT",
                     "AGENT_STRACE_NO_REDACT", "AGENT_TRACE_REDACT", "AGENT_STRACE_ENRICH"):
            os.environ.pop(name, None)

    def config(self, text, name=".agent-strace.yaml"):
        path = self.root / name
        path.write_bytes(text if isinstance(text, bytes) else text.encode("utf-8"))

    def masker(self, *packs, patterns=(), fixture_paths=()):
        return Masker(MaskingSettings(packs or tuple(PACKS), tuple(patterns), tuple(fixture_paths)), self.root)

    def kinds(self, text, *packs, **settings):
        """Return *text* masked, with the suffix of each tag left out."""
        masked, _ = self.masker(*packs, **settings).mask(text)
        return TAG_RE.sub(lambda tag: f"<{tag[0].split(':')[1]}>", masked)


class DetectorTests(_Home):
    def test_valid_identifiers(self):
        for kind, values in {
            "iban": (IBAN, "DE89 3704 0044 0532 0130 00", "GB82WEST12345698765432", "gb82 west 1234 5698 7654 32",
                     "FR1420041010050500013M02606", "NO9386011117947", "DE89-3704-0044-0532-0130-00"),
            "card": (CARD, "4111 1111 1111 1111", "4111-1111-1111-1111", "4222222222222",
                     "4111111111111111110", "4111 1111 1111 1111 110", "3056 930902 5904", "5555555555554444", "2223003122003222",
                     "378282246310005", "3782 822463 10005", "6011111111111117", "30569309025904", "3530111333300000", "6200000000000005",
                     "6759649826438453", "5085000000000007"),
            "aba": ("021000021", "011401533"),
            "in_pan": ("ABCPE1234F",),
            "npi": (NPI, "2123456784"),
            "nhs": (NHS, "943 476 5919", "943-476-5919"),
            "aadhaar": (AADHAAR, "2341 2341 2346", "987654321012", "555123456781", "364527819239"),
        }.items():
            for value in values:
                with self.subTest(value=value):
                    self.assertEqual(self.kinds(value), f"<{kind}>")
                    self.assertEqual(self.kinds(f'x="{value}", y'), f'x="<{kind}>", y')

    def test_a_wrong_check_digit_or_shape_is_kept(self):
        for value in (
            "DE88370400440532013000", "DE8937040044053201300", "XX89370400440532013000", "4111111111111112",
            "9111111111111111", "021000022", "991000025", "000000000", "ABCDE1234F", "abcpe1234f", "1234567890",
            "3234567893", "9434765918", "1111111111", "0000000000", "234123412347", "134123412346", "12345",
            # The check digit is right, and no card or Aadhaar number starts this way.
            "9111111111111110", "7111111111111114", "134123412342",
        ):
            with self.subTest(value=value):
                self.assertEqual(self.kinds(value), value)

    def test_one_digit_changed_is_never_valid(self):
        """Each of the checks finds every change of one digit."""
        for value, kind in ((IBAN, "iban"), (CARD, "card"), (NPI, "npi"), (NHS, "nhs"), (AADHAAR, "aadhaar")):
            for place in range(4, len(value)):
                other = value[:place] + str((int(value[place]) + 3) % 10) + value[place + 1:]
                with self.subTest(value=other):
                    self.assertNotIn(f"<{kind}>", self.kinds(other))

    def test_what_is_next_to_an_identifier(self):
        for before, after in (("", "."), ("(", ")"), ("id_", "_old"), (r"row\n", r"\n"), ("-", "-"), ("=", "&"), (":", ",")):
            with self.subTest(before=before, after=after):
                self.assertEqual(self.kinds(f"{before}{NPI}{after}"), f"{before}<npi>{after}")
        # Part of a longer word, number or decimal fraction.
        for text in (f"a{NPI}", f"a{IBAN}", "aABCPE1234F", "ABCPE1234Fa", f"{NPI}a", f"{NPI}0", f"0.{NPI}", f"{NPI}.25", f"{NPI}.05", hashlib.sha256(b"x").hexdigest()):
            with self.subTest(text=text):
                self.assertEqual(self.kinds(text), text)

    def test_neighbours_are_not_joined(self):
        self.assertEqual(self.kinds(f"{NPI} 42 {CARD} 123"), "<npi> 42 <card> 123")
        self.assertEqual(self.kinds("DE89 3704 0044 0532 0130 00 AND MORE"), "<iban> AND MORE")
        self.assertEqual(self.kinds("4111 1111 1111 1111 123"), "<card> 123")

    def test_a_group_before_a_number_does_not_hide_it(self):
        self.assertEqual(self.kinds("2027 4111 1111 1111 1111"), "2027 <card>")
        self.assertEqual(self.kinds("1001-4111-1111-1111-1111"), "1001-<card>")
        self.assertEqual(self.kinds("2024 2341 2341 2346"), "2024 <aadhaar>")
        self.assertEqual(self.kinds("111 943 476 5919"), "111 <nhs>")

    def test_where_it_is_in_a_long_text(self):
        """Numbers are looked for only in parts of the text, and each has its place in the whole."""
        rows = (
            (f"{NPI}.", "<npi>."), (f"%20{CARD}", "%20<card>"), ("v=943 476 5919;", "v=<nhs>;"),
            ("ABCPE1234F", "<in_pan>"), (f"a{NPI}", f"a{NPI}"), (f"0.{NPI}", f"0.{NPI}"), (f"{NPI}.5", f"{NPI}.5"),
            (f"{NPI}.0", "<npi>.0"), (IBAN, "<iban>"), ("2024 2341 2341 2346", "2024 <aadhaar>"),
            ("2024 2341 2341 2346x", "2024 2341 2341 2346x"),
        )
        text, expected = ("".join(f"row {row[side]} and 12-34 words\n" for row in rows) for side in (0, 1))
        self.assertEqual(self.kinds(text), expected)

    def test_how_programs_print_them(self):
        for before, after in (("", ".0"), ("", ".00 "), ("\x1b[31m", "\x1b[0m"), ("\x1b[1;31m", ""), ("%20", "%20"), ("npi%3A", "")):
            with self.subTest(before=before, after=after):
                self.assertEqual(self.kinds(f"{before}{NPI}{after}"), f"{before}<npi>{after}")
        self.assertEqual(self.kinds("943\u00a0476\u00a05919, DE89\u00a03704\u00a00044\u00a00532\u00a00130\u00a000"), "<nhs>, <iban>")
        self.assertRegex(self.masker().mask({"npi": float(NPI)})[0]["npi"], TAG_RE)

    def test_only_the_packs_asked_for(self):
        text = f"{IBAN} {NPI} {AADHAAR}"
        self.assertEqual(self.kinds(text, "finance"), f"<iban> {NPI} {AADHAAR}")
        self.assertEqual(self.kinds(text, "health"), f"{IBAN} <npi> {AADHAAR}")
        self.assertEqual(self.kinds(text, "india"), f"{IBAN} {NPI} <aadhaar>")


class MaskTests(_Home):
    def test_a_value_has_one_tag_however_it_is_written(self):
        masker = self.masker("finance")
        tags = {masker.mask(text)[0] for text in (IBAN, "DE89 3704 0044 0532 0130 00", IBAN.lower())}
        self.assertEqual(len(tags), 1)
        self.assertRegex(tags.pop(), r"^\[ID:iban:[0-9a-f]{8}\]$")
        # Another process, and another project.
        again = Masker(MaskingSettings(("finance",)), self.home).mask(IBAN)[0]
        self.assertEqual(again, masker.mask(IBAN)[0])
        self.assertNotEqual(masker.mask("GB82WEST12345698765432")[0], again)

    def test_another_key_gives_another_tag(self):
        first = self.masker().mask(NPI)[0]
        key_file().unlink()
        self.assertNotEqual(self.masker().mask(NPI)[0], first)

    def test_nested_values_keys_and_numbers(self):
        value = {"rows": [{"npi": int(NPI), "n": 3, "ok": True, "f": 1.5, "none": None}], NPI: [NPI]}
        masked, changed = self.masker().mask(value)
        tag = self.masker().mask(NPI)[0]
        self.assertTrue(changed)
        self.assertEqual(masked, {"rows": [{"npi": tag, "n": 3, "ok": True, "f": 1.5, "none": None}], tag: [tag]})

    def test_without_an_identifier_the_value_is_returned_and_no_key_is_made(self):
        value = {"command": "ls -la", "n": 12}
        masked, changed = self.masker().mask(value)
        self.assertIs(masked, value)
        self.assertFalse(changed)
        self.assertFalse(key_file().exists())

    def test_patterns(self):
        patterns = (("mrn", r"MRN[- ]?[0-9]{6}"), ("account", r"ACC-[0-9]+"))
        self.assertEqual(self.kinds("MRN 123456, ACC-9", patterns=patterns), "<mrn>, <account>")
        # A pattern wins over a pack for the same text, and overlaps leave nothing behind.
        self.assertEqual(self.kinds(NPI, patterns=(("staff", r"[0-9]{10}"),)), "<staff>")
        self.assertEqual(self.kinds(f"x {NPI}-77 y", patterns=(("staff", r"93-77"),)), "x <npi> y")

    def test_a_tag_is_not_masked_again(self):
        masker = self.masker(patterns=(("any", r"[0-9a-f]{4,}"),))
        once = masker.mask("id beef")[0]
        self.assertEqual(masker.mask(once), (once, False))

    def test_a_slow_pattern_is_stopped(self):
        masker = self.masker(patterns=(("slow", r"(a+)+$"),))
        with patch.object(identifiers, "MATCH_TIMEOUT", 0.5), self.assertRaises(MaskingError) as caught:
            masker.mask("a" * 60 + "b")
        self.assertEqual(caught.exception.code, "pattern_failed")

    def test_one_time_limit_for_all_the_texts_of_a_hook(self):
        masker = self.masker(patterns=(("mrn", "MRN[0-9]+"),))
        masker.mask("MRN1")
        left = masker._time_left
        self.assertLess(left, identifiers.MATCH_TIMEOUT)
        masker.mask("MRN2")
        self.assertLess(masker._time_left, left)
        masker._time_left = -1
        with self.assertRaises(MaskingError):
            masker.mask("MRN3")

    def test_a_long_text_takes_no_long_time(self):
        tag = self.masker().mask(NPI)[0]
        for text in ("1" * 300_000, "1 " * 150_000, "DE89 " * 60_000, "4111-" * 60_000, f"{tag} {NPI}\n" * 10_000):
            started = time.monotonic()
            self.masker().mask(text)
            with self.subTest(text=text[:5]):
                # It takes well under a second. Comparing each match with each tag took over four.
                self.assertLess(time.monotonic() - started, 3)

    def test_fixture_paths(self):
        outside = self.home / "data.csv"
        outside.write_text("x")
        folder = self.root / "tests" / "fixtures" / "deep"
        folder.mkdir(parents=True)
        masker = self.masker(fixture_paths=("tests/fixtures/**", "data/*.csv"))
        for path in ("tests/fixtures/a.csv", "./tests/fixtures/deep/a.csv", str(folder / "a.csv"), "data/a.csv"):
            with self.subTest(path=path):
                self.assertTrue(masker.is_fixture(path))
        for path in ("tests/a.csv", "data/deep/a.csv", "tests/fixtures/../../a.csv", str(outside), "", None, 3):
            with self.subTest(path=path):
                self.assertFalse(masker.is_fixture(path))
        if os.name == "posix":
            (folder / "link.csv").symlink_to(outside)
            self.assertFalse(masker.is_fixture("tests/fixtures/deep/link.csv"))
        self.assertRegex(masker.mask(NPI, fixture=True)[0], r"^\[ID:npi:[0-9a-f]{8}:fixture\]$")
        self.assertIn(masker.mask(NPI)[0][:-1], masker.mask(NPI, fixture=True)[0])


class KeyTests(_Home):
    def test_it_is_private_and_kept(self):
        key = load_key()
        self.assertEqual(len(key), 32)
        self.assertEqual(load_key(), key)
        if os.name == "posix":
            self.assertEqual(key_file().stat().st_mode & 0o777, 0o600)
            self.assertEqual(key_file().parent.stat().st_mode & 0o777, 0o700)

    def test_hooks_that_start_together_use_one_key(self):
        keys = []
        threads = [threading.Thread(target=lambda: keys.append(load_key())) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual((len(keys), len(set(keys))), (8, 1))

    def test_an_unusable_key_is_an_error_and_is_kept(self):
        key_file().parent.mkdir()
        for content in ("", "zz", "ab" * 31):
            key_file().write_text(content)
            with self.subTest(content=content), self.assertRaises(MaskingError) as caught:
                load_key()
            self.assertEqual(caught.exception.code, "key_unavailable")
            self.assertEqual(key_file().read_text(), content)

    @unittest.skipUnless(os.name == "posix", "needs symlinks")
    def test_a_symlink_is_refused(self):
        (self.home / "other").write_text("ab" * 32)
        key_file().parent.mkdir()
        key_file().symlink_to(self.home / "other")
        with self.assertRaises(MaskingError):
            load_key()


class SettingsTests(_Home):
    def load(self, text, name=".agent-strace.yaml"):
        self.config(text, name)
        return load_settings(self.root)

    def test_off_by_default(self):
        self.assertFalse(load_settings(self.root))
        for text in ("", "capture:\n  tool_output_chars: 4000\n", "masking:\n", "masking: # later\n", "masking: ~\n",
                     "masking:\n  identifiers: []\n", "# masking:\n#   identifiers: [health]\n", b"\xff not text"):
            with self.subTest(text=text):
                self.assertFalse(self.load(text))

    def test_yaml_and_json(self):
        expected = MaskingSettings(("finance", "health"), (("mrn", r"MRN\d+"), ("dob", "a: b # c")), ("tests/**", "data/*"))
        for text in (
            "masking:\n  identifiers: [health, finance]\n  patterns:\n    mrn: 'MRN\\d+'\n    dob: 'a: b # c' # note\n"
            "  fixture_paths:\n    - tests/**\n    - 'data/*'\nreview:\n  patterns: 1\n",
            "masking:\r\n    identifiers:\r\n    - finance\r\n    - health\r\n    fixture_paths: [tests/**, data/*]\r\n"
            "    patterns:\r\n        mrn: \"MRN\\d+\"\r\n        dob: 'a: b # c'\r\n",
        ):
            with self.subTest(text=text):
                self.assertEqual(self.load(text), expected)
        (self.root / ".agent-strace.yaml").unlink()
        self.assertEqual(self.load(json.dumps({"masking": {
            "identifiers": ["finance", "health"], "patterns": {"mrn": r"MRN\d+", "dob": "a: b # c"},
            "fixture_paths": ["tests/**", "data/*"],
        }}), ".agent-strace.json"), expected)

    def test_the_environment_turns_on_every_pack_and_the_file_cannot_turn_it_off(self):
        for value in ("1", "true", "YES", "on", "finance"):
            with self.subTest(value=value), patch.dict(os.environ, {MASK_ENV: value}):
                self.assertEqual(load_settings(self.root).packs, tuple(PACKS))
        with patch.dict(os.environ, {MASK_ENV: "1"}):
            settings = self.load("masking:\n  identifiers: []\n  patterns:\n    mrn: 'M[0-9]+'\n")
        self.assertEqual((settings.packs, settings.patterns), (tuple(PACKS), (("mrn", "M[0-9]+"),)))
        with patch.dict(os.environ, {MASK_ENV: "0"}):
            self.assertFalse(load_settings(self.root).packs)

    def test_settings_that_cannot_be_used_are_an_error(self):
        for text, code in (
            ("masking: {identifiers: [health]}\n", "config_unusable"),
            ("masking: on\n", "config_unusable"),
            ("masking:\n  identifier: [health]\n", "config_unusable"),
            ("masking:\n  identifiers: {a: 1}\n", "config_unusable"),
            ("masking:\n  identifiers: [health]\n  identifiers: []\n", "config_unusable"),
            ("masking:\n  patterns: 'M[0-9]+'\n", "config_unusable"),
            ("masking:\n  patterns:\n    - 'M[0-9]+'\n", "config_unusable"),
            (b"masking:\n  identifiers: [health]\n# \xff\n", "config_unusable"),
            ("masking:\n  identifiers: [health]\n".encode("utf-16"), "config_unusable"),
            ("review:\rmasking: {identifiers: [health]}\r", "config_unusable"),
            (" masking:\n   identifiers: [health]\n", "config_unusable"),
            ("\x0cmasking:\n  identifiers: [health]\n", "config_unusable"),
            ("a: 1\u2028masking:\n  identifiers: [health]\n", "config_unusable"),
            ("masking:\n  identifiers: [helth]\n", "unknown_pack"),
            ("masking:\n  patterns:\n    mrn: '('\n", "invalid_pattern"),
            ("masking:\n  patterns:\n    mrn:\n", "invalid_pattern"),
            ("masking:\n  patterns:\n    mrn: ''\n", "invalid_pattern"),
            ("masking:\n  patterns:\n    MRN: 'M'\n", "invalid_pattern"),
            ("masking:\n  patterns:\n    npi: 'M'\n", "invalid_pattern"),
            (f"masking:\n  patterns:\n    mrn: '{'a' * 201}'\n", "invalid_pattern"),
            ("masking:\n  patterns:\n" + "".join(f"    p{n}: 'M'\n" for n in range(21)), "invalid_pattern"),
        ):
            with self.subTest(text=text), self.assertRaises(MaskingError) as caught:
                self.load(text)
            self.assertEqual(caught.exception.code, code)
        (self.root / ".agent-strace.yaml").unlink()
        for text in ('{"masking": {"identifiers": ["health"]}', '{"masking": ["health"]}', '{"masking": {"patterns": ["a"]}}'):
            with self.subTest(text=text), self.assertRaises(MaskingError):
                self.load(text, ".agent-strace.json")

    def test_a_file_that_is_not_read_is_an_error(self):
        self.config("review:\n  masking: 1\n")
        self.assertFalse(load_settings(self.root))
        self.config("# masking: later\n", ".agent-strace.yml")
        self.assertFalse(load_settings(self.root))
        self.config(ALL, ".agent-strace.yml")
        with self.assertRaises(MaskingError):
            load_settings(self.root)
        self.config(ALL)
        self.assertTrue(load_settings(self.root))
        if os.name == "posix" and os.geteuid() != 0:
            (self.root / ".agent-strace.yaml").chmod(0)
            with self.assertRaises(MaskingError):
                load_settings(self.root)

    def test_an_error_does_not_repeat_the_pattern(self):
        with self.assertRaises(MaskingError) as caught:
            self.load("masking:\n  patterns:\n    mrn: '(JANE-DOE'\n")
        self.assertNotIn("JANE", str(caught.exception))


class _HookHome(_Home):
    def hook(self, event, *args, **payload):
        data = {"session_id": "s1", "cwd": str(self.root), **payload}
        err = io.StringIO()
        with patch.object(sys, "stdin", io.StringIO(json.dumps(data))), contextlib.redirect_stderr(err), \
                contextlib.redirect_stdout(io.StringIO()):
            hook_main([*args, event])
        return err.getvalue()

    def result(self, response, *, tool="Bash", tool_input=None, **payload):
        err = self.hook("post-tool", tool_name=tool, tool_input=tool_input or {"command": "cat"},
                        tool_response=response, **payload)
        return self.events()[-1].data, err

    def store(self):
        return TraceStore(str(self.root / ".agent-traces"))

    def events(self):
        return self.store().load_events("s1")

    def stored(self):
        return (self.root / ".agent-traces" / "s1" / "events.ndjson").read_text(encoding="utf-8")


class HookTests(_HookHome):
    def test_nothing_changes_when_it_is_off(self):
        self.hook("session-start", source="startup")
        data, err = self.result({"stdout": NPI, "n": int(NPI)})
        self.assertEqual(json.loads(data["result"]), {"stdout": NPI, "n": int(NPI)})
        self.assertEqual(err, "")
        self.assertNotIn("masking", self.stored())
        self.assertFalse(key_file().exists())
        report = assess_session(self.store(), "s1", self.store().load_meta("s1"), self.events(), load_capture_matrix())
        self.assertIsNone(report.masking)
        self.assertNotIn("masking", report.to_dict())

    def test_a_hook_loads_nothing_for_it_when_it_is_off(self):
        code = "import sys; from agent_trace.hooks import hook_main; hook_main(['pre-tool']); print('agent_trace.identifiers' in sys.modules)"
        env = {**os.environ, "PYTHONPATH": str(Path(identifiers.__file__).parents[1])}
        payload = json.dumps({"session_id": "s1", "cwd": str(self.root), "tool_name": "Bash", "tool_input": {}})
        for text, loaded in (("capture:\n  tool_output_chars: 300\n", "False"), (ALL, "True")):
            self.config(text)
            done = subprocess.run([sys.executable, "-c", code], input=payload, env=env, capture_output=True, text=True)
            self.assertEqual(done.stdout.strip(), loaded, done.stderr)

    def test_an_agent_in_a_folder_below_the_config(self):
        self.config(ALL + "  fixture_paths: [pkg/fixtures/**]\n")
        folder = self.root / "pkg"
        folder.mkdir()
        read = {"tool": "Read", "tool_input": {"file_path": "fixtures/a.csv"}, "cwd": str(folder)}
        with patch.dict(os.environ, {"AGENT_TRACE_DIR": str(self.root / ".agent-traces")}):
            # Without a repository, nothing says that the folder above belongs to the project.
            self.assertEqual(self.result(NPI, **read)[0]["result"], NPI)
            (self.root / ".git").mkdir()
            self.assertRegex(self.result(NPI, **read)[0]["result"], r"^\[ID:npi:[0-9a-f]{8}:fixture\]$")
            self.config("masking:\n  identifiers: [nope]\n")
            self.assertEqual(self.result(NPI, **read)[0]["masking_error"], "unknown_pack")

    def test_the_names_of_files_and_reasons_are_masked(self):
        from agent_trace.hooks import _HOOK_MASKER, _write_event
        from agent_trace.models import EventType, TraceEvent

        blob = "1234567893" * 4
        token = _HOOK_MASKER.set(self.masker(patterns=(("six", "[0-9]{6}"),)))
        try:
            self.hook("pre-tool", tool_name="Bash", tool_input={})
            _write_event(self.store(), "s1", TraceEvent(event_type=EventType.TOOL_CALL, session_id="s1", data={
                "tool_name": "Bash", "reason": NPI, "code_state": {"base": blob, "files": [{"path": f"p/{NPI}.txt", "blob": blob}]},
                "working_tree": {"version": 1, "changes": [{"path": f"p/{NPI}.txt", "status": "added"}]},
            }))
        finally:
            _HOOK_MASKER.reset(token)
        data = self.events()[-1].data
        self.assertRegex(data["reason"], TAG_RE)
        self.assertEqual((data["code_state"]["base"], data["code_state"]["files"][0]["blob"]), (blob, blob))
        for entry in (data["code_state"]["files"][0], data["working_tree"]["changes"][0]):
            self.assertRegex(entry["path"], r"^p/\[ID:npi:[0-9a-f]{8}\]\.txt$")

    def _write(self, data, **masker):
        """Write an event with *data* as a hook does, and return what is stored."""
        from agent_trace.hooks import _HOOK_MASKER, _write_event
        from agent_trace.models import EventType, TraceEvent

        token = _HOOK_MASKER.set(self.masker(**masker))
        try:
            self.hook("pre-tool", tool_name="Bash", tool_input={})
            with contextlib.redirect_stderr(io.StringIO()):
                _write_event(self.store(), "s1", TraceEvent(EventType.TOOL_CALL, session_id="s1", data=data))
        finally:
            _HOOK_MASKER.reset(token)
        return self.events()[-1].data

    def test_the_links_to_a_file_are_masked(self):
        change = {"path": "patients/a.json", "links": [f"current/{NPI}.json", "b.json"], "added": 3, "removed": 0}
        data = self._write({"tool_name": "Bash", "reason": NPI, "working_tree": {
            "version": 1, "changes": [{"path": f"{NHS}.txt"}], "since_start": [change],
        }})
        tree = data["working_tree"]
        self.assertRegex(tree["changes"][0]["path"], r"^\[ID:nhs:[0-9a-f]{8}\]\.txt$")
        self.assertRegex(tree["since_start"][0]["links"][0], r"^current/\[ID:npi:[0-9a-f]{8}\]\.json$")
        self.assertEqual({**tree["since_start"][0], "links": change["links"]}, change)
        self.assertEqual(tree["since_start"][0]["links"][1], "b.json")
        self.assertRegex(data["reason"], TAG_RE)

    def test_many_names_need_one_process_for_the_patterns(self):
        files = [{"path": f"p/MRN{number}.txt", "deleted": True} for number in range(150)]
        runs = []
        run = subprocess.run
        with patch.object(subprocess, "run", lambda *args, **kwargs: runs.append(args) or run(*args, **kwargs)):
            data = self._write(
                {"tool_name": "Bash", "code_state": {"version": 1, "files": files}},
                patterns=(("mrn", "MRN[0-9]+"),),
            )
        self.assertNotIn("masking_error", data)
        self.assertEqual(sum("mask_match.py" in args[0][-1] for args in runs), 1)
        self.assertEqual(len({entry["path"] for entry in data["code_state"]["files"]}), 150)
        for entry in data["code_state"]["files"]:
            self.assertRegex(entry["path"], r"^p/\[ID:mrn:[0-9a-f]{8}\]\.txt$")

    def test_the_variable_alone_turns_it_on(self):
        with patch.dict(os.environ, {MASK_ENV: "1"}):
            self.hook("user-prompt", prompt=f"for {IBAN}")
        self.assertRegex(self.events()[-1].data["prompt"], r"^for \[ID:iban:[0-9a-f]{8}\]$")

    def test_a_json_config_turns_it_on(self):
        self.config(json.dumps({"masking": {"identifiers": ["health"]}}), ".agent-strace.json")
        self.hook("user-prompt", prompt=f"for {NPI}")
        self.assertRegex(self.events()[-1].data["prompt"], r"^for \[ID:npi:[0-9a-f]{8}\]$")

    def test_a_config_that_the_hook_cannot_read_drops_the_content(self):
        self.config(ALL)
        read_bytes = Path.read_bytes

        def refuse(path):
            if path.name == ".agent-strace.yaml":
                raise PermissionError(13, "denied")
            return read_bytes(path)

        with patch.object(Path, "read_bytes", refuse), \
                patch("agent_trace.identifiers.read_config", lambda root: None):
            err = self.hook("user-prompt", prompt=NPI)
        self.assertIn("content not recorded", err)
        self.assertEqual(self.events()[-1].data, {"prompt": OMITTED, "masking_error": "config_unusable"})
        self.assertNotIn(NPI, self.stored())

    def test_a_failure_after_the_digest_of_a_file_drops_it(self):
        self.config(ALL)
        key_file().parent.mkdir()
        key_file().write_text("broken")
        # The content needs no key, so its digest is taken. The path needs one.
        data, _ = self.result("id,none\n", tool="Read", tool_input={"file_path": str(self.root / f"{NPI}.csv")})
        self.assertEqual(data["masking_error"], "key_unavailable")
        self.assertEqual(data["result"], OMITTED)
        self.assertNotIn("sha256", json.dumps(data))
        self.assertNotIn(NPI, self.stored())

    def test_every_event_with_content_is_masked(self):
        self.config(ALL)
        text = f"for {IBAN}"
        self.hook("session-start", source="startup")
        self.hook("user-prompt", prompt=text)
        self.hook("pre-tool", tool_name="Bash", tool_input={"command": f"grep {NPI} x", "n": int(NPI)}, tool_use_id=NPI)
        self.hook("post-tool", tool_name="Bash", tool_input={}, tool_response={"stdout": text}, tool_use_id=NPI)
        self.hook("post-tool-failure", tool_name="Bash", tool_input={}, error=text)
        self.hook("file-write", file_path="a.py", edits=[{"old_string": text, "new_string": CARD}])
        self.hook("subagent-stop", "--provider", "codex", last_assistant_message=text)
        self.hook("stop", last_assistant_message=text)
        events = self.events()
        self.assertEqual(
            [event.event_type.value for event in events],
            ["session_start", "user_prompt", "tool_call", "tool_result", "error", "file_write", "subagent_stop",
             "assistant_response"],
        )
        self.assertNotIn(IBAN, self.stored())
        self.assertNotIn(CARD, self.stored())
        for event in events[1:]:
            with self.subTest(event=event.event_type.value):
                self.assertRegex(json.dumps(event.data), TAG_RE)
        # An ID of the agent stays, so that calls and results still pair.
        self.assertEqual(events[2].data["tool_use_id"], NPI)
        self.assertEqual(events[3].parent_id, events[2].event_id)
        self.assertEqual(
            {key: value for key, value in events[0].data.items() if key.startswith("masking")},
            {"masking": "on", "masking_identifiers": ["finance", "health", "india"], "masking_patterns": 0},
        )

    def test_a_secret_with_digits_is_redacted_whole(self):
        """Masking first would put a tag inside the token, and its end would no longer look like a secret."""
        self.config("masking:\n  identifiers: [health]\n")
        token = f"xoxb-{NPI}-{NPI}-abcdefABCDEF123456abcdef"
        self.hook("user-prompt", prompt=f"use {token}")
        self.assertEqual(self.events()[-1].data["prompt"], "use [REDACTED:slack-token]")
        self.assertTrue(self.events()[-1].redacted)
        self.assertNotIn("abcdefABCDEF", self.stored())
        data, _ = self.result(f"use {token}")
        self.assertEqual(data["result"], "use [REDACTED:slack-token]")

    def test_a_result_is_masked_before_it_is_cut_and_hashed(self):
        self.config(ALL + "  patterns:\n    chars: '[0-9]{3,}'\n")
        for lead in range(560, 600, 3):
            output = "x" * lead + " " + IBAN + " " + "y" * 3000
            data, _ = self.result(output)
            with self.subTest(lead=lead):
                whole = Masker(load_settings(self.root)).mask(output)[0]
                self.assertEqual(data["output_sha256"], hashlib.sha256(whole.encode()).hexdigest())
                self.assertEqual(data["output_chars"], len(whole))
                self.assertNotIn("DE89", data["result"])
                self.assertLessEqual(len(data["result"]), 1000)
                # The marker of the cut is not output.
                self.assertRegex(data["result"], r"\(\d+ characters cut\)")

    def test_a_cut_test_result_keeps_its_counts_unless_its_content_is_dropped(self):
        output = f"{NPI}\n" + "x\n" * 1000 + "212 passed in 4.10s\n" + "x\n" * 1000
        self.config(ALL)
        data, _ = self.result(output, tool_input={"command": "pytest"})
        self.assertRegex(data["result"], TAG_RE)
        self.assertEqual(data["output_counts"],
                         {"found": 1, "summaries": [{"runner": "pytest", "counts": {"passed": 212}}]})
        self.config("masking:\n  identifiers: [nope]\n")
        data, _ = self.result(output, tool_input={"command": "pytest"})
        self.assertEqual((data["result"], data["masking_error"]), (OMITTED, "unknown_pack"))
        self.assertNotIn("output_counts", data)

    def test_no_digest_of_a_file_with_an_identifier(self):
        self.config(ALL)
        read = {"tool": "Read", "tool_input": {"file_path": str(self.root / "a.csv")}}
        data, _ = self.result(f"id,{NPI}\n", **read)
        self.assertNotIn("sha256", data["read"])
        data, _ = self.result("id,none\n", **read)
        self.assertEqual(data["read"]["sha256"], hashlib.sha256(b"id,none\n").hexdigest())

    def test_fixture_reads_are_labelled(self):
        self.config(ALL + "  fixture_paths: [fixtures/**]\n")
        data, _ = self.result(NPI, tool="Read", tool_input={"file_path": "fixtures/a.csv"})
        self.assertRegex(data["result"], r"^\[ID:npi:[0-9a-f]{8}:fixture\]$")
        for tool, tool_input in (("Read", {"file_path": "a.csv"}), ("Bash", {"command": "cat fixtures/a.csv"})):
            data, _ = self.result(NPI, tool=tool, tool_input=tool_input)
            self.assertRegex(data["result"], r"^\[ID:npi:[0-9a-f]{8}\]$")

    def test_settings_that_cannot_be_used_drop_the_content(self):
        self.config("masking:\n  patterns:\n    mrn: '('\n")
        self.hook("session-start", source="startup")
        err = self.hook("user-prompt", prompt=f"for {IBAN}")
        self.assertIn("content not recorded: masking.patterns: pattern 1", err)
        self.assertEqual(self.events()[-1].data, {"prompt": OMITTED, "masking_error": "invalid_pattern"})
        data, _ = self.result("x" * 1500 + IBAN, tool="Read", tool_input={"file_path": "a.csv"}, tool_use_id="t1")
        self.assertEqual(data["masking_error"], "invalid_pattern")
        self.assertEqual((data["tool_name"], data["tool_use_id"], data["result"]), ("Read", "t1", OMITTED))
        self.assertNotIn("sha256", json.dumps(data))
        self.assertEqual(self.events()[0].data["masking"], "error")
        self.assertNotIn("DE89", self.stored())
        self.assertNotIn("capture", data)

    def test_a_pattern_or_a_key_that_fails_drops_the_content(self):
        self.config("masking:\n  identifiers: [health]\n  patterns:\n    slow: '(z+)+$'\n")
        with patch.object(identifiers, "MATCH_TIMEOUT", 0.5):
            data, _ = self.result("z" * 60 + "b " + NPI)
        self.assertEqual((data["result"], data["masking_error"]), (OMITTED, "pattern_failed"))
        self.config("masking:\n  identifiers: [health]\n")
        key_file().parent.mkdir(exist_ok=True)
        key_file().write_text("broken")
        self.hook("user-prompt", prompt=NPI)
        self.assertEqual(self.events()[-1].data, {"prompt": OMITTED, "masking_error": "key_unavailable"})
        # Content with nothing to mask needs no key.
        self.hook("user-prompt", prompt="hello")
        self.assertEqual(self.events()[-1].data, {"prompt": "hello"})
        self.assertNotIn(NPI, self.stored())

    def test_it_works_without_redaction_and_in_metadata_only_mode(self):
        self.config(ALL)
        with patch.dict(os.environ, {"AGENT_TRACE_NO_REDACT": "1"}):
            data, _ = self.result({"stdout": NPI, "key": "sk-proj-abcdefghijklmnopqrstuvwx"})
        self.assertRegex(data["result"], TAG_RE)
        self.assertIn("sk-proj-", data["result"])
        self.hook("session-start", "--metadata-only", source="startup")
        self.assertNotIn("masking", self.events()[-1].data)
        err = self.hook("post-tool", "--metadata-only", tool_name="Read", tool_input={"file_path": "a"}, tool_response=NPI)
        data = self.events()[-1].data
        self.assertEqual((data["result"], err), (OMITTED, ""))
        self.assertNotIn("sha256", data["read"])

    def test_a_remote_collector_gets_masked_events(self):
        self.config(ALL)
        sent = []
        with patch.dict(os.environ, {"AGENT_STRACE_ENDPOINT": "http://127.0.0.1:9"}), \
                patch("agent_trace.server.send_event_to_endpoint", lambda event, endpoint: sent.append(event.to_json())), \
                patch("agent_trace.server.send_session_meta_to_endpoint", lambda meta, endpoint: None):
            self.hook("user-prompt", prompt=NPI)
        self.assertEqual(len(sent), 1)
        self.assertRegex(sent[0], TAG_RE)
        self.assertNotIn(NPI, sent[0])

    def test_health_reports_it(self):
        self.config(ALL + "  patterns:\n    mrn: 'MRN[0-9]+'\n")
        self.hook("session-start", source="startup")
        self.hook("user-prompt", prompt=NPI)
        self.config("masking:\n  identifiers: [nope]\n")
        self.hook("user-prompt", prompt=NPI)
        report = assess_session(self.store(), "s1", self.store().load_meta("s1"), self.events(), load_capture_matrix())
        self.assertEqual(report.to_dict()["masking"], {
            "mode": "on", "identifiers": ["finance", "health", "india"], "pattern_count": 1,
            "masked_event_count": 1, "dropped_event_count": 1,
        })
        out = io.StringIO()
        format_health_text(report, out)
        self.assertIn("Masking:   on at session start (finance, health, india, 1 pattern), tags in 1 event, content of 1 dropped\n", out.getvalue())
        live = io.StringIO()
        format_live_capture_text(inspect_live_capture(str(self.root / ".agent-traces"), "claude"), live)
        self.assertIn("Identifier masking: on at session start (finance, health, india, 1 pattern), tags in 1 event", live.getvalue())
        self.hook("session-start", source="resume")
        report = assess_session(self.store(), "s1", self.store().load_meta("s1"), self.events(), load_capture_matrix())
        self.assertEqual(report.masking.mode, "mixed")

    def test_the_review_reports_it(self):
        for text, told in (("", None), (ALL, "on")):
            self.config(text)
            self.hook("session-start", source="startup")
            matrix = load_capture_matrix()
            events = self.events()
            session = reviewability._Session(
                "s1", "explicit", self.store().load_meta("s1"), events[-1:], "claude", matrix.entry("claude"))
            finding = reviewability.assess_evidence([session], self.store(), matrix)
            with self.subTest(text=text):
                self.assertEqual(finding.facts["sessions"][0].get("masking"), told)
                self.assertEqual("Identifier masking on at the start of 1 of 1 session." in finding.detail, told == "on")


class EnrichmentTests(_HookHome):
    """An agent's own transcript is not masked, so its text is not added to a masked session."""

    def test_only_metadata_is_added(self):
        from agent_trace.agent_transcript_import import _redaction_policy

        self.hook("session-start", source="startup")
        policy = _redaction_policy(self.store(), self.store().load_meta("s1"), self.events())
        self.assertFalse(policy[0])
        self.config(ALL)
        self.hook("session-start", source="resume")
        metadata_only, _, mode, note = _redaction_policy(self.store(), self.store().load_meta("s1"), self.events())
        self.assertEqual((metadata_only, mode), (True, "on"))
        self.assertIn("masks identifiers", note)


class MaskTagTests(_Home):
    def run_tag(self, value, stdin=""):
        out, err = io.StringIO(), io.StringIO()
        before = os.getcwd()
        os.chdir(self.root)
        try:
            with patch.object(sys, "stdin", io.StringIO(stdin)), contextlib.redirect_stdout(out), \
                    contextlib.redirect_stderr(err):
                code = identifiers.cmd_mask_tag(argparse.Namespace(value=value))
        finally:
            os.chdir(before)
        return code, out.getvalue(), err.getvalue()

    def test_it_prints_the_tag_of_the_trace(self):
        self.config(ALL + "  patterns:\n    mrn: 'MRN [0-9]+'\n")
        for value in (IBAN, NPI, NHS, "MRN 77"):
            tag = Masker(load_settings(self.root)).mask(value)[0]
            with self.subTest(value=value):
                self.assertEqual(self.run_tag(value), (0, tag + "\n", ""))
                self.assertEqual(self.run_tag("-", value + "\n"), (0, tag + "\n", ""))

    def test_it_never_repeats_the_value(self):
        self.assertEqual(self.run_tag(NPI)[0], 1)
        self.config(ALL)
        code, out, err = self.run_tag(NPI)
        self.assertEqual((code, out), (1, ""))
        self.assertIn("no masking key", err)
        self.assertFalse(key_file().exists())
        load_key()
        for value in ("hello", f"{NPI} x", f"{NPI} {NPI}", ""):
            code, out, err = self.run_tag(value)
            with self.subTest(value=value):
                self.assertEqual((code, out), (1, ""))
                self.assertNotIn(NPI, err)

    def test_the_command(self):
        self.config(ALL)
        load_key()
        env = {**os.environ, "PYTHONPATH": str(Path(identifiers.__file__).parents[1])}
        done = subprocess.run(
            [sys.executable, "-m", "agent_trace.cli", "mask-tag", IBAN],
            cwd=self.root, env=env, capture_output=True, text=True,
        )
        self.assertEqual((done.returncode, done.stdout), (0, Masker(load_settings(self.root)).mask(IBAN)[0] + "\n"), done.stderr)


if __name__ == "__main__":
    unittest.main()
