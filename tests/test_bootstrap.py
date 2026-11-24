# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""bootstrap.sh: the entrypoint contract an AI assistant relies on."""
import json
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).parent.parent
SCRIPT = ROOT / "bootstrap.sh"
EXITS = {0, 2, 10, 11, 12, 13, 20, 21, 22, 30, 31, 32, 33, 40, 41, 42}


def bootstrap(*args):
    # /bin/bash is bash 3.2 on macOS: the script must not need a newer one.
    return subprocess.run(["/bin/bash", str(SCRIPT), *args], capture_output=True, text=True, timeout=30)


class BootstrapContractTests(unittest.TestCase):
    def test_the_script_parses_under_bash_3_2_and_is_executable(self):
        self.assertEqual(subprocess.run(["/bin/bash", "-n", str(SCRIPT)]).returncode, 0)
        self.assertTrue(SCRIPT.stat().st_mode & 0o111)

    def test_help_documents_every_exit_code_the_script_uses(self):
        result = bootstrap("--help")
        self.assertEqual(result.returncode, 0)
        documented = {int(code) for code in re.findall(r"^\s+(\d+)\s{2}", result.stdout, re.M)}
        used = {int(code) for code in re.findall(r"\b(?:finish|exit) (\d+)\b", SCRIPT.read_text())}
        self.assertEqual(documented, EXITS)
        self.assertLessEqual(used, documented)
        for option in ("--set KEY=VALUE", "--deploy", "--approve TOKEN", "--start", "--reconfigure",
                       "--skip-tests", "--offline", "--install-uv"):
            self.assertIn(option, result.stdout)
        self.assertNotIn("set -u", result.stdout)

    def test_usage_errors_are_one_json_summary_with_exit_2(self):
        for args in (("--bogus",), ("--set",), ('--odd"\\name',)):
            with self.subTest(args=args):
                result = bootstrap(*args)
                self.assertEqual(result.returncode, 2)
                summary = json.loads(result.stdout)["summary"]
                self.assertEqual((summary["ok"], summary["exit"]), (False, 2))
                self.assertTrue(summary["next"].startswith("assistant: "))

    def test_details_from_command_output_stay_valid_json(self):
        helper = re.search(r"^json\(\) \{.*?^\}", SCRIPT.read_text(), re.S | re.M).group(0)
        text = 'quote " back \\ line\nret\rtab\t' + "".join(map(chr, range(1, 32))) + " \x1b[31mred\x1b[0m é ✓"
        result = subprocess.run(["/bin/bash", "-c", helper + '\njson "$1"', "json", text],
                                capture_output=True, text=True, timeout=10)
        # Newlines and tabs are escaped; carriage returns and other control characters are dropped.
        self.assertEqual(json.loads(result.stdout), "".join(c for c in text if c in "\n\t" or ord(c) >= 32))

    def test_the_tests_stage_summary_reports_skipped_tests_too(self):
        pattern = re.search(r"summary=\$\(grep -E '([^']+)'", SCRIPT.read_text()).group(1)
        for line in ("573 passed, 19 warnings in 70.81s", "570 passed, 3 skipped in 60.00s", "7 skipped in 0.42s"):
            with self.subTest(line=line):
                found = subprocess.run(["grep", "-E", pattern], input=line + "\n", capture_output=True, text=True)
                self.assertEqual(found.stdout, line + "\n")

    def test_every_exit_code_is_documented_for_the_assistant(self):
        agents = (ROOT / "AGENTS.md").read_text()
        runbook = (ROOT / "docs" / "launch-runbook.md").read_text()
        for code in EXITS:
            with self.subTest(code=code):
                self.assertRegex(agents, rf"\|[^|\n]*\b{code}\b[^|\n]*\|")
                self.assertRegex(runbook, rf"\|[^|\n]*\b{code}\b[^|\n]*\|")


class BootstrapStampTests(unittest.TestCase):
    """Tests for the tests-stage stamp (skip-when-unchanged) logic."""

    def _fn_body(self) -> str:
        """Extract the _tests_key shell function from bootstrap.sh."""
        text = SCRIPT.read_text()
        m = re.search(r'(_tests_key\(\) \{.*?\n\})', text, re.S)
        self.assertIsNotNone(m, "_tests_key() function not found in bootstrap.sh")
        return m.group(1)

    def _run_key(self, cwd, py="/usr/bin/python3") -> str:
        """Run _tests_key in cwd and return the printed key (empty on non-git)."""
        script = f'PY="{py}"\n{self._fn_body()}\n_tests_key\n'
        r = subprocess.run(["/bin/bash", "-c", script], capture_output=True, text=True,
                           cwd=str(cwd), timeout=20)
        return r.stdout.strip()

    def _make_git_repo(self, tmp: Path) -> None:
        """Create a minimal git repo with the three lockfiles _tests_key hashes."""
        for cmd in (
            ["git", "init", "-q"],
            ["git", "config", "user.email", "t@t.com"],
            ["git", "config", "user.name", "T"],
        ):
            subprocess.run(cmd, cwd=str(tmp), check=True, capture_output=True)
        # .gitignore excludes .bootstrap/ so the stamp file is never an untracked file
        (tmp / ".gitignore").write_text(".bootstrap/\n")
        for name in ("requirements.lock", "requirements-dev.lock", "pyproject.toml"):
            (tmp / name).write_text("content")
        subprocess.run(["git", "add", "-A"], cwd=str(tmp), check=True, capture_output=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(tmp),
                       check=True, capture_output=True)

    def _logdir(self, tmp: Path) -> Path:
        """Return the .bootstrap/ path (gitignored) used for the stamp."""
        logdir = tmp / ".bootstrap"
        logdir.mkdir(exist_ok=True)
        return logdir

    def test_key_is_hex_sha256_in_git_repo(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            self._make_git_repo(tmp)
            key = self._run_key(tmp)
        self.assertRegex(key, r'^[0-9a-f]{64}$', "key should be a hex SHA-256")

    def test_key_is_empty_outside_git_repo(self):
        with tempfile.TemporaryDirectory() as d:
            key = self._run_key(Path(d))
        self.assertEqual(key, "", "key should be empty when not in a git repo")

    def test_key_changes_on_tracked_edit(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            self._make_git_repo(tmp)
            key1 = self._run_key(tmp)
            (tmp / "requirements.lock").write_text("changed")
            key2 = self._run_key(tmp)
        self.assertNotEqual(key1, key2)

    def test_key_changes_on_untracked_file(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            self._make_git_repo(tmp)
            key1 = self._run_key(tmp)
            (tmp / "new_untracked.py").write_text("hello")
            key2 = self._run_key(tmp)
        self.assertNotEqual(key1, key2)

    def test_key_changes_on_lockfile_change(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            self._make_git_repo(tmp)
            key1 = self._run_key(tmp)
            (tmp / "requirements-dev.lock").write_text("numpy==2.0")
            key2 = self._run_key(tmp)
        self.assertNotEqual(key1, key2)

    def test_key_is_stable_when_nothing_changes(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            self._make_git_repo(tmp)
            key1 = self._run_key(tmp)
            key2 = self._run_key(tmp)
        self.assertEqual(key1, key2, "key must be stable across two runs with no changes")

    def test_stamp_logic_skips_on_matching_key(self):
        """Stamp file with matching key → skipped line is emitted."""
        fn = self._fn_body()
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            self._make_git_repo(tmp)
            logdir = self._logdir(tmp)
            key = self._run_key(tmp)
            (logdir / "tests.stamp").write_text(key)
            script = (
                f'PY="/usr/bin/python3"\n{fn}\n'
                f'LOGDIR="{logdir}"\nSTAMP="$LOGDIR/tests.stamp"\n'
                f'KEY=$(_tests_key)\n'
                f'if [ -n "$KEY" ] && [ -f "$STAMP" ] && [ "$(cat "$STAMP" 2>/dev/null)" = "$KEY" ]; then\n'
                f'  echo skipped\nfi\n'
            )
            r = subprocess.run(["/bin/bash", "-c", script], capture_output=True, text=True,
                               cwd=str(tmp), timeout=20)
        self.assertEqual(r.stdout.strip(), "skipped")

    def test_stamp_logic_runs_on_changed_key(self):
        """Stamp file with a different key → skipped block is NOT entered."""
        fn = self._fn_body()
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            self._make_git_repo(tmp)
            logdir = self._logdir(tmp)
            (logdir / "tests.stamp").write_text("oldkey")
            script = (
                f'PY="/usr/bin/python3"\n{fn}\n'
                f'LOGDIR="{logdir}"\nSTAMP="$LOGDIR/tests.stamp"\n'
                f'KEY=$(_tests_key)\n'
                f'if [ -n "$KEY" ] && [ -f "$STAMP" ] && [ "$(cat "$STAMP" 2>/dev/null)" = "$KEY" ]; then\n'
                f'  echo skipped\nelse\n  echo ran\nfi\n'
            )
            r = subprocess.run(["/bin/bash", "-c", script], capture_output=True, text=True,
                               cwd=str(tmp), timeout=20)
        self.assertEqual(r.stdout.strip(), "ran")

    def test_no_stamp_outside_git_repo(self):
        """Non-git checkout: key is empty, stamp is never written."""
        fn = self._fn_body()
        with tempfile.TemporaryDirectory() as d:
            stamp_path = os.path.join(d, "tests.stamp")
            script = (
                f'PY="/usr/bin/python3"\n{fn}\n'
                f'KEY=$(_tests_key)\n'
                f'[ -n "$KEY" ] && printf "%s" "$KEY" > "{stamp_path}"\n'
            )
            subprocess.run(["/bin/bash", "-c", script], capture_output=True, text=True,
                           cwd=d, timeout=20)
        self.assertFalse(Path(stamp_path).exists(), "stamp should not be written outside a git repo")


if __name__ == "__main__":
    unittest.main()
