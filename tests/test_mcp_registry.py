"""Private MCP registration, explicit delegation and native provider settings."""

import json
import os
import shlex
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from test_port import PortTestCase, cli

from agport import Client, PortError, Session, TurnError, mcp_registry
from agport.config import tomllib
from agport.mcp import catalog, invoke
from agport.providers import launch

DB = "synthetic-connection-string-892"
TOKEN = "synthetic-bearer-387"
URL = "https://example.org/mcp"


def private(path, data):
    path.write_text(data)
    path.chmod(0o600)


class Registry(PortTestCase):
    def setUp(self):
        super().setUp()
        self.home.mkdir(mode=0o700)
        self.config = self.home / "config.toml"
        os.environ.update(TEST_DB=DB, TEST_TOKEN=TOKEN)

    def register(self):
        private(
            self.config,
            f"""
[mcp.db]
command = "{sys.executable}"
args = ["-c", "import os; print(os.environ['DATABASE_URI'])"]
env = {{ DATABASE_URI = "${{TEST_DB}}" }}
approve_tools = true

[mcp.remote]
url = "{URL}"
bearer_token_env = "TEST_TOKEN"

[mcp.other]
command = "unselected"
env = {{ FORWARD = "${{UNSET_MCP_VAR}}" }}
""",
        )

    def test_cli_preserves_profiles_comments_and_literal_arguments_offline(self):
        before = (
            '# preserve\n[providers.claude.endpoints.work]\napi_key_env = "TEST_GATEWAY" # keep\n'
        )
        private(self.config, before)
        command = [sys.executable, "-c", "raise RuntimeError('never run')", "--json", "--", "a b"]
        cli("mcp", "add", "db", "--env", "DATABASE_URI=TEST_DB", "--env", "OTHER", "--", *command)
        cli(
            "mcp",
            "add",
            "remote",
            "--url",
            URL,
            "--approve-tools",
            "--bearer-token-env",
            "TEST_TOKEN",
        )
        data = tomllib.loads(self.config.read_text())
        self.assertIn(before, self.config.read_text())
        self.assertEqual(self.config.stat().st_mode & 0o777, 0o600)
        self.assertEqual(
            data["mcp"]["db"],
            {
                "command": command[0],
                "args": command[1:],
                "env": {"DATABASE_URI": "${TEST_DB}", "OTHER": "${OTHER}"},
            },
        )
        rows = json.loads(cli("mcp", "ls", "--json"))
        self.assertEqual(invoke(self.client, "list_mcp", {}), rows)
        self.assertEqual(
            rows,
            [
                {"name": "db", "transport": "stdio", "approve_tools": False},
                {"name": "remote", "transport": "http", "approve_tools": True},
            ],
        )
        self.assertIn("provider default", cli("mcp", "ls"))
        self.assertNotIn(TOKEN, self.config.read_text())
        self.assertNotIn(DB, self.config.read_text())
        for args in [
            ("add", "db", "--", "changed"),
            ("remove", "missing"),
            ("add", "other", "--url", URL, "--", "program"),
            ("add", "other"),
            ("add", "other", "--env", "INVALID=raw-key", "--", "cmd"),
            ("add", "other", "--bearer-token-env", "KEY", "--", "cmd"),
            ("add", "other", "--env", "KEY", "--url", URL),
        ]:
            cli("mcp", *args, code=1)
        self.assertEqual(tomllib.loads(self.config.read_text()), data)
        with patch.dict(os.environ, AGP_PARENT="nested"):
            for args in (("ls",), ("remove", "db"), ("add", "extra", "--", "program")):
                cli("mcp", *args, code=1)
        cli("mcp", "remove", "db")
        cli("mcp", "remove", "remote")
        self.assertEqual(json.loads(cli("mcp", "ls", "--json")), [])
        self.assertEqual(tomllib.loads(self.config.read_text())["providers"], data["providers"])
        self.assertFalse((self.home / "requests").exists())

    def test_edits_are_serialized_and_private(self):
        names = [f"server-{i}" for i in range(8)]
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(lambda n: mcp_registry.edit(n, {"command": "stdio"}), names))
        self.assertCountEqual(tomllib.loads(self.config.read_text())["mcp"], names)
        self.config.chmod(0o644)
        with self.assertRaisesRegex(PortError, "0600"):
            mcp_registry.edit(names[0])
        self.config.unlink()
        target = self.root / "other"
        private(target, "# untouched")
        self.config.symlink_to(target)
        with self.assertRaises(PortError):
            mcp_registry.edit("db", {"command": "stdio"})
        self.assertEqual(target.read_text(), "# untouched")
        self.config.unlink()
        private(self.config, "[broken." + DB)
        msg = cli("mcp", "add", "db", "--json", "--", "cmd", code=1)
        self.assertNotIn(DB, msg)
        self.assertEqual(self.config.read_text(), "[broken." + DB)

    def test_definition_validation_and_daemon_enforcement(self):
        for name in ("", "agp", "AGP", "agp__shadow", "bad.key", "a" * 65, "a*", "../file"):
            with self.assertRaises(PortError):
                mcp_registry.validate({name: {"command": "stdio"}})
        for spec in [
            {"command": "./unsafe"},
            {"command": "x", "url": URL},
            {"command": "x", "args": [1]},
            {"command": "x", "args": ["${SECRET}"]},
            {"command": "x", "env": {"SECRET": DB}},
            {"command": "x", "approve_tools": 1},
            {"url": "https://name:password@example.org"},
            {"url": URL + "?token=literal"},
            {"url": URL + "/${TOKEN}"},
            {"url": URL, "headers": {"Authorization": TOKEN}},
        ]:
            with self.assertRaises(PortError):
                mcp_registry.validate({"db": spec})
        self.register()
        for value in (["missing"], "db", [None], [{"command": "x"}]):
            with self.assertRaisesRegex(PortError, "MCP"):
                self.client.create("codex", mcp=value, worktree=True)
        with self.assertRaisesRegex(PortError, "does not support"):
            Session.create("echo", mcp=["db"])
        extra = self.root / "raw.json"
        private(extra, json.dumps({"mcpServers": {"db": {"command": "other"}}}))
        with self.assertRaisesRegex(PortError, "Duplicate"):
            Session.create("agy", mcp=["db"], mcp_config=extra)
        self.assertFalse(self.client.list())
        bad = Session.create("claude", mcp=["other"], prompt="hi")
        with self.assertRaisesRegex(TurnError, "UNSET_MCP_VAR"):
            bad.wait(timeout=5)
        self.assertIsNone(bad.info()["pid"])

    def test_explicit_delegation_catalog_and_daemon(self):
        self.register()
        row = json.loads(
            cli("new", "claude", "--mcp", "db", "--mcp", "remote", "--mcp", "db", "--json")
        )
        self.assertEqual(row["mcp"], ["db", "remote"])
        spec = launch(row)
        self.addCleanup(spec.workspace.cleanup)
        path = Path(spec.argv[spec.argv.index("--mcp-config") + 1])
        server = json.loads(path.read_text())["mcpServers"]["agp"]
        calls = [{"method": "tools/list"}]
        for names in (["db"], ["other"]):
            calls.append(
                {
                    "method": "tools/call",
                    "params": {"name": "new", "arguments": {"provider": "codex", "mcp": names}},
                }
            )
        result = subprocess.check_output(
            [server["command"], *server["args"]],
            text=True,
            timeout=10,
            input="".join(
                json.dumps({"jsonrpc": "2.0", "id": i, **msg}) + "\n" for i, msg in enumerate(calls)
            ),
        )
        listing, child, denied = [json.loads(line)["result"] for line in result.splitlines()]
        fields = {t["name"]: t["inputSchema"]["properties"] for t in listing["tools"]}
        self.assertNotIn("list_mcp", fields)
        self.assertEqual(fields["new"]["mcp"]["items"]["enum"], ["db", "remote"])
        self.assertNotIn("other", json.dumps(fields["new"]["mcp"]))
        self.assertTrue(denied["isError"])
        nested = json.loads(child["content"][0]["text"])
        self.assertEqual(nested["mcp"], ["db"])
        lead = Session(row["id"])
        plain = lead.spawn("agy")
        self.assertNotIn("mcp", plain.info())
        fields = next(t for t in catalog(Client(parent=plain.id)) if t["name"] == "new")
        self.assertNotIn("mcp", fields["inputSchema"]["properties"])
        for parent, name in ((lead.id, "other"), (plain.id, "db"), (nested["id"], "remote")):
            with self.assertRaisesRegex(PortError, "not granted"):
                Client(parent=parent).create("codex", mcp=[name])
        self.assertEqual(Client(parent=nested["id"]).create("agy", mcp=["db"])["mcp"], ["db"])

    def test_provider_settings_all_backends(self):
        self.register()
        os.environ["DUPLICATE_DB_URI"] = DB
        extra = self.root / "raw.json"
        private(extra, json.dumps({"mcpServers": {"raw": {"command": "other"}}}))
        for provider in ("codex", "claude", "agy"):
            for backend in ("exec", "protocol", "pty"):
                with self.subTest(provider=provider, backend=backend):
                    row = self.client.create(
                        provider,
                        backend=backend,
                        mcp=["db", "remote"],
                        mcp_config=extra if provider == "agy" else None,
                    )
                    spec = launch(row, prompt="hello")
                    self.addCleanup(spec.workspace.cleanup)
                    root = Path(spec.workspace.name)
                    self.assertNotIn("TEST_DB", spec.env)
                    self.assertNotIn("TEST_TOKEN", spec.env)
                    self.assertNotIn("DUPLICATE_DB_URI", spec.env)
                    for secret in (DB, TOKEN):
                        self.assertNotIn(secret, spec.env.values())
                        self.assertNotIn(secret, str(spec.argv))
                        self.assertNotIn(secret, str(spec.codex_server))
                        self.assertNotIn(secret, str(row))
                    if provider == "codex":
                        args = spec.codex_server or spec.argv
                        config = "\n".join(a for a in args if a.startswith("mcp_servers."))
                        servers = tomllib.loads(config)["mcp_servers"]
                        self.assertEqual(servers["db"]["default_tools_approval_mode"], "approve")
                        self.assertNotIn("default_tools_approval_mode", servers["remote"])
                        helper = shlex.split(servers["remote"]["http_headers_helper"])
                        headers = json.loads(subprocess.check_output(helper, timeout=5))
                        self.assertEqual(headers, {"Authorization": "Bearer " + TOKEN})
                        self.assertEqual((root / "remote.json").stat().st_mode & 0o777, 0o600)
                        self.assertEqual(servers["remote"]["url"], URL)
                        self.assertEqual((root / "db.json").stat().st_mode & 0o777, 0o600)
                    else:
                        if provider == "claude":
                            path = Path(spec.argv[spec.argv.index("--mcp-config") + 1])
                            self.assertIn("mcp__db__*", spec.argv)
                            self.assertNotIn("mcp__remote__*", spec.argv)
                        else:
                            path = root / ".agents/mcp_config.json"
                            settings = json.loads(spec.argv[spec.argv.index("--settings") + 1])
                            self.assertEqual(
                                settings["permissions"]["allow"], ["mcp(agp/*)", "mcp(db/*)"]
                            )
                        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                        servers = json.loads(path.read_text())["mcpServers"]
                        self.assertEqual(
                            servers["remote"]["headers"], {"Authorization": "Bearer " + TOKEN}
                        )
                        if provider == "claude":
                            self.assertEqual(servers["remote"]["type"], "http")
                        else:
                            self.assertEqual(servers["remote"]["serverUrl"], URL)
                            self.assertIn("raw", servers)
                    self.assertIn("agp", servers)
                    self.assertNotIn("other", servers)
                    local = servers["db"]
                    output = subprocess.check_output(
                        [local["command"], *local["args"]],
                        env={**spec.env, **local.get("env", {})},
                        text=True,
                        timeout=5,
                    )
                    self.assertEqual(output.strip(), DB)

    def test_reload_restart_redaction_and_removal(self):
        self.register()
        row = invoke(
            self.client,
            "new",
            {
                "provider": "claude",
                "backend": "protocol",
                "mcp": ["db", "remote"],
                "prompt": "echo-mcp",
            },
        )
        s = Session(row["id"])
        self.assertEqual(s.wait(timeout=5), "[redacted] Bearer [redacted]")
        pid = s.info()["pid"]
        s.send("next")
        s.wait(timeout=5)
        self.assertEqual(s.info()["pid"], pid)
        private(
            self.config,
            self.config.read_text().replace("approve_tools = true", "approve_tools = false"),
        )
        s.send("new config")
        s.wait(timeout=5)
        self.assertNotEqual(s.info()["pid"], pid)
        self.stop()
        self.assertEqual(s.info()["mcp"], ["db", "remote"])
        s.send("echo-mcp")
        self.assertEqual(s.wait(timeout=5), "[redacted] Bearer [redacted]")
        cli("mcp", "remove", "db")
        s.send("removed")
        with self.assertRaisesRegex(TurnError, "Unknown MCP"):
            s.wait(timeout=5)
        self.assertIsNone(s.info()["pid"])
        self.assertFalse(list(self.home.glob("claude-*")))
        for path in [*self.home.glob("port.db*"), self.home / "daemon.log"]:
            for value in (TOKEN, DB, "DATABASE_URI", URL):
                self.assertNotIn(value.encode(), path.read_bytes())
