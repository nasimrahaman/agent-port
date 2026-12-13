"""External waits against private, synthetic transcripts and live transports."""

import fcntl
import json
import os
import socket
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from test_native import CLAUDE, CODEX, NativeCase, append, event
from test_port import cli
from websockets.sync.server import unix_serve

from agport import Client, PortError, Session, native
from agport.mcp import invoke
from agport.native_wait import Watch, capture

CL = "claude:" + CLAUDE
CX = "codex:" + CODEX


def reply(text, stop="end_turn", **fields):
    return {
        "type": "assistant",
        "message": {"content": [{"type": "text", "text": text}], "stop_reason": stop},
        **fields,
    }


def complete(tid, text):
    return event("task_complete", turn_id=tid, last_agent_message=text)


class NativeWait(NativeCase):
    def test_latest_and_pinned_saved_turns(self):
        append(
            self.rollout,
            event("task_started", turn_id="first"),
            complete("first", "first answer"),
            event("task_started", turn_id="second"),
            event("agent_message", message="reply", phase="final_answer"),
            complete("second", None),
        )
        self.assertEqual(cli("wait", CX), "reply")
        result = json.loads(cli("wait", CX[:15], "--turn-id", "first", "--json"))
        self.assertEqual(
            (result["answer"], result["turn_id"], result["session"]), ("first answer", "first", CX)
        )
        self.assertEqual(result["attribution"], "turn_id")
        append(self.rollout, event("turn_aborted", turn_id="third"))
        interrupted = json.loads(cli("wait", CX, "--json", code=1))
        self.assertEqual((interrupted["status"], interrupted["answer"]), ("interrupted", None))
        append(
            self.rollout,
            event("task_started", turn_id="fourth"),
            event("agent_message", message="intermediate", phase="commentary"),
            complete("fourth", None),
        )
        self.assertEqual(self.client.wait(CX)["status"], "failed")
        self.assertEqual(self.client.list(all=True), [])

    def test_claude_visibility_and_current_turn(self):
        append(
            self.transcript,
            reply("tool text", "tool_use"),
            {
                "type": "assistant",
                "message": {
                    "content": [{"type": "thinking", "thinking": "private"}],
                    "stop_reason": "end_turn",
                },
            },
            reply("the answer"),
            reply("private", isSidechain=True),
            reply("private", isMeta=True),
            reply("other session", sessionId=CODEX),
        )
        self.assertEqual(cli("wait", CL), "the answer")
        self.live_claude()
        with self.assertRaises(TimeoutError):
            self.client.wait(CL, timeout=0)
        append(self.transcript, self.hello, reply("thinking aloud", "tool_use"))
        self.live_claude(status="idle")
        with self.assertRaises(TimeoutError):
            self.client.wait(CL, timeout=0)
        append(self.transcript, reply("finished"))
        self.assertEqual(self.client.wait(CL)["answer"], "finished")
        append(self.transcript, reply("provider error", isApiErrorMessage=True))
        self.assertEqual(self.client.wait(CL)["status"], "failed")

    def test_next_cursor_and_mcp_scope(self):
        append(self.transcript, reply("stale"))
        self.live_claude(status="idle")
        cli("wait", CL, "--next", "--timeout", "0", code=124)
        args = {"session": CL, "next": True, "timeout": 0}
        waiting = invoke(self.client, "wait", args, native=True)
        self.assertEqual(waiting["status"], "running")
        self.assertEqual(waiting["after"], self.transcript.stat().st_size)
        append(self.transcript, reply("next"), reply("last"))
        result = invoke(
            self.client, "wait", {"session": CL, "after": waiting["after"]}, native=True
        )
        self.assertEqual(result["answer"], "next")
        self.assertEqual(cli("wait", CL, "--after", str(waiting["after"])), "next")
        self.assertEqual(self.client.wait(CL)["answer"], "last")
        self.assertEqual(result["attribution"], "observed")
        with self.assertRaises(PortError):
            invoke(self.client, "wait", {"session": CL})
        parent = Session.create("echo")
        scoped = Client(parent=parent.id)
        with self.assertRaises(PortError):
            invoke(scoped, "wait", {"session": CL}, native=True)
        with self.assertRaisesRegex(PortError, "operator"):
            scoped.wait(CL)
        for ref, params in (
            (parent.id, {"next": True}),
            (CX, {"turn": 2}),
            (CL, {"turn_id": "test"}),
            (CX, {"next": True, "after": 1}),
            (CX, {"after": -1}),
        ):
            with self.assertRaises(PortError):
                self.client.wait(ref, **params)

    def test_partial_writes_replacement_and_idle_transition(self):
        self.live_claude()
        item = native.resolve(CL)
        watcher = Watch(item, **capture(item))
        with self.transcript.open("ab") as stream:
            stream.write(json.dumps(reply("visible", None)).encode())
        self.assertEqual(watcher.poll()["status"], "running")
        with self.transcript.open("ab") as stream:
            stream.write(b"\n")
        self.assertEqual(watcher.poll()["status"], "running")
        self.live_claude(status="idle")
        done = watcher.poll()
        self.assertEqual((done["answer"], done["evidence"]), ("visible", "busy_to_idle"))
        watch = Watch(item, **capture(item))
        self.transcript.rename(self.transcript.with_suffix(".old"))
        append(self.transcript, self.hello, reply("other session"))
        with self.assertRaisesRegex(PortError, "replaced"):
            watch.poll()

    def test_continuation_across_multiple_polls(self):
        self.live_claude(status="idle")
        append(self.transcript, reply("old"))
        call = self.client.call

        def poll(op, **args):
            args["timeout"] = 0
            result = call(op, **args)
            if result["status"] == "running":
                append(self.transcript, reply("fresh"))
            return result

        with patch.object(self.client, "call", side_effect=poll) as rpc:
            answer = self.client.wait(CL, next=True, timeout=2)
        self.assertEqual(answer["answer"], "fresh")
        self.assertEqual(rpc.call_count, 2)

    def test_codex_current_turn_across_polls(self):
        append(
            self.rollout,
            complete("earlier", "stale"),
            event("task_started", turn_id="pending"),
            event("agent_message", message="actual", phase="final_answer"),
        )
        self.lock.touch()
        with self.lock.open() as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            polling = invoke(self.client, "wait", {"session": CX, "timeout": 0}, native=True)
            self.assertEqual((polling["status"], polling["turn_id"]), ("running", "pending"))
            append(self.rollout, complete("pending", None), complete("new", "later"))
            hit = invoke(
                self.client,
                "wait",
                {
                    "session": CX,
                    "turn_id": polling["turn_id"],
                    "after": polling["after"],
                    "timeout": 0,
                },
                native=True,
            )
            self.assertEqual(hit["answer"], "actual")

    def test_claude_busy_peer_metadata_is_used_only_for_matching(self):
        self.live_claude()
        item = native.resolve(CL)
        watch = Watch(item, expect="my post", **capture(item))
        meta = {
            **self.hello,
            "isMeta": True,
            "message": {"content": "private metadata\nmy post"},
            "origin": {"kind": "peer", "verifiedPeerPid": os.getpid()},
        }
        append(
            self.transcript,
            reply("already running"),
            {**meta, "origin": {"kind": "peer", "verifiedPeerPid": -1}},
            reply("unrelated"),
        )
        self.assertEqual(watch.poll()["status"], "running")
        append(self.transcript, meta, reply("actual reply"))
        done = watch.poll()
        self.assertEqual(done["answer"], "actual reply")
        self.assertNotIn("private metadata", json.dumps(done))
        self.assertEqual(done["attribution"], "inferred")
        self.assertFalse(done["confirmed"])

    def test_idle_claude_never_uses_an_unrelated_prompt(self):
        self.live_claude(status="idle")
        item = native.resolve(CL)
        watch = Watch(item, expect="my post", **capture(item))
        append(self.transcript, self.hello, reply("someone else"))
        self.assertEqual(watch.poll()["status"], "running")
        append(
            self.transcript, {**self.hello, "message": {"content": "my post"}}, reply("right reply")
        )
        self.assertEqual(watch.poll()["answer"], "right reply")

    def test_busy_claude_post_and_no_retry_on_timeout(self):
        path = self.root / f"{os.getpid()}.sock"
        with socket.socket(socket.AF_UNIX) as listener:
            try:
                listener.bind(str(path))
            except PermissionError:
                self.skipTest("Host blocks binding Unix sockets")
            listener.listen()
            listener.settimeout(4)
            self.live_claude(messagingSocketPath=str(path))
            append(self.transcript, reply("stale"))
            with ThreadPoolExecutor(1) as pool:
                job = pool.submit(cli, "send", CL, "new task", "--wait", "-t", "4", "--json")
                conn, _ = listener.accept()
                with conn, conn.makefile("rb") as stream:
                    self.assertEqual(json.loads(stream.read())["message"]["content"], "new task")
                append(
                    self.transcript,
                    reply("unrelated prior turn"),
                    {**self.hello, "message": {"content": "new task"}},
                    reply("working", "tool_use"),
                    reply("fresh"),
                )
                result = json.loads(job.result(timeout=6))
            self.assertEqual((result["answer"], result["attribution"]), ("fresh", "inferred"))
            self.assertFalse(result["confirmed"])
            self.assertEqual(result["action"], "posted")
            timeout = json.loads(
                cli("send", CL, "not acknowledged", "--wait", "-t", "0", "--json", code=124)
            )
            self.assertEqual(
                (timeout["status"], timeout["action"], timeout["confirmed"]),
                ("timeout", "posted", False),
            )
            self.assertEqual(timeout["after"], self.transcript.stat().st_size)
            conn, _ = listener.accept()
            conn.close()
            listener.setblocking(False)
            with self.assertRaises(BlockingIOError):
                listener.accept()
        self.assertEqual(self.client.list(all=True), [])

    def test_codex_reply_before_ack_and_competing_turns(self):
        path = self.root / "codex" / "app-server-control" / "app-server-control.sock"
        path.parent.mkdir()
        requests = []

        def handler(ws):
            for packet in ws:
                request = json.loads(packet)
                method = request["method"]
                requests.append(method)
                if method == "initialized":
                    continue
                result = {}
                if method == "thread/read":
                    state = "active" if "turn/start" in requests else "idle"
                    result = {"thread": {"id": CODEX, "status": {"type": state}}}
                if method == "thread/turns/list":
                    result = {"data": [{"id": "already-active", "status": "inProgress"}]}
                if method == "turn/steer":
                    append(self.rollout, complete("already-active", "combined result"))
                if method == "turn/start":
                    append(
                        self.rollout,
                        complete("wrong", "other answer"),
                        complete("right", "actual answer"),
                        complete("later", "newer answer"),
                    )
                    result = {"turn": {"id": "right"}}
                ws.send(json.dumps({"id": request["id"], "result": result}))

        try:
            server = unix_serve(handler, path=str(path))
        except PermissionError:
            self.skipTest("Host blocks binding Unix sockets")
        self.lock.touch()
        with server, self.lock.open() as lock, ThreadPoolExecutor(1) as pool:
            fcntl.flock(lock, fcntl.LOCK_EX)
            pool.submit(server.serve_forever)
            try:
                result = json.loads(cli("send", CX, "go", "-w", "-t", "3", "--json"))
                append(self.rollout, event("task_started", turn_id="already-active"))
                with self.assertRaises(PortError):
                    self.client.send(CX, "no dispatch", timeout=1)
                steered = self.client.send(CX, "steer", wait=True, timeout=3)
            finally:
                server.shutdown()
        self.assertEqual(requests.count("turn/start"), 1)
        self.assertEqual(requests.count("turn/steer"), 1)
        self.assertEqual(
            (steered["action"], steered["answer"], steered["turn_id"]),
            ("steered", "combined result", "already-active"),
        )
        self.assertEqual(
            (result["answer"], result["turn_id"], result["attribution"]),
            ("actual answer", "right", "turn_id"),
        )
        self.assertEqual(self.client.list(all=True), [])
