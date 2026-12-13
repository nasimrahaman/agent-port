"""Supervisor summaries and progress reported from inside a running turn."""

import json
import os
from unittest.mock import patch

from test_port import PortTestCase, cli

from agport import Client, PortError, Session, TurnError
from agport.mcp import catalog, invoke


class Overview(PortTestCase):
    def test_triage_and_filters(self):
        empty = self.client.overview()
        self.assertEqual(
            empty, {"total": 0, "attention": 0, "counts": {}, "sessions": [], "next_offset": None}
        )
        idle = Session.create("echo", cwd=self.project, name="idle")
        failed = Session.create("codex", prompt="fail", cwd=self.project)
        with self.assertRaises(TurnError):
            failed.wait(timeout=5)
        busy = Session.create("claude", prompt="sleep")
        complete = Session.create("echo", prompt="blocked? waiting? done?")
        complete.wait()
        archived = Session.create("echo", prompt="closed work")
        archived.wait()
        archived.close()
        page = json.loads(cli("overview", "--json"))
        self.assertEqual(page["total"], 4)
        self.assertEqual(page["counts"], {"idle": 1, "failed": 1, "running": 1, "completed": 1})
        self.assertEqual(page["attention"], 1)
        self.assertEqual([r["id"] for r in page["sessions"][:2]], [failed.id, busy.id])
        first, second = page["sessions"][:2]
        self.assertEqual(first["attention"], "failed")
        self.assertIn("quota exceeded", first["latest"]["text"])
        self.assertEqual(second["prompt"], "sleep")
        self.assertEqual(self.client.overview(attention=True)["sessions"], [first])
        self.assertEqual(invoke(self.client, "overview", {"attention": True})["sessions"], [first])
        self.assertEqual(
            self.client.overview(provider="echo", cwd=self.project)["sessions"][0]["id"], idle.id
        )
        self.assertIn("quota exceeded", cli("overview", "--attention"))
        last = self.client.overview(all=True)["sessions"][-1]
        self.assertEqual(
            (last["id"], last["state"], last["turn_status"]), (archived.id, "closed", "completed")
        )
        busy.interrupt()

    def test_reports_and_permissions_over_injected_mcp(self):
        worker = Session.create("claude", prompt="report-blocked")
        worker.wait(timeout=10)
        (hit,) = self.client.overview(attention=True)["sessions"]
        self.assertEqual(
            (hit["state"], hit["basis"], hit["status"]), ("blocked", "report", "completed")
        )
        self.assertEqual(hit["report"]["summary"], "fixture progress")
        self.assertEqual(hit["latest"]["kind"], "answer")
        self.stop()
        self.assertEqual(self.client.overview()["sessions"], [hit])
        worker.send("report-done")
        worker.wait(timeout=10)
        (done,) = self.client.overview()["sessions"]
        self.assertEqual((done["state"], done["status"], done["turn"]), ("done", "completed", 2))
        self.assertNotIn("attention", done)
        worker.send("ordinary follow-up")
        worker.wait(timeout=5)
        (followup,) = self.client.overview()["sessions"]
        self.assertEqual(followup["state"], "completed")
        self.assertNotIn("report", followup)
        worker.send("denied")
        self.assertEqual(worker.wait(timeout=5), "partial")
        (denied,) = self.client.overview(attention=True)["sessions"]
        self.assertEqual(
            (denied["state"], denied["attention"], denied["denied"]),
            ("completed", "denied", "Write"),
        )
        self.assertEqual(self.client.search("fixture progress"), [])

    def test_self_reporting_and_descendant_scope(self):
        parent = Session.create("echo")
        child = parent.spawn("claude", prompt="sleep")
        unrelated = Session.create("echo", prompt="private project")
        unrelated.wait()
        supervisor = Client(parent=parent.id)
        worker = Client(parent=child.id)
        self.assertNotIn("report", [t["name"] for t in catalog(self.client, native=True)])
        for client in (self.client, supervisor):
            with self.assertRaises(PortError):
                client.report("done", "I cannot report from here")
        with self.assertRaises(PortError):
            invoke(worker, "report", {"state": "done", "summary": "spoof", "session": unrelated.id})
        with self.assertRaises(PortError):
            worker.call("report", state="done", summary="spoof", session=unrelated.id)
        for state, text in [("invalid", "bad"), ("working", "   "), ("working", "a" * 501)]:
            with self.assertRaises(PortError):
                worker.report(state, text)
        with patch.dict(os.environ, AGP_PARENT=child.id):
            ack = json.loads(cli("report", "needs-input", "Which schema?", "--json"))
        self.assertEqual(ack, {"id": child.id, "turn": 1, "state": "needs-input"})
        (hit,) = invoke(supervisor, "overview", {}, native=True)["sessions"]
        self.assertEqual(
            (hit["id"], hit["parent"], hit["attention"]), (child.id, parent.id, "needs-input")
        )
        self.assertEqual(hit["report"]["summary"], "Which schema?")
        self.assertEqual(hit["status"], "running")
        self.assertEqual(worker.overview()["total"], 0)
        worker.report("working", "Resumed")
        self.assertEqual(supervisor.overview(attention=True)["total"], 0)
        worker.report("done", "Finishing")
        self.assertEqual(supervisor.overview()["sessions"][0]["state"], "running")
        child.interrupt()
        (hit,) = supervisor.overview(attention=True)["sessions"]
        self.assertEqual(hit["state"], "interrupted")
        self.assertEqual(hit["report"]["state"], "done")
        with self.assertRaises(PortError):
            worker.report("done", "too late")

    def test_page_budget_and_continuation(self):
        sessions = []
        for i in range(6):
            prompt = "🍐" * 550 if i == 5 else 'ab"\\\x1b[31m\n' * 200
            session = Session.create("echo", prompt=prompt)
            session.wait()
            sessions.append(session.id)
        offset = 0
        ids = []
        while offset is not None:
            output = cli("overview", "--json", "--max-bytes", "1024", "--offset", str(offset))
            self.assertLessEqual(len(output.encode()) + 1, 1024)
            page = json.loads(output)
            self.assertEqual(page["counts"], {"completed": 6})
            self.assertTrue(page["sessions"])
            if offset == 0:
                self.assertTrue(page["sessions"][0]["truncated"])
            self.assertNotIn("\x1b", str(page))
            ids.extend(r["id"] for r in page["sessions"])
            offset = page["next_offset"]
            if offset is not None:
                self.assertEqual(offset, len(ids))
        self.assertEqual(ids, sessions[::-1])
        self.assertEqual(self.client.overview(limit=2)["next_offset"], 2)
        self.assertEqual(self.client.overview(offset=20)["sessions"], [])
        for args in (
            {"max_bytes": 1023},
            {"max_bytes": 65537},
            {"offset": -1},
            {"limit": 0},
            {"limit": True},
        ):
            with self.assertRaises(PortError):
                self.client.overview(**args)
