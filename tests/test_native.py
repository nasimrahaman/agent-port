"""Private, synthetic provider homes. No CLI login, socket server or model required."""

import fcntl
import json
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from test_port import cli

from agport import Client, PortError, Session
from agport.control import command
from agport.dashboard import activity, snapshot
from agport.mcp import catalog, invoke

CLAUDE = "33333333-aaaa-4444-8888-aaaaaaaaaaaa"
CODEX = "12345678-bbbb-4444-8888-aaaaaaaaaaaa"


def append(path, *rows):
    with path.open("a") as stream:
        for row in rows:
            print(json.dumps(row), file=stream)


def event(kind, **fields):
    return {"type": "event_msg", "payload": {"type": kind, **fields}}


class NativeSessions(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        cl, cx = self.root / "cc", self.root / "codex"
        env = patch.dict(
            os.environ,
            CLAUDE_CONFIG_DIR=str(cl),
            CODEX_HOME=str(cx),
            AGP_HOME=str(self.root / "port"),
            AGP_PARENT="",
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

    def test_safe_paths_and_prefixes(self):
        other = self.transcript.with_name(CLAUDE[:-1] + "1.jsonl")
        append(other, {**self.hello, "sessionId": other.stem})
        with self.assertRaisesRegex(PortError, "Ambiguous"):
            self.client.inspect(CLAUDE[:8])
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
