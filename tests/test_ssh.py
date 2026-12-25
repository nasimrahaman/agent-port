"""Exercise the actual remote CLI and daemon behind an offline ssh stand-in."""

import json
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import patch

from test_port import PortTestCase, cli

from agport import Client, PortError, Session
from agport.ssh import command


class SSH(PortTestCase):
    def setUp(self):
        super().setUp()
        self.remote = self.root / "remote home"
        self.remote.mkdir()
        self.port = self.remote / "port"
        self.calls = self.root / "connections"
        # Run the single string passed to SSH through a shell, like sshd.
        # The remote command must find its own agp and resolve its own paths.
        ssh = self.root / "ssh"
        ssh.write_text(
            f"""#!{sys.executable}
import json, os, sys
with open({str(self.calls)!r}, "a") as stream:
    print(json.dumps(sys.argv[1:]), file=stream)
os.chdir({str(self.remote)!r})
os.environ.update(HOME=os.getcwd(), AGP_HOME={str(self.port)!r})
os.execv("/bin/sh", ["sh", "-c", sys.argv[-1]])
"""
        )
        ssh.chmod(0o700)
        agp = self.root / "agp"
        agp.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -m agport "$@"\n')
        agp.chmod(0o700)
        self.addCleanup(self.stop_remote)
        self.client = Client(remote="my-vm")

    def stop_remote(self):
        with patch.dict(os.environ, AGP_HOME=str(self.port)):
            try:
                Client(autostart=False).call("stop")
            except PortError:
                return
            for _ in range(100):
                if not (self.port / "requests").exists():
                    break
                time.sleep(0.02)

    def test_cli_shell_quoting_stdin_and_exit_status(self):
        dest = "tester@vm.example"
        prompt = """I'm "quoted" $HOME; $(touch unexpected) `pwd` \\
next line * 🌱"""
        sid = cli("-H", dest, "new", "echo", "-p", prompt)
        self.assertFalse((self.remote / "unexpected").exists())
        self.assertEqual(cli("--host", dest, "wait", sid), prompt)
        self.assertEqual(
            cli("--remote", dest, "send", sid, "-", "-w", stdin="two\nlines"), "two\nlines"
        )
        row = json.loads(cli("-H", dest, "show", sid, "--json"))
        self.assertEqual(row["cwd"], str(self.remote))
        self.assertEqual(row["turn"], 2)
        err = json.loads(cli("-H", dest, "show", "missing", "--json", code=1))
        self.assertIn("No session", err["error"])
        for line in self.calls.read_text().splitlines():
            self.assertEqual(json.loads(line)[:-1], ["-o", "BatchMode=yes", "-T", "--", dest])
        self.assertFalse(self.home.exists())

    def test_remote_cli_version_mcp_and_tty(self):
        self.assertEqual(cli("--host=my-vm", "--version"), cli("--version"))
        cli("-H", "my-vm", "mcp", "add", "db", "--", "server", "-H", "other", "--json")
        self.assertIn('"-H"', (self.port / "config.toml").read_text())
        self.assertFalse(self.home.exists())
        hello = {"jsonrpc": "2.0", "id": 42, "method": "tools/list"}
        result = json.loads(cli("-H", "my-vm", "mcp", stdin=json.dumps(hello) + "\n"))
        self.assertEqual(result["id"], 42)
        self.assertIn("tools", result["result"])
        cli("-H", "my-vm", "attach", "worker", "-i", code=1)
        self.assertIn("-t", json.loads(self.calls.read_text().splitlines()[-1]))

    def test_remote_sdk_lifecycle_scope_and_large_payload(self):
        with self.assertRaisesRegex(PortError, "Daemon is not running"):
            Client(remote="my-vm", autostart=False).call("status")
        self.assertFalse((self.port / "requests").exists())
        root = Session.create("echo", client=self.client, name="lead", prompt="one")
        self.assertEqual(root.wait(), "one")
        project = "work tree"
        (self.remote / project).mkdir()
        other = self.client.create("echo", cwd=Path(project))
        self.assertEqual(other["cwd"], str(self.remote / project))
        big = "long-prompt " * 15000
        child = root.spawn("echo", prompt=big)
        self.assertEqual(child.wait(timeout=5), big)
        self.assertEqual(child.info()["cwd"], str(self.remote))
        self.assertEqual(child.info()["parent"], root.id)
        self.assertEqual(child.client.remote, "my-vm")
        self.assertEqual([r["id"] for r in child.client.list()], [child.id])
        with self.assertRaisesRegex(PortError, "Only child sessions"):
            child.client.call("show", session=other["id"])
        self.assertEqual(root.send("second"), 2)
        self.assertEqual(root.wait(turn=1), "one")
        self.assertEqual(root.wait(), "second")
        self.assertIn("completed", [e["kind"] for e in root.events(detail="full")])
        self.assertEqual(self.client.search("second", cwd="~")[0]["id"], root.id)
        self.assertEqual(self.client.overview(cwd=Path(project))["total"], 1)
        child.close()
        root.close()
        self.assertFalse(self.home.exists())
        for line in self.calls.read_text().splitlines():
            self.assertEqual(json.loads(line)[-2:], ["my-vm", "agp _ssh_request"])

    def test_remote_sdk_paths(self):
        extra = self.remote / "a directory"
        extra.mkdir()
        skill = self.remote / "review"
        skill.mkdir()
        (skill / "SKILL.md").write_text("---\nname: review\ndescription: Check work\n---\n")
        key = self.remote / "key"
        key.write_text("test-only")
        key.chmod(0o600)
        row = self.client.create(
            "codex",
            skills=[Path("review/SKILL.md")],
            add_dirs=["~/a directory"],
            api_key_file=Path("key"),
        )
        self.assertEqual(row["add_dirs"], [str(extra)])
        self.assertEqual(row["skills"][0]["path"], str(skill))
        self.assertEqual(row["api_key_file"], str(key))
        self.assertFalse(self.home.exists())

    def test_validate_destination_and_scope(self):
        for dest in ("my-vm", "host.example", "u@192.0.2.1", "user@::1", "alias_1"):
            self.assertEqual(command(dest, ["ls"])[-2], dest)
        for dest in ("", "user@", "@host", "bad host", "-V", "-oProxyCommand=x", "x\n", "a;id", 1):
            with self.subTest(dest=dest), self.assertRaisesRegex(PortError, "SSH alias"):
                Client(remote=dest)
        cli("--host=-V", "ls", code=2)
        with patch.dict(os.environ, AGP_PARENT="local-session"):
            cli("-H", "my-vm", "ls", code=2)
            with self.assertRaisesRegex(PortError, "AGP_PARENT"):
                Client(remote="my-vm")
        self.assertFalse(self.calls.exists())

    def test_failures_never_replay_or_fall_back(self):
        failures = [
            (subprocess.CompletedProcess([], 255, b"", b"Permission denied"), "Permission denied"),
            (subprocess.CompletedProcess([], 127, b"", b"agp: not found"), "PATH"),
            (subprocess.CompletedProcess([], 0, b"banner\n{}", b""), "Invalid agp reply"),
            (subprocess.CompletedProcess([], 0, b"{}", b""), "Invalid agp reply"),
            (subprocess.TimeoutExpired("ssh", 1), "timed out"),
            (FileNotFoundError("missing"), "Cannot run ssh"),
        ]
        for failure, message in failures:
            with (
                self.subTest(message=message),
                patch("agport.ssh.subprocess.run", side_effect=[failure]) as run,
            ):
                with self.assertRaisesRegex(PortError, message):
                    self.client.send("target", "once")
                run.assert_called_once()
        self.assertFalse(self.home.exists())
