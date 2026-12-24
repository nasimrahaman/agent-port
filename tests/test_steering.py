import json
import os
from concurrent.futures import ThreadPoolExecutor

from test_backends import eventually
from test_port import PortTestCase, cli

from agport import Client, PortError, Session
from agport.mcp import invoke
from agport.store import Store


class SteeringTests(PortTestCase):
    def test_capabilities_and_invalid_targets(self):
        matrix = json.loads(cli("providers", "--json"))
        for provider, info in matrix.items():
            for backend, options in info["backends"].items():
                supported = provider in ("codex", "claude") and backend == "protocol"
                self.assertEqual(options["steer"], supported)
                self.assertEqual(options["queue"], provider != "echo")
        s = Session.create("codex", cwd=self.project)
        for op in (s.steer, s.queue):
            with self.assertRaisesRegex(PortError, "running"):
                op("idle")
        for options in (
            {"turn": 1},
            {"steer": True, "effort": "low"},
            {"steer": True, "queue": True},
        ):
            with self.assertRaises(PortError):
                self.client.send(s.id, "bad", **options)
        with self.assertRaisesRegex(PortError, "managed"):
            self.client.steer("codex:external", "wrong")
        cli("send", s.id, "bad", "--steer", "--tmux", code=2)
        s.close()
        with self.assertRaisesRegex(PortError, "closed"):
            s.steer("closed")

    def test_codex_cli_active_turn_and_journal(self):
        s = Session.create("codex", name="worker", cwd=self.project, prompt="steer-one")
        with self.assertRaisesRegex(PortError, "already running"):
            s.send("no implicit steering")
        for op in (s.queue, s.steer):
            with self.assertRaisesRegex(PortError, "changed"):
                op("stale", turn=2)
            with self.assertRaisesRegex(PortError, "nonempty"):
                op("  ")
        row = json.loads(cli("send", "worker", "focus on X", "--steer", "--turn", "1", "--json"))
        self.assertEqual((row["action"], row["id"], row["turn"]), ("steered", s.id, 1))
        self.assertEqual(row["delivery"], "delivered")
        turn = json.loads(cli("wait", s.id, "--turn", "1", "--json"))
        self.assertEqual(turn["answer"], "first:focus on X")
        self.assertEqual(turn["steers"], [{"seq": row["seq"], "delivery": "delivered"}])
        journal = [(e["kind"], e["text"]) for e in s.events() if e["kind"].startswith("steer")]
        self.assertEqual(journal, [("steer", "focus on X"), ("steer_delivered", str(row["seq"]))])
        self.assertEqual(s.info()["turn"], 1)
        s.send("steer-one")
        self.assertEqual(cli("send", s.id, "next", "--steer", "--wait"), "resumed:next")

    def test_mcp_scoped_steering_and_queue(self):
        root = Session.create("echo", cwd=self.project)
        scoped = Client(parent=root.id)
        child = root.spawn("codex", prompt="steer-one")
        other = Session.create("codex", cwd=self.project, prompt="sleep")
        for tool in ("steer", "queue"):
            with self.assertRaisesRegex(PortError, "descendants"):
                invoke(scoped, tool, {"session": other.id, "prompt": "outside"})
        args = {"session": child.id, "turn": 1}
        queued = invoke(scoped, "queue", {**args, "prompt": "after"})
        self.assertEqual(queued["turn"], 2)
        self.assertEqual(
            invoke(scoped, "wait", {**args, "turn": 2, "timeout": 0})["status"], "queued"
        )
        result = invoke(scoped, "steer", {**args, "prompt": "during"})
        self.assertEqual(result["delivery"], "delivered")
        self.assertEqual(child.wait(timeout=5), "first:during")
        self.assertEqual(child.wait(turn=2, timeout=5), "resumed:after")

    def test_concurrent_corrections(self):
        trace = self.root / "trace"
        os.environ["AGP_FIXTURE_TRACE"] = str(trace)
        for provider in ("codex", "claude"):
            with self.subTest(provider=provider):
                s = Session.create(
                    provider, backend="protocol", cwd=self.project, prompt="steer-two"
                )
                with ThreadPoolExecutor(2) as pool:
                    rows = list(pool.map(s.steer, ("alpha", "beta")))
                turn = self.client.wait(s.id, 1, 5)
                messages = [e for e in s.events() if e["kind"] == "steer"]
                self.assertEqual([m["seq"] for m in messages], sorted(r["seq"] for r in rows))
                self.assertCountEqual([m["text"] for m in messages], ["alpha", "beta"])
                self.assertEqual([x["delivery"] for x in turn["steers"]], ["delivered"] * 2)
                self.assertEqual(turn["answer"], "first:" + messages[-1]["text"])
                if provider == "codex":
                    actual = [
                        json.loads(line)["correction"]
                        for line in trace.read_text().splitlines()
                        if '"correction"' in line
                    ]
                    self.assertEqual(actual, [m["text"] for m in messages])
                    self.assertLess(turn["steers"][0]["seq"], turn["steers"][1]["seq"])
                    self.assertEqual(
                        [e["kind"] for e in s.events() if e["kind"].startswith("steer")],
                        ["steer", "steer_delivered"] * 2,
                    )

    def test_claude_continuation_after_early_result(self):
        s = Session.create("claude", backend="protocol", cwd=self.project, prompt="steer-late")
        row = s.steer("updated")
        self.assertEqual(row["action"], "steered")
        self.assertEqual(s.wait(timeout=5), "first:updated")
        self.assertEqual(
            self.client.wait(s.id)["steers"], [{"seq": row["seq"], "delivery": "delivered"}]
        )
        pid = s.info()["pid"]
        self.assertIsNotNone(pid)
        s.send("fresh")
        self.assertEqual(s.wait(timeout=5), "resumed:fresh")
        self.assertEqual(s.info()["pid"], pid)

    def test_rejection_and_unconfirmed_delivery(self):
        s = Session.create("codex", cwd=self.project, prompt="steer-reject")
        rejected = json.loads(cli("send", s.id, "late", "--steer", "--json", code=1))
        self.assertEqual(rejected["action"], "rejected")
        self.assertEqual(self.client.search("late")[0]["kind"], "steer")
        self.assertEqual(self.client.wait(s.id, 1, 5)["steers"][0]["delivery"], "rejected")
        for provider, prompt in (
            ("codex", "steer-wrong"),
            ("codex", "steer-unconfirmed"),
            ("claude", "steer-unconfirmed"),
        ):
            with self.subTest(prompt=prompt, provider=provider):
                s = Session.create(provider, backend="protocol", cwd=self.project, prompt=prompt)
                result = s.steer("missing")
                turn = self.client.wait(s.id, 1, 5)
                self.assertEqual(
                    turn["steers"], [{"seq": result["seq"], "delivery": "unconfirmed"}]
                )
                self.assertIsNone(s.info()["pid"])
                self.assertEqual(s.send("fresh"), 2)
                self.assertEqual(s.wait(timeout=5), "resumed:fresh")
                self.assertNotIn("steers", self.client.wait(s.id, 2))
                self.assertEqual(self.client.wait(s.id, 1)["steers"], turn["steers"])

    def test_interrupt_with_outstanding_rpc(self):
        s = Session.create("codex", cwd=self.project, prompt="steer-block")
        s.queue("cancel this too")
        with ThreadPoolExecutor(1) as pool:
            response = pool.submit(self.client.steer, s.id, "correction")
            eventually(lambda: any(e["kind"] == "steer" for e in s.events()))
            s.interrupt()
            self.assertEqual(response.result(timeout=3)["delivery"], "unconfirmed")
        for number in (1, 2):
            self.assertEqual(self.client.wait(s.id, number, 3)["status"], "interrupted")
        self.assertEqual(s.send("again"), 3)
        self.assertEqual(s.wait(timeout=5), "resumed:again")

    def test_queue_fifo_pinning_and_effort(self):
        os.environ["AGP_MAX_JOBS"] = "1"
        s = Session.create(
            "codex", backend="exec", cwd=self.project, prompt="wait-for-file", effort="low"
        )
        error = json.loads(cli("send", s.id, "unsupported", "--steer", "--json", code=1))
        self.assertIn("--queue", error["error"])
        row = json.loads(cli("send", s.id, "second", "--queue", "--effort", "high", "--json"))
        self.assertEqual(row, {"id": s.id, "turn": 2, "action": "queued"})
        self.assertEqual(s.queue("third", turn=1)["turn"], 3)
        info = s.info()
        self.assertEqual((info["status"], info["turn"], info["queued"]), ("running", 1, 2))
        with self.assertRaisesRegex(TimeoutError, "queued"):
            s.wait(timeout=0)
        with ThreadPoolExecutor(1) as pool:
            last = pool.submit(cli, "send", s.id, "fourth", "--queue", "--wait", "--timeout", "6")
            eventually(lambda: s.info().get("queued") == 3)
            (self.project / "finish").touch()
            self.assertEqual(last.result(timeout=8), "resumed:fourth")
        self.assertEqual(s.wait(timeout=2), "resumed:third")
        self.assertEqual(self.client.wait(s.id, 2)["effort"], "high")
        self.assertEqual(self.client.wait(s.id, 3)["effort"], "low")
        self.assertNotIn("queued", s.info())
        self.assertEqual(
            [e["text"] for e in s.events() if e["kind"] == "prompt"],
            ["wait-for-file", "second", "third", "fourth"],
        )

    def test_queue_other_backends(self):
        for provider, backend in (("claude", "pty"), ("agy", "protocol")):
            with self.subTest(provider=provider):
                s = Session.create(
                    provider, backend=backend, cwd=self.project, prompt="wait-for-file"
                )
                with self.assertRaisesRegex(PortError, "--queue"):
                    s.steer("unsupported")
                s.queue("next")
                marker = self.project / "finish"
                marker.touch()
                self.assertTrue(s.wait(timeout=6).endswith(":next"))
                marker.unlink()

    def test_queue_failure_and_limit(self):
        s = Session.create("claude", cwd=self.project, prompt="wait-for-file")
        s.queue("fail")
        for _ in range(31):
            s.queue("must not run")
        with self.assertRaisesRegex(PortError, "32"):
            s.queue("overflow")
        (self.project / "finish").touch()
        self.assertEqual(self.client.wait(s.id, 2, 5)["status"], "failed")
        self.assertEqual(self.client.wait(s.id, 33, 5)["status"], "interrupted")
        self.assertEqual([e["turn"] for e in s.events() if e["kind"] == "prompt"], [1, 2])
        self.assertEqual(s.send("fresh"), 34)

    def test_recovery_records_outstanding_work(self):
        path = self.root / "recovery.db"
        store = Store(path)
        store.create("id", None, None, "codex", None, self.project, None)
        store.start("id", 1, "original")
        seq = store.emit("id", 1, "steer", "still pending")
        store.enqueue("id", 2, "follow up", None)
        store.db.close()
        recovered = Store(path)
        self.addCleanup(recovered.db.close)
        self.assertEqual(
            recovered.turn("id", 1)["steers"], [{"seq": seq, "delivery": "unconfirmed"}]
        )
        self.assertEqual(recovered.turn("id", 2)["status"], "interrupted")
        self.assertIsNone(recovered.next_queued("id"))
