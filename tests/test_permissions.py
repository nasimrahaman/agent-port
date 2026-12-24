"""Provider permission policies, per-turn evidence and delegation boundaries."""

import json
import os
import subprocess
import sys
import time

from test_native import CLAUDE, CODEX, NativeCase, append, event
from test_port import PortTestCase, cli

from agport import Client, PortError, Session, context
from agport.mcp import invoke


class PermissionModes(PortTestCase):
    def setUp(self):
        super().setUp()
        self.trace = self.root / "trace"
        os.environ["AGP_FIXTURE_TRACE"] = os.environ["AGP_AGY_TRACE"] = str(self.trace)

    def recorded(self, key):
        return [
            row[key]
            for line in self.trace.read_text().splitlines()
            if key in (row := json.loads(line))
        ]

    def test_auto_is_default_on_every_coding_backend(self):
        matrix = self.client.providers()
        self.assertIsNone(matrix["echo"]["backends"]["exec"]["default_permission_mode"])
        self.assertNotIn("permission_mode", self.client.create("echo"))
        for provider in ("codex", "claude", "agy"):
            for backend in ("protocol", "exec", "pty"):
                with self.subTest(provider=provider, backend=backend):
                    self.trace.write_text("")
                    caps = matrix[provider]["backends"][backend]
                    self.assertIn("permission_mode", caps["session_options"])
                    self.assertIn("auto", caps["permission_modes"])
                    self.assertEqual(caps["default_permission_mode"], "auto")
                    s = Session.create(
                        provider,
                        backend=backend,
                        cwd=self.project,
                        prompt="hello",
                    )
                    s.wait(timeout=8)
                    args = self.recorded("argv")[-1]
                    self.assertNotIn("--dangerously-skip-permissions", args)
                    self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", args)
                    if provider == "codex" and backend == "protocol":
                        params = self.recorded("start")[0]["params"]
                        self.assertEqual(params["approvalPolicy"], "on-request")
                        self.assertEqual(params["approvalsReviewer"], "auto_review")
                        self.assertEqual(params["sandbox"], "workspace-write")
                        self.assertIn("denied", [e["kind"] for e in s.events()])
                    elif provider == "codex" and backend == "pty":
                        self.assertIn("--remote", args)
                        server = next(a for a in self.recorded("argv") if "--listen" in a)
                        self.assertIn('approvals_reviewer="auto_review"', server)
                        self.assertIn('sandbox_mode="workspace-write"', server)
                    elif provider == "codex":
                        self.assertIn("--approve-for-me", args)
                        self.assertNotIn("never", args)
                    else:
                        flag = "--permission-mode" if provider == "claude" else "--mode"
                        self.assertEqual(args[args.index(flag) + 1], "auto")
                    # The doubles have no Codex rollout or agy execution-mode confirmation.
                    confirmed = provider == "claude" or (
                        provider == "codex" and backend == "protocol"
                    )
                    expected = "auto" if confirmed else "unknown"
                    for row in (s.info(), self.client.wait(s.id), self.client.list()[-1]):
                        self.assertEqual(row["permission_mode"], "auto")
                        self.assertEqual(row["effective_permission_mode"], expected)
                        self.assertNotIn("permission_fallback", row)
                    s.close()

    def test_explicit_modes_across_backends(self):
        os.environ["AGP_ALLOW_BYPASS"] = "1"
        matrix = json.loads(cli("providers", "--json"))
        for provider in ("codex", "claude", "agy"):
            for backend in ("protocol", "exec", "pty"):
                caps = matrix[provider]["backends"][backend]
                self.assertIn("permission_mode", caps["session_options"])
                self.assertTrue(
                    {"auto", "default", "workspace", "bypass"} <= set(caps["permission_modes"])
                )
                for mode in ("workspace", "bypass"):
                    with self.subTest(provider=provider, backend=backend, mode=mode):
                        self.trace.write_text("")
                        s = Session.create(
                            provider,
                            backend=backend,
                            permission_mode=mode,
                            cwd=self.project,
                            prompt="hello",
                        )
                        s.wait(timeout=8)
                        args = self.recorded("argv")[-1]
                        self.assertNotIn("denied", [e["kind"] for e in s.events()])
                        if provider == "codex":
                            self.assert_codex_mode(args, backend, mode)
                        elif mode == "bypass":
                            self.assertIn("--dangerously-skip-permissions", args)
                            self.assertTrue({"--permission-mode", "--mode"}.isdisjoint(args))
                        else:
                            flag, value = (
                                ("--permission-mode", "acceptEdits")
                                if provider == "claude"
                                else ("--mode", "accept-edits")
                            )
                            self.assertEqual(args[args.index(flag) + 1], value)
                            self.assertNotIn("--dangerously-skip-permissions", args)
                        confirmed = provider == "claude" or (
                            provider == "codex" and backend == "protocol"
                        )
                        for row in (
                            s.info(),
                            self.client.wait(s.id),
                            self.client.overview(managed=True)["sessions"][0],
                        ):
                            self.assertEqual(row["permission_mode"], mode)
                            self.assertEqual(
                                row["effective_permission_mode"], mode if confirmed else "unknown"
                            )
                            self.assertNotIn("permission_fallback", row)
                        s.close()

    def assert_codex_mode(self, args, backend, mode):
        sandbox = "danger-full-access" if mode == "bypass" else "workspace-write"
        self.assertNotIn("--approve-for-me", args)
        if backend == "protocol":
            params = self.recorded("start")[0]["params"]
            self.assertEqual(
                params, {"cwd": str(self.project), "approvalPolicy": "never", "sandbox": sandbox}
            )
        elif backend == "pty":
            self.assertIn("--remote", args)
            server = next(a for a in self.recorded("argv") if "--listen" in a)
            self.assertIn('approval_policy="never"', server)
            self.assertIn(f'sandbox_mode="{sandbox}"', server)
            self.assertNotIn('approvals_reviewer="auto_review"', server)
        elif mode == "bypass":
            self.assertEqual(
                args[-4:], ["--dangerously-bypass-approvals-and-sandbox", "exec", "--json", "-"]
            )
        else:
            self.assertEqual(
                args[-7:],
                [
                    "-c",
                    'approval_policy="never"',
                    "--sandbox",
                    "workspace-write",
                    "exec",
                    "--json",
                    "-",
                ],
            )

    def test_bypass_must_be_granted_by_running_daemon(self):
        self.client.call("status")
        # A client cannot grant itself access by changing its environment.
        os.environ["AGP_ALLOW_BYPASS"] = "1"
        for provider in ("claude", "codex", "agy"):
            for backend in ("protocol", "exec", "pty"):
                with self.assertRaisesRegex(PortError, "AGP_ALLOW_BYPASS=1"):
                    self.client.create(
                        provider,
                        backend=backend,
                        permission_mode="bypass",
                        worktree=True,
                        prompt="hello",
                    )
        self.assertFalse(self.trace.exists())
        self.assertFalse((self.home / "worktrees").exists())
        self.assertEqual(self.client.list(), [])

    def test_bypass_revocation_blocks_saved_sessions_before_dispatch(self):
        os.environ["AGP_ALLOW_BYPASS"] = "1"
        row = json.loads(cli("new", "codex", "--permission-mode", "bypass", "-p", "one", "--json"))
        s = Session(row["id"])
        s.wait(timeout=6)
        self.assertEqual(
            json.loads(cli("show", s.id, "--json"))["effective_permission_mode"], "bypass"
        )
        self.stop()
        os.environ["AGP_ALLOW_BYPASS"] = "true"
        self.trace.write_text("")
        with self.assertRaisesRegex(PortError, "AGP_ALLOW_BYPASS=1"):
            s.send("two")
        with self.assertRaisesRegex(PortError, "AGP_ALLOW_BYPASS=1"):
            s.compact()
        with self.assertRaisesRegex(PortError, "AGP_ALLOW_BYPASS=1"):
            s.spawn("codex")
        self.assertEqual(s.info()["turn"], 1)
        self.assertEqual(self.recorded("argv"), [])
        self.stop()
        os.environ["AGP_ALLOW_BYPASS"] = "1"
        s.compact()
        s.wait(timeout=6)
        start = self.recorded("start")[0]
        self.assertEqual(start["method"], "thread/resume")
        self.assertEqual(start["params"]["approvalPolicy"], "never")
        self.assertEqual(start["params"]["sandbox"], "danger-full-access")
        self.assertEqual(self.client.wait(s.id, 2)["effective_permission_mode"], "bypass")

    def test_children_cannot_elevate_even_with_daemon_opt_in(self):
        os.environ["AGP_ALLOW_BYPASS"] = "1"
        for provider in ("codex", "claude", "agy"):
            other = "claude" if provider == "codex" else "codex"
            for mode in ("default", "auto", "workspace", "bypass"):
                row = invoke(self.client, "new", {"provider": provider, "permission_mode": mode})
                root = Session(row["id"])
                self.assertEqual(root.spawn(provider).info()["permission_mode"], mode)
                self.assertEqual(root.spawn(other).info()["permission_mode"], "auto")
                if mode != "bypass":
                    with self.assertRaisesRegex(PortError, "cannot change"):
                        root.spawn(provider, permission_mode="bypass")
                with self.assertRaisesRegex(PortError, "cannot change"):
                    root.spawn(other, permission_mode="bypass")
                with self.assertRaisesRegex(PortError, "Invalid argument"):
                    invoke(
                        Client(parent=root.id),
                        "new",
                        {"provider": provider, "permission_mode": "bypass"},
                    )

    def test_codex_must_confirm_policy_before_protocol_dispatch(self):
        os.environ["AGP_ALLOW_BYPASS"] = "1"
        os.environ["AGP_FIXTURE_SANDBOX"] = "readOnly"
        for mode in ("workspace", "bypass"):
            s = Session.create("codex", permission_mode=mode, prompt="hello")
            turn = self.client.wait(s.id, timeout=6)
            self.assertEqual(turn["status"], "failed")
            self.assertIn("No prompt sent", turn["error"])
            self.assertEqual(turn["effective_permission_mode"], "read-only")
            self.assertIn(mode, turn["permission_fallback"])
        self.assertEqual(self.recorded("turn"), [])

    def test_codex_sandbox_failures_are_distinct_from_ordinary_denials(self):
        for backend in ("exec", "protocol"):
            s = Session.create("codex", backend=backend, permission_mode="workspace")
            for prompt in (
                "ordinary-failure",
                "help\nerror running landlock: Sandbox(LandlockRestrict)",
            ):
                s.send(prompt)
                self.assertIn(prompt, s.wait(timeout=6))
            for prompt in (
                ["sandbox-failure", "sandbox-startup"] if backend == "exec" else ["sandbox-failure"]
            ):
                turn = self.client.send(s.id, prompt, wait=True, timeout=6)
                self.assertEqual(turn["status"], "failed")
                self.assertIn("Codex sandbox could not start", turn["error"])
                self.assertNotIn("private-detail", str(list(s.events())))

    def test_codex_worker_reuse_compaction_and_restart(self):
        row = invoke(self.client, "new", {"provider": "codex", "prompt": "one"})
        self.assertEqual(row["permission_mode"], "auto")
        s = Session(row["id"])
        s.wait(timeout=6)
        s.send("two")
        s.wait(timeout=6)
        s.compact()
        s.wait(timeout=6)
        self.assertEqual(len(self.recorded("start")), 1)
        self.stop()
        os.environ["AGP_FIXTURE_REVIEWER"] = "user"
        s.send("three")
        s.wait(timeout=6)
        params = self.recorded("start")[-1]
        self.assertEqual(params["method"], "thread/resume")
        self.assertEqual(params["params"]["approvalsReviewer"], "auto_review")
        self.assertEqual(s.info()["effective_permission_mode"], "on-request")
        self.assertIn("permission_fallback", s.info())
        for number in range(1, 4):
            turn = self.client.wait(s.id, number)
            self.assertEqual(turn["effective_permission_mode"], "auto")
            self.assertNotIn("permission_fallback", turn)

    def test_claude_fallback_is_visible_and_resets_on_restart(self):
        os.environ["AGP_FIXTURE_CLAUDE_MODE"] = "default"
        row = json.loads(cli("new", "claude", "-p", "one", "--json"))
        self.assertEqual(row["permission_mode"], "auto")
        sid = row["id"]
        result = self.client.wait(sid, timeout=6)
        shown = json.loads(cli("show", sid, "--json"))
        page = self.client.overview(managed=True, attention=True)
        self.assertEqual(page["sessions"][0]["attention"], "permission_fallback")
        for entry in (result, shown, page["sessions"][0]):
            self.assertEqual(entry["permission_mode"], "auto")
            self.assertEqual(entry["effective_permission_mode"], "default")
            self.assertIn("Claude", entry["permission_fallback"])
        p = subprocess.run(
            [sys.executable, "-m", "agport", "wait", sid],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(p.stdout.strip(), "first:one")
        self.assertIn("default", p.stderr)
        self.stop()
        os.environ["AGP_FIXTURE_CLAUDE_MODE"] = "untrusted-value"
        result = self.client.send(sid, "again", wait=True, timeout=6)
        self.assertEqual(result["effective_permission_mode"], "unknown")
        self.assertNotIn("permission_fallback", Session(sid).info())
        self.assertNotIn("untrusted-value", cli("logs", sid, "--json"))
        self.assertEqual(self.client.wait(sid, 1)["effective_permission_mode"], "default")

    def test_antigravity_fallback_survives_stderr_truncation_and_worker_reuse(self):
        os.environ["AGP_FIXTURE_AGY_FALLBACK"] = "1"
        for backend in ("protocol", "exec"):
            s = Session.create("agy", backend=backend, permission_mode="auto", prompt="hello")
            s.wait(timeout=6)
            s.send("again")
            s.wait(timeout=6)
            for n in (1, 2):
                turn = self.client.wait(s.id, n)
                self.assertEqual(turn["effective_permission_mode"], "default")
                self.assertIn("AppArmor", turn["permission_fallback"])
            records = [e for e in s.events() if e["kind"] == "permission"]
            self.assertEqual([e["turn"] for e in records], [1, 2])
            self.assertNotIn("private-diagnostic", str(list(s.events())))
            s.close()

    def test_mode_validation_and_child_scope(self):
        for provider, mode in (
            ("echo", "auto"),
            ("claude", "invalid"),
            ("codex", "plan"),
            ("codex", True),
        ):
            with self.assertRaisesRegex(PortError, "permission_mode"):
                self.client.create(provider, permission_mode=mode, worktree=True)
        self.assertEqual(self.client.list(), [])
        self.assertFalse((self.home / "worktrees").exists())
        for provider in ("codex", "agy", "claude"):
            root = Session.create(provider, permission_mode="auto")
            self.assertEqual(root.spawn(provider).info()["permission_mode"], "auto")
            other = "claude" if provider == "agy" else "agy"
            self.assertEqual(root.spawn(other).info()["permission_mode"], "auto")
            with self.assertRaises(PortError):
                root.spawn(other, permission_mode="auto")
            with self.assertRaises(PortError):
                root.spawn(provider, permission_mode="default")
            with self.assertRaisesRegex(PortError, "Invalid argument"):
                invoke(
                    Client(parent=root.id), "new", {"provider": provider, "permission_mode": "auto"}
                )
        parent = Session.create("codex", permission_mode="default")
        self.assertEqual(parent.spawn("codex").info()["permission_mode"], "default")
        with self.assertRaises(PortError):
            parent.spawn("codex", permission_mode="auto")

    def test_explicit_default_leaves_provider_settings_alone(self):
        for provider in ("codex", "claude", "agy"):
            for backend in ("protocol", "exec", "pty"):
                with self.subTest(provider=provider, backend=backend):
                    self.trace.write_text("")
                    s = Session.create(
                        provider,
                        backend=backend,
                        permission_mode="default",
                        cwd=self.project,
                        prompt="hi",
                    )
                    s.wait(timeout=8)
                    for row in (s.info(), self.client.wait(s.id), self.client.list()[0]):
                        self.assertEqual(row["permission_mode"], "default")
                        self.assertNotIn("effective_permission_mode", row)
                        self.assertNotIn("permission_fallback", row)
                    args = self.recorded("argv")[-1]
                    self.assertTrue(
                        {
                            "--permission-mode",
                            "--mode",
                            "--approve-for-me",
                            "-a",
                            "--sandbox",
                            "--dangerously-skip-permissions",
                        }.isdisjoint(args)
                    )
                    if provider == "agy":
                        self.assertNotIn("agentMode", self.recorded("settings")[-1])
                    if provider == "codex" and backend == "protocol":
                        params = self.recorded("start")[0]["params"]
                        self.assertTrue(
                            {"approvalPolicy", "approvalsReviewer", "sandbox"}.isdisjoint(params)
                        )
                    s.close()

    def test_opt_out_survives_restart_and_compaction(self):
        row = json.loads(cli("new", "codex", "--permission-mode", "default", "--json"))
        s = Session(row["id"])
        self.assertEqual(self.client.list()[0]["permission_mode"], "default")
        s.send("one")
        s.wait(timeout=6)
        self.stop()
        s.compact()
        s.wait(timeout=6)
        self.assertEqual(s.info()["permission_mode"], "default")
        starts = self.recorded("start")
        self.assertEqual([start["method"] for start in starts], ["thread/start", "thread/resume"])
        for start in starts:
            self.assertTrue(
                {"approvalPolicy", "approvalsReviewer", "sandbox"}.isdisjoint(start["params"])
            )


class AdoptPermissions(NativeCase):
    def test_workspace_adoption(self):
        row = invoke(
            self.client,
            "adopt",
            {"session": "codex:" + CODEX, "permission_mode": "workspace"},
            native=True,
        )
        turn = self.client.send(row["id"], "hello", wait=True, timeout=6)
        self.assertEqual(turn["status"], "completed")
        self.assertEqual(turn["effective_permission_mode"], "workspace")
        turn = self.client.send(row["id"], "masked-denial", wait=True, timeout=6)
        self.assertEqual(turn["status"], "failed")
        self.assertIn("Codex sandbox could not start", turn["error"])
        self.assertEqual(turn["effective_permission_mode"], "workspace")

    def test_codex_never_requires_sandbox_evidence(self):
        payload = {"approval_policy": "never"}
        row = {"type": "turn_context", "timestamp": "2021-01-01T00:00:00Z", "payload": payload}
        append(self.rollout, row)

        def mode(requested):
            return context.turn_metadata("codex", CODEX, 0, requested=requested).permission

        self.assertIsNone(mode("bypass"))
        for expected, sandbox in (
            ("workspace", "workspace-write"),
            ("bypass", "danger-full-access"),
        ):
            payload["sandbox_policy"] = {"type": sandbox}
            append(self.rollout, row)
            self.assertEqual(
                mode(expected), {"permission_mode": expected, "effective_permission_mode": expected}
            )
            other = "workspace" if expected == "bypass" else "bypass"
            self.assertIn("permission_fallback", mode(other))
            self.assertEqual(mode(other)["effective_permission_mode"], expected)

    def test_sandbox_diagnostic_requires_matching_current_shell_call(self):
        def response(kind, **fields):
            return {
                "type": "response_item",
                "timestamp": "2021-01-01T00:00:00Z",
                "payload": {"type": kind, "call_id": "test", **fields},
            }

        output = "Process exited with code 1\nOutput:\nbwrap: loopback: Failed RTM_NEWADDR: Operation not permitted\n"
        result = response("function_call_output", output=output)
        call = response("function_call", name="exec_command")
        append(
            self.rollout,
            response("function_call", name="another_tool"),
            result,
            call,
            response("function_call_output", output=output.replace("code 1", "code 0")),
        )
        self.assertIsNone(context.turn_metadata("codex", CODEX, 0).sandbox_error)
        policy = {
            "type": "turn_context",
            "timestamp": "2021-01-01T00:00:00Z",
            "payload": {"approval_policy": "never", "sandbox_policy": {"type": "workspace-write"}},
        }
        append(self.rollout, policy, call, result)
        self.assertIsNone(context.turn_metadata("codex", CODEX, time.time()).sandbox_error)
        self.assertIsNone(
            context.turn_metadata("codex", CODEX, 0, requested="bypass").sandbox_error
        )
        context.lookup("codex", CODEX)
        metadata = context.turn_metadata("codex", CODEX, 0, requested="workspace")
        self.assertIn("Codex sandbox could not start", metadata.sandbox_error)
        self.assertEqual(metadata.permission["effective_permission_mode"], "workspace")

    def test_adopt_mode_and_existing_owner(self):
        ref = "claude:" + CLAUDE
        row = json.loads(cli("adopt", ref, "--json"))
        self.assertEqual(row["permission_mode"], "auto")
        s = Session.adopt(ref, permission_mode="auto")
        self.assertEqual(row["id"], s.id)
        s.send("hello")
        s.wait(timeout=6)
        self.assertEqual(s.info()["effective_permission_mode"], "auto")
        with self.assertRaisesRegex(PortError, "different permission_mode"):
            self.client.adopt(ref, permission_mode="default")
        with self.assertRaises(PortError):
            self.client.adopt("codex:" + CODEX, permission_mode="bypass")
        row = invoke(
            self.client,
            "adopt",
            {"session": "codex:" + CODEX, "permission_mode": "default"},
            native=True,
        )
        self.assertEqual(row["permission_mode"], "default")
        self.assertEqual(self.client.adopt("codex:" + CODEX)["permission_mode"], "default")

    def test_codex_rollout_cannot_confirm_using_an_older_turn(self):
        row = {
            "type": "turn_context",
            "timestamp": "2020-01-01T00:00:00Z",
            "payload": {"approval_policy": "on-request", "approvals_reviewer": "auto_review"},
        }
        append(self.rollout, row)
        self.assertIsNone(context.turn_metadata("codex", CODEX, time.time()).permission)
        report = context.turn_metadata("codex", CODEX, 0).permission
        self.assertEqual(report["effective_permission_mode"], "auto")
        append(self.rollout, {**event("task_started"), "timestamp": "2021-01-01T00:00:00Z"})
        self.assertIsNone(context.turn_metadata("codex", CODEX, 0).permission)
        append(self.rollout, {**row, "timestamp": "malformed"})
        self.assertIsNone(context.turn_metadata("codex", CODEX, 0).permission)
