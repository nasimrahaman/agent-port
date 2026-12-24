"""Offline gateway integration tests with isolated daemons and synthetic credentials."""

import hashlib
import json
import os
import time

from test_port import PortTestCase, cli

from agport import Client, PortError, Session, TurnError, readiness
from agport.config import tomllib
from agport.dashboard import page, snapshot
from agport.endpoints import Endpoints
from agport.mcp import catalog, invoke

KEY = "synthetic-gateway-credential-923x"
OTHER = "alternate-credential-273y"
HEADER = "tenant-secret-450z"
URL = "https://gateway.example:9443/private/route"


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def write(path, data):
    path.write_text(data)
    path.chmod(0o600)


class Gateway(PortTestCase):
    def setUp(self):
        super().setUp()
        self.home.mkdir(mode=0o700)
        self.trace = self.root / "trace"
        self.config = self.home / "config.toml"
        self.key = self.root / "secret"
        os.environ.update(AGP_FIXTURE_TRACE=str(self.trace), AGP_FIXTURE_ENDPOINTS="1", MY_KEY=KEY)

    def traces(self, name="endpoint"):
        return [
            row[name]
            for line in self.trace.read_text().splitlines()
            if name in (row := json.loads(line))
        ]

    def assert_private(self, *outputs):
        for value in (KEY, OTHER, HEADER):
            for output in outputs:
                self.assertNotIn(value, str(output))
            for path in [self.trace, self.home / "daemon.log", *self.home.glob("port.db*")]:
                if path.exists():
                    self.assertFalse(value.encode() in path.read_bytes(), path.name)

    def test_direct_cli_and_python_all_backends(self):
        os.environ.update(
            ANTHROPIC_AUTH_TOKEN=OTHER,
            CLAUDE_CODE_OAUTH_TOKEN=OTHER,
            OPENAI_API_KEY=OTHER,
            OPENAI_BASE_URL="https://unused.example",
        )
        for provider in ("claude", "codex"):
            for backend in ("exec", "protocol", "pty"):
                with self.subTest(provider=provider, backend=backend):
                    if provider == "claude":
                        result = json.loads(
                            cli(
                                "new",
                                provider,
                                "--base-url",
                                URL,
                                "--api-key-env",
                                "MY_KEY",
                                "--backend",
                                backend,
                                "-p",
                                "one",
                                "--json",
                            )
                        )
                        self.assertEqual(result["base_url"], "gateway.example")
                        self.assertEqual(
                            self.client.wait(result["id"], timeout=8)["answer"], "first:one"
                        )
                        self.client.call("close", session=result["id"])
                    else:
                        s = Session.create(
                            provider,
                            backend=backend,
                            base_url=URL,
                            api_key_env="MY_KEY",
                            prompt="one",
                            instructions="Review",
                        )
                        self.assertEqual(s.wait(8), "first:one")
                        s.close()
                    spec = self.traces()[-1]
                    self.assertEqual(spec[provider], URL)
                    other = "codex" if provider == "claude" else "claude"
                    self.assertIsNone(spec[other])
                    var = "ANTHROPIC_API_KEY" if provider == "claude" else "OPENAI_API_KEY"
                    self.assertEqual(spec["values"], {var: digest(KEY)})
                    if provider == "codex":
                        args = self.traces("argv")[-1]
                        if backend == "pty":
                            self.assertIn("--remote", args)
                            args = next(a for a in self.traces("argv") if "--listen" in a)
                        self.assertIn('model_provider="agport"', args)
                        table = next(a for a in args if a.startswith("model_providers."))
                        model = tomllib.loads(table)["model_providers"]["agport"]
                        self.assertEqual(
                            model,
                            {
                                "name": "agport",
                                "base_url": URL,
                                "env_key": var,
                                "wire_api": "responses",
                            },
                        )
        self.assert_private(self.client.list(all=True))

    def test_named_profiles_headers_and_redaction(self):
        os.environ.update(MY_HEADER=HEADER, ALT_KEY=OTHER)
        write(
            self.config,
            f"""
[providers.claude.endpoints.team]
base_url = "{URL}"
api_key_env = "MY_KEY"
auth_token = true
model = "claude-example"
header_env = {{ X-Tenant = "MY_HEADER" }}
[providers.codex.endpoints.team]
base_url = "{URL}"
api_key_env = "ALT_KEY"
header_env = {{ X-Tenant = "MY_HEADER" }}
""",
        )
        results = []
        for provider in ("claude", "codex"):
            row = invoke(
                self.client,
                "new",
                {"provider": provider, "endpoint": "team", "prompt": "echo-credentials"},
            )
            sid = row["id"]
            result = self.client.wait(sid, timeout=5)
            self.assertEqual(result["answer"].count("[redacted]"), 2)
            spec = self.traces()[-1]
            if provider == "claude":
                self.assertEqual(spec["model"], "claude-example")
                self.assertEqual(
                    spec["values"],
                    {
                        "ANTHROPIC_AUTH_TOKEN": digest(KEY),
                        "ANTHROPIC_CUSTOM_HEADERS": digest("X-Tenant: " + HEADER),
                    },
                )
                for prompt in ("echo-error", "echo-stderr"):
                    failed = self.client.send(sid, prompt, wait=True, timeout=5)
                    self.assertEqual(failed["status"], "failed")
                    self.assertIn("[redacted]", failed["error"])
                    results.append(failed)
            else:
                self.assertEqual(
                    spec["values"],
                    {"OPENAI_API_KEY": digest(OTHER), "AGP_HEADER_0": digest(HEADER)},
                )
                self.assertIn(
                    'env_http_headers={"X-Tenant"="AGP_HEADER_0"}', str(self.traces("argv")[-1])
                )
            results.extend((row, result, cli("show", sid, "--json"), cli("logs", sid, "--json")))
        results.extend([cli("overview", "--managed", "--json"), page(snapshot(self.client))])
        self.assert_private(*results)
        self.stop()
        self.assert_private()

    def test_hot_reload_running_turn_and_reused_worker(self):
        write(self.key, KEY + "\n")

        def configure(url):
            write(
                self.config,
                f"""
[providers.codex]
default_endpoint = "proxy"
[providers.codex.endpoints.proxy]
base_url = "{url}"
api_key_file = "{self.key}"
""",
            )

        configure(URL)
        s = Session.create("codex", cwd=self.project, prompt="wait-for-file")
        daemon = self.client.call("status")["pid"]
        for _ in range(120):
            if self.trace.exists() and self.traces("turn"):
                break
            time.sleep(0.025)
        self.assertTrue(self.traces("turn"))
        configure("https://new.example/v1")
        (self.project / "finish").touch()
        self.assertEqual(s.wait(5), "first:wait-for-file")
        for word in ("next", "again"):
            s.send(word)
            self.assertEqual(s.wait(5), "resumed:" + word)
        self.assertEqual([x["codex"] for x in self.traces()], [URL, "https://new.example/v1"])
        write(self.key, OTHER)
        s.send("rotate")
        self.assertEqual(s.wait(5), "resumed:rotate")
        self.assertEqual(self.traces()[-1]["values"], {"OPENAI_API_KEY": digest(OTHER)})
        self.assertEqual(len(self.traces()), 3)
        self.key.unlink()
        s.send("missing")
        with self.assertRaisesRegex(TurnError, "missing_api_key"):
            s.wait(5)
        self.assertIsNone(s.info()["pid"])
        self.assertEqual(self.client.call("status")["pid"], daemon)
        self.assert_private()

    def test_child_inheritance_grants_and_mcp(self):
        write(
            self.config,
            """
[providers.claude.endpoints.team]
api_key_env="MY_KEY"
[providers.claude.endpoints.alt]
api_key_env="ALT_KEY"
[providers.codex]
default_endpoint="proxy"
[providers.codex.endpoints.proxy]
api_key_env="MY_KEY"
""",
        )
        os.environ["ALT_KEY"] = OTHER
        parent = Session.create("claude", endpoint="team", allow_endpoints=["alt", "codex:proxy"])
        self.assertEqual(parent.spawn("claude").info()["endpoint"], "team")
        scoped = Client(parent=parent.id)
        fields = next(t for t in catalog(scoped) if t["name"] == "new")["inputSchema"]["properties"]
        self.assertNotIn("api_key_env", fields)
        other = invoke(scoped, "new", {"provider": "claude", "endpoint": "alt", "prompt": "one"})
        self.assertEqual(self.client.wait(other["id"], timeout=5)["answer"], "first:one")
        self.assertEqual(self.traces()[-1]["values"], {"ANTHROPIC_API_KEY": digest(OTHER)})
        delegated = Client(parent=other["id"])
        for params in (
            {"endpoint": "team"},
            {"allow_endpoints": ["team"]},
            {"api_key_env": "MY_KEY"},
            {"base_url": URL},
            {"api_key_file": self.key},
        ):
            with self.assertRaises(PortError):
                delegated.create("claude", **params)
        with self.assertRaises(PortError):
            delegated.create("codex")
        self.assertEqual(parent.spawn("codex", endpoint="proxy").info()["endpoint"], "proxy")
        direct = invoke(
            self.client, "new", {"provider": "claude", "api_key_env": "MY_KEY", "base_url": URL}
        )
        child = Client(parent=direct["id"]).create("claude", prompt="one")
        self.client.wait(child["id"], timeout=5)
        self.assertEqual(self.traces()[-1]["claude"], URL)
        self.assertEqual(self.traces()[-1]["values"], {"ANTHROPIC_API_KEY": digest(KEY)})
        self.assert_private(child)

    def test_new_default_cannot_bypass_cross_provider_grants(self):
        lead = Session.create("claude")
        child = lead.spawn("codex")
        grandchild = child.spawn("codex")
        write(
            self.config,
            """
[providers.codex]
default_endpoint = "private"
[providers.codex.endpoints.private]
api_key_env = "MY_KEY"
""",
        )
        for session in (child, grandchild):
            session.send("one")
            with self.assertRaisesRegex(TurnError, "granted endpoint"):
                session.wait(5)
        self.assertFalse(self.trace.exists())
        same_provider = Session.create("codex").spawn("codex", prompt="one")
        self.assertEqual(same_provider.wait(5), "first:one")
        self.assertEqual(self.traces()[-1]["values"], {"OPENAI_API_KEY": digest(KEY)})

    def test_invalid_or_removed_settings_fail_closed(self):
        for settings in (
            {"base_url": URL},
            {"endpoint": "missing"},
            {"api_key_env": KEY},
            {"api_key_env": "MY_KEY", "api_key_file": self.key},
            {"endpoint": "test", "api_key_env": "MY_KEY"},
            {"allow_endpoints": ["absent"]},
        ):
            with self.assertRaises(PortError):
                self.client.create("claude", **settings)
        for url in (
            f"https://user:{KEY}@example.org",
            "http://x?key=" + KEY,
            "ftp://x",
            "https://x#y",
            "https://gateway\n.example",
            "https://example.org:invalid",
        ):
            with self.assertRaises(PortError):
                self.client.create("codex", base_url=url, api_key_env="MY_KEY")
        with self.assertRaises(PortError):
            invoke(self.client, "new", {"provider": "claude", "api_key": KEY})
        self.assertFalse(self.client.list())
        write(self.config, '[providers.claude.endpoints.work]\napi_key_env="MY_KEY"\n')
        s = Session.create("claude", backend="protocol", endpoint="work", prompt="one")
        self.assertEqual(s.wait(5), "first:one")
        self.config.chmod(0o644)
        s.send("wrong-mode")
        with self.assertRaisesRegex(TurnError, "0600"):
            s.wait(5)
        write(self.config, '[providers.claude.endpoints.work]\napi_key="' + KEY + '"')
        s.send("literal")
        with self.assertRaisesRegex(TurnError, "Unknown endpoint setting"):
            s.wait(5)
        self.config.unlink()
        s.send("removed")
        with self.assertRaisesRegex(TurnError, "Unknown endpoint"):
            s.wait(5)
        self.assertEqual(len(self.traces()), 1)
        self.assert_private()

    def test_key_file_security_and_restart(self):
        write(self.key, KEY)
        self.key.chmod(0o644)
        link = self.root / "symlink"
        link.symlink_to(self.key)
        for path in (self.key, link):
            s = Session.create("claude", api_key_file=path, prompt="one")
            with self.assertRaises(TurnError):
                s.wait(5)
        self.key.chmod(0o600)
        s = Session.create("claude", api_key_file=self.key)
        self.stop()
        s.send("echo-credentials")
        self.assertIn("[redacted]", s.wait(5))
        self.assert_private(s.info())

    def test_agy_endpoint_contract(self):
        os.environ["GOOGLE_API_KEY"] = OTHER
        write(
            self.config,
            f"""
[providers.agy.endpoints.gateway]
base_url="{URL}"
api_key_env="MY_KEY"
[providers.agy.endpoints.cloud]
adc=true
quota_project="test-project"
location="eu"
""",
        )
        endpoints = Endpoints()
        api = endpoints.for_session({"provider": "agy", "endpoint": "gateway"})
        self.assertEqual(api.env["GEMINI_API_KEY"], KEY)
        self.assertEqual(api.env["GOOGLE_GEMINI_BASE_URL"], URL)
        self.assertNotIn("GOOGLE_API_KEY", api.env)
        self.assertEqual(api.args[0], "--settings")
        self.assertEqual(json.loads(api.args[1]), {"modelProvider": "gemini"})
        cloud = endpoints.for_session({"provider": "agy", "endpoint": "cloud"})
        self.assertEqual(cloud.env["AGY_ADC_AUTH"], "true")
        self.assertNotIn("GEMINI_API_KEY", cloud.env)
        self.assertEqual(cloud.env["GOOGLE_CLOUD_QUOTA_PROJECT"], "test-project")
        self.assertEqual(cloud.env["GOOGLE_CLOUD_LOCATION"], "eu")
        self.assertEqual(readiness.STATUS_ARGS["agy"], ("login", "--status"))
        self.assertEqual(
            [readiness._authenticated("agy", n, "") for n in (0, 1, 2)], [True, False, None]
        )
