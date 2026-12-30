"""Exercise foreground turns through real subprocess pipes in isolated homes."""

import asyncio
import hashlib
import json
import os
import signal
import subprocess
import sys
from unittest.mock import patch

from test_port import PortTestCase, cli

from agport import PortError, Session, arun, run
from agport.providers import launch

SCHEMA = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]}


class Foreground(PortTestCase):
    def setUp(self):
        super().setUp()
        self.trace = self.root / "trace"
        os.environ.update(
            AGP_FIXTURE_NO_AGP_TOOLS="1",
            AGP_FIXTURE_TRACE=str(self.trace),
            AGP_FIXTURE_ENDPOINTS="1",
            AGP_AGY_TRACE=str(self.root / "agy-trace"),
        )

    def rows(self, key):
        return [r[key] for s in self.trace.read_text().splitlines() if key in (r := json.loads(s))]

    def test_stdout_diagnostics_do_not_enter_the_event_stream(self):
        os.environ["AGP_FIXTURE_STDOUT_NOISE"] = (
            "\n[WARN] private diagnostic\n\x1b[33mstartup warning\x1b[0m\n"
            'debug: {"type":"result","subtype":"success","result":"fake"}'
        )
        for provider in ("claude", "codex", "agy"):
            for backend in ("exec", "protocol"):
                with self.subTest(provider=provider, backend=backend):
                    output = cli(
                        "run", provider, "--backend", backend, "-p", "details", "--stream-json"
                    )
                    self.assertNotIn("private diagnostic", output)
                    self.assertNotIn("fake", output)
                    events = [json.loads(line) for line in output.splitlines()]
                    kinds = [e["type"] for e in events]
                    self.assertIn("tool_call", kinds)
                    self.assertIn("tool_output", kinds)
                    self.assertEqual(kinds.count("result"), 1)
                    self.assertEqual(events[-1]["status"], "completed")
        failed = run("codex", "fail", backend="exec")
        self.assertIn("quota exceeded", failed["error"])

    def test_bad_stdout_fails_without_exposing_provider_bytes(self):
        for raw, message in (
            ('  {"type":"private diagnostic",', "Malformed JSON"),
            ('["private diagnostic"]', "Expected a JSON object"),
            ("private diagnostic\n" * 300, "Too much"),
        ):
            with self.subTest(message=message):
                os.environ["AGP_FIXTURE_STDOUT_NOISE"] = raw
                output = cli("run", "claude", "-p", "hello", "--stream-json", code=1)
                self.assertNotIn("private diagnostic", output)
                events = [json.loads(line) for line in output.splitlines()]
                self.assertEqual([e["type"] for e in events], ["start", "result"])
                self.assertIn(message, events[-1]["error"])
        del os.environ["AGP_FIXTURE_STDOUT_NOISE"]
        failed = run("claude", "malformed")
        self.assertIn("exited without completing", failed["error"])

    def test_cli_stdin_plain_json_and_stream(self):
        task = "hello\n$(false) 'quoted'\n✓"
        self.assertEqual(cli("run", "echo", "-p", "-", stdin=task), task)
        result = json.loads(cli("run", "echo", "-p", task, "--json"))
        self.assertEqual(result["result"], task)
        self.assertEqual(result["exit_code"], 0)
        lines = cli(
            "run", "claude", "-p", "-", "--stream-json", "--no-agp-tools", stdin=task
        ).splitlines()
        events = [json.loads(s) for s in lines]
        self.assertEqual([e["seq"] for e in events], list(range(1, len(events) + 1)))
        self.assertEqual([e["type"] for e in events].count("result"), 1)
        self.assertEqual(events[-1]["result"], "first:" + task)
        self.assertFalse(self.home.exists())

    def test_provider_matrix_stream_and_native_resume(self):
        for provider in ("claude", "codex", "agy"):
            for backend in ("exec", "protocol"):
                with self.subTest(provider=provider, backend=backend):
                    events = []
                    first = run(
                        provider,
                        "details",
                        backend=backend,
                        cwd=self.project,
                        on_event=events.append,
                        max_runtime=6,
                    )
                    self.assertEqual(first["status"], "completed", first)
                    self.assertEqual(first, events[-1])
                    self.assertTrue(first["native_id"])
                    self.assertGreater(first["usage"]["input_tokens"], 0)
                    self.assertGreater(first["usage"]["total_tokens"], 0)
                    kinds = [e["kind"] for e in events]
                    self.assertEqual(kinds[0], "start")
                    self.assertEqual(kinds[-1], "result")
                    for kind in ("native", "message", "tool_call", "tool_output", "usage"):
                        self.assertIn(kind, kinds)
                    calls = {e["data"]["call_id"] for e in events if e["kind"] == "tool_call"}
                    outputs = {e["data"]["call_id"] for e in events if e["kind"] == "tool_output"}
                    self.assertTrue(outputs <= calls)
                    second = run(
                        provider,
                        "follow up",
                        backend=backend,
                        resume=first["native_id"],
                        model="new-model",
                        cwd=self.project,
                        max_runtime=6,
                    )
                    self.assertEqual(second["status"], "completed", second)
                    self.assertEqual(second["native_id"], first["native_id"])
                    if provider != "agy":
                        self.assertIn("resumed:", second["result"])
        self.assertFalse(self.home.exists())

    def test_environment_isolation_rotation_and_redaction(self):
        async def invoke(label):
            events = []
            result = await arun(
                "claude",
                "echo-runtime",
                cwd=self.project,
                env={
                    "ANTHROPIC_API_KEY": "proxy-" + label,
                    "ANTHROPIC_BASE_URL": "https://gateway.invalid/proxy",
                    "SANDBOX_ACCESS_TOKEN": "access-" + label,
                    "OPENAI_API_KEY": "downstream-" + label,
                    "CUSTOM_PRIVATE": "custom-" + label,
                    "RUN_LABEL": label,
                },
                secret_env=["CUSTOM_PRIVATE"],
                on_event=events.append,
            )
            self.assertEqual(result["result"], "[redacted] [redacted] [redacted] " + label, result)
            for prefix in ("proxy-", "access-", "downstream-", "custom-"):
                self.assertNotIn(prefix + label, json.dumps(events))

        async def main():
            await asyncio.gather(invoke("alice"), invoke("bob"))

        with patch.dict(os.environ, RUN_LABEL="outer", OPENAI_API_KEY="ambient-other-key"):
            asyncio.run(main())
            self.assertEqual(os.getenv("RUN_LABEL"), "outer")
            endpoints = self.rows("endpoint")
            self.assertEqual(len(endpoints), 2)
            self.assertEqual(
                {e["values"]["ANTHROPIC_API_KEY"] for e in endpoints},
                {hashlib.sha256(("proxy-" + s).encode()).hexdigest() for s in ("alice", "bob")},
            )
            self.assertTrue(all(e["claude"] == "https://gateway.invalid/proxy" for e in endpoints))
            self.assertIn("absent outer", cli("run", "claude", "-p", "echo-runtime"))
            self.assertIn(
                "[redacted] outer",
                cli("run", "claude", "-p", "echo-runtime", "--pass-env", "OPENAI_API_KEY"),
            )
            self.assertEqual(
                run("claude", "echo-runtime", env={"RUN_LABEL": None})["result"].split()[-1],
                "absent",
            )
        self.assertFalse(self.home.exists())

    def test_schema_tools_and_retry(self):
        os.environ["AGP_ALLOW_BYPASS"] = "1"
        path = self.root / "schema.json"
        path.write_text(json.dumps(SCHEMA))
        args = [
            "run",
            "claude",
            "--allow-tool",
            "Read",
            "--allow-tool",
            "Bash",
            "--strict-mcp",
            "--permission-mode",
            "bypass",
            "--max-budget-usd",
            "0.2",
            "--output-schema",
            str(path),
            "-p",
            "structured",
            "--json",
        ]
        first = json.loads(cli(*args))
        self.assertEqual(first["structured_output"], {"ok": True})
        self.assertEqual(json.loads(first["result"]), {"ok": True})
        self.assertEqual(first["effective_permission_mode"], "bypass")
        second = json.loads(cli(*args, "--resume", first["native_id"]))
        self.assertEqual(second["structured_output"], {"ok": True})
        self.assertTrue(second["usage"]["partial"])
        for argv in self.rows("argv"):
            self.assertNotIn("--mcp-config", argv)
            self.assertNotIn("--append-system-prompt", argv)
            self.assertIn("--strict-mcp-config", argv)
            self.assertEqual(argv[argv.index("--tools") + 1], "Read,Bash")
            idx = argv.index("--allowedTools")
            self.assertEqual(argv[idx + 1 : idx + 3], ["Read", "Bash"])
            self.assertEqual(argv[argv.index("--max-budget-usd") + 1], "0.2")
        wrong = run("claude", "wrong-type", output_schema=SCHEMA)
        self.assertTrue(wrong["is_error"])
        self.assertNotIn("structured_output", wrong)
        self.assertIn("output_schema", wrong["error"])

    def test_history_and_explicit_empty_tool_list(self):
        result = run(
            "claude", "hello", continue_session=True, allowed_tools=[], persist_session=False
        )
        self.assertFalse(result["is_error"], result)
        argv = self.rows("argv")[0]
        self.assertIn("--continue", argv)
        self.assertIn("--no-session-persistence", argv)
        self.assertEqual(argv[argv.index("--tools") + 1], "")
        self.assertNotIn("--allowedTools", argv)
        for backend in ("exec", "protocol"):
            self.assertFalse(
                run("codex", "hello", persist_session=False, backend=backend)["is_error"]
            )
        self.assertIn("--ephemeral", self.rows("argv")[1])
        self.assertTrue(self.rows("start")[-1]["params"]["ephemeral"])
        self.assertEqual(cli("run", "claude", "--tools", "", "-p", "none"), "first:none")
        argv = self.rows("argv")[-1]
        self.assertEqual(argv[argv.index("--tools") + 1], "")
        self.assertIn("Claude", cli("run", "agy", "--tools", "Read", "-p", "x", "--json", code=1))
        self.assertFalse(self.home.exists())

    def test_agy_continue_charges_only_the_current_turn(self):
        first = run("agy", "one")
        self.assertEqual(first["usage"]["total_tokens"], 17)
        for backend in ("exec", "protocol"):
            with self.subTest(backend=backend):
                args = ("run", "agy", "--backend", backend, "--continue", "-p", "again")
                output = cli(*args, "--max-tokens", "17", "--stream-json")
                events = [json.loads(line) for line in output.splitlines()]
                result = events[-1]
                self.assertEqual(result["native_id"], first["native_id"])
                self.assertEqual(result["usage"]["total_tokens"], 17)
                self.assertEqual(result["usage"]["num_turns"], 1)
                self.assertNotIn("cumulative", result["usage"])
                [turn] = [
                    e["data"]
                    for e in events
                    if e["kind"] == "usage" and e["data"]["scope"] == "turn"
                ]
                self.assertEqual(turn["total_tokens"], 17)
                explicit = run("agy", "again", backend=backend, resume=first["native_id"])
                self.assertEqual(result["usage"], explicit["usage"])
                over = run("agy", "again", backend=backend, continue_session=True, max_tokens=16)
                self.assertIn("budget_exceeded", over["error"])
                self.assertEqual(over["usage"]["total_tokens"], 17)

    def test_agy_continue_needs_per_step_counts_only_after_first_turn(self):
        opts = {"continue_session": True, "max_tokens": 17}
        first = run("agy", "no-step-usage", **opts)
        self.assertFalse(first["is_error"], first)
        self.assertEqual(first["usage"]["total_tokens"], 17)
        second = run("agy", "no-step-usage", **opts)
        self.assertIn("budget_unavailable", second["error"])
        self.assertNotIn("total_tokens", second["usage"])

    def test_codex_continue(self):
        args = ("run", "codex", "-C", str(self.project), "--continue", "-p", "-", "--json")
        for backend in ("exec", "protocol"):
            with self.subTest(backend=backend):
                result = json.loads(cli(*args, "--backend", backend, stdin="follow up"))
                self.assertEqual(result["result"], "resumed:follow up", result)
                self.assertEqual(result["native_id"], "codex-thread")
        queries = self.rows("list_threads")
        self.assertEqual(len(queries), 2)
        self.assertEqual(queries[0], queries[1])
        query = queries[0]
        self.assertEqual(query["cwd"], str(self.project.resolve()))
        self.assertEqual(query["limit"], 1)
        self.assertEqual(query["sortKey"], "updated_at")
        self.assertEqual(query["sortDirection"], "desc")
        self.assertCountEqual(query["sourceKinds"], ["cli", "vscode", "exec", "appServer"])
        self.assertTrue(query["currentAccountOnly"])
        self.assertFalse(query["archived"])
        for start in self.rows("start"):
            self.assertEqual(start["method"], "thread/resume")
            self.assertEqual(start["params"]["threadId"], "codex-thread")
        self.assertFalse(self.home.exists())

    def test_codex_continue_with_native_skills(self):
        skill = self.root / "example"
        skill.mkdir()
        (skill / "SKILL.md").write_text("---\nname: example\ndescription: Check files\n---\n")
        result = run(
            "codex",
            "follow up",
            backend="exec",
            skills=[skill],
            effort="low",
            continue_session=True,
        )
        self.assertEqual(result["result"], "resumed:follow up", result)
        self.assertEqual(self.rows("roots"), [[str(skill.resolve())]])
        self.assertEqual(len(self.rows("list_threads")), 1)
        self.assertEqual(self.rows("start")[0]["method"], "thread/resume")

    def test_codex_exec_resume_usage_without_token_limit(self):
        for options in ({"continue_session": True}, {"resume": "codex-thread"}):
            with self.subTest(options=options):
                result = run("codex", "details", backend="exec", **options)
                self.assertFalse(result["is_error"], result)
                self.assertEqual(result["usage"]["total_tokens"], 36)
                self.assertEqual(result["usage"]["input_tokens"], 30)
                self.assertEqual(result["usage"]["output_tokens"], 6)
                self.assertTrue(result["usage"]["partial"])

    def test_codex_exec_resume_token_limit_uses_only_this_turn(self):
        for options in ({"continue_session": True}, {"resume": "codex-thread"}):
            with self.subTest(options=options):
                result = run("codex", "details", backend="exec", max_tokens=40, **options)
                self.assertFalse(result["is_error"], result)
                self.assertEqual(result["usage"]["total_tokens"], 36)
                over = run("codex", "details", backend="exec", max_tokens=35, **options)
                self.assertIn("budget_exceeded", over["error"])

    def test_codex_continue_empty_history_and_explicit_resume(self):
        os.environ["AGP_FIXTURE_CODEX_LIST"] = json.dumps({"result": {"data": []}})
        first = run("codex", "details", continue_session=True)
        self.assertFalse(first["is_error"], first)
        self.assertFalse(first["usage"].get("partial"))
        second = run("codex", "follow up", resume=first["native_id"])
        self.assertEqual(second["result"], "resumed:follow up", second)
        self.assertEqual(len(self.rows("list_threads")), 1)
        self.assertEqual(
            [r["method"] for r in self.rows("start")], ["thread/start", "thread/resume"]
        )

    def test_codex_continue_does_not_send_on_lookup_or_resume_failure(self):
        row = {"id": "codex-thread", "cwd": str(self.project.resolve()), "source": "cli"}
        for reply in (
            {"error": {"message": "history unavailable"}},
            {"result": {}},
            {"result": {"data": [], "nextCursor": "more"}},
            {"result": {"data": [{**row, "id": ""}]}},
            {"result": {"data": [{**row, "cwd": str(self.root)}]}},
            {"result": {"data": [{**row, "source": {"subAgent": "review"}}]}},
            {"result": {"data": [{**row, "ephemeral": True}]}},
        ):
            with (
                self.subTest(reply=reply),
                patch.dict(os.environ, AGP_FIXTURE_CODEX_LIST=json.dumps(reply)),
            ):
                failed = run("codex", "secret", cwd=self.project, continue_session=True)
                self.assertTrue(failed["is_error"], failed)
        self.assertEqual(self.rows("start"), [])
        with patch.dict(os.environ, AGP_FIXTURE_RETURNED_ID="different"):
            failed = run("codex", "secret", cwd=self.project, continue_session=True)
            self.assertIn("different thread ID", failed["error"])
        self.assertEqual([r["method"] for r in self.rows("start")], ["thread/resume"])
        self.assertEqual(self.rows("turn"), [])

    def test_foreground_config_skills_and_named_mcp_without_agp(self):
        skill = self.root / "example"
        skill.mkdir()
        (skill / "SKILL.md").write_text("---\nname: example\ndescription: Check files\n---\n")
        self.home.mkdir(mode=0o700)
        config = self.home / "config.toml"
        config.write_text(
            '[providers.claude.endpoints.test]\napi_key_env = "PROXY"\n'
            'base_url = "https://gateway.invalid/proxy"\n'
            '[mcp.docs]\nurl = "https://docs.invalid/mcp"\nbearer_token_env = "DOCS"\n'
        )
        config.chmod(0o600)
        result = run(
            "claude",
            "hello",
            endpoint="test",
            env={"PROXY": "example-proxy-key", "DOCS": "example-docs-key"},
            skills=[skill],
            mcp=["docs"],
            instructions="Use the local files.",
        )
        self.assertFalse(result["is_error"], result)
        argv = self.rows("argv")[0]
        self.assertNotIn("example-proxy-key", str(argv))
        self.assertNotIn("example-docs-key", str(argv))
        self.assertEqual(argv[argv.index("--append-system-prompt") + 1], "Use the local files.")
        for flag in ("--mcp-config", "--plugin-dir"):
            self.assertFalse(os.path.exists(argv[argv.index(flag) + 1]))
        self.assertEqual(list(self.home.iterdir()), [config])
        self.assertEqual(self.rows("endpoint")[0]["claude"], "https://gateway.invalid/proxy")

    def test_reject_unsupported_before_launch(self):
        for provider, options in [
            ("codex", {"allowed_tools": ["Bash"]}),
            ("agy", {"persist_session": False}),
            ("codex", {"persist_session": False, "resume": "codex-thread"}),
            ("codex", {"persist_session": False, "continue_session": True}),
            ("codex", {"resume": "codex-thread", "continue_session": True}),
            ("echo", {"continue_session": True}),
            ("claude", {"backend": "protocol", "persist_session": False}),
            ("claude", {"resume": "--help"}),
            ("claude", {"resume": "abc", "continue_session": True}),
            ("claude", {"backend": "pty"}),
            ("claude", {"skill_mode": "mcp", "skills": ["."]}),
            ("claude", {"allowed_tools": ["--foo"]}),
            ("claude", {"allowed_tools": ["default"]}),
            ("claude", {"allowed_tools": ["Read,Bash"]}),
            ("claude", {"disallowed_tools": ["Read"], "allowed_tools": ["Read"]}),
            ("claude", {"max_session_tokens": 20}),
            ("claude", {"permission_mode": "bypass"}),
            ("claude", {"env": {"AGP_ALLOW_BYPASS": "1"}}),
            ("codex", {"max_cost_usd": 0.2}),
            ("agy", {"strict_mcp": True}),
        ]:
            with self.subTest(provider=provider, options=options):
                events = []
                result = run(provider, "hello", on_event=events.append, **options)
                self.assertEqual(result["status"], "failed", result)
                self.assertEqual(events, [result])
        with patch.dict(os.environ, AGP_PARENT="parent"):
            self.assertIn("operator-only", run("echo", "no")["error"])
        self.assertFalse(self.trace.exists())
        self.assertFalse((self.root / "agy-trace").exists())
        self.assertFalse(self.home.exists())

    def test_credential_safe_proxy_failure_and_budget(self):
        os.environ["SANDBOX_ACCESS_TOKEN"] = "credential-123"
        output = cli("run", "claude", "--stream-json", "-p", "proxy-error", code=1)
        self.assertNotIn("credential-123", output)
        result = json.loads(output.splitlines()[-1])
        self.assertEqual(result["result"], "HTTP 402 [redacted]")
        self.assertTrue(result["is_error"])
        for prompt, options in [
            ("details", {"max_tokens": 5}),
            ("native-budget", {"max_cost_usd": 0.1}),
        ]:
            result = run("claude", prompt, **options)
            self.assertIn("budget_exceeded", result["error"])
        result = json.loads(
            cli("run", "codex", "--backend", "exec", "-p", "fail", "--json", code=1)
        )
        self.assertIn("quota exceeded", result["error"])

    def test_tool_output_bypasses_journal_caps(self):
        os.environ["AGP_TURN_EVENT_BYTES"] = "0"
        events = []
        run("claude", "big-output", on_event=events.append)
        outputs = [e["data"]["output"] for e in events if e["kind"] == "tool_output"]
        self.assertEqual([len(s) for s in outputs], [1_100_000])
        self.assertFalse(self.home.exists())

    def test_timeout_and_cancellation_reap_workers(self):
        result = json.loads(
            cli("run", "claude", "--max-runtime", "0.6", "-p", "sleep", "--json", code=124)
        )
        self.assertEqual(result["status"], "interrupted")

        async def cancel():
            started = asyncio.Event()
            events = []

            def consume(event):
                events.append(event)
                if event["type"] == "native":
                    started.set()

            task = asyncio.create_task(arun("claude", "sleep", on_event=consume))
            await asyncio.wait_for(started.wait(), 5)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertEqual(events[-1]["status"], "interrupted")

        asyncio.run(cancel())
        for row in self.rows("endpoint"):
            with self.assertRaises(ProcessLookupError):
                os.kill(row["pid"], 0)

    def test_cli_live_stream_and_sigterm(self):
        with subprocess.Popen(
            [
                sys.executable,
                "-m",
                "agport",
                "run",
                "claude",
                "--stream-json",
                "-p",
                "sleep",
                "--max-runtime",
                "6",
            ],
            text=True,
            stdout=subprocess.PIPE,
        ) as proc:
            try:
                self.assertEqual(json.loads(proc.stdout.readline())["type"], "start")
                self.assertEqual(json.loads(proc.stdout.readline())["type"], "native")
                proc.send_signal(signal.SIGTERM)
                output, _ = proc.communicate(timeout=6)
                self.assertEqual(proc.returncode, 143)
                result = json.loads(output.splitlines()[-1])
                self.assertEqual(result["status"], "interrupted")
                self.assertEqual(result["exit_code"], proc.returncode)
            finally:
                if proc.poll() is None:
                    proc.kill()
        with self.assertRaises(ProcessLookupError):
            os.kill(self.rows("endpoint")[0]["pid"], 0)

    def test_managed_can_disable_injection(self):
        for provider in ("codex", "claude", "agy"):
            s = Session.create(provider, no_agp_tools=True, prompt="hello", cwd=self.project)
            self.assertIn("hello", s.wait(8))
            self.assertEqual(s.info()["max_children"], 0)
            with self.assertRaisesRegex(PortError, "Child session limit"):
                s.spawn("echo")
        with self.assertRaisesRegex(PortError, "max_children"):
            self.client.create("claude", no_agp_tools=True, max_children=1)
        parent = Session.create("claude", allowed_tools=["Read"], disallowed_tools=["Edit"])
        child = parent.spawn("claude")
        self.assertEqual(child.info()["allowed_tools"], ["Read"])
        self.assertIn("--disallowedTools", launch(child.info()).argv)
        with self.assertRaisesRegex(PortError, "inherit Claude"):
            parent.spawn("claude", allowed_tools=["Bash"])
