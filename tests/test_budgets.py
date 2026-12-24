"""Budgets on real daemon dispatch, offline CLI fixtures and delegated work."""

import json
import os
import time

from test_port import PortTestCase, cli

from agport import Client, PortError, Session, TurnError
from agport.mcp import invoke


class Budgets(PortTestCase):
    def setUp(self):
        super().setUp()
        self.trace = self.root / "trace"
        os.environ["AGP_FIXTURE_TRACE"] = str(self.trace)

    def launch_costs(self):
        result = []
        for line in self.trace.read_text().splitlines():
            args = json.loads(line).get("argv", [])
            if "--max-budget-usd" in args:
                result.append(float(args[args.index("--max-budget-usd") + 1]))
        return result

    def failure(self, session, limit="budget_exceeded"):
        with self.assertRaisesRegex(TurnError, limit) as caught:
            session.wait(timeout=6)
        turn = caught.exception.turn
        self.assertEqual(turn["status"], "failed")
        self.assertIsNone(turn["answer"])
        self.assertIsNone(session.info()["pid"])
        return turn

    def test_limit_capabilities_and_validation(self):
        matrix = self.client.providers()
        for provider in ("codex", "agy", "claude"):
            for name, info in matrix[provider]["backends"].items():
                with self.subTest(provider=provider, backend=name):
                    self.assertEqual("max_tokens" in info["session_options"], name != "pty")
                    self.assertEqual(
                        "max_session_cost_usd" in info["session_options"],
                        provider == "claude" and name != "pty",
                    )
                    self.assertEqual("tokens" in info["budget_enforcement"], name != "pty")
            with self.assertRaisesRegex(PortError, "does not support"):
                Session.create(provider, backend="pty", max_tokens=10)
        self.assertEqual(
            matrix["codex"]["backends"]["exec"]["budget_enforcement"]["tokens"], "turn_end"
        )
        for provider in ("codex", "agy", "echo"):
            with self.assertRaisesRegex(PortError, "does not support"):
                Session.create(provider, max_cost_usd=1)
        for kwargs in (
            {"max_tokens": 0},
            {"max_session_tokens": True},
            {"max_tokens": 1.5},
            {"max_cost_usd": False},
            {"max_cost_usd": -1},
            {"max_session_cost_usd": "1"},
            {"max_session_tokens": -20},
        ):
            with self.assertRaises(PortError):
                Session.create("claude", prompt="details", **kwargs)
        self.assertEqual(self.client.list(), [])

    def test_token_counting_and_per_turn_reset(self):
        for provider, total in (("codex", 36), ("claude", 44), ("agy", 17)):
            for backend in ("protocol", "exec"):
                with self.subTest(provider=provider, backend=backend):
                    exact = Session.create(
                        provider, backend=backend, prompt="details", max_tokens=total
                    )
                    exact.wait(8)
                    exact.send("details")
                    exact.wait(8)
                    exact.close()
                    over = Session.create(
                        provider, backend=backend, prompt="details", max_tokens=total - 1
                    )
                    result = self.failure(over, "budget_exceeded: max_tokens")
                    self.assertIn("usage", result)
                    turns = [
                        ev
                        for ev in over.events(detail="full")
                        if ev["kind"] == "usage" and ev["data"]["scope"] == "turn"
                    ]
                    self.assertEqual(len(turns), 1)
                    over.close()

    def test_claude_caps_and_roundoff_across_resume(self):
        for backend in ("exec", "protocol"):
            session = Session.create(
                "claude",
                backend=backend,
                prompt="details",
                max_cost_usd=0.11,
                max_session_cost_usd=0.15,
            )
            session.wait(6)
            self.assertEqual(session.info()["budget"]["cost_usd"]["remaining"], 0.05)
            session.send("details")
            session.wait(6)
            self.assertEqual(self.launch_costs()[-2:], [0.11, 0.05])
            self.assertEqual(
                session.info()["budget"]["cost_usd"], {"used": 0.15, "limit": 0.15, "remaining": 0}
            )
            with self.assertRaisesRegex(PortError, "budget_exceeded"):
                session.send("details")
            session.close()

    def test_cli_native_limit_result_preserves_usage(self):
        failed = json.loads(
            cli(
                "new",
                "claude",
                "--max-budget-usd",
                "0.1",
                "--max-session-cost-usd",
                "1",
                "-p",
                "native-budget",
                "--wait",
                "--json",
                code=1,
            )
        )
        self.assertEqual(failed["status"], "failed")
        self.assertIn("budget_exceeded", failed["error"])
        self.assertEqual(failed["usage"]["input_tokens"], 42)
        self.assertEqual(failed["usage"]["output_tokens"], 9)
        self.assertEqual(failed["usage"]["cached_tokens"], 6)
        self.assertEqual(failed["usage"]["cost_usd"], 0.1)
        self.assertEqual(self.launch_costs(), [0.1])

    def test_cumulative_deltas_persist_even_after_failure(self):
        for provider, limit, total in (("claude", 70, 88), ("agy", 20, 34), ("codex", 50, 72)):
            for backend in ("exec", "protocol"):
                with self.subTest(provider=provider, backend=backend):
                    s = Session.create(
                        provider, backend=backend, max_session_tokens=limit, prompt="details"
                    )
                    s.wait(6)
                    self.stop()
                    s.send("details")
                    turn = self.failure(s, "budget_exceeded: max_session_tokens")
                    self.assertIn("usage", turn)
                    self.stop()
                    balance = s.info()["budget"]["tokens"]
                    self.assertEqual(balance["remaining"], 0)
                    self.assertLessEqual(balance["used"], total)
                    self.assertGreater(balance["used"], limit)
                    with self.assertRaisesRegex(PortError, "budget_exceeded"):
                        s.send("details")
                    self.assertEqual(s.info()["turn"], 2)
                    s.close()

    def test_mcp_usd_inheritance_and_closed_children(self):
        lead = Session.create("claude", max_cost_usd=0.5, max_session_cost_usd=0.25)
        child_client = Client(parent=lead.id)
        with self.assertRaisesRegex(PortError, "parent"):
            invoke(child_client, "new", {"provider": "claude", "max_session_cost_usd": 1})
        with self.assertRaisesRegex(PortError, "does not support"):
            lead.spawn("codex")
        child = invoke(
            child_client, "new", {"provider": "claude", "max_cost_usd": 0.15, "prompt": "details"}
        )
        self.assertEqual(child["max_session_cost_usd"], 0.25)
        Session(child["id"]).wait(6)
        grandchild = Session(child["id"]).spawn("claude", prompt="details")
        grandchild.wait(6)
        grandchild.close()
        Session(child["id"]).close()
        self.stop()
        self.assertEqual(lead.info()["budget"]["cost_usd"]["remaining"], 0.05)
        lead.send("details")
        self.failure(lead, "budget_exceeded: max_session_cost_usd")
        self.assertEqual(self.launch_costs(), [0.15, 0.15, 0.05])
        self.assertEqual(lead.info()["budget"]["cost_usd"]["used"], 0.3)

    def test_cross_provider_token_tree_and_stricter_child(self):
        lead = Session.create("codex", max_tokens=100, max_session_tokens=75)
        child = lead.spawn("claude", max_session_tokens=40, prompt="details")
        self.failure(child)
        self.assertEqual(child.info()["max_tokens"], 100)
        self.assertEqual(lead.info()["budget"]["tokens"]["remaining"], 31)
        child.close()
        for kwargs in ({"max_tokens": 101}, {"max_session_tokens": 76}, {"backend": "pty"}):
            with self.assertRaises(PortError):
                lead.spawn("codex", **kwargs)
        another = lead.spawn("agy", prompt="details")
        another.wait(6)
        self.assertEqual(another.info()["budget"]["tokens"]["remaining"], 14)
        another.send("details")
        self.failure(another)
        with self.assertRaisesRegex(PortError, "budget_exceeded"):
            lead.send("details")

    def test_concurrent_workers_and_queued_work_stop_at_shared_limit(self):
        lead = Session.create("codex", max_session_tokens=30)
        other = Session.create("codex", prompt="sleep")
        waiting = lead.spawn("codex", prompt="sleep")
        for _ in range(150):
            if waiting.info()["native_id"]:
                break
            time.sleep(0.02)
        self.assertTrue(waiting.info()["native_id"])
        queued = waiting.queue("details")
        offender = lead.spawn("codex", prompt="details")
        self.failure(offender, "budget_exceeded")
        self.assertEqual(self.client.wait(waiting.id, turn=1, timeout=5)["status"], "failed")
        self.assertEqual(
            self.client.wait(waiting.id, turn=queued["turn"], timeout=5)["status"], "interrupted"
        )
        self.assertEqual(other.info()["status"], "running")
        other.interrupt()
        with self.assertRaisesRegex(PortError, "budget_exceeded"):
            lead.send("details")

    def test_codex_stops_on_stream_before_result_even_without_detail(self):
        os.environ["AGP_TURN_EVENT_BYTES"] = "0"
        s = Session.create(
            "codex",
            backend="protocol",
            max_session_tokens=100,
            max_tokens=20,
            prompt="budget-stream",
        )
        result = self.failure(s)
        self.assertEqual(result["usage"]["total_tokens"], 25)
        self.assertEqual(s.info()["budget"]["tokens"]["used"], 25)
        self.assertEqual(len([r for r in s.events(detail="full") if r["kind"] == "usage"]), 1)

    def test_steering_cannot_reset_per_turn_usage(self):
        s = Session.create("claude", backend="protocol", max_tokens=25, prompt="steer-budget")
        s.steer("details")
        turn = self.failure(s)
        self.assertEqual(turn["turn"], 1)
        self.assertEqual(turn["usage"]["total_tokens"], 27)
        self.assertTrue(turn["usage"]["partial"])

    def test_missing_counters_fail_closed_across_restart(self):
        s = Session.create("codex", max_session_tokens=20, prompt="unmetered")
        self.failure(s, "budget_unavailable")
        self.stop()
        self.assertIsNone(s.info()["budget"]["tokens"]["remaining"])
        with self.assertRaisesRegex(PortError, "budget_unavailable"):
            s.send("details")

    def test_cancelled_queue_preserves_cost_baseline_for_next_turn(self):
        s = Session.create(
            "claude",
            backend="protocol",
            max_cost_usd=0.1,
            max_session_cost_usd=0.5,
            prompt="steer-before-limit",
        )
        queued = s.queue("details")
        s.steer("native-budget")
        failed = self.client.wait(s.id, turn=1, timeout=6)
        self.assertIn("budget_exceeded", failed["error"])
        cancelled = self.client.wait(s.id, turn=queued["turn"], timeout=6)
        self.assertEqual(cancelled["status"], "interrupted")
        s.send("details")
        s.wait(6)
        self.assertEqual(s.info()["budget"]["cost_usd"]["used"], 0.15)

    def test_queue_rechecks_remaining_at_dispatch(self):
        s = Session.create("codex", cwd=self.project, prompt="live", max_session_tokens=36)
        queued = s.queue("details")
        (self.project / "finish").touch()
        self.assertEqual(self.client.wait(s.id, turn=1, timeout=6)["status"], "completed")
        pending = self.client.wait(s.id, turn=queued["turn"], timeout=6)
        self.assertEqual(pending["status"], "interrupted")
        self.assertIn("budget_exceeded", pending["error"])
