"""Private, synthetic provider homes. No CLI login or model required."""

import fcntl
import json
import os
import shutil
import socket
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from test_port import cli

from agport import Client, PortError, Session
from agport.control import command
from agport.daemon import Port
from agport.dashboard import activity, snapshot
from agport.mcp import catalog, invoke
from agport.native import Native

CLAUDE = "33333333-aaaa-4444-8888-aaaaaaaaaaaa"
CODEX = "12345678-bbbb-4444-8888-aaaaaaaaaaaa"


def append(path, *rows):
    with path.open("a") as stream:
        for row in rows:
            print(json.dumps(row), file=stream)


def event(kind, **fields):
    return {"type": "event_msg", "payload": {"type": kind, **fields}}


class NativeCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        cl, cx = self.root / "cc", self.root / "codex"
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        for provider in ("claude", "codex"):
            executable = bin_dir / provider
            shutil.copyfile(Path(__file__).with_name("provider_fixture.py"), executable)
            executable.chmod(0o700)
        env = patch.dict(
            os.environ,
            HOME=str(self.root),
            CLAUDE_CONFIG_DIR=str(cl),
            CODEX_HOME=str(cx),
            AGP_HOME=str(self.root / "port"),
            AGP_PARENT="",
            AGP_MAX_JOBS="1",
            AGP_ALLOW_BYPASS="",
            AGP_FIXTURE_CLAUDE_ID=CLAUDE,
            AGP_FIXTURE_CODEX_ID=CODEX,
            PATH=str(bin_dir) + os.pathsep + os.environ["PATH"],
        )
        env.start()
        self.addCleanup(env.stop)
        self.register = cl / "sessions" / f"{os.getpid()}.json"
        self.transcript = cl / "projects" / "-test" / f"{CLAUDE}.jsonl"
        self.lock = cx / "thread-writer-locks" / f"{CODEX}.lock"
        self.rollout = cx / "sessions" / "2026/12/15" / f"rollout-2026-12-15T00-00-00-{CODEX}.jsonl"
        for path in [self.register, self.transcript, self.lock, self.rollout]:
            path.parent.mkdir(parents=True)
        self.hello = {
            "type": "user",
            "cwd": str(self.root),
            "sessionId": CLAUDE,
            "message": {"content": "hi"},
        }
        self.meta = {"type": "session_meta", "payload": {"id": CODEX, "cwd": str(self.root)}}
        append(self.transcript, self.hello)
        append(self.rollout, self.meta)
        self.client = Client()
        self.client.call("status")
        self.addCleanup(self.client.call, "stop")

    def live_claude(self, **kw):
        self.register.write_text(
            json.dumps(
                {
                    "sessionId": CLAUDE,
                    "pid": os.getpid(),
                    "status": "busy",
                    "kind": "interactive",
                    "cwd": str(self.root),
                    **kw,
                }
            )
        )


class NativeSessions(NativeCase):
    def test_strict_adoption_and_tool_policy(self):
        cli("mcp", "add", "db", "--", "server")
        ref = f"claude:{CLAUDE}"
        with self.assertRaisesRegex(PortError, "strict_mcp"):
            Session.adopt(f"codex:{CODEX}", strict_mcp=True)
        row = json.loads(
            cli(
                "adopt", ref, "--strict-mcp", "--mcp", "db", "--allow-mcp-tool", "db.read", "--json"
            )
        )
        self.assertTrue(row["strict_mcp"])
        self.assertEqual(row["allowed_mcp_tools"], ["db.read"])
        self.assertEqual(Session.adopt(ref, strict_mcp=True).id, row["id"])
        with self.assertRaisesRegex(PortError, "strict_mcp"):
            self.client.adopt(ref, strict_mcp=False)
        with self.assertRaisesRegex(PortError, "allowed_mcp_tools"):
            invoke(
                self.client,
                "adopt",
                {"session": ref, "mcp": ["db"], "allowed_mcp_tools": ["db.write"]},
                native=True,
            )

    def test_adopt_with_named_mcp_servers(self):
        cli("mcp", "add", "db", "--", "server")
        ref = f"claude:{CLAUDE}"
        with self.assertRaisesRegex(PortError, "Unknown MCP"):
            Session.adopt(ref, mcp=["unknown"])
        self.assertEqual(self.client.list(), [])
        row = json.loads(cli("adopt", ref, "--mcp", "db", "--json"))
        self.assertEqual(row["mcp"], ["db"])
        self.assertEqual(Session.adopt(ref, mcp=["db"]).id, row["id"])
        self.assertEqual(Session.adopt(ref).info()["mcp"], ["db"])
        with self.assertRaisesRegex(PortError, "different MCP"):
            self.client.adopt(ref, mcp=[])
        other = invoke(
            self.client, "adopt", {"session": f"codex:{CODEX}", "mcp": ["db"]}, native=True
        )
        self.assertEqual(other["mcp"], ["db"])

    def test_adopt_with_session_skills(self):
        skill = self.root / "review"
        skill.mkdir()
        (skill / "SKILL.md").write_text("---\nname: review\ndescription: Review changes.\n---\n")
        ref = f"claude:{CLAUDE}"
        row = json.loads(cli("adopt", ref, "--skill", str(skill), "--json"))
        self.assertEqual(row["skills"][0]["name"], "review")
        self.assertEqual(row["skill_mode"], "native")
        with self.assertRaisesRegex(PortError, "different skill_mode"):
            Session.adopt(ref, skills=[skill], skill_mode="mcp")
        self.assertEqual(Session.adopt(ref, skills=[skill]).id, row["id"])
        with self.assertRaisesRegex(PortError, "different skills"):
            self.client.adopt(ref, skills=[])
        # A plain Markdown source grants the same name and description.
        (skill / "SKILL.md").write_text("# Review\n\nReview changes.\n")
        other = invoke(
            self.client,
            "adopt",
            {"session": f"codex:{CODEX}", "skills": [str(skill)], "skill_mode": "mcp"},
            native=True,
        )
        self.assertEqual(other["skills"], row["skills"])
        self.assertEqual(other["skill_mode"], "mcp")

    def test_overview_activity_evidence_and_native_scope(self):
        self.live_claude()
        append(
            self.transcript,
            {
                **self.hello,
                "type": "assistant",
                "message": {
                    "content": [
                        {"type": "thinking", "thinking": "private"},
                        {"type": "tool_use", "name": "Read", "input": "private"},
                    ]
                },
            },
            {**self.hello, "isMeta": True, "message": {"content": "private"}},
            {**self.hello, "message": {"content": [{"type": "tool_result", "content": "private"}]}},
        )
        self.lock.touch()
        with self.lock.open() as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertEqual(self.client.overview(managed=True)["total"], 0)
            self.assertEqual(invoke(self.client, "overview", {})["total"], 0)
            self.assertEqual(
                invoke(self.client, "overview", {"managed": True}, native=True)["total"], 0
            )
            with self.assertRaises(PortError):
                invoke(self.client, "overview", {"managed": False})
            page = invoke(self.client, "overview", {}, native=True)
            self.assertNotIn("private", json.dumps(page))
            self.assertEqual(page["counts"], {"running": 1, "open": 1})
            claude, codex = page["sessions"]
            self.assertEqual(
                (claude["state"], claude["basis"], claude["provider_state"]),
                ("running", "provider", "busy"),
            )
            self.assertEqual(claude["prompt"], "hi")
            self.assertEqual(claude["latest"], {"kind": "tool", "text": "Read"})
            self.assertEqual(codex["basis"], "registration")
            append(
                self.rollout,
                event("task_started"),
                event("user_message", message="test work"),
                event("agent_message", message="need help?"),
                event("exec_command_end", output="private"),
            )
            (cx,) = self.client.overview(provider="codex")["sessions"]
            self.assertEqual(
                (cx["state"], cx["basis"], cx["signal"]), ("running", "transcript", "task_started")
            )
            self.assertEqual(cx["latest"], {"kind": "tool", "text": "exec_command_end"})
            self.assertNotIn("private", json.dumps(cx))
            append(self.rollout, event("agent_message", message="response"), event("task_complete"))
            self.assertEqual(self.client.overview(provider="codex")["counts"], {"completed": 1})
            append(self.rollout, event("task_started"), event("turn_aborted"))
            (hit,) = self.client.overview(attention=True)["sessions"]
            self.assertEqual((hit["state"], hit["status"]), ("interrupted", "open"))
            self.assertNotIn("prompt", hit)
            self.assertNotIn("latest", hit)

            parent = Session.create("echo")
            child = Client(parent=parent.id)
            self.assertEqual(child.call("overview", managed=False)["total"], 0)
            self.assertEqual(invoke(child, "overview", {}, native=True)["total"], 0)
        self.assertEqual(self.client.overview(provider="codex")["total"], 0)

    def test_overview_tail_bounds_missing_history_and_ownership(self):
        adopted = Session.adopt("claude:" + CLAUDE)
        self.live_claude(status="idle")
        (hit,) = self.client.overview()["sessions"]
        self.assertEqual(hit["id"], adopted.id)
        adopted.close()
        append(self.transcript, {**self.hello, "message": {"content": "old prompt" + "x" * 300000}})
        append(
            self.transcript,
            {**self.hello, "type": "assistant", "message": {"content": "recent reply"}},
        )
        with self.transcript.open("ab") as f:
            f.write(b'{"type":"user","message":{"content":"partial"}}')
        (hit,) = json.loads(cli("overview", "--json", "--cwd", str(self.root)))["sessions"]
        self.assertEqual(hit["history"], "tail")
        self.assertEqual(hit["latest"]["text"], "recent reply")
        self.assertNotIn("prompt", hit)
        self.assertEqual(hit["state"], "idle")
        self.transcript.unlink()
        self.live_claude(status="mystery")
        (hit,) = self.client.overview()["sessions"]
        self.assertEqual((hit["history"], hit["state"]), ("unavailable", "open"))

    def test_search_native_messages_and_cursors(self):
        append(
            self.transcript,
            {**self.hello, "timestamp": "2025-01-01T10:00:00Z", "message": {"content": "Café [1]"}},
            {
                **self.hello,
                "type": "assistant",
                "timestamp": "2025-01-02T10:00:00Z",
                "message": {
                    "content": [
                        {"type": "thinking", "thinking": "hidden"},
                        {"type": "text", "text": "x" * 800 + " Café [1] fixed"},
                        {"type": "tool_use", "name": "hidden", "input": "hidden"},
                    ]
                },
            },
            {**self.hello, "isMeta": True, "message": {"content": "hidden"}},
            {**self.hello, "isSidechain": True, "message": {"content": "hidden"}},
            {**self.hello, "message": {"content": [{"type": "tool_result", "content": "hidden"}]}},
        )
        with self.transcript.open("ab") as stream:
            stream.write(b"invalid json\n" + b"x" * (4 * 1024 * 1024) + b"\n")
            stream.write(json.dumps({**self.hello, "message": {"content": "unfinished"}}).encode())
        append(
            self.rollout,
            {**event("user_message", message="CAFÉ [1]"), "timestamp": "2025-01-03T10:00:00Z"},
            event("exec_command_end", output="hidden"),
            {"type": "response_item", "payload": {"message": "hidden"}},
        )

        rows = self.client.search("café [1]")
        self.assertEqual([r["id"] for r in rows], ["codex:" + CODEX, "claude:" + CLAUDE])
        self.assertEqual([r["kind"] for r in rows], ["prompt", "message"])
        self.assertTrue(rows[1]["snippet"].endswith("Café [1] fixed"))
        self.assertLess(len(rows[1]["snippet"]), 200)
        for row in rows:
            self.assertEqual(row["source"], "native")
            hit = self.client.inspect(row["ref"], after=row["after"], limit=1)["events"][0]
            self.assertEqual((hit["kind"], hit["at"]), (row["kind"], row["at"]))
            self.assertIn("café [1]", hit["text"].lower())
        self.assertEqual(self.client.search("café [1]", since="2025-01-03T00:00:00Z"), rows[:1])
        self.assertEqual(self.client.search("café [1]", provider="claude"), rows[1:])
        self.assertEqual(self.client.search("café [1]", open=True), [])
        self.live_claude()
        self.assertEqual(
            [r["id"] for r in self.client.search("café [1]", open=True)], [rows[1]["id"]]
        )
        for query in ("hidden", "exec_command_end", "unfinished"):
            self.assertEqual(self.client.search(query), [])
        with self.transcript.open("ab") as stream:
            stream.write(b"\n")
        self.assertEqual(len(self.client.search("unfinished")), 1)
        self.assertEqual(self.client.list(), [])

    def test_search_adoption_and_scope(self):
        ref = "claude:" + CLAUDE
        append(self.transcript, {**self.hello, "message": {"content": "shared history"}})
        args = {"query": "shared"}
        self.assertEqual(invoke(self.client, "search", args), [])
        self.assertEqual(invoke(self.client, "search", args, native=True)[0]["id"], ref)
        with self.assertRaises(PortError):
            invoke(self.client, "search", {**args, "managed": False})

        owner = Session.adopt(ref)
        (hit,) = self.client.search("shared", open=True)
        self.assertEqual((hit["id"], hit["ref"], hit["source"]), (owner.id, ref, "native"))
        self.assertEqual(self.client.search("shared", managed=True), [])
        owner.send("shared again")
        owner.wait()
        (hit,) = self.client.search("shared")
        self.assertEqual((hit["id"], hit["ref"], hit["source"]), (owner.id, owner.id, "managed"))
        child = owner.spawn("echo", prompt="shared child")
        child.wait()
        unrelated = Session.create("echo", prompt="shared unrelated")
        unrelated.wait()
        scoped = Client(parent=owner.id)
        visible = scoped.call("search", query="shared", managed=False)
        self.assertEqual([r["id"] for r in visible], [child.id])
        self.assertEqual(invoke(scoped, "search", args, native=True), visible)
        self.assertEqual(Client(parent=child.id).search("shared"), [])

    def test_search_escaped_keys_and_tied_timestamps(self):
        append(self.rollout, event("user_message", message="retry first"))
        with self.rollout.open("a") as stream:
            stream.write(
                r'{"type":"event_\u006dsg","payload":{"type":"agent_message","message":"ret\u0072y last"}}'
                + "\n"
            )
        (hit,) = self.client.search("RETRY")
        self.assertEqual(hit["snippet"], "retry last")
        self.assertEqual(hit["kind"], "message")

    def test_external_lifecycle(self):
        self.assertEqual(self.client.discover(), [])
        self.live_claude()
        self.lock.touch()
        with self.lock.open() as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            rows = self.client.discover()
            self.assertEqual({r["provider"] for r in rows}, {"codex", "claude"})
            self.assertTrue(all(r["status"] == "open" and not r["adoptable"] for r in rows))
            for row in rows:
                with self.assertRaisesRegex(PortError, "open"):
                    self.client.adopt(row["id"])
        self.assertEqual(len(self.client.discover()), 1)
        self.assertEqual(self.client.list(), [])
        self.assertEqual(self.client.list(native=True)[0]["provider_state"], "busy")
        self.register.unlink()
        self.assertEqual(len(self.client.discover(all=True)), 2)

    def test_missing_transcript_and_reused_pid(self):
        self.live_claude()
        self.transcript.unlink()
        row = self.client.discover()[0]
        self.assertFalse(row["has_history"])
        self.assertEqual(self.client.inspect(row["id"])["events"], [])
        if Path("/proc/self/stat").exists():
            self.live_claude(procStart="1")
            self.assertEqual(self.client.discover(), [])

    def test_guard_after_adoption(self):
        for sid in (CODEX, CLAUDE):
            session = Session.adopt(sid[:8])
            self.assertEqual(session.info()["native_id"], sid)
            self.assertEqual(session.info()["cwd"], str(self.root))
            self.assertEqual(session.info()["turn"], 0)
            self.assertEqual(self.client.adopt(sid)["id"], session.id)
            self.assertEqual([e["kind"] for e in session.events()], ["created", "adopted"])
        self.live_claude()
        self.assertEqual(self.client.discover(all=True), [])
        with self.assertRaisesRegex(PortError, "open"):
            session.send("must not start")
        with self.assertRaisesRegex(PortError, "open"):
            self.client.send("claude:" + CLAUDE, "must not start via alias")
        self.assertEqual(session.info()["turn"], 0)
        session.close()
        self.assertEqual(len(self.client.discover()), 1)

    def test_backend_choice_for_adoption(self):
        ref = "claude:" + CLAUDE
        s = Session.adopt(ref, backend="pty")
        self.assertEqual(s.info()["backend"], "pty")
        self.assertEqual(self.client.adopt(ref)["id"], s.id)
        with self.assertRaisesRegex(PortError, "different backend"):
            self.client.adopt(ref, backend="protocol")
        self.assertEqual(s.info()["turn"], 0)

    def test_concurrent_adoption(self):
        with ThreadPoolExecutor(4) as pool:
            rows = list(pool.map(self.client.adopt, [CODEX] * 5))
        self.assertEqual(len({r["id"] for r in rows}), 1)

    def test_send_adopts_and_reuses_saved_session(self):
        for provider, sid, backend in (("claude", CLAUDE, "exec"), ("codex", CODEX, "protocol")):
            with self.subTest(provider=provider):
                ref = f"{provider}:{sid}"
                prefix = f"{provider}:{sid[:8]}"
                row = json.loads(cli("send", prefix, "-", "--json", stdin="hello"))
                self.assertEqual(row["native_id"], sid)
                self.assertEqual(row["permission_mode"], "auto")
                self.assertEqual(row["backend"], backend)
                self.assertEqual(row["cwd"], str(self.root))
                self.assertEqual(row["turn"], 1)
                session = Session(row["id"])
                self.assertEqual(session.wait(timeout=5), "resumed:hello")
                reply = json.loads(cli("send", ref, "again", "--wait", "-t", "5", "--json"))
                self.assertEqual(reply["session"], session.id)
                self.assertEqual(reply["turn"], 2)
                self.assertEqual(reply["answer"], "resumed:again")
                self.assertEqual(self.client.adopt(ref)["id"], session.id)
                self.assertEqual([e["kind"] for e in session.events()].count("adopted"), 1)
                session.close()

    def test_send_preserves_explicit_adoption(self):
        ref = "claude:" + CLAUDE
        session = Session.adopt(ref, name="original", backend="protocol")
        self.assertEqual(cli("send", ref, "first"), session.id)
        self.assertEqual(session.wait(timeout=5), "resumed:first")
        self.assertEqual(Session("original").info()["backend"], "protocol")
        self.assertEqual(self.client.send(ref, "second")["id"], session.id)
        self.assertEqual(session.wait(timeout=5), "resumed:second")
        self.assertEqual(len(self.client.list()), 1)

    def test_send_rejects_unsafe_or_invalid_adoption(self):
        ref = "claude:" + CLAUDE
        with self.assertRaisesRegex(PortError, "nonempty"):
            self.client.send(ref, " ")
        error = json.loads(cli("send", ref, "no", "--wait", "-t", "-1", "--json", code=1))
        self.assertIn("nonnegative", error["error"])
        with self.assertRaisesRegex(PortError, "open Claude"):
            self.client.native_send(ref, "live only")
        self.live_claude()
        error = json.loads(cli("send", ref, "no", "--json", code=1))["error"]
        self.assertIn("no supported inbox", error)
        self.register.unlink()
        self.register = self.register.with_name("2000000000.json")
        self.live_claude(pid=2000000000)
        with self.assertRaisesRegex(PortError, "unverified"):
            self.client.send(ref, "no")
        self.register.unlink()
        self.transcript.write_text(
            json.dumps({**self.hello, "cwd": str(self.root / "gone")}) + "\n"
        )
        with self.assertRaisesRegex(PortError, "working directory"):
            self.client.send(ref, "no")
        self.assertEqual(self.client.list(all=True), [])

    def test_claude_inbox(self):
        ref = "claude:" + CLAUDE
        path = self.root / f"{os.getpid()}.sock"
        with socket.socket(socket.AF_UNIX) as listener:
            listener.settimeout(3)
            try:
                listener.bind(str(path))
            except PermissionError:
                self.skipTest("Host blocks binding Unix sockets")
            listener.listen()
            prompt = 'test\n"second line" →'
            for kind in ("interactive", "bg"):
                self.live_claude(kind=kind, messagingSocketPath=str(path), peerProtocol=1)
                row = self.client.discover()[0]
                self.assertEqual(row["live_transports"], ["inbox"])
                self.assertNotIn(str(path), json.dumps(row))
                if kind == "interactive":
                    reply = json.loads(cli("send", ref, "-", "--json", stdin=prompt))
                else:
                    reply = invoke(
                        self.client, "native_send", {"session": ref, "prompt": prompt}, native=True
                    )
                self.assertEqual(
                    reply, {"id": ref, "transport": "inbox", "action": "posted", "confirmed": False}
                )
                conn, _ = listener.accept()
                with conn, conn.makefile("rb") as stream:
                    packet = stream.read()
                self.assertEqual(packet.count(b"\n"), 1)
                self.assertEqual(
                    json.loads(packet),
                    {"type": "user", "message": {"role": "user", "content": prompt}},
                )
            # The daemon must never follow a socket symlink, even to a valid listener.
            alias = self.root / "other" / path.name
            alias.parent.mkdir(mode=0o700)
            alias.symlink_to(path)
            self.live_claude(messagingSocketPath=str(alias))
            with self.assertRaisesRegex(PortError, "private directory"):
                self.client.send(ref, prompt)
            listener.setblocking(False)
            with self.assertRaises(BlockingIOError):
                listener.accept()
        self.assertEqual(self.client.list(all=True), [])

    def test_claude_live_guards(self):
        ref = "claude:" + CLAUDE
        with self.assertRaisesRegex(PortError, "open Claude"):
            self.client.send(ref, "no", tmux=True)
        with self.assertRaisesRegex(PortError, "--tmux"):
            self.client.send("codex:" + CODEX, "no", tmux=True)
        self.live_claude(tmux="test:@1.%3")
        for flag, reason in [
            (["--wait"], "no supported inbox"),
            (["--timeout", "2"], "--wait"),
            (["--tmux", "--wait"], "idle"),
        ]:
            error = json.loads(cli("send", ref, "no", *flag, "--json", code=1))
            self.assertIn(reason, error["error"])
        with self.assertRaisesRegex(PortError, "idle"):
            self.client.send(ref, "no", tmux=True)
        with self.assertRaisesRegex(PortError, "no supported inbox"):
            self.client.send(ref, "must never fall back to tmux")
        self.assertEqual(self.client.list(all=True), [])
        child = Client(parent=Session.create("echo").id)
        with self.assertRaisesRegex(PortError, "operator"):
            child.send(ref, "blocked", tmux=True)
        with self.assertRaisesRegex(PortError, "operator"):
            child.send(ref, "blocked")
        with self.assertRaisesRegex(PortError, "operator"):
            invoke(self.client, "send", {"session": ref, "prompt": "no"})
        with self.assertRaisesRegex(PortError, "terminal"):
            self.client.native_interrupt(ref)

    def test_competing_sends_and_full_pool(self):
        ref = "codex:" + CODEX
        with ThreadPoolExecutor(2) as pool:
            results = [pool.submit(self.client.send, ref, "sleep") for _ in range(2)]
        success, rejected = sorted(results, key=lambda future: future.exception() is not None)
        session = Session(success.result()["id"])
        with self.assertRaisesRegex(PortError, "already running"):
            rejected.result()
        with self.assertRaisesRegex(PortError, "limit"):
            self.client.send("claude:" + CLAUDE, "no room")
        self.assertEqual(len(self.client.list(all=True)), 1)
        session.interrupt()

    def test_send_native_access_requires_operator_opt_in(self):
        ref = "codex:" + CODEX
        args = {"session": ref, "prompt": "resume"}
        child = Client(parent=Session.create("echo").id)
        with self.assertRaisesRegex(PortError, "operator"):
            child.send(ref, "blocked")
        for client, native in [(self.client, False), (child, True)]:
            with self.assertRaises(PortError):
                invoke(client, "send", args, native=native)
        self.assertEqual(len(self.client.list()), 1)
        row = invoke(self.client, "send", args, native=True)
        self.assertEqual(Session(row["id"]).wait(timeout=5), "resumed:resume")

    def test_live_timeout_without_wait_does_not_dispatch(self):
        self.lock.touch()
        with self.lock.open() as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            error = json.loads(
                cli("send", "codex:" + CODEX, "no", "--timeout", "2", "--json", code=1)
            )
            self.assertIn("--wait", error["error"])
        self.assertEqual(self.client.list(), [])

    def test_safe_paths_and_prefixes(self):
        other = self.transcript.with_name(CLAUDE[:-1] + "1.jsonl")
        append(other, {**self.hello, "sessionId": other.stem})
        with self.assertRaisesRegex(PortError, "Ambiguous"):
            self.client.inspect(CLAUDE[:8])
        with self.assertRaisesRegex(PortError, "Ambiguous"):
            self.client.send("claude:" + CLAUDE[:8], "no")
        self.assertEqual(self.client.list(), [])
        with self.assertRaises(PortError):
            self.client.inspect("claude:../../etc/passwd")
        other.unlink()
        other.symlink_to(self.transcript)
        self.assertEqual(len(self.client.discover(all=True, provider="claude")), 1)
        self.transcript.write_text("invalid json\n")
        with self.assertRaises(PortError):
            self.client.adopt(CLAUDE)

    def test_claude_visible_messages_only_and_partial_tail(self):
        append(
            self.transcript,
            {
                "type": "assistant",
                "message": {
                    "content": [
                        {"type": "thinking", "thinking": "private"},
                        {"type": "text", "text": "hello"},
                    ]
                },
            },
            {
                "type": "user",
                "message": {"content": [{"type": "tool_result", "content": "private"}]},
            },
            {
                "type": "assistant",
                "message": {"content": [{"type": "tool_use", "name": "Read", "input": "private"}]},
            },
            {**self.hello, "isMeta": True, "message": {"content": "private"}},
        )
        with self.transcript.open("a") as f:
            f.write('{"type":"assistant","message":{"content":')
        page = self.client.inspect(CLAUDE)
        self.assertEqual([e["text"] for e in page["events"]], ["hi", "hello", "Read"])
        with self.transcript.open("a") as f:
            f.write('"done"}}\n')
        next_page = self.client.inspect(CLAUDE, after=page["cursor"])
        self.assertEqual([e["text"] for e in next_page["events"]], ["done"])
        self.assertEqual(self.client.inspect(CLAUDE, after=next_page["cursor"])["events"], [])

    def test_codex_legacy_and_paginated(self):
        append(
            self.rollout,
            event("user_message", message="first"),
            event("agent_message", message="reply"),
        )
        page = self.client.inspect(CODEX, after=0, limit=1)
        self.assertEqual(page["events"][0]["text"], "first")
        self.assertEqual(
            self.client.inspect(CODEX, after=page["cursor"])["events"][0]["text"], "reply"
        )
        self.rollout.write_text("")
        self.meta["payload"]["history_mode"] = "paginated"
        append(
            self.rollout,
            self.meta,
            event("user_message", message="duplicate"),
            {"type": "response_item", "payload": {"role": "developer", "content": "private"}},
            event(
                "item_completed",
                item={"type": "UserMessage", "content": [{"type": "text", "text": "foo"}]},
            ),
            event("item_completed", item={"type": "FileChange", "input": "private"}),
            event(
                "item_completed",
                item={"type": "AgentMessage", "content": [{"type": "Text", "text": "bar"}]},
            ),
        )
        self.assertEqual(
            [e["text"] for e in self.client.inspect(CODEX)["events"]], ["foo", "FileChange", "bar"]
        )
        self.assertEqual(self.client.search("bar")[0]["kind"], "message")
        self.assertEqual(self.client.search("duplicate"), [])
        self.assertEqual(self.client.search("private"), [])

    def test_opt_in_and_child_isolation(self):
        self.live_claude()
        self.assertEqual(snapshot(self.client)["sessions"], [])
        self.assertEqual(len(snapshot(self.client, native=True)["sessions"]), 1)
        with self.assertRaises(PortError):
            activity(self.client, "claude:" + CLAUDE, False)
        with self.assertRaises(PortError):
            invoke(self.client, "discover", {})
        self.assertEqual(len(invoke(self.client, "discover", {}, native=True)), 1)
        child = Client(parent=Session.create("echo").id)
        self.assertNotIn("discover", [t["name"] for t in catalog(child, native=True)])
        for op in ("discover", "inspect", "adopt", "native_send", "native_interrupt"):
            with self.assertRaisesRegex(PortError, "operator"):
                child.call(op, session=CLAUDE)

    def test_ls_filters(self):
        active = Session.create("echo")
        closed = Session.create("echo")
        closed.close()
        self.live_claude()
        self.lock.touch()
        with self.lock.open() as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            visible = [active.id, "claude:" + CLAUDE, "codex:" + CODEX]
            for flags, expected in [
                ([], visible),
                (["--managed"], [active.id]),
                (["-a"], [*visible, closed.id]),
                (["--all", "--managed"], [active.id, closed.id]),
            ]:
                with self.subTest(flags=flags):
                    rows = json.loads(cli("ls", *flags, "--json"))
                    self.assertCountEqual([row["id"] for row in rows], expected)
            table = cli("ls").splitlines()[1:]
            self.assertCountEqual([line.split()[0] for line in table], visible)
        # A saved transcript alone does not belong in either listing.
        self.register.unlink()
        self.assertEqual(json.loads(cli("ls", "--json")), self.client.list())
        self.assertEqual(json.loads(cli("ls", "-a", "--json")), self.client.list(all=True))

    def test_ls_child_scope(self):
        self.live_claude()
        root = Session.create("echo")
        child = root.spawn("echo")
        with patch.dict(os.environ, AGP_PARENT=root.id):
            for flags in ([], ["--all"], ["--managed"]):
                rows = json.loads(cli("ls", *flags, "--json"))
                self.assertEqual([row["id"] for row in rows], [child.id])

    def test_cli(self):
        def run(*args):
            return json.loads(cli(*args, "--json"))

        self.live_claude()
        ref = run("discover")[0]["id"]
        self.assertEqual(run("ls")[0]["id"], ref)
        self.assertEqual(run("inspect", ref)["events"][0]["text"], "hi")
        self.register.unlink()
        self.assertEqual(run("adopt", ref, "-n", "test")["native_id"], CLAUDE)
        self.assertEqual(run("show", "test")["native_id"], CLAUDE)
        self.live_claude()
        self.assertEqual(run("ls"), self.client.list())


class FakeSocket:
    def __init__(self, state):
        self.state = state
        self.requests = []

    async def send(self, data):
        self.requests.append(json.loads(data))

    async def recv(self):
        req = self.requests[-1]
        responses = {
            "thread/read": {"thread": {"status": {"type": self.state}, "id": CODEX}},
            "thread/turns/list": {"data": [{"id": "turn-1", "status": "inProgress"}]},
            "turn/start": {"turn": {"id": "turn-2"}},
        }
        return json.dumps({"id": req["id"], "result": responses.get(req["method"], {})})


class LiveControl(unittest.IsolatedAsyncioTestCase):
    async def test_send_routes_to_live_codex_once_without_adopting(self):
        with tempfile.TemporaryDirectory() as root:
            port = Port(Path(root))
            self.addCleanup(port.store.db.close)
            item = Native("codex", CODEX, root, 0, status="open")
            with (
                patch("agport.daemon.native.resolve", return_value=item),
                patch("agport.daemon.control") as control,
            ):
                control.return_value = {"id": item.ref, "action": "steered", "turn_id": "turn-1"}
                reply = await port.dispatch("send_ref", session=item.ref, prompt="more")
                self.assertEqual(reply, control.return_value)
                control.assert_awaited_once_with(item, "more")
                control.side_effect = PortError("lost reply")
                with self.assertRaisesRegex(PortError, "lost reply"):
                    await port.dispatch("send_ref", session=item.ref, prompt="follow up")
                self.assertEqual(control.await_count, 2)
                self.assertEqual(port.store.sessions(True), [])

    async def test_native_methods_pin_active_turn(self):
        for state, prompt, method, key in [
            ("active", "more", "turn/steer", "expectedTurnId"),
            ("active", None, "turn/interrupt", "turnId"),
            ("idle", "go", "turn/start", None),
        ]:
            socket = FakeSocket(state)
            await command(socket, CODEX, prompt)
            self.assertEqual(socket.requests[-1]["method"], method)
            if key:
                self.assertEqual(socket.requests[-1]["params"][key], "turn-1")
            self.assertNotIn("thread/resume", [r["method"] for r in socket.requests])

    async def test_no_takeover(self):
        for state in ("idle", "notLoaded"):
            with self.assertRaises(PortError):
                await command(FakeSocket(state), CODEX, None)
