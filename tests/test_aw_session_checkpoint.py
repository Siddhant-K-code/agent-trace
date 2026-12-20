"""Tests for verifying and writing gh-aw aw_session checkpoints."""

import json
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from agent_trace.aw_session_checkpoint import (  # noqa: E402
    ABSENT,
    INVALID,
    VALID,
    checkpoint_line,
    verify,
)

FIXTURES = Path(__file__).parent / "fixtures" / "aw_session"
_HEADER = (
    b'{"data":{"version":1},"provenance":{"component":"collector","index":0,'
    b'"path":"usage/aw_session.jsonl","phase":"conclusion"},"type":"session.format"}\n'
)


class TestVectors(unittest.TestCase):
    def test_published_vectors(self):
        vectors = json.loads((FIXTURES / "session-checkpoint-vectors.json").read_text("utf-8"))
        self.assertEqual(vectors["version"], 1)
        for vector in vectors["vectors"]:
            with self.subTest(vector=vector["id"]):
                prefix = vector["prefix"].encode("utf-8")
                self.assertEqual(len(prefix), vector["byteLength"])
                line = checkpoint_line(prefix, vector["eventCount"])
                self.assertEqual(json.loads(line)["data"]["digest"], vector["digest"])
                result = verify(prefix + line)
                self.assertEqual(result.state, VALID, result.reason)
                self.assertEqual(result.digest, vector["digest"])
                self.assertEqual(result.event_count, vector["eventCount"])

    def test_line_matches_the_specification_example(self):
        self.assertEqual(
            checkpoint_line(_HEADER, 1),
            b'{"data":{"algorithm":"sha256","digest":"cbb35da31a8a8406a9eef5fb071e776a76e0a9326ec68ecb'
            b'25919ce8c377c2f9","eventCount":1,"version":1},"provenance":{"component":"collector",'
            b'"index":1,"path":"usage/aw_session.jsonl","phase":"conclusion"},'
            b'"type":"session.checkpoint"}\n',
        )


class TestVerify(unittest.TestCase):
    def test_newer_checkpoint_is_distinct_but_never_verified(self):
        line = checkpoint_line(_HEADER, 1)
        for version, newer in ((b"0", False), (b"2", True), (b"true", False), (b'2,"version":2', False)):
            with self.subTest(version=version):
                result = verify(_HEADER + line.replace(b'"version":1', b'"version":' + version))
                self.assertEqual(result.state, INVALID)
                self.assertIs(result.newer_version, newer)
        self.assertFalse(verify(_HEADER + line).newer_version)

    def test_no_checkpoint_is_absent(self):
        self.assertEqual(verify(b"").state, ABSENT)
        self.assertEqual(verify(_HEADER).state, ABSENT)
        # Without a checkpoint nothing is checked, so a bad line is the reader's concern.
        self.assertEqual(verify(_HEADER + b"not json\n\n").state, ABSENT)

    def test_a_checkpoint_type_inside_data_is_not_a_checkpoint(self):
        line = b'{"type":"user.message","data":{"type":"session.checkpoint"}}\n'
        self.assertEqual(verify(_HEADER + line).state, ABSENT)

    def test_invalid_utf8_before_the_checkpoint(self):
        prefix = _HEADER + b'{"type":"user.message","data":{"content":"\xff"}}\n'
        result = verify(prefix + checkpoint_line(prefix, 2))
        self.assertEqual(result.state, INVALID)
        self.assertEqual(result.reason, "line 2 is not valid UTF-8 JSON")

    def test_a_line_that_is_not_a_record(self):
        for line, number in ((b"[1, 2]\n", 2), (b'{"type":"x"}\n', 2), (b'{"data":{}}\n', 2)):
            with self.subTest(line=line):
                prefix = _HEADER + line
                result = verify(prefix + checkpoint_line(prefix, 2))
                self.assertEqual(result.state, INVALID)
                self.assertEqual(
                    result.reason,
                    f"line {number} is not a record with a nonempty string type and object data",
                )

    def test_nan_and_an_empty_type_are_not_records(self):
        for line in (b'{"type":"x","data":{"v":NaN}}\n', b'{"type":"","data":{}}\n'):
            with self.subTest(line=line):
                prefix = _HEADER + line
                result = verify(prefix + checkpoint_line(prefix, 2))
                self.assertEqual(result.state, INVALID)

    def test_a_large_event_count_is_out_of_range(self):
        line = checkpoint_line(_HEADER, 1).replace(b'"eventCount":1', b'"eventCount":9007199254740992')
        line = line.replace(b'"index":1', b'"index":9007199254740992')
        result = verify(_HEADER + line)
        self.assertEqual(result.state, INVALID)
        self.assertEqual(result.reason, "the checkpoint eventCount is not a whole number in range")

    def test_a_fractional_event_count_is_refused(self):
        line = checkpoint_line(_HEADER, 1).replace(b'"eventCount":1', b'"eventCount":1.0')
        result = verify(_HEADER + line)
        self.assertEqual(result.state, INVALID)
        self.assertEqual(result.reason, "the checkpoint eventCount is not a whole number in range")


if __name__ == "__main__":
    unittest.main()
