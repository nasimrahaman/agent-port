"""Use real isolated listeners, changing only the version they advertise."""

import concurrent.futures
import json
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

from test_port import PortTestCase, cli

from agport import Client, PortError, __version__, upgrade

DAEMON = """
import asyncio
import sys
from agport import daemon
if sys.argv.pop() == "slow":
    # Keep the original FIFO open briefly after acknowledging retirement.
    listen = daemon.transport.listen
    async def slow_listener(root, port):
        wait = port.stopping.wait
        async def slow_stop():
            await wait()
            await asyncio.sleep(0.15)
        port.stopping.wait = slow_stop
        await listen(root, port)
    daemon.transport.listen = slow_listener
daemon.__version__ = sys.argv.pop()
if daemon.__version__ == "legacy":
    dispatch = daemon.Port.dispatch
    async def legacy(self, op, **args):
        assert op != "retire"
        result = await dispatch(self, op, **args)
        if op == "status":
            del result["daemon_version"]
        return result
    daemon.Port.dispatch = legacy
daemon.main()
"""


class Versions(unittest.TestCase):
    def test_version_order(self):
        self.assertTrue(upgrade.newer("0.10.0", "0.9.9"))
        self.assertTrue(upgrade.newer("1.2", "1.2rc1"))
        self.assertFalse(upgrade.newer("1.2", "1.2.0"))
        self.assertFalse(upgrade.newer("0.9", "0.10"))
        self.assertFalse(upgrade.newer("1.2", "unrecognized"))
        self.assertFalse(upgrade.needs_upgrade({"pid": 1, "running": 0}))


class Upgrades(PortTestCase):
    def setUp(self):
        super().setUp()
        self.observe = Client(autostart=False)

    def boot(self, version, *, slow=False):
        proc = subprocess.Popen(
            [sys.executable, "-c", DAEMON, version, "slow" if slow else "normal"]
        )

        def cleanup():
            if proc.poll() is None:
                proc.terminate()
            proc.wait(timeout=5)

        self.addCleanup(cleanup)
        for _ in range(200):
            self.assertIsNone(proc.poll())
            try:
                status = self.observe.call("status")
            except PortError:
                time.sleep(0.025)
                continue
            self.assertEqual(status["pid"], proc.pid)
            self.assertEqual(status["daemon_version"], version)
            self.assertEqual(status["client_version"], __version__)
            self.assertFalse(status["upgrade_pending"])
            return proc
        self.fail("test daemon never started")

    def test_start_reuses_current_daemon_and_status_is_passive(self):
        self.assertIn("not running", cli("status", "--json", code=1))
        first = json.loads(cli("start", "--json"))
        self.assertEqual(first["client_version"], first["daemon_version"])
        self.assertEqual(first, json.loads(cli("status", "--json")))
        self.assertEqual(first, self.client.call("status"))
        self.assertIn("daemon_version", cli("status"))
        self.assertIn("client_version", cli("status"))

    def test_no_downgrade(self):
        proc = self.boot("1000.0.0")
        self.client.create("echo", name="first")
        self.assertEqual(json.loads(cli("start", "--json"))["pid"], proc.pid)
        self.assertFalse(self.observe.call("status")["upgrade_pending"])

    def test_scoped_clients_and_inspection_do_not_upgrade(self):
        proc = self.boot("0.1.0")
        parent = self.observe.create("echo")
        self.assertEqual(Client(parent=parent["id"]).list(), [])
        self.assertEqual(json.loads(cli("status", "--json"))["pid"], proc.pid)
        self.assertFalse(self.observe.call("status")["upgrade_pending"])
        status = json.loads(cli("start", "--json"))
        self.assertNotEqual(status["pid"], proc.pid)
        self.assertEqual(status["daemon_version"], __version__)
        self.assertFalse(status["upgrade_pending"])

    def test_concurrent_upgrade_submits_each_request_once(self):
        proc = self.boot("0.1.0")
        with patch.object(upgrade, "replace_if_idle", wraps=upgrade.replace_if_idle) as replace:
            with concurrent.futures.ThreadPoolExecutor(8) as pool:
                rows = list(pool.map(lambda i: self.client.create("echo", prompt=str(i)), range(8)))
            replace.assert_called_once()
        self.assertNotEqual(self.observe.call("status")["pid"], proc.pid)
        self.assertEqual(len(self.observe.list()), 8)
        for i, row in enumerate(rows):
            self.assertEqual(self.observe.wait(row["id"], timeout=5)["answer"], str(i))

    def test_retirement_write_does_not_make_old_listener_a_replacement(self):
        proc = self.boot("0.1.0", slow=True)
        with upgrade.submission(self.home):
            status = upgrade.exchange(self.home, {"op": "status"})
            # Put the retire ticket on a different filesystem clock tick.
            time.sleep(0.03)
            new = upgrade.replace_if_idle(self.home, status)
        self.assertNotEqual(new["pid"], proc.pid)
        self.assertEqual(new["daemon_version"], __version__)

    def test_legacy_idle_upgrades_before_dispatch_with_journal_intact(self):
        proc = self.boot("legacy")
        self.observe.create("echo", name="kept", prompt="one")
        self.assertEqual(self.observe.wait("kept", timeout=5)["answer"], "one")
        reply = self.client.send("kept", "two", wait=True, timeout=5)
        self.assertEqual((reply["turn"], reply["answer"]), (2, "two"))
        self.assertNotEqual(self.observe.call("status")["pid"], proc.pid)
        self.assertEqual(self.client.wait("kept", turn=1)["answer"], "one")

    def test_idle_process_is_released_and_resumed(self):
        proc = self.boot("0.1.0")
        self.observe.create("claude", backend="protocol", name="worker", prompt="one")
        self.assertEqual(self.observe.wait("worker", timeout=5)["answer"], "first:one")
        self.assertEqual(self.observe.call("status")["processes"], 1)
        status = self.client.call("status")
        self.assertNotEqual(status["pid"], proc.pid)
        self.assertEqual(status["processes"], 0)
        reply = self.client.send("worker", "two", wait=True, timeout=5)
        self.assertEqual(reply["answer"], "resumed:two")

    def test_legacy_rechecks_activity_before_unconditional_stop(self):
        self.boot("legacy")
        status = upgrade.exchange(self.home, {"op": "status"})
        self.observe.create("claude", cwd=self.project, prompt="wait-for-file", name="busy")
        with upgrade.submission(self.home):
            self.assertFalse(upgrade.replace_if_idle(self.home, status))
        self.assertEqual(self.observe.call("status")["running"], 1)
        (self.project / "finish").touch()
        self.assertEqual(self.observe.wait("busy", timeout=5)["status"], "completed")

    def test_legacy_upgrade_wakes_log_followers(self):
        proc = self.boot("legacy")
        row = self.observe.create("echo")
        with concurrent.futures.ThreadPoolExecutor(1) as pool:
            waiting = pool.submit(
                self.observe.call, "events", session=row["id"], after=9999, timeout=10
            )
            for _ in range(100):
                if list(self.home.glob("rpc-*/in")):
                    break
                time.sleep(0.01)
            else:
                self.fail("log follower did not submit")
            status = self.client.call("status")
            self.assertNotEqual(status["pid"], proc.pid)
            waiting.result(timeout=2)

    def check_deferred(self, version):
        proc = self.boot(version)
        row = self.observe.create("claude", cwd=self.project, prompt="wait-for-file")
        with patch.object(upgrade, "start", wraps=upgrade.start) as start:
            for _ in range(3):
                self.assertEqual(self.client.list()[0]["status"], "running")
            start.assert_called_once()
        pending = json.loads(cli("status", "--json"))
        self.assertTrue(pending["upgrade_pending"])
        self.assertEqual(pending["pid"], proc.pid)
        # Allow a full poll while busy, then leave the upgrade entirely to the
        # background helper. No autostart-capable calls until after handoff.
        time.sleep(0.7)
        self.assertIsNone(proc.poll())
        (self.project / "finish").touch()
        proc.wait(timeout=8)
        status = self.observe.call("status")
        self.assertEqual(status["daemon_version"], __version__)
        self.assertFalse(status["upgrade_pending"])
        turn = self.observe.wait(row["id"], timeout=1)
        self.assertEqual(turn["status"], "completed")
        self.assertEqual(turn["answer"], "first:wait-for-file")

    def test_deferred_upgrade(self):
        self.check_deferred("0.1.0")

    def test_deferred_legacy_upgrade(self):
        self.check_deferred("legacy")

    def test_guard_rechecks_pid_version_and_activity(self):
        proc = self.boot("0.1.0")
        self.assertFalse(self.observe.call("retire", pid=proc.pid + 1, client_version="1.0"))
        self.assertFalse(self.observe.call("retire", pid=proc.pid, client_version="0.1.0"))
        self.observe.create("claude", cwd=self.project, prompt="wait-for-file", name="busy")
        self.assertFalse(self.observe.call("retire", pid=proc.pid, client_version="1.0"))
        (self.project / "finish").touch()
        self.assertEqual(self.observe.wait("busy", timeout=5)["status"], "completed")

    def test_stop_cancels_pending_upgrade(self):
        proc = self.boot("0.1.0")
        self.observe.create("claude", cwd=self.project, prompt="wait-for-file")
        self.assertTrue(json.loads(cli("start", "--json"))["upgrade_pending"])
        cli("stop")
        proc.wait(timeout=5)
        time.sleep(0.8)
        self.assertFalse(upgrade.watcher(self.home, proc.pid))
        with self.assertRaisesRegex(PortError, "not running"):
            self.observe.call("status")
