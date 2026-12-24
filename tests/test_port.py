import concurrent.futures
import json
import os
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from agport import Client, PortError, Session, TurnError
from agport.dashboard import loopback_host, page, snapshot
from agport.mcp import invoke
from agport.providers import launch
from agport.store import Store


def cli(*args, stdin="", code=0):
    p = subprocess.run(
        [sys.executable, "-m", "agport", *args],
        input=stdin,
        text=True,
        capture_output=True,
        timeout=15,
        check=False,
    )
    if p.returncode != code:
        raise AssertionError((p.returncode, p.stdout, p.stderr))
    return p.stdout.strip()


class PortTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / "port"
        self.project = self.root / "a repo"
        self.project.mkdir()
        for name in ("claude", "codex", "agy"):
            exe = self.root / name
            fixture = "agy_fixture.py" if name == "agy" else "provider_fixture.py"
            shutil.copyfile(Path(__file__).with_name(fixture), exe)
            exe.chmod(0o700)
        env = patch.dict(
            os.environ,
            {
                "AGP_HOME": str(self.home),
                "HOME": str(self.root),
                "AGP_PARENT": "",
                "CLAUDE_CONFIG_DIR": str(self.root / "claude-home"),
                "CODEX_HOME": str(self.root / "codex-home"),
                "AGP_MAX_CHILDREN": "3",
                "AGP_MAX_DEPTH": "2",
                "AGP_MAX_JOBS": "8",
                "PATH": str(self.root) + os.pathsep + os.environ["PATH"],
            },
        )
        env.start()
        for key in (
            "ANTHROPIC_API_KEY",
            "ANTHROPIC_AUTH_TOKEN",
            "ANTHROPIC_BASE_URL",
            "CLAUDE_CODE_OAUTH_TOKEN",
            "OPENAI_API_KEY",
            "OPENAI_BASE_URL",
            "GOOGLE_GEMINI_BASE_URL",
            "GEMINI_API_KEY",
            "AGY_ADC_AUTH",
            "AGP_ALLOW_BYPASS",
            "AGP_EVENT_BYTES",
            "AGP_TURN_EVENT_BYTES",
            "AGP_RAW_EVENTS",
        ):
            os.environ.pop(key, None)
        self.addCleanup(env.stop)
        self.addCleanup(self.stop)
        self.client = Client()

    def stop(self):
        try:
            Client(autostart=False).call("stop")
        except PortError:
            return
        for _ in range(100):
            if not (self.home / "requests").exists():
                break
            time.sleep(0.02)


class Integration(PortTestCase):
    def test_search_managed_history(self):
        first = Session.create("echo", cwd=self.project, name="review", prompt="fix [ABC].")
        first.wait()
        first.send("unrelated")
        first.wait()
        first.close()
        sibling = self.root / "a repo too"
        sibling.mkdir()
        second = Session.create("echo", cwd=sibling, prompt="again [abc].")
        second.wait()
        second.send("latest [aBc].\n\x1b[31mred")
        second.wait()

        args = ["search", "[abc].", "--provider", "echo", "--since", "7d", "--managed"]
        rows = json.loads(cli(*args, "--json"))
        self.assertEqual([r["id"] for r in rows], [second.id, first.id])
        latest, earlier = rows
        self.assertEqual((latest["kind"], latest["turn"]), ("message", 2))
        self.assertEqual(
            (earlier["status"], earlier["name"], earlier["turn"]), ("closed", "review", 1)
        )
        self.assertIn("latest [aBc].", latest["snippet"])
        self.assertNotIn("\x1b", cli(*args))
        self.assertEqual(json.loads(cli(*args, "--open", "--json")), [latest])
        self.assertEqual(json.loads(cli(*args, "-C", str(self.project), "--json")), [earlier])
        self.assertEqual(self.client.search("[abc].", cwd=self.root, limit=1), [latest])
        self.assertEqual(self.client.search("[abc].", provider="codex"), [])
        self.assertEqual(self.client.search("[abc].", since="2099-01-01"), [])
        self.assertEqual(self.client.search("fix .*"), [])
        for row in rows:
            self.assertEqual(row["source"], "managed")
            hit = next(Session(row["ref"]).events(after=row["after"]))
            self.assertEqual(
                (hit["turn"], hit["at"], hit["kind"]), (row["turn"], row["at"], "message")
            )
        self.assertEqual(invoke(self.client, "search", {"query": "[abc]."}), rows)

    def test_search_input_errors(self):
        for args in (["  "], ["a" * 257], ["abc", "--since", "recently"], ["abc", "-n", "101"]):
            self.assertIn("error", json.loads(cli("search", *args, "--json", code=1)))
        self.assertEqual(cli("search", "absent", "--json"), "[]")
        self.assertIn("No matching sessions", cli("search", "absent"))

    def test_prime_is_offline_and_self_contained(self):
        skill = Path(cli("prime", "--path"))
        self.assertTrue(skill.is_absolute())
        self.assertTrue((skill / "agents/openai.yaml").is_file())
        self.assertEqual(json.loads(cli("prime", "--path", "--json")), {"path": str(skill)})
        source = (skill / "SKILL.md").read_text()
        guide = json.loads(cli("prime", "--json"))
        self.assertIsNone(guide["topic"])
        self.assertEqual(guide["text"], cli("prime"))
        self.assertTrue(guide["text"].startswith("# "))
        self.assertLess(len(guide["text"]), 2600)
        self.assertNotIn("references/", guide["text"])
        refs = skill / "references"
        self.assertCountEqual(guide["topics"], [p.stem for p in refs.glob("*.md")])
        for topic in guide["topics"]:
            self.assertIn(f"(references/{topic}.md)", source)
            self.assertIn(f"agp prime {topic}`", guide["text"])
            page = json.loads(cli("prime", topic, "--json"))
            self.assertEqual(page["topic"], topic)
            self.assertEqual(page["text"], (refs / f"{topic}.md").read_text().strip())
        cli("prime", "../SKILL", code=2)
        cli("prime", "--path", "commands", code=2)
        self.assertFalse(self.home.exists())

    def test_prime_in_scoped_mcp_without_daemon(self):
        def call(topic=None):
            args = {} if topic is None else {"topic": topic}
            params = {"name": "prime", "arguments": args}
            return json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params})

        with patch.dict(os.environ, AGP_PARENT="unavailable"):
            requests = [call(), call("commands"), call("../SKILL")]
            replies = cli("mcp", stdin="\n".join(requests)).splitlines()
        guide, commands, rejected = [json.loads(r)["result"] for r in replies]
        self.assertIn('prime(topic="commands")', guide["content"][0]["text"])
        self.assertEqual(commands["content"][0]["text"], cli("prime", "commands"))
        self.assertTrue(rejected["isError"])
        self.assertFalse(self.home.exists())

    def test_prime_offline_examples(self):
        # Exercise the actual documented examples even without an installed console script.
        exe = self.root / "agp"
        exe.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -m agport "$@"\n')
        exe.chmod(0o700)
        docs = cli("prime", "commands")

        def run_example(language, command):
            code = docs.split(f"```{language}\n", 1)[1].split("```", 1)[0]
            return subprocess.check_output(
                command, input=code, cwd=self.project, text=True, timeout=30
            ).splitlines()

        lines = run_example("sh", ["sh"])
        self.assertEqual(lines[:2], ["baseline", "revision"])
        original = json.loads(lines[2])
        self.assertEqual((original["turn"], original["answer"]), (1, "baseline"))
        self.assertEqual(run_example("python", [sys.executable]), ["api + tests"])
        self.assertEqual(self.client.list(), [])

    def test_cli_detach_restart_and_replay(self):
        sid = cli("new", "echo", "-n", "alpha", "-C", str(self.project))
        self.assertEqual(cli("send", sid, "-", "-w", stdin="hello\nworld"), "hello\nworld")
        self.stop()
        row = json.loads(cli("show", "alpha", "--json"))
        self.assertEqual(row["id"], sid)
        self.assertEqual(row["cwd"], str(self.project))
        self.assertEqual(cli("wait", "alpha"), "hello\nworld")
        events = json.loads(cli("logs", "alpha", "--json", "--after", "1"))
        self.assertEqual([x["kind"] for x in events], ["prompt", "message", "completed"])
        cli("close", sid)
        self.assertIn("closed", cli("attach", sid))
        self.assertEqual(self.client.list(), [])
        self.assertEqual(len(self.client.list(all=True)), 1)
        self.assertNotEqual(cli("new", "echo", "-n", "alpha"), sid)

    def test_native_resume(self):
        for provider in ("codex", "claude"):
            with self.subTest(provider=provider):
                session = Session.create(provider, model="model-1", prompt="one")
                self.assertEqual(session.wait(timeout=5), "first:one")
                self.assertEqual(session.info()["native_id"], provider + "-thread")
                self.stop()
                session.send("two")
                self.assertEqual(session.wait(timeout=5), "resumed:two")
                kinds = [event["kind"] for event in session.events()]
                self.assertIn("tool", kinds)
                if provider == "codex":
                    self.assertIn("denied", kinds)
                self.assertEqual(session.wait(turn=1), "first:one")
                session.send("fail")
                with self.assertRaisesRegex(TurnError, "quota exceeded"):
                    session.wait(timeout=5)

    def test_provider_handshake_failure(self):
        for prompt in ("eof", "malformed"):
            with self.assertRaises(TurnError):
                Session.create("claude", prompt=prompt).wait(timeout=5)

    def test_wait_pins_turn(self):
        a = Session.create("echo", prompt="first")
        b = Session(a.id)
        self.assertEqual(b.wait(), "first")
        b.send("second")
        self.assertEqual(a.wait(), "first")
        self.assertEqual(b.wait(), "second")

    def test_wait_deadline_cli_and_mcp(self):
        worker = Session.create("claude", prompt="sleep")
        wait = ["wait", worker.id, "--turn", "1", "--timeout", "0", "--json"]
        self.assertIn("still running", json.loads(cli(*wait, code=124))["error"])
        args = {"session": worker.id, "turn": 1, "timeout": 0}
        poll = invoke(self.client, "wait", args)
        self.assertEqual(poll["status"], "running")
        self.assertNotIn("prompt", poll)
        worker.interrupt()
        self.assertEqual(json.loads(cli(*wait, code=1))["status"], "interrupted")
        self.assertEqual(invoke(self.client, "wait", args)["status"], "interrupted")

    def test_recursive_scope_and_limits(self):
        parent = Session.create("echo", cwd=self.project)
        other = Session.create("echo")
        child = parent.spawn("echo")
        leaf = child.spawn("echo", prompt="deep")
        self.assertEqual(leaf.wait(), "deep")
        self.assertEqual(leaf.info()["cwd"], str(self.project))
        self.assertEqual(leaf.info()["parent"], child.id)
        self.assertEqual([r["id"] for r in child.client.list()], [child.id, leaf.id])
        with self.assertRaisesRegex(PortError, "depth"):
            leaf.spawn("echo")
        with self.assertRaisesRegex(PortError, "descendants"):
            Session(other.id, client=child.client)
        with self.assertRaisesRegex(PortError, "inherit"):
            parent.spawn("echo", cwd="/")
        with self.assertRaises(PortError):
            parent.close()
        parent.spawn("echo")
        parent.spawn("echo")
        with self.assertRaisesRegex(PortError, "limit"):
            parent.spawn("echo")
        leaf.close()
        child.close()
        parent.spawn("echo")

    def test_interrupt_and_reattach(self):
        parent = Session.create("codex", prompt="sleep")
        child = parent.spawn("claude", prompt="sleep")
        for s in (parent, child):
            with self.assertRaises(TimeoutError):
                s.wait(timeout=0.1)
            with self.assertRaisesRegex(PortError, "already running"):
                s.send("racing turn", new_turn=True)
            with self.assertRaises(PortError):
                s.close()
        parent.interrupt(tree=True)
        for s in (parent, child):
            with self.assertRaisesRegex(TurnError, "interrupted"):
                s.wait(timeout=5)
            s.send("go")
            self.assertEqual(s.wait(timeout=5), "resumed:go")

    def test_concurrent_clients_and_large_prompt(self):
        def task(n):
            text = f"{n}→" * 10000
            s = Session.create("echo", prompt=text)
            self.assertEqual(s.wait(timeout=5), text)
            return s.id

        with concurrent.futures.ThreadPoolExecutor(6) as pool:
            ids = set(pool.map(task, range(12)))
        self.assertEqual(len(ids), 12)
        self.assertEqual({row["id"] for row in self.client.list()}, ids)
        self.assertEqual(stat.S_IMODE(self.home.stat().st_mode), 0o700)
        self.assertFalse(list(self.home.glob("rpc-*")))

    def test_mcp_stdio(self):
        parent = Session.create("echo")
        Session.create("echo", name="unrelated")

        def call(tool, **args):
            return ("tools/call", {"name": tool, "arguments": args})

        msgs = [
            ("initialize", {"protocolVersion": "2025-11-25"}),
            ("tools/list", {}),
            call("new", provider="echo", name="worker", prompt="job"),
            call("wait", session="worker"),
            call("list"),
            call("show", session="unrelated"),
            call("new", provider="echo", scope=None),
            call("stop"),
        ]
        lines = [
            json.dumps({"id": i, "method": name, "params": params, "jsonrpc": "2.0"})
            for i, (name, params) in enumerate(msgs)
        ]
        with patch.dict(os.environ, AGP_PARENT=parent.id):
            replies = cli("mcp", stdin="\n".join(lines)).splitlines()
        answers = [json.loads(r)["result"] for r in replies]
        self.assertIn("tools", answers[0]["capabilities"])
        self.assertCountEqual(
            [tool["name"] for tool in answers[1]["tools"]],
            [
                "prime",
                "providers",
                "new",
                "list",
                "overview",
                "report",
                "search",
                "show",
                "context",
                "compact",
                "send",
                "steer",
                "queue",
                "wait",
                "events",
                "diff",
                "interrupt",
                "close",
            ],
        )
        self.assertEqual(json.loads(answers[2]["content"][0]["text"])["parent"], parent.id)
        self.assertEqual(json.loads(answers[3]["content"][0]["text"])["answer"], "job")
        self.assertEqual(len(json.loads(answers[4]["content"][0]["text"])), 1)
        for result in answers[5:]:
            self.assertTrue(result["isError"])

    def test_worktree(self):
        def git(*args):
            subprocess.run(["git", "-C", self.project, *args], check=True, capture_output=True)

        git("init")
        (self.project / "version").write_text("one")
        git("add", "version")
        git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "base")
        session = Session.create("echo", cwd=self.project, worktree=True)
        checkout = Path(session.info()["cwd"])
        self.assertEqual(session.info()["branch"], "agp/" + session.id)
        (checkout / "version").write_text("two")
        self.assertIn("+two", session.diff())
        session.close()
        self.assertTrue(checkout.exists())
        self.assertEqual((self.project / "version").read_text(), "one")

    def test_dashboard_accepts_forwarded_loopback_ports(self):
        for host in (
            "127.0.0.1:8765",
            "127.0.0.1:8768",
            "localhost:8768",
            "[::1]:8768",
            "localhost",
        ):
            self.assertTrue(loopback_host(host), host)
        for host in (
            "",
            "0.0.0.0:8768",
            "example.org:8768",
            "localhost.example.org:8768",
            "127.0.0.1@example.org:8768",
            "localhost:0",
            "[::1]:65536",
            "127.0.0.1:",
        ):
            self.assertFalse(loopback_host(host), host)

    def test_snapshot_escapes_markup(self):
        session = Session.create("echo", prompt="</script><script>alert('x')</script>")
        session.wait()
        body = page(snapshot(self.client))
        self.assertNotIn(b"</script><script>", body)
        self.assertIn(session.id.encode(), body)

    def test_recovery_of_unfinished_turn(self):
        path = self.root / "state"
        db = Store(path)
        db.create("id", None, None, "echo", None, "/", None)
        db.start("id", 1, "unfinished")
        db.db.close()
        recovered = Store(path)
        self.assertEqual(recovered.get("id")["status"], "interrupted")
        self.assertEqual(recovered.events("id", 0, 100)[-1]["kind"], "interrupted")
        recovered.db.close()

    def test_stop_active_then_restart(self):
        session = Session.create("claude", prompt="sleep")
        with self.assertRaises(TimeoutError):
            session.wait(timeout=0.2)
        cli("stop")
        self.assertEqual(session.info()["status"], "interrupted")
        session.send("restart")
        self.assertEqual(session.wait(timeout=5), "resumed:restart")

    def test_exactly_one_concurrent_sender_wins(self):
        session = Session.create("claude")

        def submit(_):
            try:
                return session.send("sleep", new_turn=True)
            except PortError:
                return None

        with concurrent.futures.ThreadPoolExecutor(5) as pool:
            outcomes = list(pool.map(submit, range(5)))
        self.assertEqual(outcomes.count(1), 1)
        self.assertEqual(outcomes.count(None), 4)
        session.interrupt()

    def test_delegation_from_scoped_python(self):
        root = Session.create("echo")
        with patch.dict(os.environ, AGP_PARENT=root.id):
            child = Session.create("echo")
            grandchild = child.spawn("echo")
            self.assertEqual(grandchild.info()["parent"], child.id)
            with self.assertRaisesRegex(PortError, "depth"):
                grandchild.spawn("echo")

    def test_bounds_and_names(self):
        with patch.dict(os.environ, AGP_MAX_JOBS="1", AGP_MAX_DEPTH="0"):
            s = Session.create("claude", name="busy", prompt="sleep")
            with self.assertRaisesRegex(PortError, "limit"):
                Session.create("echo", prompt="rejected")
            with self.assertRaisesRegex(PortError, "limit"):
                s.spawn("echo")
            with self.assertRaisesRegex(PortError, "in use"):
                Session.create("echo", name="busy")
            with self.assertRaisesRegex(PortError, "nonempty"):
                Session.create("echo", prompt="  ")
            self.assertEqual(len(self.client.list()), 1)
            s.interrupt()

    def test_active_session_can_be_followed_and_closed(self):
        s = Session.create("echo")
        with concurrent.futures.ThreadPoolExecutor(1) as pool:
            future = pool.submit(list, s.events(follow=True))
            s.send("one")
            s.wait(timeout=2)
            s.close()
            events = future.result(5)
        self.assertEqual(
            [e["kind"] for e in events], ["created", "prompt", "message", "completed", "closed"]
        )

    def test_codex_events_before_acknowledgement(self):
        session = Session.create("codex", prompt="early")
        self.assertEqual(session.wait(timeout=3), "first:early")

    def test_headless_delegation_approval_is_scoped(self):
        session = Session.create("codex")
        argv = launch(session.info()).argv
        self.assertEqual(argv[:3], ["codex", "app-server", "-c"])
        self.assertEqual(len(argv), 4)
        config = argv[3]
        self.assertTrue(config.startswith("mcp_servers.agp={"))
        self.assertIn('default_tools_approval_mode="approve"', config)
        self.assertIn('"--parent", "' + session.id + '"', config)
        self.assertIn('"agport.mcp"', config)
