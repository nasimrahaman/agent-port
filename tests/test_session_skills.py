"""Exercise the session catalog, injected MCP server and provider launch paths."""

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import yaml
from test_port import PortTestCase, cli

from agport import Client, PortError, Session, TurnError, session_skills
from agport.mcp import catalog, invoke
from agport.providers import launch


class SessionSkills(PortTestCase):
    def setUp(self):
        super().setUp()
        self.trace = self.root / "trace"
        # The private socket fixture needs the same websockets dependency as AGP.
        exe = self.root / "codex"
        exe.write_text(f"#!{sys.executable}\n" + exe.read_text().split("\n", 1)[1])
        os.environ["AGP_FIXTURE_TRACE"] = os.environ["AGP_AGY_TRACE"] = str(self.trace)
        self.a = self.skill("proof-a")
        self.b = self.skill("proof-b")

    def recorded(self, field):
        return [
            row[field]
            for line in self.trace.read_text().splitlines()
            if field in (row := json.loads(line))
        ]

    def skill(self, name):
        folder = self.root / f"skill {name}"
        folder.mkdir()
        (folder / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: >-\n  META-{name}\n  in scope\n---\n\nBODY-{name}\n"
        )
        return folder

    def test_plain_markdown_native_copies_and_mixed_codex_roots(self):
        source = self.root / "review notes"
        source.mkdir()
        doc = source / "SKILL.md"
        body = '# Review\r\n\r\nCheck: "quotes" & YAML\r\n  across lines ✓\r\n\r\nPrivate detail.'
        doc.write_bytes(body.encode())
        (source / "notes.md").write_text("See also")
        (source / ".hidden").write_text("private")
        original = {"name": "review-notes", "description": 'Check: "quotes" & YAML across lines ✓'}
        for provider in ("codex", "claude", "agy"):
            with self.subTest(provider=provider):
                session = Session.create(
                    provider, backend="protocol", skills=[doc, self.a], prompt="hello"
                )
                session.wait(timeout=8)
                self.assertEqual(
                    session.info()["skills"][0], {**original, "path": str(source.resolve())}
                )
                if provider == "codex":
                    root, authored = self.recorded("roots")[-1]
                    self.assertEqual(authored, str(self.a.resolve()))
                    copy = Path(root)
                else:
                    (workspace,) = self.home.glob(f"{provider}-*")
                    base = workspace if provider == "claude" else workspace / ".agents"
                    copy = base / "skills" / "review-notes"
                    self.assertEqual(
                        (base / "skills/proof-a/SKILL.md").read_bytes(),
                        (self.a / "SKILL.md").read_bytes(),
                    )
                self.assertNotEqual(copy, source)
                staged = (copy / "SKILL.md").read_bytes()
                header, content = staged.split(b"\n---\n\n", 1)
                self.assertEqual(yaml.safe_load(header), original)
                self.assertEqual(content, body.encode())
                self.assertEqual((copy / "notes.md").read_text(), "See also")
                self.assertFalse((copy / ".hidden").exists())
                session.close()
                self.assertFalse(copy.exists())
                self.assertEqual(doc.read_bytes(), body.encode())

    def test_plain_markdown_mcp_catalog_and_child_reads_keep_original(self):
        source = self.root / "review"
        source.mkdir()
        doc = source / "SKILL.md"
        body = "# Review\n\nReview the changes.\n\nDetails for the reader."
        doc.write_text(body)
        sid = cli("new", "claude", "--skill", str(doc), "--skill-mode", "mcp")
        self.stop()
        parent = Session(sid)
        self.assertEqual(
            parent.info()["skills"],
            [
                {
                    "name": "review",
                    "description": "Review the changes.",
                    "path": str(source.resolve()),
                }
            ],
        )
        child = parent.spawn("agy", skills=["review"])
        self.assertEqual(child.info()["skill_mode"], "mcp")
        self.assertEqual(Client(parent=child.id).call("read_skill", name="review"), body)
        parent.send("check")
        parent.wait(timeout=8)
        self.assertIn("Review the changes.", self.trace.read_text())
        self.assertNotIn("Details for the reader.", self.trace.read_text())

    def test_plain_markdown_codex_remote_and_foreground_cleanup(self):
        source = self.root / "review"
        source.mkdir()
        doc = source / "SKILL.md"
        doc.write_text("Check files.")
        for backend in ("exec", "pty"):
            s = Session.create("codex", backend=backend, skills=[source], prompt="hello")
            s.wait(timeout=8)
            s.close()
            (root,) = self.recorded("roots")[-1]
            self.assertNotEqual(root, str(source.resolve()))
            self.assertFalse(Path(root).exists())
        with patch.dict(os.environ, AGP_FIXTURE_NO_AGP_TOOLS="1"):
            cli("run", "codex", "--skill", str(source), "-p", "hello")
        (root,) = self.recorded("roots")[-1]
        self.assertFalse(Path(root).exists())
        self.assertEqual(doc.read_text(), "Check files.")

    def test_plain_markdown_limits_and_duplicate_names(self):
        source = self.root / "proof-a"
        source.mkdir()
        doc = source / "SKILL.md"
        doc.write_text("# A short title")
        self.assertEqual(session_skills.metadata(str(source))["description"], "A short title")
        with self.assertRaisesRegex(PortError, "Duplicate skill name"):
            Session.create("codex", skills=[source, self.a])
        doc.write_text("a" + "✓" * 8000)
        entry = session_skills.metadata(str(source))
        self.assertEqual(len(entry["description"]), 1024)
        with (
            patch.object(session_skills, "STAGE_BYTES", doc.stat().st_size),
            self.assertRaisesRegex(PortError, "exceed"),
        ):
            session_skills.stage([entry], self.root / "stage")
        for raw in (b"\xff", b"body\0", b" \n\t", b"---\nname: broken\n"):
            doc.write_bytes(raw)
            with self.assertRaises(PortError):
                session_skills.metadata(str(source))

    def test_plain_codex_refreshes_from_source_and_rejects_replaced_links(self):
        source = self.root / "review"
        source.mkdir()
        doc = source / "SKILL.md"
        doc.write_text("Check files.")
        s = Session.create("codex", skills=[source], prompt="one")
        s.wait(timeout=8)
        first = Path(self.recorded("roots")[-1][0])
        self.stop()
        self.assertFalse(first.exists())
        doc.write_text("Check files.\n\nNew instructions.")
        s.send("two")
        self.assertEqual(s.wait(timeout=8), "resumed:two")
        second = Path(self.recorded("roots")[-1][0])
        self.assertIn("New instructions.", (second / "SKILL.md").read_text())
        self.assertEqual(s.info()["skills"][0]["path"], str(source.resolve()))
        self.stop()
        (source / "linked").symlink_to(self.b)
        s.send("three")
        with self.assertRaisesRegex(TurnError, "symlink"):
            s.wait(timeout=8)
        self.assertEqual(len(self.recorded("turn")), 2)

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
        self.assertEqual(row["skill_mode"], "native")
        self.assertNotIn("skills", self.client.list()[0])
        self.assertEqual(cli("send", sid, "first", "--wait"), "first:first")
        self.stop()
        saved = json.loads(cli("show", sid, "--json"))
        self.assertEqual(saved["skills"], expected)
        self.assertEqual(saved["instructions"], "Review only")
        self.assertNotIn("BODY-", json.dumps(saved))
        self.assertEqual(cli("send", sid, "second", "--wait"), "resumed:second")
        starts = self.recorded("start")
        self.assertEqual(self.recorded("roots"), [[s["path"] for s in expected]] * 2)
        self.assertEqual([s["method"] for s in starts], ["thread/start", "thread/resume"])
        for start in starts:
            rules = start["params"]["developerInstructions"]
            self.assertEqual(rules, "Existing instructions\n\nReview only")
        self.assertEqual(list(self.project.iterdir()), [])

    def test_native_launches_assign_only_requested_skills_without_an_mcp_catalog(self):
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
                    self.assertIn("CUSTOM", trace)
                    for marker in ("META-", "BODY-", "read_skill", "proof-b"):
                        self.assertNotIn(marker, trace)
                    if provider == "codex":
                        self.assertEqual(self.recorded("roots"), [[str(self.a.resolve())]])
                        self.assertEqual(len(self.recorded("socket")), int(backend != "protocol"))
                        for socket in self.recorded("socket"):
                            self.assertFalse(Path(socket).parent.exists())
                        for pid in self.recorded("server_pid"):
                            with self.assertRaises(ProcessLookupError):
                                os.kill(pid, 0)
                    else:
                        self.assertEqual(self.recorded("assigned"), [["proof-a"]])
                        self.assertFalse(list(self.home.glob(f"{provider}-*")))
        self.assertEqual(list(self.project.iterdir()), [])

    def test_mcp_fallback_all_launch_modes_include_only_metadata(self):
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
                        skill_mode="mcp",
                    )
                    session.wait(timeout=10)
                    session.close()
                    trace = self.trace.read_text()
                    for marker in ("CUSTOM", "META-proof-a", "read_skill"):
                        self.assertIn(marker, trace)
                    for marker in ("BODY-", "META-proof-b", "To delegate,"):
                        self.assertNotIn(marker, trace)
                    self.assertNotIn("--plugin-dir", trace)
                    self.assertNotIn("skills/extraRoots/set", trace)
                    for marker in ("--remote", "--listen"):
                        self.assertEqual(marker in trace, provider == "codex" and backend == "pty")
        for root in (self.root, self.project):
            for folder in (".claude", ".agents", ".gemini/config"):
                self.assertFalse((root / folder / "skills").exists())

    def test_native_injected_mcp_can_delegate_without_exposing_a_reader(self):
        lead = Session.create("claude", skills=[self.a, self.b])
        spec = launch(lead.info())
        self.addCleanup(spec.workspace.cleanup)
        argv = spec.argv
        server = json.loads(argv[argv.index("--mcp-config") + 1])["mcpServers"]["agp"]
        requests = [{"method": "tools/list"}]
        for name, arguments in [
            ("new", {"provider": "agy", "skills": ["proof-b"]}),
            ("new", {"provider": "codex"}),
            ("read_skill", {"name": "proof-a"}),
            ("new", {"provider": "agy", "skills": ["absent"]}),
        ]:
            requests.append(
                {"method": "tools/call", "params": {"name": name, "arguments": arguments}}
            )
        output = subprocess.check_output(
            [server["command"], *server["args"]],
            input="".join(
                json.dumps({"jsonrpc": "2.0", "id": i, **msg}) + "\n"
                for i, msg in enumerate(requests)
            ),
            text=True,
            timeout=10,
        )
        listing, child, plain, denied, missing = [
            json.loads(line)["result"] for line in output.splitlines()
        ]
        tools = {t["name"]: t["inputSchema"]["properties"] for t in listing["tools"]}
        self.assertNotIn("read_skill", tools)
        self.assertNotIn("skill_mode", tools["new"])
        self.assertEqual(tools["new"]["skills"]["items"]["enum"], ["proof-a", "proof-b"])
        row = json.loads(child["content"][0]["text"])
        self.assertEqual(row["skill_mode"], "native")
        self.assertEqual(row["skills"], lead.info()["skills"][1:])
        self.assertNotIn("skill_mode", json.loads(plain["content"][0]["text"]))
        self.assertTrue(denied["isError"])
        self.assertTrue(missing["isError"])
        with self.assertRaisesRegex(PortError, "MCP skills"):
            Client(parent=lead.id).call("read_skill", name="proof-a")
        with self.assertRaisesRegex(PortError, "inherit"):
            lead.spawn("codex", skills=["proof-a"], skill_mode="mcp")

    def test_private_bundles_refresh_on_resume_and_never_follow_links(self):
        folder = self.a / "scripts"
        folder.mkdir()
        script = folder / "check"
        script.write_bytes(b"first")
        script.chmod(0o755)
        (self.a / ".env").write_text("private")
        for provider in ("claude", "agy"):
            with self.subTest(provider=provider):
                s = Session.create(provider, backend="protocol", skills=[self.a])
                for version in (b"first", b"second"):
                    script.write_bytes(version)
                    s.send("hello")
                    s.wait(timeout=8)
                    (root,) = self.home.glob(f"{provider}-*")
                    base = root if provider == "claude" else root / ".agents"
                    skill = base / "skills" / "proof-a"
                    copy = skill / "scripts" / "check"
                    self.assertTrue(os.access(copy, os.X_OK))
                    self.assertFalse(copy.samefile(script))
                    self.assertEqual(copy.read_bytes(), version)
                    self.assertFalse((skill / ".env").exists())
                    self.stop()
                    self.assertFalse(root.exists())
                link = folder / "unsafe"
                link.symlink_to(self.b)
                s.send("hello")
                with self.assertRaisesRegex(TurnError, "symlink"):
                    s.wait(timeout=5)
                self.assertFalse(list(self.home.glob(f"{provider}-*")))
                link.unlink()
                s.close()

    def test_codex_auto_configures_private_server(self):
        for backend in ("exec", "pty"):
            with self.subTest(backend=backend):
                self.trace.write_text("")
                s = Session.create(
                    "codex",
                    backend=backend,
                    skills=[self.a],
                    prompt="hello",
                )
                s.wait(timeout=8)
                s.close()
                argv = next(a for a in self.recorded("argv") if "--listen" in a)
                self.assertIn('approvals_reviewer="auto_review"', argv)
                self.assertNotIn('approval_policy="never"', argv)
                client = next(a for a in self.recorded("argv") if "--remote" in a)
                self.assertNotIn("--approve-for-me", client)

                self.trace.write_text("")
                s = Session.create(
                    "codex",
                    backend=backend,
                    skills=[self.a],
                    permission_mode="default",
                    prompt="hello",
                )
                s.wait(timeout=8)
                s.close()
                argv = next(a for a in self.recorded("argv") if "--listen" in a)
                self.assertFalse(
                    any(
                        arg.startswith(("approval_policy=", "approvals_reviewer=", "sandbox_mode="))
                        for arg in argv
                    )
                )

    def test_codex_exec_with_native_skills_configures_explicit_permissions_on_server(self):
        os.environ["AGP_ALLOW_BYPASS"] = "1"
        for mode, sandbox in (("workspace", "workspace-write"), ("bypass", "danger-full-access")):
            self.trace.write_text("")
            s = Session.create(
                "codex", backend="exec", skills=[self.a], permission_mode=mode, prompt="hello"
            )
            s.wait(timeout=8)
            s.close()
            argv = next(a for a in self.recorded("argv") if "--listen" in a)
            self.assertIn('approval_policy="never"', argv)
            self.assertIn(f'sandbox_mode="{sandbox}"', argv)
            self.assertNotIn('approvals_reviewer="auto_review"', argv)
            client = next(a for a in self.recorded("argv") if "--remote" in a)
            self.assertTrue(
                {"--sandbox", "--dangerously-bypass-approvals-and-sandbox"}.isdisjoint(client)
            )

    def test_codex_remote_settings_and_schema_turns(self):
        os.environ["AGP_FIXTURE_WRITABLE_ROOT"] = str(self.root)
        s = Session.create(
            "codex",
            backend="exec",
            skills=[self.a],
            instructions="Review",
            add_dirs=[self.project],
            effort="high",
            prompt="hello",
        )
        self.assertEqual(s.wait(timeout=8), "first:hello")
        argv = next(a for a in self.recorded("argv") if "--listen" in a)
        self.assertIn('model_reasoning_effort="high"', argv)
        self.assertIn('developer_instructions="Existing instructions\\n\\nReview"', argv)
        roots = next(a for a in argv if a.startswith("sandbox_workspace_write.writable_roots="))
        self.assertEqual(json.loads(roots.split("=", 1)[1]), [str(self.root), str(self.project)])
        self.assertIsNone(s.info()["pid"])
        s.send("next", effort="low")
        self.assertEqual(s.wait(timeout=8), "resumed:next")
        for args, effort in zip(
            (args for args in self.recorded("argv") if "--remote" in args),
            ["high", "low"],
            strict=True,
        ):
            self.assertEqual(args[args.index("--effort") + 1], effort)
        self.trace.write_text("")
        schema = {"type": "object", "required": ["ok"]}
        s = Session.create("codex", backend="exec", skills=[self.a], output_schema=schema)
        for expected in ("thread/start", "thread/resume"):
            s.send("structured")
            self.assertEqual(json.loads(s.wait(timeout=8)), {"ok": True})
            self.assertIsNone(s.info()["pid"])
            self.assertEqual(self.recorded("start")[-1]["method"], expected)
            self.assertEqual(self.recorded("turn")[-1]["outputSchema"], schema)
        self.assertEqual(self.recorded("socket"), [])
        self.assertEqual(len(self.recorded("roots")), 2)

    def test_codex_native_exec_restores_implicit_effort_and_releases_workers(self):
        s = Session.create("codex", backend="exec", skills=[self.a], prompt="one")
        self.assertEqual(s.wait(timeout=8), "first:one")
        s.send("two", effort="low")
        self.assertEqual(s.wait(timeout=8), "resumed:two")
        self.stop()
        s.send("three")
        self.assertEqual(s.wait(timeout=8), "resumed:three")
        self.assertIsNone(s.info()["pid"])
        self.assertEqual([t.get("effort") for t in self.recorded("turn")], ["low", None])
        self.assertEqual(self.recorded("start")[-1]["params"]["model"], "fixture")
        self.assertEqual(len(self.recorded("roots")), 3)

    def test_codex_pty_interrupt_closes_private_socket_and_resumes(self):
        s = Session.create("codex", backend="pty", skills=[self.a], prompt="ready")
        s.wait(timeout=8)
        path = Path(self.recorded("socket")[0])
        self.assertTrue(path.is_socket())
        s.send("sleep")
        s.interrupt()
        with self.assertRaises(TurnError):
            s.wait(timeout=8)
        self.assertFalse(path.parent.exists())
        s.send("again")
        self.assertEqual(s.wait(timeout=8), "resumed:again")
        self.assertNotEqual(path, Path(self.recorded("socket")[-1]))
        s.close()

    def test_native_skill_rename_is_caught_before_dispatch(self):
        session = Session.create("codex", skills=[self.a])
        path = self.a / "SKILL.md"
        path.write_text(path.read_text().replace("proof-a", "renamed"))
        session.send("one")
        with self.assertRaisesRegex(TurnError, "changed name"):
            session.wait(timeout=5)
        self.assertFalse(self.trace.exists())

    def test_unsupported_codex_fails_before_dispatch_and_reaps_server(self):
        os.environ["AGP_FIXTURE_NO_SKILLS"] = "1"
        for backend in ("protocol", "exec", "pty"):
            s = Session.create("codex", backend=backend, skills=[self.a], prompt="hello")
            with self.assertRaisesRegex(TurnError, "--skill-mode mcp"):
                s.wait(timeout=8)
            self.assertIsNone(s.info()["pid"])
        self.assertEqual(self.recorded("turn"), [])
        self.assertFalse(any("--remote" in argv for argv in self.recorded("argv")))
        for socket in self.recorded("socket"):
            self.assertFalse(Path(socket).parent.exists())
        other = Session.create("codex", skills=[self.a], skill_mode="mcp", prompt="hello")
        self.assertEqual(other.wait(timeout=8), "first:hello")

    def test_skill_mode_validation_and_legacy_journal(self):
        for kwargs in ({"skill_mode": "mcp"}, {"skill_mode": "unknown", "skills": [self.a]}):
            with self.assertRaisesRegex(PortError, "skill_mode"):
                Session.create("claude", **kwargs)
        session = Session.create("claude", skills=[self.a])
        old = {"skills": session.info()["skills"]}
        self.stop()
        with sqlite3.connect(self.home / "port.db") as db:
            db.execute(
                "UPDATE session_options SET settings=? WHERE session=?",
                (json.dumps(old), session.id),
            )
        self.assertEqual(session.info()["skill_mode"], "mcp")
        session.send("hello")
        session.wait(timeout=8)
        self.assertIn("read_skill", self.trace.read_text())
        self.assertNotIn("--plugin-dir", self.trace.read_text())
        self.assertEqual(session.spawn("agy", skills=["proof-a"]).info()["skill_mode"], "mcp")

    def test_injected_mcp_lazy_reads_and_explicit_delegation(self):
        row = invoke(
            self.client,
            "new",
            {"provider": "claude", "skills": [str(self.a), str(self.b)], "skill_mode": "mcp"},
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
        self.assertEqual(child["skill_mode"], "mcp")
        scoped = Client(parent=child["id"])
        self.assertIn("BODY-proof-b", scoped.call("read_skill", name="proof-b"))
        with self.assertRaisesRegex(PortError, "not assigned"):
            scoped.call("read_skill", name="proof-a")
        with self.assertRaisesRegex(PortError, "assigned to their parent"):
            scoped.create("claude", skills=[self.a])
        with self.assertRaises(PortError):
            scoped.call("new", provider="codex", options={"skills": row["skills"]})
        parent = Session(row["id"])
        with self.assertRaisesRegex(PortError, "inherit"):
            parent.spawn("agy", skills=["proof-a"], skill_mode="native")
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
        sid = cli("new", "claude", "--skill", skill, "--skill-mode", "mcp")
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
            "   \n\t",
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
        session = Session.create("agy", skills=[self.a], skill_mode="mcp")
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
