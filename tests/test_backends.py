import asyncio
import base64
import concurrent.futures
import json
import os
import select
import sqlite3
import subprocess
import sys
import termios
import time
from types import SimpleNamespace
from unittest.mock import patch

from test_port import PortTestCase, cli

from agport import Client, PortError, Session, TurnError
from agport.common import MAX_FRAME
from agport.mcp import invoke
from agport.providers import receive
from agport.store import Store
from agport.terminal import set_size

MODES = [
    (provider, backend)
    for provider in ("codex", "claude")
    for backend in ("exec", "protocol", "pty")
]


def eventually(fn, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if result := fn():
            return result
        time.sleep(0.02)
    raise AssertionError("condition timed out")


class Backends(PortTestCase):
    def test_stdout_noise_limit_resets_for_each_event(self):
        async def check():
            stream = asyncio.StreamReader(limit=MAX_FRAME)
            proc = SimpleNamespace(stdout=stream)
            noise = b"\xff" + b"x" * 140000 + b"\n"
            frame = b'{"ok":true}\n'
            stream.feed_data((noise + frame) * 2 + noise * 2 + frame)
            stream.feed_eof()
            for _ in range(2):
                self.assertEqual(await receive(proc), {"ok": True})
            with self.assertRaisesRegex(PortError, "Too much non-JSON"):
                await receive(proc)

        asyncio.run(check())

    def assert_reaped(self, pid):
        self.assertIsInstance(pid, int)
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    def test_session_lifetime_and_resume(self):
        for provider, backend in MODES:
            with self.subTest(provider=provider, backend=backend):
                s = Session.create(
                    provider, backend=backend, cwd=self.project, prompt="hello", model="model-1"
                )
                self.assertEqual(s.wait(timeout=6), "first:hello")
                row = s.info()
                self.assertEqual(row["backend"], backend)
                self.assertEqual(row["native_id"], provider + "-thread")
                pid = row["pid"]
                self.assertEqual(bool(pid), backend != "exec")
                other = Session(s.id)
                turn = other.send("hello again\nsecond line →")
                self.assertEqual(other.wait(timeout=6), "resumed:hello again\nsecond line →")
                self.assertEqual(turn, 2)
                self.assertEqual(s.wait(timeout=1), "first:hello")
                self.assertEqual(other.info()["pid"], pid)
                self.assertEqual(self.client.list()[0]["pid"], pid)
                self.stop()
                if pid:
                    self.assert_reaped(pid)
                self.assertEqual(s.info()["backend"], backend)
                self.assertIsNone(s.info()["pid"])
                s.send("after restart")
                self.assertEqual(s.wait(timeout=6), "resumed:after restart")
                pid = s.info()["pid"]
                s.close()
                if pid:
                    self.assert_reaped(pid)
                self.assertIsNone(s.info()["pid"])
                self.assertEqual(self.client.call("status")["processes"], 0)
                self.assertFalse(list(self.home.glob("tty-*")))

    def test_cli_mcp_and_capabilities(self):
        matrix = json.loads(cli("providers", "--json"))
        self.assertEqual(matrix, self.client.providers())
        self.assertEqual(matrix, invoke(self.client, "providers", {}))
        self.assertEqual(matrix["codex"]["default"], "protocol")
        self.assertEqual(matrix["claude"]["default"], "exec")
        self.assertEqual(list(matrix["echo"]["backends"]), ["exec"])
        self.assertTrue(matrix["claude"]["backends"]["pty"]["interactive"])
        for provider, info in matrix.items():
            for backend, capabilities in info["backends"].items():
                self.assertEqual(
                    capabilities["continue_session"], provider != "echo" and backend != "pty"
                )
        for provider, backend in MODES:
            with self.subTest(provider=provider, backend=backend):
                row = json.loads(cli("new", provider, "--backend", backend, "--json"))
                self.assertEqual(row["backend"], backend)
                self.assertIn(backend, cli("ls"))
                scoped = Client(parent=row["id"])
                child = invoke(
                    scoped, "new", {"provider": provider, "backend": backend, "prompt": "nested"}
                )
                self.assertEqual(child["backend"], backend)
                self.assertEqual(child["parent"], row["id"])
                self.assertEqual(Session(child["id"]).wait(timeout=6), "first:nested")
                invoke(scoped, "close", {"session": child["id"]})
                cli("close", row["id"])

    def test_invalid_backend_is_rejected_before_creation(self):
        for provider, backend in [
            ("echo", "pty"),
            ("echo", "protocol"),
            ("claude", "native"),
            ("codex", ""),
            ("codex", "bad"),
        ]:
            with self.assertRaisesRegex(PortError, "backend"):
                self.client.create(provider, backend=backend, worktree=True)
        self.assertEqual(self.client.list(), [])
        self.assertFalse((self.home / "worktrees").exists())
        cli("new", "codex", "--backend", "native", code=2)

    def test_pty_prompt_validation_precedes_dispatch(self):
        with self.assertRaisesRegex(PortError, "control"):
            Session.create("codex", backend="pty", prompt="text\x1b[201~\ry")
        self.assertEqual(self.client.list(), [])
        s = Session.create("claude", backend="pty", prompt="one")
        s.wait(timeout=6)
        pid = s.info()["pid"]
        for prompt in ("\x03interrupt", "→" * 45000):
            with self.assertRaises(PortError):
                s.send(prompt)
        self.assertEqual(s.info()["turn"], 1)
        self.assertEqual(s.info()["pid"], pid)
        s.send("ask")
        with self.assertRaisesRegex(PortError, "Turn changed"):
            self.client.call("interrupt", session=s.id, turn=1)
        self.assertEqual(s.info()["status"], "running")
        s.interrupt()

    def test_pty_failure_keeps_control_plane_available(self):
        with patch.dict(os.environ, PATH=str(self.root)):
            (self.root / "claude").rename(self.root / "unavailable")
            self.assertFalse(self.client.providers()["claude"]["installed"])
            s = Session.create("claude", backend="pty", prompt="test")
            with self.assertRaisesRegex(TurnError, "Missing executable"):
                s.wait(timeout=6)
            self.assertFalse(list(self.home.glob("tty-*")))
            self.assertEqual(Session.create("echo", prompt="ready").wait(timeout=6), "ready")

    def test_migrate_old_sessions(self):
        path = self.root / "legacy.db"
        db = sqlite3.connect(path)
        db.execute("""CREATE TABLE sessions (id TEXT PRIMARY KEY, name TEXT, parent TEXT,
            provider TEXT NOT NULL, model TEXT, cwd TEXT NOT NULL, branch TEXT, native_id TEXT,
            created REAL NOT NULL, closed REAL)""")
        db.execute("CREATE VIEW overview AS SELECT s.* FROM sessions s")
        for p in ("codex", "claude", "echo"):
            db.execute(
                "INSERT INTO sessions(id,provider,cwd,created,native_id) VALUES(?,?,?,1,?)",
                (p, p, "/", p + "-saved"),
            )
        db.commit()
        db.close()
        for _ in range(2):
            store = Store(path)
            self.assertEqual(store.get("codex")["backend"], "protocol")
            self.assertEqual(store.get("claude")["backend"], "exec")
            self.assertEqual(store.get("echo")["backend"], "exec")
            self.assertEqual(store.get("codex")["native_id"], "codex-saved")
            self.assertEqual(len(store.sessions()), 3)
            store.db.close()

    def test_idle_process_exit_or_eviction(self):
        with patch.dict(os.environ, AGP_MAX_JOBS="1"):
            s = Session.create("codex", backend="protocol", prompt="exit-after")
            self.assertEqual(s.wait(timeout=6), "first:exit-after")
            eventually(lambda: s.info()["pid"] is None)
            s.send("two")
            self.assertEqual(s.wait(timeout=6), "resumed:two")
            pid = s.info()["pid"]
            s2 = Session.create("claude", backend="pty", prompt="three")
            self.assertEqual(s2.wait(timeout=6), "first:three")
            self.assert_reaped(pid)
            self.assertIsNone(s.info()["pid"])
            self.assertEqual(self.client.call("status")["processes"], 1)
            s.send("four")
            self.assertEqual(s.wait(timeout=6), "resumed:four")
            self.assertEqual(s.info()["turn"], 3)

    def test_interrupt_running_tree_and_resume(self):
        for backend in ("protocol", "pty", "exec"):
            with self.subTest(backend=backend):
                root = Session.create("codex", backend=backend, prompt="hello")
                child = root.spawn("claude", backend=backend, prompt="hello")
                for s in (root, child):
                    self.assertEqual(s.wait(timeout=6), "first:hello")
                    s.send("sleep")
                pids = [eventually(lambda s=s: s.info()["pid"]) for s in (root, child)]
                with self.assertRaises(TimeoutError):
                    child.wait(timeout=0.25)
                root.interrupt(tree=True)
                for pid, s in zip(pids, (root, child)):
                    self.assert_reaped(pid)
                    with self.assertRaises(TurnError) as err:
                        s.wait(timeout=1)
                    self.assertEqual(err.exception.turn["status"], "interrupted")
                    s.send("continue")
                    self.assertEqual(s.wait(timeout=6), "resumed:continue")
                child.close()
                root.close()

    def test_failures_never_replay(self):
        for provider, backend in MODES:
            with self.subTest(provider=provider, backend=backend):
                s = Session.create(provider, backend=backend, prompt="one")
                s.wait(timeout=6)
                failing = "eof" if (provider, backend) == ("codex", "pty") else "fail"
                s.send(failing)
                with self.assertRaises(TurnError):
                    s.wait(timeout=6)
                self.assertIsNone(s.info()["pid"])
                self.assertEqual(
                    [e["text"] for e in s.events() if e["kind"] == "prompt"], ["one", failing]
                )
                s.send("recover")
                self.assertEqual(s.wait(timeout=6), "resumed:recover")
                s.close()

    def test_concurrent_workers_and_pinned_answers(self):
        def work(pair):
            provider, backend = pair
            prompt = provider + "-" + backend
            s = Session.create(provider, backend=backend, prompt=prompt)
            self.assertEqual(s.wait(timeout=10), "first:" + prompt)
            s.send("next")
            self.assertEqual(s.wait(timeout=10), "resumed:next")
            self.assertEqual(s.wait(turn=1, timeout=1), "first:" + prompt)
            return s

        with concurrent.futures.ThreadPoolExecutor(6) as pool:
            sessions = list(pool.map(work, MODES))
        pids = [s.info()["pid"] for s in sessions if s.info()["pid"]]
        self.assertEqual(len(set(pids)), 4)
        self.stop()
        for pid in pids:
            self.assert_reaped(pid)

    def test_terminal_scope_cursor_and_single_writer(self):
        parent = Session.create("echo")
        child = parent.spawn("claude", backend="pty", prompt="ask")
        args = {"session": child.id, "token": "one", "turn": 1, "after": 0}
        eventually(lambda: child.info()["pid"])
        with self.assertRaisesRegex(PortError, "operator"):
            Client(parent=parent.id).call("terminal", **args)

        def output():
            reply = self.client.call("terminal", **args)
            if b"terminal-ready" in base64.b64decode(reply["data"]):
                return reply

        args["after"] = eventually(output)["after"]
        self.assertEqual(self.client.call("terminal", **args)["data"], "")
        with self.assertRaisesRegex(PortError, "attached"):
            self.client.call("terminal", **{**args, "token": "two"})
        self.client.call("terminal", **args, detach=True)
        with self.assertRaisesRegex(PortError, "turn changed"):
            self.client.call("terminal", **{**args, "turn": 0})
        self.client.call("terminal", **{**args, "token": "two"}, data="eQ==")
        self.assertEqual(child.wait(timeout=5), "first:y")
        self.assertFalse(any("terminal-ready" in e["text"] for e in child.events()))

    def test_attach_real_terminal_and_detach(self):
        s = Session.create("codex", backend="pty", prompt="ask")
        eventually(lambda: s.info()["pid"])
        master, slave = os.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        set_size(slave, 36, 100)
        saved = termios.tcgetattr(slave)
        for key in (b"\x1d", b"y", b"\x03"):
            if key == b"\x03":
                self.assertEqual(s.wait(timeout=3), "first:y")
                s.send("ask")
            p = subprocess.Popen(
                [sys.executable, "-m", "agport", "attach", s.id, "-i"],
                stdin=slave,
                stdout=slave,
                stderr=subprocess.PIPE,
            )
            try:

                def ready():
                    if select.select([master], [], [], 0.1)[0]:
                        return b"terminal-ready" in os.read(master, 65536)

                eventually(ready)
                os.write(master, key)
                _, err = p.communicate(timeout=6)
                self.assertEqual(p.returncode, 0, err)
                self.assertEqual(termios.tcgetattr(slave), saved)
                if key == b"\x1d":
                    self.assertEqual(s.info()["status"], "running")
            finally:
                if p.poll() is None:
                    p.kill()
                    p.communicate()
        with self.assertRaises(TurnError):
            s.wait(timeout=3)
        self.assertEqual(s.info()["status"], "interrupted")
