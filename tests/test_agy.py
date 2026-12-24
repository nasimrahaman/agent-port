"""Antigravity CLI, daemon, scoped MCP and read-only native history."""

import asyncio
import base64
import fcntl
import json
import os
import sqlite3
import time
from pathlib import Path
from unittest.mock import patch

from test_port import PortTestCase, cli

from agport import Client, PortError, Session, TurnError, native
from agport.agy_pty import Interactive, hook
from agport.common import ProviderInterrupted
from agport.mcp import invoke

KEY = "secret-agy-456"


class Antigravity(PortTestCase):
    def setUp(self):
        super().setUp()
        self.trace = self.root / "launches"
        os.environ["AGP_AGY_TRACE"] = str(self.trace)
        self.settings = self.root / ".gemini/antigravity-cli/settings.json"
        self.settings.parent.mkdir(parents=True)
        self.settings.write_text('{"untouched":true}')

    def launches(self):
        return [json.loads(line) for line in self.trace.read_text().splitlines()]

    def test_interactive_lifetime_paste_and_restart(self):
        created = json.loads(
            cli(
                "new",
                "agy",
                "--backend",
                "pty",
                "--effort",
                "high",
                "--instructions",
                "Proofread",
                "-p",
                "one",
                "--json",
            )
        )
        s = Session(created["id"])
        self.assertEqual(s.wait(6), "1:one")
        first = s.info()
        self.assertTrue(first["pid"])
        with self.assertRaises(PortError):
            s.send("change", effort="low")
        with self.assertRaises(PortError):
            s.send("break\x1b[201~")
        s.send("multi\nline →")
        self.assertEqual(s.wait(6), "2:multi\nline →")
        self.assertEqual(s.info()["pid"], first["pid"])
        self.assertEqual(s.wait(turn=1), "1:one")
        self.stop()
        s.send("again")
        self.assertEqual(s.wait(6), "3:again")
        self.assertEqual(s.info()["native_id"], first["native_id"])
        spec = self.launches()[-1]
        self.assertIn("Proofread", spec["instructions"])
        self.assertIn("high", spec["argv"])
        self.assertIn("--conversation", spec["argv"])
        self.assertEqual(spec["argv"][-2:], ["--prompt-interactive", "again"])
        self.assertNotIn("private-trace", str(list(s.events())))
        self.assertEqual(self.settings.read_text(), '{"untouched":true}')
        self.assertFalse((self.project / ".agents").exists())
        self.assertFalse((self.root / ".gemini/config/hooks.json").exists())
        s.close()
        self.assertFalse(list(self.home.glob("tty-*")))
        self.assertFalse(list(self.home.glob("agy-*")))

    def test_interactive_attach_and_delegate(self):
        row = invoke(self.client, "new", {"provider": "agy", "backend": "pty", "prompt": "ask"})
        s = Session(row["id"])
        args = {"session": s.id, "turn": 1, "token": "operator", "after": 0}
        for _ in range(120):
            if s.info()["native_id"]:
                reply = self.client.call("terminal", **args)
                if b"terminal-ready" in base64.b64decode(reply["data"]):
                    break
            time.sleep(0.025)
        else:
            self.fail("Interactive worker did not become ready")
        self.client.call("terminal", **args, detach=True)
        self.assertEqual(s.info()["status"], "running")
        self.client.call("terminal", **{**args, "token": "second"}, data="eQ==")
        self.assertEqual(s.wait(6), "1:y")
        self.assertNotIn("terminal-ready", str(list(s.events())))
        s.send("delegate codex")
        child = Session(s.wait(6))
        self.assertEqual(child.wait(6), "first:child")
        self.assertEqual(child.info()["parent"], s.id)
        child.close()
        s.close()

    def test_interactive_escape_requires_idle_and_no_result(self):
        from types import SimpleNamespace

        sid = "c46894b4-979c-42d2-b827-379a710542d1"
        spec = SimpleNamespace(workspace=SimpleNamespace(name=str(self.root)))
        (self.root / ".agents").mkdir()
        terminal = Interactive(spec, ["test"], self.root / "result")
        terminal.started.write_text(json.dumps({"native": sid, "first_step": 1}))
        item = native.Native("agy", sid, "", 0, status="open", state="busy")
        events = []

        def poll():
            terminal.check_at = 0
            asyncio.run(terminal.poll(lambda *args: events.append(args)))

        with patch.object(native, "resolve", return_value=item) as resolve:
            terminal.escaped()
            poll()
            resolve.assert_called_once_with("agy:" + sid)
            item.state = "idle"
            terminal.result.touch()
            poll()
            terminal.result.unlink()
            with self.assertRaises(ProviderInterrupted):
                poll()
        self.assertEqual(events, [("native", sid)])

    def test_interactive_errors_cancel_and_stale_reply(self):
        s = Session.create("agy", backend="pty", prompt="one")
        self.assertEqual(s.wait(6), "1:one")
        for prompt in ("stale", "ERROR", "USER_CANCELED", "MAX_INVOCATIONS", "eof"):
            row = self.client.send(s.id, prompt, wait=True, timeout=6)
            self.assertEqual(
                row["status"], "interrupted" if prompt == "USER_CANCELED" else "failed"
            )
            self.assertIsNone(row["answer"])
            self.assertIsNone(s.info()["pid"])
        self.assertEqual([e["text"] for e in s.events() if e["kind"] == "message"], ["1:one"])
        s.send("continue")
        self.assertEqual(s.wait(6), "6:continue")

    def test_interactive_hook_scope_and_transcript_boundaries(self):
        sid = "c46894b4-979c-42d2-b827-379a710542d1"
        result = self.root / "result"
        path = self.settings.parent / "brain" / sid / ".system_generated/logs/transcript.jsonl"
        path.parent.mkdir(parents=True)
        payload = {
            "hookEventName": "Stop",
            "conversationId": sid,
            "rootConversationId": sid,
            "terminationReason": "NO_TOOL_CALL",
            "transcriptPath": str(path),
            "fullyIdle": True,
        }
        self.assertIsNone(hook(result, {**payload, "rootConversationId": "unrelated"}))
        row = {
            "step_index": 3,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "content": "answer",
        }
        path.write_text(json.dumps(row))
        self.assertIn("error", hook(result, payload)[1])
        (self.root / "started").write_text(json.dumps({"native": sid, "first_step": 3}))
        self.assertEqual(hook(result, payload)[1]["answer"], "answer")
        for changes in (
            {"type": "USER_INPUT"},
            {"step_index": 1},
            {"status": "ACTIVE"},
            {"source": "SYSTEM"},
            {"tool_calls": [{"args": "private"}]},
        ):
            path.write_text(json.dumps({**row, **changes}))
            self.assertIn("error", hook(result, payload)[1])
        path.write_text("{bad json")
        self.assertIn("error", hook(result, payload)[1])
        outside = self.root / "transcript.jsonl"
        outside.write_text(json.dumps(row))
        self.assertIn("error", hook(result, {**payload, "transcriptPath": str(outside)})[1])
        path.unlink()
        path.symlink_to(outside)
        self.assertIn("error", hook(result, payload)[1])

    def test_cli_exec_protocol_and_usage_across_restarts(self):
        for backend in ("protocol", "exec"):
            row = json.loads(
                cli(
                    "new",
                    "agy",
                    "--backend",
                    backend,
                    "--model",
                    "gemini-example",
                    "--effort",
                    "high",
                    "--add-dir",
                    str(self.project),
                    "--instructions",
                    "Proofread",
                    "-p",
                    "one",
                    "--json",
                )
            )
            sid = row["id"]
            first = json.loads(cli("wait", sid, "--json"))
            self.assertEqual(first["answer"], "1:one")
            info = json.loads(cli("show", sid, "--json"))
            pid = info["pid"]
            self.assertEqual(bool(pid), backend == "protocol")
            second = json.loads(cli("send", sid, "tool", "--wait", "--json"))
            self.assertEqual(second["answer"], "2:tool")
            self.assertEqual(json.loads(cli("show", sid, "--json"))["pid"], pid)
            self.stop()
            third = self.client.send(sid, "three", wait=True, effort="low", timeout=8)
            self.assertEqual(third["answer"], "3:three")
            for turn in (first, second, third):
                self.assertEqual(
                    turn["usage"],
                    {
                        "input_tokens": 11,
                        "output_tokens": 4,
                        "thinking_tokens": 2,
                        "cache_read_tokens": 3,
                        "total_tokens": 17,
                        "duration_seconds": 0.25,
                        "num_turns": 1,
                    },
                )
                self.assertEqual(turn["context"]["used_tokens"], 18)
            spec = self.launches()[-1]
            args = spec["argv"]
            self.assertIn("Proofread", spec["instructions"])
            self.assertIn("gemini-example", args)
            self.assertIn(str(self.project), args)
            self.assertIn("low", args)
            self.assertEqual(args[args.index("--conversation") + 1], info["native_id"])
            s = Session(sid)
            self.assertEqual(s.info()["native_id"], info["native_id"])
            events = list(s.events())
            self.assertEqual([e["text"] for e in events if e["kind"] == "tool"], ["run_command"])
            self.assertNotIn("do-not-journal", str(events))
            self.assertEqual(s.context()["used_tokens"], 18)
            s.close()
            self.assertFalse(Path(args[-1]).exists())
        self.assertEqual(self.settings.read_text(), '{"untouched":true}')
        self.assertFalse((self.root / ".gemini/config/mcp_config.json").exists())

    def test_interrupt_resume_and_timeout(self):
        for backend in ("exec", "protocol", "pty"):
            s = Session.create("agy", backend=backend, prompt="sleep")
            for _ in range(120):
                if s.info()["native_id"]:
                    break
                time.sleep(0.025)
            native = s.info()["native_id"]
            self.assertTrue(native)
            s.interrupt()
            self.assertEqual(self.client.wait(s.id, timeout=5)["status"], "interrupted")
            s.send("again")
            self.assertEqual(s.wait(6), "1:again")
            self.assertEqual(s.info()["native_id"], native)
            s.close()
        timed = Session.create("agy", prompt="sleep", max_runtime=0.3)
        with self.assertRaisesRegex(TurnError, "runtime"):
            timed.wait(4)

    def test_soft_denials_failures_and_interrupts(self):
        for backend in ("protocol", "exec"):
            s = Session.create("agy", backend=backend)
            for prompt in ("soft-deny", "ERROR", "INVALID", "CANCELED", "INTERRUPTED", "malformed"):
                row = self.client.send(s.id, prompt, wait=True, timeout=6)
                expected = "interrupted" if prompt in ("CANCELED", "INTERRUPTED") else "failed"
                self.assertEqual(row["status"], expected)
                self.assertIsNone(s.info()["pid"])
            self.assertEqual(sum(e["kind"] == "denied" for e in s.events()), 1)

    def test_permissions_schema_mcp_and_scope(self):
        config = self.root / "extra.json"
        config.write_text('{"mcpServers":{"extra":{"command":"true"}}}')
        config.chmod(0o600)
        row = invoke(
            self.client,
            "new",
            {
                "provider": "agy",
                "permission_mode": "workspace",
                "sandbox": True,
                "allowed_tools": ["read_file(*)"],
                "disallowed_tools": ["write_file(*)"],
                "tool_permission": "request-review",
                "mcp_config": str(config),
                "output_schema": {"type": "object", "required": ["ok"]},
                "prompt": "schema",
            },
        )
        result = invoke(self.client, "wait", {"session": row["id"], "timeout": 8})
        self.assertEqual(result["output"], {"ok": True})
        spec = self.launches()[-1]
        args = spec["argv"]
        self.assertIn("--json-schema", args)
        self.assertIn("accept-edits", args)
        self.assertIn("--sandbox", args)
        self.assertNotIn("--dangerously-skip-permissions", args)
        self.assertCountEqual(spec["servers"], ["agp", "extra"])
        self.assertEqual(spec["settings"]["permissions"]["deny"], ["write_file(*)"])
        self.assertIn("read_file(*)", spec["settings"]["permissions"]["allow"])
        scoped = Client(parent=row["id"])
        self.assertTrue(scoped.create("agy")["sandbox"])
        for opts in ({"permission_mode": "auto"}, {"allowed_tools": ["all"]}, {"sandbox": False}):
            with self.assertRaises(PortError):
                scoped.create("agy", **opts)
        self.assertEqual(
            self.client.overview(managed=True)["sessions"][0]["permission_mode"], "workspace"
        )

    def test_bypass_pty_trust_is_scoped_to_the_worker_directory(self):
        os.environ["AGP_ALLOW_BYPASS"] = "1"
        extra = self.root / "other"
        extra.mkdir()
        for backend, options in (
            ("pty", {"permission_mode": "bypass"}),
            ("pty", {"permission_mode": "workspace"}),
            ("pty", {"tool_permission": "always-proceed"}),
            ("exec", {"permission_mode": "bypass"}),
            ("protocol", {"permission_mode": "bypass"}),
        ):
            with self.subTest(backend=backend, options=options):
                s = Session.create(
                    "agy",
                    backend=backend,
                    cwd=self.project,
                    add_dirs=[extra],
                    prompt="hello",
                    **options,
                )
                s.wait(6)
                s.close()
                spec = self.launches()[-1]
                self.assertEqual(spec["argv"].count("--settings"), 1)
                settings = spec["settings"]
                if backend == "pty" and options.get("permission_mode") == "bypass":
                    self.assertEqual(settings["trustedWorkspaces"], [str(self.project)])
                else:
                    self.assertNotIn("trustedWorkspaces", settings)
                self.assertEqual(self.settings.read_text(), '{"untouched":true}')

    def test_unsupported_options_and_bypass_guard(self):
        for options in (
            {"backend": "pty", "output_schema": {"type": "object"}},
            {"effort": "ultra"},
            {"permission_mode": "bypass"},
            {"permission_mode": "unsafe"},
            {"tool_permission": "always-proceed"},
            {"allowed_tools": "bash"},
            {"mcp_config": self.root / "absent"},
        ):
            with self.assertRaises(PortError):
                self.client.create("agy", **options)
        self.assertEqual(self.client.list(), [])
        self.stop()
        os.environ["AGP_ALLOW_BYPASS"] = "1"
        s = Session.create("agy", permission_mode="bypass", prompt="hello")
        s.wait(6)
        self.assertIn("--dangerously-skip-permissions", self.launches()[0]["argv"])
        with self.assertRaises(PortError):
            s.compact()

    def test_delegate_both_directions(self):
        for provider in ("codex", "claude"):
            parent = Session.create(provider)
            scoped = Client(parent=parent.id)
            worker = invoke(scoped, "new", {"provider": "agy", "prompt": "delegate " + provider})
            child = self.client.wait(worker["id"], timeout=8)["answer"]
            self.assertEqual(self.client.wait(child, timeout=8)["answer"], "first:child")
            self.assertEqual(Session(child).info()["parent"], worker["id"])
            self.assertEqual(Session(child).info()["provider"], provider)
            with self.assertRaises(PortError):
                Client(parent=worker["id"]).call("show", session=parent.id)

    def test_readiness_and_keys(self):
        os.environ.update(GOOGLE_API_KEY="not-supported", AGP_AGY_STATUS="1", MY_KEY=KEY)
        info = json.loads(cli("providers", "--check", "--json"))["agy"]
        self.assertEqual(info["version"], "1.6.4")
        self.assertEqual(info["auth_mode"], "login")
        self.assertEqual(info["reason"], "signed_out")
        self.assertEqual(info["default"], "protocol")
        self.assertCountEqual(info["backends"], ["exec", "protocol", "pty"])
        self.assertTrue(info["backends"]["pty"]["interactive"])
        self.assertFalse(info["backends"]["pty"]["turn_effort"])
        self.assertNotIn("output_schema", info["backends"]["pty"]["session_options"])
        self.assertFalse(info["backends"]["protocol"]["compact"])
        self.assertIn("permission_mode", info["backends"]["exec"]["session_options"])
        url = "https://gemini.example/test"
        config = self.home / "config.toml"
        config.write_text(
            f'[providers.agy]\ndefault_endpoint="test"\n[providers.agy.endpoints.test]\nbase_url="{url}"\napi_key_env="MY_KEY"'
        )
        config.chmod(0o600)
        info = self.client.providers(check=True)["agy"]
        self.assertTrue(info["ready"])
        self.assertEqual(info["auth_mode"], "api_key")
        self.assertEqual(info["endpoint"], "gemini.example")
        for backend in ("exec", "protocol", "pty"):
            s = Session.create("agy", backend=backend, prompt="echo-key")
            self.assertEqual(s.wait(6), "[redacted]")
            spec = self.launches()[-1]
            self.assertTrue(spec["key"])
            self.assertFalse(spec["leaked"])
            self.assertEqual(spec["url"], url)
            self.assertEqual(spec["settings"]["modelProvider"], "gemini")
            self.assertNotIn(KEY, str(spec) + str(list(s.events())))
        config.write_text(
            '[providers.agy]\ndefault_endpoint="adc"\n[providers.agy.endpoints.adc]\nadc=true'
        )
        self.assertEqual(self.client.providers(check=True)["agy"]["auth_mode"], "adc")
        s = Session.create("agy", prompt="cloud")
        s.wait(6)
        self.assertEqual(self.launches()[-1]["adc"], "true")

    def test_skill(self):
        rows = json.loads(cli("skill", "install", "agy", "--json"))["providers"]
        path = self.root / ".gemini/config/skills/agent-port"
        self.assertEqual(rows["agy"]["path"], str(path))
        self.assertTrue((path / "SKILL.md").exists())
        cli("skill", "uninstall", "agy")
        self.assertFalse(path.is_symlink())

    def test_native_sqlite_history_lock_and_adoption(self):
        root = self.settings.parent
        native = "c46894b4-979c-42d2-b827-379a710542d1"
        ref = "agy:" + native
        (root / "conversations").mkdir()
        (root / "presence").mkdir()
        with sqlite3.connect(root / "conversation_summaries.db") as db:
            db.execute(
                "CREATE TABLE conversation_summaries(conversation_id, workspace_uris, status, not_fully_idle)"
            )
            db.execute(
                "INSERT INTO conversation_summaries VALUES (?,?,?,0)",
                (native, json.dumps([self.project.as_uri()]), "CASCADE_RUN_STATUS_IDLE"),
            )
        with sqlite3.connect(root / "conversations" / (native + ".db")) as db:
            db.execute("CREATE TABLE steps(idx,step_type,step_payload,metadata,status,step_format)")
            # Only the public user text, assistant answer and observed usage fields.
            db.executemany(
                "INSERT INTO steps VALUES (?,?,?,?,3,0)",
                [
                    (0, 14, b"\x9a\x01\x07\x12\x05hello", b""),
                    (1, 15, b"\xa2\x01\x07\x0a\x05world", b"\x4a\x04\x10\x0b\x18\x04"),
                    (2, 15, b"\xff", b""),
                ],
            )
        with (root / "presence" / (native + ".lock")).open("wb") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            self.assertEqual(self.client.discover(provider="agy")[0]["status"], "open")
            self.assertEqual(
                self.client.overview(provider="agy")["sessions"][0]["latest"]["text"], "world"
            )
            with self.assertRaisesRegex(PortError, "open"):
                self.client.send(ref, "again")
        self.assertFalse(self.client.discover(provider="agy"))
        self.assertTrue(self.client.discover(provider="agy", all=True)[0]["adoptable"])
        self.assertEqual(self.client.inspect(ref, after=1)["events"][0]["text"], "world")
        self.assertEqual(self.client.context(ref)["used_tokens"], 15)
        self.assertEqual(self.client.wait(ref, timeout=1)["answer"], "world")
        self.assertEqual(self.client.search("hello", provider="agy")[0]["ref"], ref)
        # The provider includes all earlier turns in its first resumed result.
        (self.root / native).write_text("5")
        resumed = self.client.send(ref, "again", wait=True, timeout=6)
        self.assertEqual(resumed["answer"], "6:again")
        self.assertEqual(resumed["usage"]["total_tokens"], 17)
        self.assertEqual(resumed["usage"]["num_turns"], 1)
        self.assertIn(native, self.launches()[-1]["argv"])
