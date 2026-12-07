from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
import zipfile

from tests.helpers import SORTER, make_log_zip


def run_sorter(*args, cwd):
    return subprocess.run([sys.executable, SORTER, *args], cwd=cwd,
                          capture_output=True, text=True)


class SorterTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = self.tmp.name
        self.zip = make_log_zip(os.path.join(self.d, "TJS1.zip"))
        self.out = os.path.join(self.d, "TJS1 - Formatted Logs")

    def tearDown(self):
        self.tmp.cleanup()

    def test_buckets_sorting_and_cleanup(self):
        r = run_sorter("TJS1.zip", cwd=self.d)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        java = sorted(os.listdir(os.path.join(self.out, "Java Backend Logs")))
        self.assertEqual(len(java), 2)
        # Same timestamp: Request sorts before Response.
        self.assertTrue(java[0].startswith("1.API Request"), java)
        self.assertTrue(java[1].startswith("2.API Response"), java)
        self.assertEqual(len(os.listdir(os.path.join(self.out, "JS Node Logs"))), 1)
        lh = os.listdir(os.path.join(self.out, "LH Logs"))
        self.assertEqual(len(lh), 1)
        self.assertTrue(lh[0].endswith(".xml"))
        self.assertFalse(os.path.exists(os.path.join(self.d, "TJS1 - Extracted")))

    def test_zip_name_without_extension(self):
        r = run_sorter("TJS1", cwd=self.d)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(os.path.isdir(self.out))

    def test_refuses_to_clear_foreign_output_folder(self):
        mine = os.path.join(self.d, "important")
        os.makedirs(mine)
        open(os.path.join(mine, "notes.txt"), "w").write("keep")
        r = run_sorter("TJS1.zip", "--output-dir", "important", cwd=self.d)
        self.assertEqual(r.returncode, 2)
        self.assertIn("Refusing to clear", r.stdout)
        self.assertEqual(os.listdir(mine), ["notes.txt"])

    def test_reruns_on_its_own_output(self):
        self.assertEqual(run_sorter("TJS1.zip", cwd=self.d).returncode, 0)
        r = run_sorter("TJS1.zip", cwd=self.d)
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("Clearing existing output folder", r.stdout)

    def test_accepts_output_from_old_version_without_marker(self):
        os.makedirs(os.path.join(self.out, "Java Backend Logs"))
        open(os.path.join(self.out, "Java Backend Logs", "1.x.json"), "w").write("{}")
        self.assertEqual(run_sorter("TJS1.zip", cwd=self.d).returncode, 0)

    def test_refuses_output_folder_containing_source(self):
        os.makedirs(os.path.join(self.d, "src", "in"))
        os.rename(self.zip, os.path.join(self.d, "src", "in", "TJS1.zip"))
        r = run_sorter("src/in/TJS1.zip", "--output-dir", "src", cwd=self.d)
        self.assertEqual(r.returncode, 2)
        self.assertTrue(os.path.exists(os.path.join(self.d, "src", "in", "TJS1.zip")))

    def test_foreign_extract_folder_refused_before_output_is_touched(self):
        self.assertEqual(run_sorter("TJS1.zip", cwd=self.d).returncode, 0)
        before = sorted(os.listdir(self.out))
        mine = os.path.join(self.d, "mine")
        os.makedirs(mine)
        open(os.path.join(mine, "a.txt"), "w").write("keep")
        r = run_sorter("TJS1.zip", "--extract-dir", "mine", cwd=self.d)
        self.assertEqual(r.returncode, 2)
        self.assertEqual(os.listdir(mine), ["a.txt"])
        self.assertEqual(sorted(os.listdir(self.out)), before)

    def test_unknown_logs_are_numbered_not_overwritten(self):
        with zipfile.ZipFile(os.path.join(self.d, "U.zip"), "w") as zf:
            zf.writestr("a/x.txt", "one")
            zf.writestr("b/x.txt", "two")
        self.assertEqual(run_sorter("U.zip", cwd=self.d).returncode, 0)
        files = sorted(os.listdir(os.path.join(self.d, "U - Formatted Logs", "_Unknown Logs")))
        self.assertEqual(files, ["1.x.txt", "2.x.txt"])

    def test_zip_slip_entry_is_skipped(self):
        with zipfile.ZipFile(os.path.join(self.d, "E.zip"), "w") as zf:
            zf.writestr("../evil.txt", "x")
            zf.writestr("ok/API Request-a/:1:2026-03-19_11:20:11.344.txt", "{}")
        r = run_sorter("E.zip", "--keep-extracted", cwd=self.d)
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("unsafe zip entry", r.stdout)
        self.assertFalse(os.path.exists(os.path.join(os.path.dirname(self.d), "evil.txt")))

    def test_zip_output_leaves_out_marker(self):
        self.assertEqual(run_sorter("TJS1.zip", "--zip-output", cwd=self.d).returncode, 0)
        with zipfile.ZipFile(self.out + ".zip") as zf:
            self.assertFalse(any("created_by" in n for n in zf.namelist()))


if __name__ == "__main__":
    unittest.main()
