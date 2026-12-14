"""Shellcheck-free offline static checks for every *.sh script in the repository.

Guards:
- `bash -n` syntax validity on every *.sh file
- Bash shebang, LF line endings (no CRLF), and `set -euo pipefail` as the first
  executable statement in every *.sh file
"""
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
IGNORED_DIRS = {".git", ".agy-context", ".agy-input", "__pycache__"}
STRICT_MODE_RE = re.compile(r"^set\s+-euo\s+pipefail(?:\s+#.*)?$")
EXPECTED_SCRIPTS = {"build.sh", "plan.sh", "publish.sh", "update-list.sh"}


def discover_shell_scripts():
    scripts = []
    for path in sorted(REPO_ROOT.rglob("*.sh")):
        rel_parts = path.relative_to(REPO_ROOT).parts
        if any(part in IGNORED_DIRS for part in rel_parts):
            continue
        if path.is_file():
            scripts.append(path)
    return scripts


def first_executable_line(text: str):
    """Return the first non-blank, non-comment line after the shebang (or None)."""
    lines = text.splitlines()
    start = 1 if lines and lines[0].startswith("#!") else 0
    for raw in lines[start:]:
        s = raw.strip()
        if not s or s.startswith("#"):
            continue
        return s
    return None


class TestShellStaticChecks(unittest.TestCase):
    def test_expected_shell_scripts_are_discovered(self):
        scripts = discover_shell_scripts()
        rel_names = {p.relative_to(REPO_ROOT).as_posix() for p in scripts}
        self.assertTrue(
            EXPECTED_SCRIPTS.issubset(rel_names),
            f"missing expected scripts: {sorted(EXPECTED_SCRIPTS - rel_names)}",
        )

    def test_bash_syntax_check_passes_on_every_shell_script(self):
        scripts = discover_shell_scripts()
        self.assertTrue(scripts, "no *.sh scripts found")
        for script in scripts:
            rel = script.relative_to(REPO_ROOT).as_posix()
            res = subprocess.run(
                ["bash", "-n", str(script)],
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(res.returncode, 0, f"bash -n failed for {rel}:\n{res.stderr}")
            self.assertEqual(res.stderr, "", f"unexpected bash -n warning for {rel}:\n{res.stderr}")

        # Negative control: confirm bash -n catches broken syntax.
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "broken.sh"
            bad.write_text("#!/bin/bash\nset -euo pipefail\nif then fi\n", encoding="utf-8")
            res = subprocess.run(["bash", "-n", str(bad)], capture_output=True, text=True, timeout=15)
            self.assertNotEqual(res.returncode, 0)

    def test_every_shell_script_has_bash_shebang_lf_endings_and_strict_mode(self):
        scripts = discover_shell_scripts()
        self.assertTrue(scripts, "no *.sh scripts found")
        for script in scripts:
            rel = script.relative_to(REPO_ROOT).as_posix()
            raw = script.read_bytes()
            self.assertNotIn(b"\r\n", raw, f"{rel} contains CRLF line endings")
            text = raw.decode("utf-8")
            lines = text.splitlines()
            self.assertTrue(lines, f"{rel} is empty")
            self.assertIn(
                lines[0],
                ("#!/bin/bash", "#!/usr/bin/env bash"),
                f"{rel} must use a bash shebang, got {lines[0]!r}",
            )
            first_cmd = first_executable_line(text)
            self.assertIsNotNone(first_cmd, f"{rel} has no executable statements")
            assert first_cmd is not None
            self.assertRegex(
                first_cmd,
                STRICT_MODE_RE,
                f"{rel} must start with 'set -euo pipefail', found {first_cmd!r}",
            )


if __name__ == "__main__":
    unittest.main()
