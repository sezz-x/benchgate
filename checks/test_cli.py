"""Acceptance checks. Run from the project root with python -m unittest discover -s checks -v."""
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / 'benchgate.py'


class CommandTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory(prefix="sample data ")
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def invoke(self, code, *args):
        self.assertTrue(APP.is_file(), f"Build {APP.name} before running acceptance checks")
        result = subprocess.run(
            [sys.executable, str(APP), *map(str, args)],
            cwd=ROOT, capture_output=True, text=True, timeout=5, check=False,
        )
        self.assertEqual(result.returncode, code, result.stderr or result.stdout)
        self.assertNotIn("Traceback", result.stderr)
        if code == 2:
            self.assertTrue(result.stderr.strip(), "Explain input errors on stderr")
            self.assertFalse(result.stdout.strip(), "No partial report for invalid data")
        return result.stdout

    def test_missing_file(self):
        self.invoke(2, self.folder / "no.csv", "examples/candidate.csv")

    def compare(self, before, after, code):
        paths = [self.folder / name for name in ("before.csv", "after.csv")]
        for file, rows in zip(paths, (before, after)):
            file.write_text("metric,value,direction\n" + rows, encoding="utf-8-sig")
        out = self.invoke(code, *paths, "--json")
        if code != 2:
            return json.loads(out)["regressions"]

    def test_shuffled_rows(self):
        result = self.invoke(1, "examples/baseline.csv", "examples/candidate.csv", "--json")
        self.assertEqual(json.loads(result)["regressions"], ["latency_ms"])

    def test_human_report(self):
        result = self.invoke(1, "examples/baseline.csv", "examples/candidate.csv")
        for part in ("latency_ms", "106", "FAIL", "PASS"):
            self.assertIn(part, result)

    def test_exact_boundary_passes(self):
        before = "cost,0.1,lower\nfps,20,higher\n"
        after = "cost,0.105,lower\nfps,19,higher\n"
        self.assertEqual(self.compare(before, after, 0), [])

    def test_round_after_decision(self):
        before = "z,100,higher\na,100,lower\n"
        after = "z,94.9999,higher\na,105.0001,lower\n"
        self.assertEqual(self.compare(before, after, 1), ["a", "z"])

    def test_large_improvements_pass(self):
        self.assertEqual(self.compare("x,10,higher\ny,10,lower", "y,1,lower\nx,20,higher", 0), [])

    def test_invalid_measurements(self):
        for bad in ("0", "-3", "NaN", "Infinity", "oops", ""):
            with self.subTest(value=bad):
                self.compare("x,10,lower", f"x,{bad},lower", 2)

    def test_duplicate_or_mismatched_rows(self):
        for bad in ("x,5,lower\nx,6,lower", "y,5,lower", "x,5,higher", "", "x,12,lower\ny,1,lower"):
            with self.subTest(rows=bad):
                self.compare("x,10,lower", bad, 2)
