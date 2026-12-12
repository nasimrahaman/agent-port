"""Opt-in smoke test. Uses both signed-in CLIs and consumes real provider usage."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_port import Client, Session

PROMPT = """This is a nested delegation test in a disposable repository.
Use only the agp MCP tools. Using agp new, create exactly one child with
provider claude, name reviewer, worktree true, and this verbatim prompt:

"Use only agp MCP. Use agp new to create exactly one child with provider codex,
name fixer, worktree false. Give fixer the following assignment: In calc.py,
replace just n + n with n * n. No other edits. No delegation, no commits.
Report the outcome. You (reviewer) must then use agp wait until fixer has
finished and use agp diff to verify the change. Report the verified result."

You (lead) must wait using agp wait on reviewer until done. Use agp diff on
reviewer to verify and report briefly. If tools are unavailable report the
error. No alternative delegation or additional tasks."""

BEFORE = "def square(n):\n    return n + n\n"


@unittest.skipUnless(os.getenv("AGP_LIVE_TESTS") == "1", "requires live provider accounts")
class LiveDelegation(unittest.TestCase):
    def test_codex_claude_codex(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            project = root / "toy"
            project.mkdir()
            (project / "calc.py").write_text(BEFORE)
            for args in [
                ["init", "-q"],
                ["add", "calc.py"],
                [
                    "-c",
                    "user.name=Test",
                    "-c",
                    "user.email=test@example.com",
                    "commit",
                    "-qm",
                    "fixture",
                ],
            ]:
                subprocess.run(["git", *args], cwd=project, check=True)

            with patch.dict(
                os.environ,
                AGP_HOME=str(root / "port"),
                AGP_PARENT="",
                AGP_MAX_DEPTH="2",
                AGP_MAX_CHILDREN="1",
                AGP_MAX_JOBS="3",
            ):
                client = Client()
                client.call("status")
                try:
                    lead = Session.create("codex", name="lead", cwd=project, prompt=PROMPT)
                    answer = lead.wait(timeout=180)
                    rows = {r["name"]: r for r in client.list(all=True)}
                    self.assertEqual(set(rows), {"lead", "reviewer", "fixer"}, answer)
                    reviewer, fixer = rows["reviewer"], rows["fixer"]
                    self.assertEqual(
                        (reviewer["provider"], reviewer["parent"]), ("claude", lead.id)
                    )
                    self.assertEqual(
                        (fixer["provider"], fixer["parent"]), ("codex", reviewer["id"])
                    )
                    for row in rows.values():
                        self.assertEqual(row["status"], "completed", row["name"])
                        self.assertTrue(row["native_id"])
                    for name in ("lead", "reviewer"):
                        calls = {
                            e["text"].split("__")[-1]
                            for e in Session(name).events()
                            if e["kind"] == "tool"
                        }
                        self.assertTrue({"new", "wait", "diff"} <= calls, (name, calls))
                    self.assertEqual(reviewer["cwd"], fixer["cwd"])
                    checkout = Path(fixer["cwd"])
                    self.assertTrue(checkout.is_relative_to(root / "port" / "worktrees"))
                    self.assertEqual((project / "calc.py").read_text(), BEFORE)
                    self.assertEqual((checkout / "calc.py").read_text(), BEFORE.replace("+", "*"))
                finally:
                    Client(autostart=False).call("stop")


if __name__ == "__main__":
    unittest.main()
