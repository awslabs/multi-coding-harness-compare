# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The test agent review reads the harness's tests from the snapshot the re-run tested."""
import tempfile
import unittest
from pathlib import Path

from arena.worker import _reviewed_test_files


class ReviewedTestFiles(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.development = self.tmp / "development"
        self.tested = self.tmp / "tested"
        for snapshot in (self.development, self.tested):
            (snapshot / "tests").mkdir(parents=True)
        # The candidate's own suite exists before the test stage; the scored tests
        # are written during it, so only the tested snapshot has them.
        (self.development / "tests/test_workflow.py").write_text("def test_own(): pass\n")
        (self.tested / "tests/test_workflow.py").write_text("def test_own(): pass\n")
        (self.tested / "tests/test_approved.py").write_text("def test_a1(): assert 1\n")
        self.run = {"artifacts": {"snapshot": str(self.development),
                                  "test_snapshot": str(self.tested)}}

    def test_scored_tests_come_from_the_tested_snapshot(self):
        files = _reviewed_test_files(self.run, {"test_files": [
            "tests/test_approved.py", "tests/test_workflow.py"]})
        self.assertEqual(files["tests/test_approved.py"], "def test_a1(): assert 1\n")
        self.assertEqual(files["tests/test_workflow.py"], "def test_own(): pass\n")

    def test_without_a_tested_snapshot_the_development_snapshot_is_read(self):
        run = {"artifacts": {"snapshot": str(self.development)}}
        files = _reviewed_test_files(run, {"test_files": ["tests/test_workflow.py"]})
        self.assertEqual(files, {"tests/test_workflow.py": "def test_own(): pass\n"})

    def test_a_listed_file_that_is_absent_is_reported_not_dropped(self):
        files = _reviewed_test_files(self.run, {"test_files": ["tests/test_missing.py"]})
        self.assertIn("missing", files["tests/test_missing.py"])

    def test_a_link_out_of_the_snapshot_is_not_read(self):
        outside = self.tmp / "outside.txt"
        outside.write_text("not a test\n")
        (self.tested / "tests/link.py").symlink_to(outside)
        files = _reviewed_test_files(self.run, {"test_files": ["tests/link.py"]})
        self.assertNotIn("not a test", files["tests/link.py"])
        self.assertIn("leaves the tested snapshot", files["tests/link.py"])


if __name__ == "__main__":
    unittest.main()
