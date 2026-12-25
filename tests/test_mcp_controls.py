"""MCP selection, provider launch settings and real JSON-RPC requests through the relay."""

import json
import os
import select
import shlex
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from test_port import PortTestCase, cli

from agport import Client, PortError, Session, TurnError, mcp_registry
from agport.config import tomllib
from agport.mcp import catalog, invoke
from agport.providers import launch

URL = "https://example.org/mcp"
KEY = "test-header-private-54629"
TOKEN = "test-bearer-67122"


def reply(msg):
    method = msg["method"]
    if method == "initialize":
        result = {
            "protocolVersion": "2025-11-25",
            "serverInfo": {"name": "db", "version": "1"},
            "capabilities": {"tools": {}},
        }
    elif method == "tools/list":
        result = {
            "tools": [
                {"name": t, "inputSchema": {"type": "object"}} for t in ("read", "write", "future")
            ],
            "nextCursor": "page2",
        }
    elif method == "tools/call":
        result = {"content": [{"type": "text", "text": "ok"}]}
    else:
        result = {}
    return {"id": msg["id"], "jsonrpc": "2.0", "result": result}


class Controls(PortTestCase):
    def setUp(self):
        super().setUp()
        os.environ.update(MCP_KEY=KEY, MCP_BEARER=TOKEN)

    def test_strict_is_opt_in_and_inherited(self):
        caps = self.client.providers()
        for provider in ("codex", "claude", "agy"):
            for backend, spec in caps[provider]["backends"].items():
                with self.subTest(provider=provider, backend=backend):
                    options = spec["session_options"]
                    self.assertIn("allowed_mcp_tools", options)
                    self.assertIn("denied_mcp_tools", options)
                    self.assertEqual("strict_mcp" in options, provider == "claude")
                    if provider != "claude":
                        with self.assertRaisesRegex(PortError, "strict_mcp"):
                            Session.create(provider, backend=backend, strict_mcp=True)
                        continue
                    normal = self.client.create(provider, backend=backend)
                    self.assertNotIn("--strict-mcp-config", launch(normal).argv)
                    strict = Session.create(provider, backend=backend, strict_mcp=True)
                    spec = launch(strict.info())
                    self.assertIn("--strict-mcp-config", spec.argv)
                    data = json.loads(spec.argv[spec.argv.index("--mcp-config") + 1])
                    self.assertEqual(list(data["mcpServers"]), ["agp"])
        child = strict.spawn("claude")
        self.assertTrue(child.info()["strict_mcp"])
        with self.assertRaisesRegex(PortError, "strict_mcp"):
            strict.spawn("claude", strict_mcp=False)
        with self.assertRaisesRegex(PortError, "strict_mcp"):
            strict.spawn("agy")
        with self.assertRaisesRegex(PortError, "strict_mcp"):
            Session.create("claude", strict_mcp="yes")
        self.stop()
        self.assertTrue(Session(child.id).info()["strict_mcp"])

    def test_custom_headers_and_selective_approval_across_backends(self):
        cli(
            "mcp",
            "add",
            "db",
            "--url",
            URL,
            "--header-env",
            "X-Api-Key=MCP_KEY",
            "--bearer-token-env",
            "MCP_BEARER",
            "--approve-tool",
            "read",
            "--approve-tool",
            "lookup",
        )
        self.assertNotIn(KEY, (self.home / "config.toml").read_text())
        self.assertEqual(
            json.loads(cli("mcp", "ls", "--json"))[0]["approve_tools"], ["read", "lookup"]
        )
        for provider in ("claude", "agy", "codex"):
            for backend in ("exec", "protocol", "pty"):
                with self.subTest(provider=provider, backend=backend):
                    row = self.client.create(provider, backend=backend, mcp=["db"])
                    spec = launch(row, prompt="hi")
                    self.addCleanup(spec.workspace.cleanup)
                    for secret in (KEY, TOKEN):
                        self.assertNotIn(secret, str((spec.argv, spec.codex_server, row)))
                        self.assertFalse(any(secret in value for value in spec.env.values()))
                    root = Path(spec.workspace.name)
                    if provider == "codex":
                        args = spec.codex_server or spec.argv
                        entry = tomllib.loads(
                            next(v for v in args if v.startswith("mcp_servers.db="))
                        )["mcp_servers"]["db"]
                        self.assertNotIn("default_tools_approval_mode", entry)
                        self.assertEqual(
                            entry["tools"],
                            {t: {"approval_mode": "approve"} for t in ("read", "lookup")},
                        )
                        headers = json.loads(
                            subprocess.check_output(shlex.split(entry["http_headers_helper"]))
                        )
                    else:
                        if provider == "claude":
                            path = Path(spec.argv[spec.argv.index("--mcp-config") + 1])
                            self.assertIn("mcp__db__read", spec.argv)
                            self.assertNotIn("mcp__db__*", spec.argv)
                        else:
                            path = root / ".agents/mcp_config.json"
                            settings = json.loads(spec.argv[spec.argv.index("--settings") + 1])
                            self.assertEqual(
                                settings["permissions"]["allow"],
                                ["mcp(agp/*)", "mcp(db/read)", "mcp(db/lookup)"],
                            )
                        headers = json.loads(path.read_text())["mcpServers"]["db"]["headers"]
                    self.assertEqual(
                        headers, {"X-Api-Key": KEY, "Authorization": "Bearer " + TOKEN}
                    )
        self.assertNotIn(KEY.encode(), (self.home / "port.db").read_bytes())

    def test_custom_authorization_redacted_in_answers_and_journal(self):
        os.environ["MCP_AUTH"] = "Basic synthetic-secret-16432"
        cli("mcp", "add", "db", "--env", "DATABASE_URI=MCP_KEY", "--", "server")
        cli("mcp", "add", "remote", "--url", URL, "--header-env", "Authorization=MCP_AUTH")
        session = Session.create("claude", mcp=["db", "remote"], strict_mcp=True, prompt="echo-mcp")
        self.assertEqual(session.wait(5), "[redacted] [redacted]")
        self.stop()
        for path in [
            *self.home.glob("port.db*"),
            self.home / "daemon.log",
            self.home / "config.toml",
        ]:
            for value in (KEY, os.environ["MCP_AUTH"]):
                self.assertNotIn(value.encode(), path.read_bytes())

    def test_antigravity_checks_explicit_denials_before_prompting(self):
        cli("mcp", "add", "db", "--url", URL, "--approve-tool", "query", "--deny-tool", "write")
        for backend in ("exec", "protocol", "pty"):
            row = self.client.create(
                "agy",
                backend=backend,
                mcp=["db"],
                denied_mcp_tools=["db.drop"],
                disallowed_tools=["run(rm)"],
            )
            spec = launch(row, prompt="hi")
            self.addCleanup(spec.workspace.cleanup)
            settings = json.loads(spec.argv[spec.argv.index("--settings") + 1])
            self.assertCountEqual(
                settings["permissions"]["deny"], ["mcp(db/write)", "mcp(db/drop)", "run(rm)"]
            )
            self.assertIn("mcp(db/query)", settings["permissions"]["allow"])

    def test_bad_headers_names_and_policies(self):
        for bad in [
            {"header_env": {"Host": "MCP_KEY"}},
            {"header_env": {"X-Bad\nHeader": "MCP_KEY"}},
            {"header_env": {"X-Key": "literal value"}},
            {"header_env": {"X-Key": "TOKEN", "x-key": "TOKEN"}},
            {"header_env": {"authorization": "KEY"}, "bearer_token_env": "KEY"},
            {"header_env": {"Content-Length": "KEY"}},
            {"approved_tools": ["read"]},
            {"approve_tools": ["*"]},
            {"allowed_tools": []},
            {"allowed_tools": ["read"], "denied_tools": ["read"]},
            {"approve_tools": ["missing"], "allowed_tools": ["read"]},
            {"approve_tools": ["write"], "denied_tools": ["write"]},
        ]:
            with self.subTest(bad=bad), self.assertRaises(PortError):
                mcp_registry.validate({"db": {"url": URL, **bad}})
        cli(
            "mcp",
            "add",
            "db",
            "--url",
            URL,
            "--header-env",
            "X-Key=MCP_KEY",
            "--header-env",
            "X-Key=OTHER",
            code=1,
        )
        cli("mcp", "add", "db", "--url", URL, "--approve-tool", "read", "--approve-tools", code=2)
        cli("mcp", "add", "db", "--url", URL, "--header-env", "Authorization=MISSING")
        for value in (None, "bad\nheader", "bad\rval", " invalid"):
            with (
                patch.dict(os.environ, {"MISSING": value or ""}),
                self.assertRaisesRegex(PortError, "MCP"),
            ):
                mcp_registry.resolve({"db": {"url": URL, "header_env": {"X-Key": "MISSING"}}})
        session = Session.create("claude", mcp=["db"], prompt="hi")
        with self.assertRaisesRegex(TurnError, "MISSING"):
            session.wait(5)
        self.assertIsNone(session.info()["pid"])

    def test_delegation_can_only_tighten_session_and_registry(self):
        cli(
            "mcp",
            "add",
            "db",
            "--allow-tool",
            "read",
            "--allow-tool",
            "lookup",
            "--allow-tool",
            "more",
            "--approve-tool",
            "read",
            "--",
            "server",
        )
        row = json.loads(
            cli(
                "new",
                "codex",
                "--mcp",
                "db",
                "--allow-mcp-tool",
                "db.read",
                "--allow-mcp-tool",
                "db.lookup",
                "--deny-mcp-tool",
                "db.write",
                "--json",
            )
        )
        parent = Session(row["id"])
        for bad in (
            ["db.more"],
            ["db.write"],
            ["other.read"],
            ["db.*"],
            ["read"],
            [],
            [None],
            "db.read",
        ):
            with self.subTest(bad=bad), self.assertRaises(PortError):
                parent.spawn("claude", mcp=["db"], allowed_mcp_tools=bad)
        with self.assertRaises(PortError):
            Session.create("agy", mcp=["db"], allowed_mcp_tools=["db.other"])
        child = parent.spawn("claude", mcp=["db"], denied_mcp_tools=["db.lookup"])
        self.assertEqual(child.info()["allowed_mcp_tools"], ["db.read"])
        self.assertEqual(child.info()["denied_mcp_tools"], ["db.lookup", "db.write"])
        nested = Client(parent=child.id)
        fields = next(x for x in catalog(nested, mcp_names=["db"]) if x["name"] == "new")[
            "inputSchema"
        ]["properties"]
        self.assertIn("allowed_mcp_tools", fields)
        other = invoke(nested, "new", {"provider": "agy", "mcp": ["db"]}, mcp_names=["db"])
        self.assertEqual(other["allowed_mcp_tools"], ["db.read"])
        self.assertNotIn("allowed_mcp_tools", parent.spawn("agy").info())
        with self.assertRaises(PortError):
            parent.spawn("codex", denied_mcp_tools=["db.write"])
        cli("mcp", "remove", "db")
        cli("mcp", "add", "db", "--deny-tool", "read", "--", "server")
        child.send("test")
        with self.assertRaisesRegex(TurnError, "restricted MCP tool"):
            child.wait(5)

    def exercise(self, row, calls):
        spec = launch(row)
        self.addCleanup(spec.workspace.cleanup)
        cfg = Path(spec.argv[spec.argv.index("--mcp-config") + 1])
        entry = json.loads(cfg.read_text())["mcpServers"]["db"]
        self.assertNotIn(KEY, str((entry, spec.argv)))
        self.assertNotIn("MCP_KEY", spec.env)
        self.assertEqual(Path(entry["args"][-1]).stat().st_mode & 0o777, 0o600)
        with subprocess.Popen(
            [entry["command"], *entry["args"]],
            env=spec.env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        ) as proc:

            def call(index, method, params):
                msg = {"jsonrpc": "2.0", "id": index, "method": method, "params": params}
                print(json.dumps(msg), file=proc.stdin, flush=True)
                self.assertTrue(select.select([proc.stdout], [], [], 10)[0])
                response = json.loads(proc.stdout.readline())
                self.assertEqual(response["id"], index)
                return response

            try:
                call(
                    1,
                    "initialize",
                    {
                        "protocolVersion": "2025-11-25",
                        "capabilities": {},
                        "clientInfo": {"name": "tester", "version": "1"},
                    },
                )
                listing = call("list", "tools/list", {})["result"]
                self.assertEqual([it["name"] for it in listing["tools"]], ["read"])
                self.assertEqual(listing["nextCursor"], "page2")
                for i, tool in enumerate(("write", "future", "unknown"), 2):
                    blocked = call(i, "tools/call", {"name": tool})
                    self.assertIn("denied", blocked["error"]["message"])
                ok = call(5, "tools/call", {"name": "read", "arguments": {}})
                self.assertEqual(ok["result"]["content"][0]["text"], "ok")
                self.assertEqual(calls(), ["read"])
                proc.stdin.close()
                self.assertEqual(proc.wait(timeout=8), 0)
            finally:
                if proc.poll() is None:
                    proc.kill()

    def test_stdio_filter_checks_catalog_and_direct_calls(self):
        import inspect

        calls = self.root / "calls"
        script = self.root / "server.py"
        script.write_text(
            "import json,sys,os\n"
            + inspect.getsource(reply)
            + """
for line in sys.stdin:
    msg=json.loads(line)
    assert os.environ["DB_TOKEN"].startswith("test-header-private")
    if msg["method"]=="tools/call":
        with open(sys.argv[1],"a") as out:
            print(msg["params"]["name"],file=out)
    print(json.dumps(reply(msg)),flush=True)
"""
        )
        cli(
            "mcp",
            "add",
            "db",
            "--deny-tool",
            "write",
            "--approve-tools",
            "--env",
            "DB_TOKEN=MCP_KEY",
            "--",
            sys.executable,
            str(script),
            str(calls),
        )
        row = json.loads(
            cli(
                "new",
                "claude",
                "--mcp",
                "db",
                "--strict-mcp",
                "--deny-mcp-tool",
                "db.future",
                "--deny-mcp-tool",
                "db.unknown",
                "--json",
            )
        )
        self.exercise(row, lambda: calls.read_text().splitlines())

    def test_http_filter_forwards_auth_and_blocks_unlisted_calls(self):
        calls = []
        headers = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                msg = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                headers.append((self.headers.get("X-Key"), self.headers.get("Authorization")))
                if msg["method"] == "tools/call":
                    calls.append(msg["params"]["name"])
                data = json.dumps(reply(msg)).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        cli(
            "mcp",
            "add",
            "db",
            "--url",
            f"http://127.0.0.1:{server.server_port}/mcp",
            "--allow-tool",
            "read",
            "--header-env",
            "X-Key=MCP_KEY",
            "--bearer-token-env",
            "MCP_BEARER",
        )
        self.exercise(self.client.create("claude", mcp=["db"]), lambda: calls)
        self.assertEqual(set(headers), {(KEY, "Bearer " + TOKEN)})
