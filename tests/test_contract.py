"""Contract tests: the installed harness CLIs still have every flag bin/agent relies on.

Free (only --help, no model calls). Run after any harness update. A failure here means bin/agent's
harness_cmd() must be updated before jobs on that harness will work.
"""
import os
import re
import shutil
import subprocess
import unittest
from pathlib import Path

AGY = os.environ.get("AGY_BIN", str(Path.home() / ".local/bin/agy"))


def help_text(*cmd):
    r = subprocess.run(list(cmd), capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)
    return r.stdout + r.stderr


def flags_in(text, flags):
    """Flags missing from a help text, matched as whole tokens (`-m` is not found inside `--model`)."""
    return [f for f in flags if not re.search(rf"(?<![\w-]){re.escape(f)}(?![\w-])", text)]


class ContractTest(unittest.TestCase):
    def need(self, binary):
        if not (shutil.which(binary) or Path(binary).exists()):
            self.skipTest(f"{binary} not installed")

    def test_codex_exec(self):
        self.need("codex")
        missing = flags_in(help_text("codex", "exec", "--help"),
                           ["-C", "-m", "-s", "--sandbox", "--skip-git-repo-check", "--json", "-o",
                            "--output-last-message", "--add-dir", "-c", "--config"])
        self.assertEqual(missing, [], "codex exec lost flags")
        text = help_text("codex", "exec", "--help")
        for mode in ("read-only", "workspace-write"):
            self.assertIn(mode, text, f"sandbox mode {mode}")

    def test_codex_exec_resume(self):
        self.need("codex")
        missing = flags_in(help_text("codex", "exec", "resume", "--help"),
                           ["SESSION_ID", "PROMPT", "--skip-git-repo-check", "-m", "-c", "--json", "-o"])
        self.assertEqual(missing, [], "codex exec resume lost flags")

    def test_agy(self):
        self.need(AGY)
        text = help_text(AGY, "--help")
        missing = flags_in(text, ["-p", "--model", "--mode", "--sandbox", "--output-format", "--conversation",
                                  "--add-dir"])
        self.assertEqual(missing, [], "agy lost flags")
        self.assertIn("auto", text, "agy --mode auto")
        self.assertIn("stream-json", text, "agy --output-format stream-json")

    def test_opencode_run(self):
        self.need("opencode")
        missing = flags_in(help_text("opencode", "run", "--help"), ["--model", "-m", "--agent", "--format", "--session"])
        self.assertEqual(missing, [], "opencode run lost flags")

    def test_claude_code(self):
        claude = os.environ.get("CLAUDE_BIN") or shutil.which("claude") or "/opt/homebrew/bin/claude"
        self.need(claude)
        text = help_text(claude, "--help")
        missing = flags_in(text, ["-p", "--model", "--output-format", "stream-json", "--verbose", "--resume", "--effort", "--permission-mode",
                                  "--allowedTools", "--disallowedTools", "--settings", "--add-dir"])
        self.assertEqual(missing, [], "claude lost flags")
        for mode in ("acceptEdits", "dontAsk"):
            self.assertIn(mode, text, f"claude --permission-mode {mode}")

    def test_models_in_models_md_still_exist(self):
        """Every agy and codex model id named in config/models.md is still offered (catches renamed models)."""
        md = (Path(__file__).resolve().parent.parent / "config" / "models.md").read_text()
        table = md.split("## Rules")[0]
        if shutil.which("codex"):
            have = help_text("codex", "debug", "models")
            ids = sorted(set(re.findall(r"\bcodex `([^`]+)`", table)))
            self.assertTrue(ids, "no codex model ids found in models.md: the table format changed")
            for m in ids:
                with self.subTest(codex=m):
                    self.assertIn(f'"{m}"', have)
        if Path(AGY).exists():
            have = help_text(AGY, "models")
            ids = sorted(set(re.findall(r"\bagy `([^`]+)`", table)))
            self.assertTrue(ids, "no agy model ids found in models.md: the table format changed")
            for m in ids:
                with self.subTest(agy=m):
                    self.assertIn(m, have)


if __name__ == "__main__":
    unittest.main()
