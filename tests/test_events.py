import json
import os
import sqlite3
import subprocess
import sys
import time
from contextlib import closing

from test_port import PortTestCase, cli

from agport import PortError, Session
from agport.accounting import Accounting
from agport.endpoints import Endpoint
from agport.event_mapping import ProviderEvents
from agport.journal import Limits, TurnJournal
from agport.mcp import invoke
from agport.store import Store


def payloads(events, kind):
    return [event["data"] for event in events if event["kind"] == kind]


class StructuredEvents(PortTestCase):
    def test_matched_calls_results_and_usage_after_restart(self):
        for provider in ("codex", "claude"):
            for backend in ("exec", "protocol"):
                with self.subTest(provider=provider, backend=backend):
                    session = Session.create(
                        provider, backend=backend, cwd=self.project, prompt="details"
                    )
                    session.wait(8)
                    summary = list(session.events())
                    self.assertTrue(any(e["kind"] == "tool" for e in summary))
                    self.assertTrue(
                        all(
                            set(e) == {"seq", "turn", "session", "kind", "at", "text"}
                            for e in summary
                        )
                    )
                    self.assertNotIn("check failed", str(summary))
                    self.assertNotIn("usage", [e["kind"] for e in summary])
                    events = list(session.events(detail="full"))
                    self.assertTrue(all(e["data"]["version"] == 1 for e in events))
                    self.assertNotIn("raw", str(events))
                    self.assertEqual(payloads(events, "prompt")[0]["role"], "user")
                    self.assertEqual(payloads(events, "message")[-1]["role"], "assistant")
                    shell, edit, third = payloads(events, "tool_call")
                    self.assertEqual(shell["kind"], "shell")
                    self.assertEqual(shell["input"]["command"], "run-check")
                    self.assertEqual(edit["kind"], "edit")
                    results = payloads(events, "tool_output")
                    self.assertEqual(
                        [r["call_id"] for r in results],
                        [s["call_id"] for s in (shell, edit, third)],
                    )
                    self.assertEqual([r["is_error"] for r in results], [True, False, False])
                    self.assertEqual(results[0]["output"], "check failed")
                    self.assertEqual(results[0]["exit_code"], 2)
                    (change,) = payloads(events, "file_change")
                    self.assertEqual(
                        (change["call_id"], change["path"], change["change"]),
                        ("c1", "example.py", "update"),
                    )
                    usage = payloads(events, "usage")
                    self.assertEqual(usage[-1]["scope"], "turn")
                    self.assertTrue(all(u["scope"] == "model" for u in usage[:-1]))
                    if provider == "claude":
                        self.assertEqual(shell["parent_call_id"], "task1")
                        self.assertEqual(results[0]["parent_call_id"], "task1")
                        self.assertEqual(shell["input"]["token"], "[redacted]")
                        self.assertEqual(usage[0]["model"], "child")
                        self.assertEqual(usage[0]["parent_call_id"], "task1")
                        self.assertTrue(usage[0]["partial"])
                        self.assertEqual(len(usage), 4)
                        self.assertEqual(
                            payloads(events, "todo")[0]["items"][0]["content"], "check"
                        )
                    else:
                        self.assertEqual(change["diff"], "-a\n+b")
                        self.assertEqual(
                            (third["kind"], third["server"], third["name"]),
                            ("mcp", "demo", "lookup"),
                        )
                        self.assertEqual(results[2]["output"]["content"][0]["text"], "found")
                        self.assertTrue(
                            payloads(events, "plan" if backend == "protocol" else "todo")
                        )
                        self.assertEqual(len(usage), 2 if backend == "protocol" else 1)
                    self.stop()
                    session.send("details")
                    session.wait(8)
                    for n in (1, 2):
                        record = self.client.wait(session.id, turn=n)["usage"]
                        self.assertEqual(
                            (
                                record["input_tokens"],
                                record["output_tokens"],
                                record["cached_tokens"],
                            ),
                            (30, 6, 8),
                        )
                        self.assertNotIn("cumulative", record)
                        if provider == "claude":
                            self.assertEqual(record["num_turns"], 3)
                            self.assertEqual(record["cost_usd"], 0.1 if n == 1 else 0.05)
                    session.close()

    def test_agy_tool_step_and_usage(self):
        for backend in ("exec", "protocol"):
            session = Session.create(
                "agy", backend=backend, cwd=self.project, prompt="details", model="gemini-example"
            )
            session.wait(8)
            events = list(session.events(detail="full"))
            call, update = payloads(events, "tool_call")
            output, completed = payloads(events, "tool_output")
            (plan,) = payloads(events, "plan")
            self.assertEqual(update["call_id"], plan["call_id"])
            self.assertEqual(completed["call_id"], plan["call_id"])
            self.assertEqual(plan["items"][0]["status"], "failed")
            self.assertEqual(
                (call["name"], call["kind"], call["input"]["CommandLine"]),
                ("run_command", "shell", "run-check"),
            )
            self.assertEqual(output["call_id"], call["call_id"])
            self.assertTrue(output["is_error"])
            self.assertEqual(output["exit_code"], 2)
            model, turn = payloads(events, "usage")
            self.assertEqual((model["scope"], turn["scope"]), ("model", "turn"))
            self.assertEqual((model["cached_tokens"], turn["cached_tokens"]), (3, 3))
            self.assertEqual(turn["model"], "gemini-example")
            self.assertNotIn("check failed", str(list(session.events())))
            session.close()

    def test_attach_receives_delta_before_tool_finishes(self):
        session = Session.create("codex", backend="protocol", cwd=self.project, prompt="live")
        path = self.root / "attached"
        with (
            path.open("w") as out,
            subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "agport",
                    "attach",
                    session.id,
                    "--detail",
                    "full",
                    "--json",
                ],
                stdout=out,
            ) as follower,
        ):
            try:
                for _ in range(250):
                    if "tool_output_delta" in path.read_text():
                        break
                    time.sleep(0.02)
                lines = [json.loads(line) for line in path.read_text().splitlines()]
                (delta,) = payloads(lines, "tool_output_delta")
                self.assertEqual(delta["output"], "check")
                self.assertEqual(delta["call_id"], payloads(lines, "tool_call")[0]["call_id"])
                self.assertFalse(payloads(lines, "tool_output"))
                self.assertEqual(session.info()["status"], "running")
                (self.project / "finish").touch()
                session.wait(8)
                session.close()
                self.assertEqual(follower.wait(6), 0)
            finally:
                if follower.poll() is None:
                    follower.kill()
        self.assertIn("check failed", path.read_text())

    def test_cli_mcp_cursors_and_early_ack(self):
        session = Session.create("codex", backend="protocol", cwd=self.project, prompt="early")
        session.wait(8)
        events = list(session.events(detail="full"))
        self.assertEqual([d["output"] for d in payloads(events, "tool_output_delta")], ["check"])
        self.assertEqual(json.loads(cli("logs", session.id, "--detail", "full", "--json")), events)
        self.assertEqual(
            invoke(self.client, "events", {"session": session.id, "detail": "full"}), events
        )
        self.assertEqual(list(session.events(detail="full", after=events[2]["seq"])), events[3:])
        summary = list(session.events())
        self.assertEqual(
            json.loads(cli("logs", session.id, "--json", "--limit", "3")), summary[-3:]
        )
        self.assertEqual(invoke(self.client, "events", {"session": session.id}), summary)
        with self.assertRaisesRegex(PortError, "detail"):
            list(session.events(detail="other"))
        self.assertFalse(self.client.search("check failed", managed=True))

    def test_payload_limits_and_raw_opt_in(self):
        os.environ.update(AGP_EVENT_BYTES="512", AGP_TURN_EVENT_BYTES="4096", AGP_RAW_EVENTS="1")
        session = Session.create("codex", backend="exec", cwd=self.project, prompt="big")
        session.wait(8)
        events = list(session.events(detail="full"))
        output = payloads(events, "tool_output")[0]
        self.assertTrue(output["truncated"])
        self.assertTrue(output["output"].startswith("🐍"))
        self.assertNotIn("raw", output)
        self.assertEqual(output["call_id"], "c0")
        self.assertEqual(payloads(events, "tool_call")[0]["raw"]["type"], "item.started")
        with closing(sqlite3.connect(self.home / "port.db")) as db:
            sizes = [
                len(row[0].encode())
                for row in db.execute("SELECT data FROM events WHERE data IS NOT NULL")
            ]
        self.assertLessEqual(max(sizes), 512)
        self.assertLessEqual(sum(sizes), 4096)
        self.stop()
        os.environ["AGP_TURN_EVENT_BYTES"] = "650"
        session = Session.create("codex", backend="exec", cwd=self.project, prompt="big")
        session.wait(8)
        events = list(session.events(detail="full"))
        (marker,) = payloads(events, "truncated")
        self.assertEqual(marker["reason"], "turn_limit")
        self.assertEqual(self.client.wait(session.id)["usage"]["input_tokens"], 30)

    def test_storage_opt_out(self):
        os.environ.update(AGP_RAW_EVENTS="1", AGP_TURN_EVENT_BYTES="0")
        session = Session.create("claude", prompt="details", cwd=self.project)
        session.wait(8)
        events = list(session.events(detail="full"))
        self.assertTrue(payloads(events, "tool"))
        self.assertFalse(payloads(events, "tool_call"))
        self.assertEqual(payloads(events, "usage")[0]["scope"], "turn")
        self.assertNotIn("check failed", str(events))

    def test_migration_preserves_rows_and_cursors(self):
        path = self.root / "legacy.db"
        with closing(sqlite3.connect(path)) as db:
            db.executescript("""
                CREATE TABLE events(seq INTEGER PRIMARY KEY,session TEXT,turn INTEGER,at REAL,kind TEXT,text TEXT);
                INSERT INTO events VALUES(11,'old',2,5,'tool','Read'),(12,'old',2,6,'message','hi');
            """)
        store = Store(path)
        self.addCleanup(store.db.close)
        summary = store.events("old", 0, 10)
        self.assertNotIn("data", summary[0])
        self.assertEqual(summary[0]["seq"], 11)
        self.assertEqual(
            store.events("old", 11, 1, detail="full")[0]["data"],
            {"version": 1, "role": "assistant", "text": "hi"},
        )

    def test_redact_credentials_in_arguments_raw_and_split_deltas(self):
        endpoint = Endpoint({}, [], ("endpoint-secret", "mcp-secret"), None, "login")
        store = Store(self.root / "test.db")
        self.addCleanup(store.db.close)
        session = store.create("test", None, None, "codex", None, self.project, None)
        journal = TurnJournal(store, session, 1, endpoint, Limits(raw=True), None, lambda: None)
        journal.events.codex(
            {
                "type": "item.started",
                "item": {
                    "type": "mcp_tool_call",
                    "id": "t",
                    "arguments": {
                        "foo": ["mcp-secret", "Bearer xyz"],
                        "apiKey": "private-field",
                        "env": {"A": "env-value"},
                    },
                },
            }
        )
        for delta in ("before end", "point-se", "cret after"):
            journal.events.stream("t", delta)
        journal.finish()
        rows = list(store.db.execute("SELECT data FROM events WHERE data IS NOT NULL"))
        self.assertTrue(rows)
        for word in ("endpoint-secret", "mcp-secret", "private-field", "env-value", "xyz"):
            self.assertNotIn(word, "".join(row[0] for row in rows))
        events = store.events("test", 0, 10, detail="full")
        self.assertEqual(
            "".join(d["output"] for d in payloads(events, "tool_output_delta")),
            "before [redacted] after",
        )

    def test_no_adopted_history_charged_to_current_turn(self):
        accounting = Accounting({"provider": "codex", "native_id": "existing"}, {}, lambda *_: None)
        accounting.codex(
            {
                "total": {"inputTokens": 5000, "outputTokens": 300},
                "last": {"inputTokens": 35, "outputTokens": 4},
            }
        )
        result = accounting.finish()
        self.assertTrue(result["partial"])
        self.assertEqual(result["input_tokens"], 35)
        self.assertEqual(result["output_tokens"], 4)
        self.assertEqual(result["cumulative"]["input_tokens"], 5000)

    def test_usage_after_several_results_or_a_counter_reset(self):
        claude = Accounting(
            {"provider": "claude", "native_id": "resumed"}, {"cost_usd": 0.1}, lambda *_: None
        )
        for cost in (0.15, 0.2):
            claude.claude_result(
                {"usage": {"input_tokens": 10}, "total_cost_usd": cost, "num_turns": 1}
            )
        usage = claude.finish()
        self.assertEqual(
            (usage["input_tokens"], usage["num_turns"], usage["cost_usd"]), (20, 2, 0.1)
        )
        codex = Accounting(
            {"provider": "codex", "native_id": "resumed"}, {"input_tokens": 100}, lambda *_: None
        )
        codex.codex({"input_tokens": 25})
        self.assertEqual(codex.finish()["input_tokens"], 25)

    def test_failed_edit_replay_and_subagent_linkage(self):
        seen = []

        def capture(kind, data, *_):
            seen.append((kind, data))

        mapper = ProviderEvents(capture, Accounting({"provider": "claude"}, {}, capture), ())
        block = {"type": "tool_use", "id": "w1", "name": "Write", "input": {"file_path": "a.py"}}
        message = {
            "type": "assistant",
            "parent_tool_use_id": "task",
            "message": {"content": [block]},
        }
        mapper.claude({**message, "isReplay": True})
        self.assertFalse(seen)
        mapper.claude(message)
        result = {"type": "tool_result", "tool_use_id": "w1", "is_error": True, "content": "failed"}
        mapper.claude({"type": "user", "message": {"content": [result]}})
        self.assertEqual([kind for kind, _ in seen], ["tool_call", "tool_output"])
        self.assertEqual(seen[-1][1]["parent_call_id"], "task")
        mapper.claude({**message, "message": {"content": [{**block, "id": "w2"}]}})
        mapper.claude(
            {
                "type": "user",
                "message": {
                    "content": [{**result, "tool_use_id": "w2", "is_error": False, "content": "ok"}]
                },
                "tool_use_result": {
                    "type": "update",
                    "filePath": "a.py",
                    "structuredPatch": [{"lines": ["+a"]}],
                },
            }
        )
        kind, change = seen[-1]
        self.assertEqual(
            (kind, change["change"], change["parent_call_id"]), ("file_change", "update", "task")
        )
        self.assertEqual(change["diff"][0]["lines"], ["+a"])

    def test_oversized_raw_and_reasoning_are_not_exposed(self):
        endpoint = Endpoint({}, [], (), None, "login")
        store = Store(self.root / "detail.db")
        self.addCleanup(store.db.close)
        session = store.create("detail", None, None, "codex", None, self.project, None)
        journal = TurnJournal(
            store, session, 1, endpoint, Limits(event=512, raw=True), None, lambda: None
        )
        journal.events.codex(
            {"type": "item.completed", "item": {"type": "reasoning", "text": "private"}}
        )
        journal.events.codex(
            {"type": "item.updated", "item": {"type": "todo_list", "items": [{"text": "check"}]}}
        )
        journal.events.codex(
            {
                "type": "item.completed",
                "item": {"id": "t", "type": "web_search", "query": "q", "extra": "a" * 10000},
            }
        )
        events = store.events("detail", 0, 10, detail="full")
        self.assertNotIn("private", str(events))
        self.assertEqual(payloads(events, "todo")[0]["items"][0]["text"], "check")
        (call,) = payloads(events, "tool_call")
        self.assertEqual((call["kind"], call["input"]["query"]), ("web", "q"))
        self.assertTrue(call["truncated"])
        self.assertNotIn("raw", call)
