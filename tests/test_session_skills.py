"""Exercise the session catalog, injected MCP server and provider launch paths."""

import json
import os
import subprocess

from test_port import PortTestCase, cli

from agport import Client, PortError, Session
from agport.mcp import catalog, invoke
from agport.providers import launch


class SessionSkills(PortTestCase):
    def setUp(self):
        super().setUp()
        self.trace = self.root / "trace"
        os.environ["AGP_FIXTURE_TRACE"] = os.environ["AGP_AGY_TRACE"] = str(self.trace)
        self.a = self.skill("proof-a")
        self.b = self.skill("proof-b")

    def skill(self, name):
        folder = self.root / f"skill {name}"
        folder.mkdir()
        (folder / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: >-\n  META-{name}\n  in scope\n---\n\nBODY-{name}\n"
        )
        return folder

    def test_cli_catalog_persists_across_resume_without_changing_user_text(self):
        row = json.loads(
            cli(
                "new",
                "codex",
                "-C",
                str(self.project),
                "--skill",
                os.path.relpath(self.a),
                "--skill",
                str(self.b / "SKILL.md"),
                "--skill",
                str(self.a),
                "--instructions",
                "Review only",
                "--json",
            )
        )
        sid = row["id"]
        expected = [
            {"name": name, "description": f"META-{name} in scope", "path": str(path.resolve())}
            for name, path in (("proof-a", self.a), ("proof-b", self.b))
        ]
        self.assertEqual(row["skills"], expected)
        self.assertNotIn("skills", self.client.list()[0])
        self.assertEqual(cli("send", sid, "first", "--wait"), "first:first")
        self.stop()
        saved = json.loads(cli("show", sid, "--json"))
        self.assertEqual(saved["skills"], expected)
        self.assertEqual(saved["instructions"], "Review only")
        self.assertNotIn("BODY-", json.dumps(saved))
        self.assertEqual(cli("send", sid, "second", "--wait"), "resumed:second")
        starts = [
            record["start"]
            for line in self.trace.read_text().splitlines()
            if "start" in (record := json.loads(line))
        ]
        self.assertEqual([s["method"] for s in starts], ["thread/start", "thread/resume"])
        for start in starts:
            rules = start["params"]["developerInstructions"]
            self.assertTrue(rules.startswith("Existing instructions\n\n"))
            self.assertTrue(rules.endswith("Review only"))
            for skill in expected:
                self.assertEqual(rules.count(skill["description"]), 1)
            self.assertNotIn("BODY-", rules)
        self.assertEqual(list(self.project.iterdir()), [])

    def test_all_launch_modes_include_only_metadata_even_with_delegation_disabled(self):
        for provider in ("codex", "claude", "agy"):
            for backend in ("exec", "protocol", "pty"):
                with self.subTest(provider=provider, backend=backend):
                    self.trace.write_text("")
                    session = Session.create(
                        provider,
                        backend=backend,
                        cwd=self.project,
                        prompt="hello",
                        instructions="CUSTOM",
                        max_children=0,
                        skills=[self.a],
                    )
                    session.wait(timeout=10)
                    session.close()
                    trace = self.trace.read_text()
                    for marker in ("CUSTOM", "META-proof-a", "read_skill"):
                        self.assertIn(marker, trace)
                    for marker in ("BODY-", "META-proof-b", "To delegate,"):
                        self.assertNotIn(marker, trace)
        for root in (self.root, self.project):
            for folder in (".claude", ".agents", ".gemini/config"):
                self.assertFalse((root / folder / "skills").exists())

    def test_injected_mcp_lazy_reads_and_explicit_delegation(self):
        row = invoke(
            self.client, "new", {"provider": "claude", "skills": [str(self.a), str(self.b)]}
        )
        argv = launch(row).argv
        server = json.loads(argv[argv.index("--mcp-config") + 1])["mcpServers"]["agp"]
        folder = self.a / "references"
        folder.mkdir()
        (folder / "one.md").write_text("only on demand")
        calls = [
            ("read_skill", {"name": "proof-a"}),
            ("read_skill", {"name": "proof-a", "path": "references/one.md"}),
            ("read_skill", {"name": "absent"}),
            ("new", {"provider": "agy", "skills": ["proof-b"]}),
            ("new", {"provider": "codex"}),
        ]
        messages = [{"id": 0, "method": "tools/list"}]
        for i, (name, args) in enumerate(calls, 1):
            messages.append(
                {"id": i, "method": "tools/call", "params": {"name": name, "arguments": args}}
            )
        result = subprocess.run(
            [server["command"], *server["args"]],
            input="".join(json.dumps({"jsonrpc": "2.0", **msg}) + "\n" for msg in messages),
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
        listing, *results = [json.loads(line)["result"] for line in result.stdout.splitlines()]
        tools = {t["name"]: t["inputSchema"]["properties"] for t in listing["tools"]}
        self.assertEqual(tools["read_skill"]["name"]["enum"], ["proof-a", "proof-b"])
        self.assertEqual(tools["new"]["skills"]["items"]["enum"], ["proof-a", "proof-b"])
        body, ref, error, child, plain = [r["content"][0]["text"] for r in results]
        self.assertEqual(body, (self.a / "SKILL.md").read_text())
        self.assertEqual(ref, "only on demand")
        self.assertTrue(results[2]["isError"])
        self.assertIn("not assigned", error)
        self.assertNotIn("skills", json.loads(plain))
        child = json.loads(child)
        self.assertEqual(child["skills"], row["skills"][1:])
        scoped = Client(parent=child["id"])
        self.assertIn("BODY-proof-b", scoped.call("read_skill", name="proof-b"))
        with self.assertRaisesRegex(PortError, "not assigned"):
            scoped.call("read_skill", name="proof-a")
        with self.assertRaisesRegex(PortError, "assigned to their parent"):
            scoped.create("claude", skills=[self.a])
        with self.assertRaises(PortError):
            scoped.call("new", provider="codex", options={"skills": row["skills"]})
        parent = Session(row["id"])
        leaf = parent.spawn("codex", skills=["proof-a"], max_children=0)
        reader = Client(parent=leaf.id)
        self.assertEqual(leaf.info()["skills"], row["skills"][:1])
        self.assertIn("BODY-proof-a", reader.call("read_skill", name="proof-a"))
        leaf.close()
        with self.assertRaisesRegex(PortError, "Inactive parent"):
            reader.call("read_skill", name="proof-a")

    def test_no_skills_no_reader_or_delegation_of_arbitrary_directories(self):
        session = Session.create("claude")
        scoped = Client(parent=session.id)
        for client in (self.client, scoped):
            self.assertNotIn("read_skill", [t["name"] for t in catalog(client)])
            with self.assertRaises(PortError):
                client.call("read_skill", name="proof-a")
        with self.assertRaisesRegex(PortError, "assigned to their parent"):
            session.spawn("agy", skills=[self.a])
        with self.assertRaises(PortError):
            Session.create("echo", skills=[self.a])

    def test_bundled_guide_by_path_and_child_cli_by_name(self):
        skill = cli("prime", "--path")
        sid = cli("new", "claude", "--skill", skill)
        with self.assertRaisesRegex(PortError, "assigned to their parent"):
            Session(sid).spawn("codex", skills=["absent"])
        os.environ["AGP_PARENT"] = sid
        try:
            child = json.loads(cli("new", "agy", "--skill", "agent-port", "--json"))
        finally:
            os.environ["AGP_PARENT"] = ""
        self.assertEqual(child["skills"][0]["path"], skill)
        reader = Client(parent=child["id"])
        commands = reader.call("read_skill", name="agent-port", path="references/commands.md")
        self.assertEqual(commands.strip(), cli("prime", "commands"))
        self.assertIn("--skill", cli("prime"))
        self.assertIn("read_skill", commands)

    def test_reject_invalid_skills_before_creating_a_worktree(self):
        invalid = self.root / "bad"
        invalid.mkdir()
        path = invalid / "SKILL.md"
        for source in (
            "",
            "no header",
            "---\nname: [\n---",
            "---\nname: x\n---",
            "---\nname: ../x\ndescription: text\n---",
            "---\nname: x\ndescription: text\nname: y\n---",
            "---\nname: x\ndescription: !!str [foo]\n---",
            "---\nname: Proof-A\ndescription: duplicate\n---",
            "---\nname: x\ndescription: " + "x" * 17000 + "\n---",
        ):
            with self.subTest(source=source[:60]):
                path.write_text(source)
                with self.assertRaisesRegex(PortError, "[Ss]kill|YAML"):
                    Session.create("codex", skills=[self.a, invalid], worktree=True)
        path.unlink()
        path.symlink_to(self.a / "SKILL.md")
        for value in (invalid, path, self.root / "absent"):
            with self.assertRaisesRegex(PortError, "Cannot read skill"):
                Session.create("claude", skills=[value])
        self.assertFalse((self.home / "worktrees").exists())
        self.assertEqual(self.client.list(), [])

    def test_read_fresh_bounded_text_without_escaping_the_assigned_directory(self):
        session = Session.create("agy", skills=[self.a])
        self.stop()
        self.assertEqual(session.info()["skills"][0]["description"], "META-proof-a in scope")
        reader = Client(parent=session.id)
        path = self.a / "SKILL.md"
        path.write_text(path.read_text().replace("BODY-proof-a", "updated"))
        self.assertIn("updated", reader.call("read_skill", name="proof-a"))
        (self.a / "link").symlink_to(self.b)
        (self.a / "file").symlink_to(self.b / "SKILL.md")
        (self.a / "directory").mkdir()
        (self.a / "large").write_bytes(b"x" * (256 * 1024 + 1))
        (self.a / "binary").write_bytes(b"\0")
        os.mkfifo(self.a / "fifo")
        for relative in (
            str(self.b / "SKILL.md"),
            "../skill proof-b/SKILL.md",
            "link/SKILL.md",
            "file",
            "directory",
            "large",
            "binary",
            "fifo",
            "",
            ".",
            "missing",
        ):
            with self.subTest(path=relative), self.assertRaises(PortError):
                reader.call("read_skill", name="proof-a", path=relative)
        self.a.rename(self.root / "original")
        self.a.symlink_to(self.b)
        with self.assertRaises(PortError):
            reader.call("read_skill", name="proof-a")
