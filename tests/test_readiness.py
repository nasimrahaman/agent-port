"""Provider status checks must never run inference or relay account information."""

import asyncio
import fcntl
import json
import os
import sys
from unittest.mock import patch

from test_port import PortTestCase, cli

from agport import Client, PortError, readiness
from agport.daemon import Port
from agport.mcp import invoke

FIXTURE = """
import fcntl, json, os, sys, time
from pathlib import Path

exe = Path(__file__)
name = exe.name
command = ' '.join(sys.argv[1:])
with (exe.parent / 'calls').open('a') as log:
    print(name, command, file=log)
mode = (exe.parent / (name + '.mode')).read_text()
if command == '--version':
    if mode == 'key':
        assert not any(name in os.environ for name in ('GATEWAY_KEY', 'OPENAI_API_KEY', 'ANTHROPIC_API_KEY'))
    if mode == 'bad-version':
        print('private-value')
    else:
        print('codex-cli 0.177.3' if name == 'codex' else '2.1.346 (Claude Code)')
    sys.exit(0)
assert command == ('login status' if name == 'codex' else 'auth status --json')
assert sys.stdin.read() == ''
if mode in ('hang', 'wrapper'):
    if mode == 'wrapper' and os.fork():
        sys.exit(0)
    lock = (exe.parent / name).with_suffix('.hung').open('w')
    fcntl.flock(lock, fcntl.LOCK_EX)
    print(os.getpid(), file=lock, flush=True)
    time.sleep(60)
if mode == 'oversized':
    print('x' * 200000)
    sys.exit(0)
if mode == 'error':
    print('private-value', file=sys.stderr)
    sys.exit(2)
if name == 'codex':
    print('warning: private-value', file=sys.stderr)
    print('Not logged in' if mode == 'off' else 'Logged in using an API key - private-value',
          file=sys.stderr)
else:
    flag = 'false' if mode == 'invalid' else mode != 'off'
    print(json.dumps({'loggedIn': flag, 'email': 'private-value'}))
sys.exit(1 if mode in ('off','failed') else 0)
"""


class Readiness(PortTestCase):
    def setUp(self):
        super().setUp()
        for name in ("codex", "claude"):
            (self.root / name).write_text(f"#!{sys.executable}\n" + FIXTURE)
            self.mode(name, "on")

    def mode(self, name, value):
        (self.root / (name + ".mode")).write_text(value)

    def test_opt_in_and_sanitized_across_interfaces(self):
        plain = json.loads(cli("providers", "--json"))
        self.assertEqual(plain, self.client.providers())
        self.assertEqual(plain, invoke(self.client, "providers", {}))
        self.assertFalse((self.root / "calls").exists())
        rows = json.loads(cli("providers", "--check", "--json"))
        self.assertCountEqual(
            (self.root / "calls").read_text().splitlines(),
            [
                "codex --version",
                "codex login status",
                "claude --version",
                "claude auth status --json",
            ],
        )
        for provider, version in (("codex", "0.177.3"), ("claude", "2.1.346"), ("echo", None)):
            self.assertEqual(set(plain[provider]), {"installed", "backends", "default"})
            self.assertEqual(
                rows[provider],
                dict(
                    plain[provider],
                    version=version,
                    auth_mode="login" if version else "unknown",
                    endpoint=None,
                    authenticated=True if version else None,
                    ready=True,
                    reason=None,
                ),
            )
        self.assertEqual(rows, self.client.providers(check=True))
        self.assertEqual(rows, invoke(self.client, "providers", {"check": True}))
        human = cli("providers", "--check")
        self.assertIn("signed in", human)
        self.assertIn("built-in", human)
        self.assertNotIn("private-value", human + (self.home / "daemon.log").read_text())
        self.assertEqual(self.client.list(), [])

    def test_signed_out_and_fresh_checks_in_daemon_environment(self):
        self.client.providers()
        self.mode("codex", "off")
        self.mode("claude", "off")
        with patch.dict(os.environ, PATH="/nonexistent"):
            rows = self.client.providers(check=True)
        for name in ("claude", "codex"):
            self.assertIs(rows[name]["authenticated"], False)
            self.assertFalse(rows[name]["ready"])
            self.assertEqual(rows[name]["reason"], "signed_out")
        self.assertIn("signed out", cli("providers", "--check"))
        self.mode("claude", "on")
        self.assertTrue(self.client.providers(check=True)["claude"]["ready"])

    def test_api_defaults_skip_login_and_reload_key_file(self):
        self.home.mkdir(mode=0o700)
        key = self.root / "key"
        config = self.home / "config.toml"
        os.environ["GATEWAY_KEY"] = "synthetic-credential"
        for name in ("claude", "codex"):
            self.mode(name, "key")
        config.write_text(f"""
[providers.claude]
default_endpoint="team"
[providers.claude.endpoints.team]
api_key_env="GATEWAY_KEY"
base_url="https://gateway.test:443/secret-route"
[providers.codex]
default_endpoint="team"
[providers.codex.endpoints.team]
api_key_file="{key}"
base_url="https://example.test/secret-route"
""")
        config.chmod(0o600)
        rows = json.loads(cli("providers", "--check", "--json"))
        self.assertTrue(rows["claude"]["ready"])
        self.assertEqual(rows["claude"]["endpoint"], "gateway.test")
        self.assertEqual(rows["claude"]["auth_mode"], "api_key")
        self.assertIsNone(rows["claude"]["authenticated"])
        self.assertEqual(rows["codex"]["reason"], "missing_api_key")
        self.assertFalse(rows["codex"]["ready"])
        self.assertNotIn("secret-route", str(rows))
        self.assertNotIn("synthetic-credential", str(rows))
        key.write_text("synthetic-file-key\n")
        key.chmod(0o600)
        config.write_text(config.read_text().replace("GATEWAY_KEY", "MISSING_FIXTURE_KEY"))
        rows = invoke(self.client, "providers", {"check": True})
        self.assertTrue(rows["codex"]["ready"])
        self.assertEqual(rows["claude"]["reason"], "missing_api_key")
        self.assertIn("missing_api_key", cli("providers", "--check"))
        self.assertFalse(
            any("status" in line for line in (self.root / "calls").read_text().splitlines())
        )
        key.chmod(0o644)
        self.assertEqual(self.client.providers(check=True)["codex"]["reason"], "invalid_endpoint")

    def test_ambient_api_only(self):
        os.environ.update(
            OPENAI_API_KEY="demo-key",
            OPENAI_BASE_URL="https://proxy.test/v1",
            ANTHROPIC_API_KEY="other-key",
            ANTHROPIC_BASE_URL="https://proxy.test/claude",
        )
        for name in ("claude", "codex"):
            self.mode(name, "key")
        rows = self.client.providers(check=True)
        for name in ("claude", "codex"):
            self.assertTrue(rows[name]["ready"])
            self.assertEqual(
                (rows[name]["endpoint"], rows[name]["auth_mode"]), ("proxy.test", "api_key")
            )
        self.assertCountEqual(
            (self.root / "calls").read_text().splitlines(), ["claude --version", "codex --version"]
        )

    def test_missing_and_failed_checks_are_independent(self):
        (self.root / "codex").rename(self.root / "absent")
        self.mode("claude", "error")
        with patch.dict(os.environ, PATH=str(self.root)):
            rows = json.loads(cli("providers", "--check", "--json"))
        self.assertFalse(rows["codex"]["installed"])
        self.assertEqual(rows["codex"]["reason"], "missing_cli")
        self.assertIsNone(rows["codex"]["version"])
        self.assertEqual(rows["claude"]["reason"], "auth_unknown")
        for name in ("codex", "claude"):
            self.assertIsNone(rows[name]["authenticated"])
            self.assertFalse(rows[name]["ready"])
        self.assertTrue(rows["echo"]["ready"])
        self.assertNotIn("private-value", json.dumps(rows) + (self.home / "daemon.log").read_text())

    def test_unknown_output_and_inconsistent_exit(self):
        for codex, claude in (("oversized", "invalid"), ("failed", "failed")):
            self.mode("codex", codex)
            self.mode("claude", claude)
            rows = self.client.providers(check=True)
            for name in ("codex", "claude"):
                self.assertIsNone(rows[name]["authenticated"])
                self.assertEqual(rows[name]["reason"], "auth_unknown")
                self.assertFalse(rows[name]["ready"])
        self.mode("codex", "bad-version")
        row = self.client.providers(check=True)["codex"]
        self.assertIsNone(row["version"])
        self.assertTrue(row["authenticated"])
        self.assertFalse(row["ready"])
        self.assertEqual(row["reason"], "version_unknown")

    def test_timeout_reaps_process_and_preserves_other_provider(self):
        self.mode("codex", "hang")
        with patch.object(readiness, "TIMEOUT", 1):
            rows = asyncio.run(readiness.check_providers())
        self.assertEqual(rows["codex"]["reason"], "timeout")
        self.assertIsNone(rows["codex"]["authenticated"])
        self.assertFalse(rows["codex"]["ready"])
        self.assertTrue(rows["claude"]["ready"])
        with self.assertRaises(ProcessLookupError):
            os.kill(int((self.root / "codex.hung").read_text()), 0)

    def test_timeout_terminates_child_after_wrapper_exits(self):
        self.mode("claude", "wrapper")
        with patch.object(readiness, "TIMEOUT", 1):
            rows = asyncio.run(readiness.check_providers())
        self.assertEqual(rows["claude"]["reason"], "timeout")
        with (self.root / "claude.hung").open() as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_simultaneous_checks_share_probes_and_leave_daemon_responsive(self):
        async def exercise():
            port = Port(self.root)
            self.addCleanup(port.store.db.close)
            one = asyncio.create_task(port.dispatch("providers", check=True))
            two = asyncio.create_task(port.dispatch("providers", check=True))
            await asyncio.sleep(0)
            self.assertFalse(one.done())
            self.assertNotIn("ready", (await port.dispatch("providers"))["codex"])
            self.assertEqual((await port.dispatch("status"))["running"], 0)
            self.assertEqual(await one, await two)

        asyncio.run(exercise())
        self.assertEqual(len((self.root / "calls").read_text().splitlines()), 4)

    def test_older_daemons_and_invalid_checks(self):
        with (
            patch.object(Client, "call", return_value={"codex": {"installed": True}}),
            self.assertRaisesRegex(PortError, "does not support"),
        ):
            self.client.providers(check=True)
        with self.assertRaises(PortError):
            self.client.providers(check="yes")
        with self.assertRaises(PortError):
            invoke(self.client, "providers", {"check": 1})
