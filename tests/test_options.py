"""Verify session policies through real daemons and offline provider processes."""

import json
import os
import sqlite3
import time
from unittest.mock import patch

from test_port import PortTestCase, cli

from agport import Client, PortError, Session
from agport.mcp import catalog, invoke

SCHEMA = {
    "type": "object",
    "properties": {"ok": {"type": "boolean"}},
    "required": ["ok"],
    "additionalProperties": False,
}
RULES = 'Review "edge cases".\nUse Unicode · and spaces.'


class Options(PortTestCase):
    def setUp(self):
        super().setUp()
        self.trace = self.root / "trace"
        env = patch.dict(os.environ, AGP_FIXTURE_TRACE=str(self.trace))
        env.start()
        self.addCleanup(env.stop)

    def events(self, key):
        return [
            v[key] for line in self.trace.read_text().splitlines() if key in (v := json.loads(line))
        ]

    def test_cli_settings_schema_snapshot_and_restart(self):
        path = self.root / "review.json"
        path.write_text(json.dumps(SCHEMA))
        args = [
            "new",
            "codex",
            "--effort",
            "high",
            "--instructions",
            RULES,
            "--max-children",
            "1",
            "--max-runtime",
            "10",
            "--output-schema",
            str(path),
            "--add-dir",
            str(self.root),
            "--add-dir",
            str(self.project),
            "-n",
            "reviewer",
            "--json",
        ]
        session = json.loads(cli(*args))
        path.unlink()
        self.assertFalse(self.trace.exists())
        self.stop()
        info = json.loads(cli("show", "reviewer", "--json"))
        self.assertEqual(info["effort"], "high")
        self.assertEqual(info["instructions"], RULES)
        self.assertEqual(info["output_schema"], SCHEMA)
        self.assertEqual(info["max_runtime"], 10)
        self.assertEqual(info["max_children"], 1)
        self.assertEqual(info["add_dirs"], [str(self.root), str(self.project)])
        self.assertNotIn("instructions", self.client.list()[0])
        one = json.loads(
            cli("send", session["id"], "--effort", "low", "structured", "--wait", "--json")
        )
        self.assertEqual(one["output"], {"ok": True})
        self.assertEqual(json.loads(one["answer"]), one["output"])
        self.assertEqual(one["effort"], "low")
        self.assertEqual(self.client.send("reviewer", "structured", wait=True)["effort"], "high")
        self.stop()
        self.assertEqual(
            self.client.send("reviewer", "structured", wait=True)["output"], {"ok": True}
        )
        self.assertEqual(self.client.wait("reviewer", turn=1)["effort"], "low")
        starts = self.events("start")
        self.assertEqual([s["method"] for s in starts], ["thread/start", "thread/resume"])
        for start in starts:
            params = start["params"]
            self.assertEqual(params["developerInstructions"], "Existing instructions\n\n" + RULES)
            self.assertEqual(params["config"]["model_reasoning_effort"], "high")
            self.assertEqual(
                params["config"]["sandbox_workspace_write"]["writable_roots"], info["add_dirs"]
            )
        turns = self.events("turn")
        self.assertEqual([t.get("effort") for t in turns], ["low", "high", None])
        self.assertTrue(all(t["outputSchema"] == SCHEMA for t in turns))

    def test_default_effort_is_restored_without_explicit_session_effort(self):
        s = Session.create("codex")
        for restart in (False, True):
            s.send("first", effort="low")
            s.wait(timeout=6)
            if restart:
                self.stop()
            s.send("second")
            s.wait(timeout=6)
        self.assertEqual([t.get("effort") for t in self.events("turn")], ["low", None] * 2)
        starts = self.events("start")
        self.assertEqual(
            [start["method"] for start in starts],
            ["thread/start", "thread/resume", "thread/resume"],
        )
        for start in starts[1:]:
            self.assertEqual(start["params"]["model"], "fixture")
            self.assertNotIn("model_reasoning_effort", start["params"].get("config", {}))
        self.assertIsNone(s.info()["model"])
        self.assertNotIn("effort", s.info())

    def test_launch_settings_survive_relaunch_and_turn_overrides(self):
        for provider, backend in (("codex", "exec"), ("claude", "exec"), ("claude", "protocol")):
            with self.subTest(provider=provider, backend=backend):
                self.trace.write_text("")
                s = Session.create(
                    provider,
                    backend=backend,
                    effort="high",
                    instructions=RULES,
                    output_schema=SCHEMA,
                    add_dirs=[self.project],
                    prompt="structured",
                )
                self.assertEqual(json.loads(s.wait(timeout=6)), {"ok": True})
                for effort in ("low", None):
                    s.send("structured", effort=effort)
                    self.assertEqual(json.loads(s.wait(timeout=6)), {"ok": True})
                launches = [a for a in self.events("argv") if a != ["app-server"]]
                self.assertEqual(len(launches), 3)
                for argv, effort in zip(launches, ["high", "low", "high"], strict=True):
                    self.assertEqual(argv[argv.index("--add-dir") + 1], str(self.project))
                    if provider == "codex":
                        self.assertIn("model_reasoning_effort=" + json.dumps(effort), argv)
                        config = next(a for a in argv if a.startswith("developer_instructions="))
                        self.assertEqual(
                            json.loads(config.split("=", 1)[1]), "Existing instructions\n\n" + RULES
                        )
                    else:
                        self.assertEqual(argv[argv.index("--effort") + 1], effort)
                        self.assertEqual(json.loads(argv[argv.index("--json-schema") + 1]), SCHEMA)
                        instructions = argv[argv.index("--append-system-prompt") + 1]
                        self.assertIn("delegate", instructions)
                        self.assertTrue(instructions.endswith(RULES))
                if provider == "codex":
                    self.assertEqual(list(filter(None, self.events("schema"))), [SCHEMA] * 3)
                    self.assertFalse(list(self.home.glob("schema-*")))
                self.assertEqual(s.info()["effort"], "high")
                s.close()

    def test_codex_extra_directories_preserve_configured_workspace_roots(self):
        with patch.dict(os.environ, AGP_FIXTURE_WRITABLE_ROOT=str(self.root)):
            s = Session.create("codex", add_dirs=[self.project, self.project], prompt="one")
            s.wait(timeout=6)
            self.assertEqual(s.info()["add_dirs"], [str(self.project)])
            config = self.events("start")[0]["params"]["config"]
            self.assertEqual(
                config["sandbox_workspace_write"]["writable_roots"],
                [str(self.root), str(self.project)],
            )

    def test_pty_instructions_and_effort_are_launch_settings(self):
        for provider in ("codex", "claude"):
            self.trace.write_text("")
            s = Session.create(
                provider,
                backend="pty",
                instructions=RULES,
                effort="high",
                add_dirs=[self.project],
                prompt="one",
            )
            self.assertEqual(s.wait(timeout=6), "first:one")
            argv = self.events("argv")[-1]
            if provider == "codex":
                self.assertIn("--remote", argv)
                argv = next(a for a in self.events("argv") if "--listen" in a)
                roots = next(
                    a for a in argv if a.startswith("sandbox_workspace_write.writable_roots=")
                )
                self.assertIn(str(self.project), json.loads(roots.split("=", 1)[1]))
            else:
                self.assertIn(str(self.project), argv)
            self.assertIn("edge cases", str(argv))
            self.assertIn("high", str(argv))
            with self.assertRaisesRegex(PortError, "Per-turn effort"):
                s.send("two", effort="low")
            self.assertEqual(s.info()["turn"], 1)
            s.close()

    def test_max_runtime_interrupts_only_the_turn_and_reaps_worker(self):
        for provider, backend in (("claude", "exec"), ("codex", "protocol"), ("claude", "pty")):
            s = Session.create(provider, backend=backend, max_runtime=1, prompt="sleep")
            for _ in range(50):
                pid = s.info()["pid"]
                if pid:
                    break
                time.sleep(0.01)
            self.assertTrue(pid)
            with self.assertRaises(TimeoutError):
                s.wait(timeout=0.01)
            turn = self.client.wait(s.id, timeout=6)
            self.assertEqual(turn["status"], "interrupted")
            self.assertIn("runtime", turn["error"])
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)
            prefix = "resumed" if s.info()["native_id"] else "first"
            s.send("again")
            self.assertEqual(s.wait(timeout=6), f"{prefix}:again")
            s.close()

    def test_child_limits_and_directory_grants_can_only_narrow(self):
        parent = Session.create("codex", max_children=1, max_runtime=12, add_dirs=[self.project])
        for kwargs in ({"max_children": 2}, {"max_runtime": 13}, {"add_dirs": [self.root]}):
            with self.assertRaises(PortError):
                parent.spawn("claude", **kwargs)
        child = parent.spawn("claude", add_dirs=[self.project])
        self.assertEqual(child.info()["max_runtime"], 12)
        self.assertEqual(child.info()["max_children"], 1)
        with self.assertRaisesRegex(PortError, "Child session limit"):
            parent.spawn("echo")
        child.close()
        leaf = parent.spawn("echo", max_children=0, max_runtime=3)
        self.stop()
        self.assertEqual(self.client.call("show", session=leaf.id)["max_children"], 0)
        with self.assertRaisesRegex(PortError, "Child session limit"):
            leaf.spawn("echo")
        with self.assertRaisesRegex(PortError, "Child session limit"):
            invoke(Client(parent=leaf.id), "new", {"provider": "echo"})

    def test_scoped_mcp_cannot_override_limits_or_request_new_directories(self):
        lead = Session.create("codex", max_children=1, max_runtime=10, add_dirs=[self.project])
        scoped = Client(parent=lead.id)
        for opts in ({"max_runtime": 11}, {"max_children": 2}, {"add_dirs": [str(self.root)]}):
            with self.assertRaises(PortError):
                invoke(scoped, "new", {"provider": "claude", **opts})
        child = invoke(scoped, "new", {"provider": "claude", "max_children": 0, "prompt": "go"})
        self.assertEqual(child["max_runtime"], 10)
        self.assertNotIn("add_dirs", child)
        self.assertEqual(self.client.wait(child["id"], timeout=5)["status"], "completed")
        argv = self.events("argv")[-1]
        self.assertIn("disabled", argv[argv.index("--append-system-prompt") + 1])
        with self.assertRaisesRegex(PortError, "Child session limit"):
            invoke(scoped, "new", {"provider": "echo"})

    def test_schema_with_local_reference_and_cli_errors(self):
        schema = {
            **SCHEMA,
            "properties": {"ok": {"$ref": "#/$defs/ok"}},
            "$defs": {"ok": {"type": "boolean"}},
        }
        path = self.root / "schema.json"
        for invalid in ("[", "null", " " * 65537):
            path.write_text(invalid)
            message = cli("new", "claude", "--output-schema", str(path), "--json", code=1)
            self.assertIn("error", json.loads(message))
        self.assertFalse(self.client.list())
        session = self.client.create("claude", output_schema=schema, prompt="structured")
        self.assertEqual(self.client.wait(session["id"], timeout=5)["output"], {"ok": True})

    def test_invalid_settings_rejected_before_creation_or_send(self):
        for opts in (
            {"effort": "turbo"},
            {"instructions": " "},
            {"max_runtime": 0},
            {"max_children": -1},
            {"max_children": 4},
            {"max_runtime": True},
            {"add_dirs": ["/nonexistent-dir-agp"]},
            {"output_schema": {"type": "object", "required": True}},
            {"output_schema": {"type": "object", "$ref": "https://example.com/schema"}},
            {"output_schema": SCHEMA, "backend": "pty"},
        ):
            with self.subTest(opts=opts), self.assertRaises(PortError):
                self.client.create("claude", prompt="never", **opts)
        with self.assertRaisesRegex(PortError, "does not support"):
            self.client.create("echo", effort="medium")
        self.assertFalse(self.client.list())
        self.assertFalse(self.trace.exists())
        with self.assertRaisesRegex(PortError, "managed"):
            self.client.send("codex:anything", "never", effort="high")
        s = Session.create("codex")
        with self.assertRaises(PortError):
            s.send("never", effort="bogus")
        self.assertEqual(s.info()["turn"], 0)

    def test_wrong_schema_and_non_json_responses_fail_the_turn(self):
        for provider in ("claude", "codex"):
            s = Session.create(provider, output_schema=SCHEMA)
            for prompt in ("wrong-type", "not json"):
                result = self.client.send(s.id, prompt, wait=True, timeout=6)
                self.assertEqual(result["status"], "failed")
                self.assertIn("output_schema", result["error"])
                self.assertNotIn("output", result)

    def test_mcp_settings_and_capabilities(self):
        client = Client()
        specs = {t["name"]: t["inputSchema"]["properties"] for t in catalog(client)}
        args = {
            "provider": "claude",
            "effort": "high",
            "instructions": RULES,
            "output_schema": SCHEMA,
            "max_runtime": 5.5,
            "max_children": 0,
            "add_dirs": [str(self.project)],
        }
        self.assertTrue(args.keys() <= specs["new"].keys())
        self.assertIn("effort", specs["send"])
        session = invoke(client, "new", args)
        for k, v in args.items():
            self.assertEqual(session[k], v)
        invoke(client, "send", {"session": session["id"], "prompt": "structured", "effort": "low"})
        turn = invoke(client, "wait", {"session": session["id"], "timeout": 5})
        self.assertEqual(turn["effort"], "low")
        self.assertEqual(turn["output"], {"ok": True})
        matrix = client.providers(check=True)
        for provider in ("codex", "claude"):
            modes = matrix[provider]["backends"]
            self.assertIn("high", modes["protocol"]["effort_levels"])
            self.assertIn("output_schema", modes["exec"]["session_options"])
            self.assertNotIn("output_schema", modes["pty"]["session_options"])
            self.assertFalse(modes["pty"]["turn_effort"])
        self.assertEqual(
            matrix["echo"]["backends"]["exec"]["session_options"], ["max_runtime", "max_children"]
        )

    def test_migrate_old_turns(self):
        s = Session.create("echo", prompt="before")
        self.assertEqual(s.wait(timeout=5), "before")
        previous = Session.create("codex", prompt="before")
        previous.wait(timeout=6)
        archived = Session.create("claude")
        archived.close()
        self.stop()
        with sqlite3.connect(self.home / "port.db") as db:
            db.execute("DROP TABLE session_options")
            db.execute("ALTER TABLE turns DROP COLUMN effort")
            db.execute("ALTER TABLE turns DROP COLUMN permissions")
        self.assertEqual(self.client.wait(s.id)["answer"], "before")
        self.assertEqual(self.client.create("echo", max_children=0)["max_children"], 0)
        self.assertNotIn("permission_mode", archived.info())
        self.assertNotIn("permission_mode", self.client.wait(previous.id, 1))
        self.assertEqual(previous.info()["permission_mode"], "auto")
        previous.send("after")
        previous.wait(timeout=6)
        self.assertEqual(self.client.wait(previous.id, 2)["effective_permission_mode"], "auto")
        self.assertNotIn("permission_mode", self.client.wait(previous.id, 1))
