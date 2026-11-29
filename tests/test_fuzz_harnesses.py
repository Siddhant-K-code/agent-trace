"""Replay the fuzz seed corpus through each harness in fuzz/, without atheris.

This keeps the harnesses working as the code they fuzz changes. Fuzzing
itself runs in .github/workflows/fuzz.yml.
"""

import importlib
import re
import sys
import unittest
from pathlib import Path

FUZZ_DIR = Path(__file__).resolve().parent.parent / "fuzz"
CORPUS_DIR = FUZZ_DIR / "corpus"
# Each harness and the corpus directory it starts from.
HARNESSES = {
    "fuzz_store_events": "trace",
    "fuzz_validate_trace": "trace",
    "fuzz_redact": "redact",
    "fuzz_shell_split": "shell_split",
}
HELPERS = ("trace_input",)
WORKFLOW = FUZZ_DIR.parent / ".github" / "workflows" / "fuzz.yml"


class TestFuzzHarnesses(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, str(FUZZ_DIR))
        try:
            cls.harnesses = {name: importlib.import_module(name) for name in HARNESSES}
        finally:
            sys.path.remove(str(FUZZ_DIR))

    @classmethod
    def tearDownClass(cls):
        for name in (*HARNESSES, *HELPERS):
            sys.modules.pop(name, None)

    def test_every_harness_is_replayed(self):
        found = {path.stem for path in FUZZ_DIR.glob("fuzz_*.py")}
        self.assertEqual(found, set(HARNESSES))

    def test_ci_fuzzes_every_harness_from_its_corpus(self):
        workflow = WORKFLOW.read_text()
        matrix = dict(re.findall(r"- harness: (\S+)\n\s+corpus: (\S+)", workflow))
        self.assertEqual(matrix, HARNESSES)
        self.assertIn("pip install --require-hashes -r .github/requirements/fuzz.txt", workflow)

    def test_the_seed_corpus_passes_every_harness(self):
        for name, corpus in HARNESSES.items():
            seeds = sorted(path for path in (CORPUS_DIR / corpus).iterdir() if path.is_file())
            self.assertTrue(seeds, f"{corpus} has no seeds")
            for seed in seeds:
                with self.subTest(harness=name, seed=seed.name):
                    self.harnesses[name].test_one_input(seed.read_bytes())

    def test_the_harnesses_import_atheris_only_to_fuzz(self):
        self.assertNotIn("atheris", sys.modules)


if __name__ == "__main__":
    unittest.main()
