"""Exercise skill management in disposable homes without running either provider."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_port import cli


class SkillCommands(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.home = root / "home with spaces"
        self.home.mkdir()
        self.bin = root / "bin"
        self.bin.mkdir()
        self.codex = self.home / ".agents/skills/agent-port"
        self.claude = self.home / ".claude/skills/agent-port"
        env = patch.dict(
            os.environ,
            HOME=str(self.home),
            PATH=str(self.bin),
            AGP_HOME=str(self.home / "port"),
            AGP_PARENT="unavailable",
            CLAUDE_CONFIG_DIR="",
            CODEX_HOME=str(self.home / "codex-profile"),
        )
        env.start()
        self.addCleanup(env.stop)
        self.bundle = Path(cli("prime", "--path"))

    def tearDown(self):
        self.assertFalse((self.home / "port").exists())
        self.assertFalse((self.home / "launched").exists())

    def executable(self, name):
        path = self.bin / name
        path.write_text('#!/bin/sh\n: > "$HOME/launched"\nexit 1\n')
        path.chmod(0o700)
        return path

    def run_skill(self, *args, code=0):
        result = json.loads(cli("skill", *args, "--json", code=code))
        self.assertEqual(result["action"], args[0])
        self.assertEqual(result["source"], str(self.bundle))
        return result["providers"]

    def test_detect_install_repeat_and_remove(self):
        codex = self.executable("codex")
        claude = self.executable("claude")
        agy = self.executable("agy")
        agy_skill = self.home / ".gemini/config/skills/agent-port"
        rows = self.run_skill("status")
        self.assertEqual(set(rows), {"codex", "claude", "agy"})
        self.assertTrue(all(r["status"] == "missing" for r in rows.values()))
        self.assertEqual(list(self.home.iterdir()), [])
        rows = self.run_skill("install")
        for name, path in (("codex", self.codex), ("claude", self.claude), ("agy", agy_skill)):
            self.assertTrue(rows[name]["detected"] and rows[name]["changed"])
            self.assertEqual(rows[name]["status"], "installed")
            self.assertEqual(rows[name]["path"], str(path))
            self.assertTrue(path.is_symlink())
            self.assertEqual(path.resolve(), self.bundle)
            self.assertTrue((path / "SKILL.md").is_file())
            self.assertTrue((path / "references/commands.md").is_file())
        self.assertEqual(cli("skill", "install").count("already installed"), 3)
        self.assertFalse(any(r["changed"] for r in self.run_skill("install").values()))
        codex.unlink()
        claude.unlink()
        agy.unlink()
        rows = self.run_skill("status")
        self.assertTrue(
            all(not r["detected"] and r["status"] == "installed" for r in rows.values())
        )
        self.assertIn("uninstalled", cli("skill", "uninstall", "codex"))
        self.assertFalse(self.codex.is_symlink())
        self.assertTrue(self.claude.is_symlink())
        self.assertTrue(self.run_skill("uninstall")["claude"]["changed"])
        self.assertFalse(self.claude.is_symlink())
        self.assertFalse(agy_skill.is_symlink())
        self.assertFalse(any(r["changed"] for r in self.run_skill("uninstall").values()))
        self.assertTrue((self.bundle / "SKILL.md").is_file())

    def test_no_cli_and_manual_selection(self):
        error = json.loads(cli("skill", "install", "--json", code=1))
        self.assertIn("agp skill install codex", error["error"])
        self.assertEqual(list(self.home.iterdir()), [])
        row = self.run_skill("install", "codex")["codex"]
        self.assertTrue(row["changed"])
        self.assertFalse(row["detected"])
        self.assertEqual(self.codex.resolve(), self.bundle)
        self.assertFalse(self.claude.exists())
        cli("skill", "install", "echo", code=2)

    def test_only_detected_provider_and_custom_profile(self):
        self.executable("claude")
        profile = self.home / "claude work"
        with patch.dict(os.environ, CLAUDE_CONFIG_DIR=str(profile)):
            self.assertEqual(set(self.run_skill("install")), {"claude"})
            target = profile / "skills/agent-port"
            self.assertEqual(target.resolve(), self.bundle)
            self.assertFalse(self.claude.exists())
            self.assertFalse(self.codex.exists())
            self.assertIn(str(target), cli("skill", "status", "claude"))
            self.run_skill("uninstall", "claude")
            self.assertFalse(target.is_symlink())

    def test_unrelated_file_and_directory_survive(self):
        self.codex.mkdir(parents=True)
        marker = self.codex / "SKILL.md"
        marker.write_text("custom")
        self.claude.parent.mkdir(parents=True)
        self.claude.write_text("unrelated")
        self.executable("codex")
        self.executable("claude")
        self.executable("agy")
        agy = self.home / ".gemini/config/skills/agent-port"
        agy.mkdir(parents=True)
        for action in ("install", "uninstall"):
            rows = self.run_skill(action, code=1)
            self.assertTrue(
                all(r["status"] == "conflict" and not r["changed"] for r in rows.values())
            )
            self.assertEqual(marker.read_text(), "custom")
            self.assertEqual(self.claude.read_text(), "unrelated")
            self.assertTrue(agy.is_dir())

    def test_other_and_broken_symlinks_are_preserved(self):
        self.executable("codex")
        self.executable("claude")
        self.codex.parent.mkdir(parents=True)
        target = self.home / "other-venv" / "agent-port"
        target.mkdir(parents=True)
        self.codex.symlink_to(target)
        rows = self.run_skill("install", code=1)
        self.assertEqual(rows["codex"]["status"], "conflict")
        self.assertEqual(rows["codex"]["target"], str(target))
        self.assertTrue(rows["claude"]["changed"])
        self.run_skill("uninstall", code=1)
        self.assertFalse(self.claude.is_symlink())
        self.assertEqual(self.codex.readlink(), target)
        target.rmdir()
        self.assertEqual(self.run_skill("status")["codex"]["status"], "broken")
        for action in ("install", "uninstall"):
            self.assertEqual(self.run_skill(action, "codex", code=1)["codex"]["status"], "broken")
            self.assertEqual(self.codex.readlink(), target)

    def test_relative_link_and_unusable_parent(self):
        self.codex.parent.mkdir(parents=True)
        self.codex.symlink_to(os.path.relpath(self.bundle, self.codex.parent))
        self.assertFalse(self.run_skill("install", "codex")["codex"]["changed"])
        self.assertTrue(self.run_skill("uninstall", "codex")["codex"]["changed"])
        self.claude.parent.parent.mkdir()
        self.claude.parent.write_text("file in the way")
        row = self.run_skill("install", "claude", code=1)["claude"]
        self.assertEqual(row["status"], "error")
        self.assertIn("error", row)
        self.assertEqual(self.claude.parent.read_text(), "file in the way")
