"""Context and manual compaction through isolated daemons and CLI doubles."""

import json
import os
import sqlite3
import time
from unittest.mock import patch

from test_native import CLAUDE, CODEX, NativeCase, append, event
from test_options import SCHEMA
from test_port import PortTestCase, cli

from agport import Client, PortError, Session, TurnError, context
from agport.dashboard import snapshot
from agport.mcp import invoke


class Context(PortTestCase):
    def test_latest_readings_are_persisted_and_visible(self):
        for provider, backend in (
            ("codex", "protocol"),
            ("claude", "protocol"),
            ("claude", "exec"),
        ):
            s = Session.create(provider, backend=backend, prompt="measure")
            s.wait(timeout=5)
            usage = s.context()
            self.assertEqual(usage["session"], s.id)
            self.assertEqual(usage["used_tokens"], 400)
            self.assertEqual(usage["window_tokens"], 1000)
            self.assertEqual(usage["remaining_tokens"], 600)
            self.assertEqual(usage["used_percent"], 40)
            self.assertTrue(usage["estimated"])
            self.assertEqual(usage["turn"], 1)
            self.assertEqual(s.info()["turn"], 1)
            self.assertEqual(json.loads(cli("context", s.id, "--json")), usage)
            self.assertIn("400 / 1,000", cli("context", s.id))
            self.assertEqual(invoke(self.client, "context", {"session": s.id}), usage)
            self.stop()
            self.assertEqual(s.context(), usage)
            del usage["session"]
            self.assertEqual(s.info()["context"], usage)
            self.assertEqual(self.client.overview()["sessions"][0]["context"], usage)
            self.assertIn("40% used", cli("overview", "--managed"))
            self.assertEqual(snapshot(self.client)["sessions"][-1]["context"], usage)
            self.assertEqual(self.client.wait(s.id)["context"], usage)
            s.close()

    def test_compact_is_a_numbered_operation_with_a_pinned_result(self):
        for provider, backend in (
            ("codex", "protocol"),
            ("codex", "exec"),
            ("claude", "protocol"),
            ("claude", "exec"),
        ):
            with self.subTest(provider=provider, backend=backend):
                s = Session.create(provider, backend=backend, prompt="hello")
                s.wait(timeout=5)
                before = s.info()
                number = s.compact()
                self.assertEqual(number, 2)
                self.assertEqual(s.wait(timeout=6), "Context compacted")
                after = s.info()
                self.assertEqual(after["native_id"], before["native_id"])
                self.assertEqual(after["backend"], backend)
                self.assertEqual(after["pid"], before["pid"])
                self.assertEqual(after["operation"], "compact")
                self.assertEqual(s.context()["used_tokens"], 85 if provider == "codex" else 82)
                self.assertEqual(
                    [e["text"] for e in s.events() if e["kind"] == "compacted"], ["manual"]
                )
                self.assertEqual(s.send("more"), 3)
                self.assertEqual(s.wait(timeout=6), "resumed:more")
                self.assertNotIn("operation", s.info())
                pinned = self.client.wait(s.id, turn=number)
                self.assertEqual(pinned["operation"], "compact")
                self.assertEqual(pinned["context"]["turn"], 2)
                s.close()

    def test_schema_remains_active_for_normal_turns(self):
        for provider in ("codex", "claude"):
            s = Session.create(
                provider, backend="protocol", output_schema=SCHEMA, prompt="structured"
            )
            s.wait(timeout=5)
            self.stop()
            compact = self.client.compact(s.id, wait=True, timeout=6)
            self.assertEqual(compact["status"], "completed")
            self.assertNotIn("output", compact)
            result = self.client.send(s.id, "structured", wait=True, timeout=6)
            self.assertEqual(result["output"], {"ok": True})
            self.assertEqual(self.client.wait(s.id, turn=1)["output"], {"ok": True})
            s.close()

    def test_cli_and_scoped_mcp(self):
        parent = Session.create("echo")
        scoped = Client(parent=parent.id)
        s = parent.spawn("claude", name="check", prompt="measure")
        s.wait(timeout=6)
        answer = json.loads(
            cli("compact", "check", "--instructions", "Keep this", "--wait", "--json")
        )
        self.assertEqual(answer["prompt"], "/compact Keep this")
        self.assertEqual(answer["status"], "completed")
        self.assertEqual(answer["context"]["used_tokens"], 82)
        self.assertEqual(invoke(scoped, "context", {"session": "check"})["turn"], 2)
        dispatch = invoke(scoped, "compact", {"session": "check", "instructions": "Keep files"})
        self.assertEqual(dispatch["turn"], 3)
        self.assertEqual(self.client.wait(s.id, 3, 6)["prompt"], "/compact Keep files")
        unrelated = Session.create("codex", prompt="measure")
        unrelated.wait(timeout=5)
        for op in ("compact", "context"):
            with self.assertRaises(PortError):
                invoke(scoped, op, {"session": unrelated.id})
        self.assertEqual(unrelated.info()["turn"], 1)
        result = json.loads(cli("compact", "check", "--json"))
        self.assertEqual(result["turn"], 4)
        self.assertEqual(cli("wait", "check", "--turn", "4", "-t", "5"), "Context compacted")

    def test_no_false_success_and_errors_propagate(self):
        with patch.dict(os.environ, AGP_FIXTURE_COMPACT="missing"):
            s = Session.create("codex", prompt="first")
            s.wait(timeout=5)
            s.compact()
            with self.assertRaisesRegex(TurnError, "did not confirm"):
                s.wait(timeout=5)
        self.stop()
        with patch.dict(os.environ, AGP_FIXTURE_COMPACT="fail"):
            s.compact()
            with self.assertRaisesRegex(TurnError, "cannot summarize"):
                s.wait(timeout=5)
        c = Session.create("claude", prompt="first")
        c.wait(timeout=5)
        c.compact("skip")
        with self.assertRaisesRegex(TurnError, "No summary"):
            c.wait(timeout=5)

    def test_limits_interrupt_and_no_overlapping_operations(self):
        with patch.dict(os.environ, AGP_FIXTURE_COMPACT="sleep"):
            s = Session.create("codex", prompt="one", max_runtime=1)
            s.wait(timeout=5)
            s.compact()
            with self.assertRaises(TimeoutError):
                s.wait(timeout=0.1)
            for op in (s.compact, lambda: s.send("never", new_turn=True)):
                with self.assertRaisesRegex(PortError, "already running"):
                    op()
            result = self.client.wait(s.id, timeout=5)
            self.assertEqual(result["status"], "interrupted")
            self.assertIn("runtime", result["error"])
            s.compact()
            time.sleep(0.15)
            s.interrupt()
            self.assertEqual(self.client.wait(s.id)["status"], "interrupted")

    def test_reject_unsupported_before_dispatch(self):
        for provider, backend in (("echo", "exec"), ("claude", "pty"), ("codex", "pty")):
            s = Session.create(provider, backend=backend)
            with self.assertRaises(PortError):
                s.compact()
            self.assertIsNone(s.context()["used_tokens"])
            self.assertEqual(s.info()["turn"], 0)
        s = Session.create("codex")
        with self.assertRaisesRegex(PortError, "conversation"):
            s.compact()
        s.send("hello")
        s.wait(timeout=6)
        with self.assertRaisesRegex(PortError, "only by Claude"):
            s.compact("Keep tests")
        self.assertEqual(s.info()["turn"], 1)
        s.close()
        with self.assertRaisesRegex(PortError, "closed"):
            s.compact()
        self.assertIsNone(context.codex({"total": {"totalTokens": 1234}}))
        self.assertIsNone(context.claude({"input_tokens": True}))
        self.assertEqual(context.snapshot(102, 100, "test")["remaining_tokens"], 0)
        self.assertIsNone(context.snapshot(5, 0, "test")["used_percent"])

    def test_upgrade_an_existing_turn(self):
        s = Session.create("echo", prompt="survives")
        s.wait(timeout=6)
        self.stop()
        with sqlite3.connect(self.home / "port.db") as db:
            db.execute("DROP INDEX measured")
            db.execute("ALTER TABLE turns DROP COLUMN operation")
            db.execute("ALTER TABLE turns DROP COLUMN context")
        self.assertEqual(s.wait(timeout=6), "survives")
        self.assertIsNone(s.context()["observed_at"])


class TranscriptUsage(NativeCase):
    def test_native_reads_are_passive_and_scoped(self):
        self.live_claude()
        append(
            self.transcript,
            {
                **self.hello,
                "type": "assistant",
                "message": {
                    "usage": {
                        "input_tokens": 100,
                        "cache_read_input_tokens": 30,
                        "cache_creation_input_tokens": 15,
                        "output_tokens": 5,
                    }
                },
            },
            {
                **self.hello,
                "type": "assistant",
                "isSidechain": True,
                "message": {"usage": {"input_tokens": 5555}},
            },
        )
        ref = "claude:" + CLAUDE
        usage = self.client.context(ref)
        self.assertEqual(usage["used_tokens"], 150)
        self.assertIsNone(usage["window_tokens"])
        self.assertIsNone(usage["used_percent"])
        self.assertEqual(self.client.overview()["sessions"][0]["context"]["used_tokens"], 150)
        self.assertEqual(
            snapshot(self.client, native=True)["sessions"][0]["context"]["used_tokens"], 150
        )
        self.assertEqual(invoke(self.client, "context", {"session": ref}, native=True), usage)
        with self.assertRaises(PortError):
            invoke(self.client, "context", {"session": ref})
        with self.assertRaises(PortError):
            self.client.compact(ref)
        self.assertEqual(self.client.list(), [])
        append(
            self.transcript,
            {
                **self.hello,
                "type": "system",
                "subtype": "compact_boundary",
                "compactMetadata": {"preTokens": 150},
            },
        )
        self.assertIsNone(self.client.context(ref)["used_tokens"])

    def test_codex_native_and_adopted_sessions(self):
        append(
            self.rollout,
            event(
                "token_count",
                info={
                    "last_token_usage": {"total_tokens": 19},
                    "total_token_usage": {"total_tokens": 1000},
                    "model_context_window": 100,
                },
            ),
            event("token_count", info=None),
        )
        ref = "codex:" + CODEX
        self.assertEqual(self.client.context(ref)["used_percent"], 19)
        self.assertEqual(self.client.list(), [])
        s = Session.adopt(ref)
        self.assertEqual(s.context()["remaining_tokens"], 81)
        self.assertEqual(self.client.list()[0]["context"]["remaining_tokens"], 81)
        self.assertEqual(self.client.overview()["sessions"][0]["context"]["used_tokens"], 19)
        s.compact()
        self.assertEqual(s.wait(timeout=6), "Context compacted")
        self.assertEqual(s.context()["used_tokens"], 85)
