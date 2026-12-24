"""Provider-native auto review, per-turn evidence and delegation boundaries."""

import json
import os
import subprocess
import sys
import time

from test_native import CLAUDE, CODEX, NativeCase, append, event
from test_port import PortTestCase, cli

from agport import Client, PortError, Session, context
from agport.mcp import invoke


class AutoMode(PortTestCase):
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

    def test_auto_on_every_backend(self):
        matrix = self.client.providers()
        for provider in ("codex", "claude", "agy"):
            for backend in ("protocol", "exec", "pty"):
                with self.subTest(provider=provider, backend=backend):
                    self.trace.write_text("")
                    caps = matrix[provider]["backends"][backend]
                    self.assertIn("permission_mode", caps["session_options"])
                    self.assertIn("auto", caps["permission_modes"])
                    s = Session.create(
                        provider,
                        backend=backend,
                        permission_mode="auto",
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
                    for row in (s.info(), self.client.wait(s.id), self.client.list()[0]):
                        self.assertEqual(row["permission_mode"], "auto")
                        self.assertEqual(row["effective_permission_mode"], expected)
                        self.assertNotIn("permission_fallback", row)
                    s.close()

    def test_codex_worker_reuse_compaction_and_restart(self):
        row = invoke(
            self.client, "new", {"provider": "codex", "prompt": "one", "permission_mode": "auto"}
        )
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
        row = json.loads(cli("new", "claude", "--permission-mode", "auto", "-p", "one", "--json"))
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
            ("claude", "bypass"),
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
            self.assertNotIn("permission_mode", root.spawn(other).info())
            with self.assertRaises(PortError):
                root.spawn(other, permission_mode="auto")
            with self.assertRaises(PortError):
                root.spawn(provider, permission_mode="default")
            with self.assertRaisesRegex(PortError, "Invalid argument"):
                invoke(
                    Client(parent=root.id), "new", {"provider": provider, "permission_mode": "auto"}
                )
        with self.assertRaises(PortError):
            Session.create("codex").spawn("codex", permission_mode="auto")

    def test_omitting_mode_preserves_launch_defaults(self):
        codex = Session.create("codex", prompt="hi")
        codex.wait(timeout=6)
        params = self.recorded("start")[0]["params"]
        self.assertEqual(params["approvalPolicy"], "never")
        self.assertNotIn("approvalsReviewer", params)
        self.assertNotIn("effective_permission_mode", codex.info())
        for provider in ("codex", "claude"):
            s = Session.create(provider, backend="exec", prompt="hi")
            s.wait(timeout=6)
            self.assertNotIn("permission_mode", s.info())
            args = self.recorded("argv")[-1]
            self.assertNotIn("--permission-mode", args)
            self.assertNotIn("--approve-for-me", args)
            if provider == "codex":
                self.assertIn("never", args)
                self.assertIn("workspace-write", args)


class AdoptAuto(NativeCase):
    def test_adopt_mode_and_existing_owner(self):
        ref = "claude:" + CLAUDE
        row = json.loads(cli("adopt", ref, "--permission-mode", "auto", "--json"))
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
            {"session": "codex:" + CODEX, "permission_mode": "auto"},
            native=True,
        )
        self.assertEqual(row["permission_mode"], "auto")

    def test_codex_rollout_cannot_confirm_using_an_older_turn(self):
        row = {
            "type": "turn_context",
            "timestamp": "2020-01-01T00:00:00Z",
            "payload": {"approval_policy": "on-request", "approvals_reviewer": "auto_review"},
        }
        append(self.rollout, row)
        self.assertIsNone(context.turn_metadata("codex", CODEX, time.time())[1])
        report = context.turn_metadata("codex", CODEX, 0)[1]
        self.assertEqual(report["effective_permission_mode"], "auto")
        append(self.rollout, {**event("task_started"), "timestamp": "2021-01-01T00:00:00Z"})
        self.assertIsNone(context.turn_metadata("codex", CODEX, 0)[1])
        append(self.rollout, {**row, "timestamp": "malformed"})
        self.assertIsNone(context.turn_metadata("codex", CODEX, 0)[1])
