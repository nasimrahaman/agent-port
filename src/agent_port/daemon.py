"""Private, single-writer daemon. Only the event loop mutates session state."""

import argparse
import asyncio
import fcntl
import json
import logging
import os
import re
import secrets
import signal
from pathlib import Path

from . import native, providers, transport
from .common import LONG_POLL, PROVIDERS, PortError, ensure_home, frame
from .control import control
from .store import Store


async def git(cwd, *args):
    try:
        proc = await asyncio.create_subprocess_exec(
            "git",
            "-C",
            str(cwd),
            *args,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=dict(os.environ, GIT_TERMINAL_PROMPT="0"),
            start_new_session=True,
        )
    except OSError as e:
        raise PortError(str(e)) from e
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), 30)
    except asyncio.TimeoutError:
        await providers.terminate(proc)
        raise PortError("Git timed out") from None
    if proc.returncode:
        raise PortError(stderr.decode(errors="replace").strip() or "Git command failed")
    return stdout.decode(errors="replace")


async def diff(cwd):
    status = await git(cwd, "status", "--short")
    patch = await git(cwd, "diff", "--no-ext-diff", "--no-textconv", "HEAD")
    data = status + patch
    return data[:250000] + ("\n[truncated]" if len(data) > 250000 else "")


def check_prompt(prompt):
    if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 250000:
        raise PortError("Expected a nonempty prompt of at most 250000 characters")


def descendants(rows, root):
    ids = {root}
    # Sessions can only be created after their parent.
    children = {}
    for row in rows:
        children.setdefault(row["parent"], []).append(row["id"])
    queue = [root]
    while queue:
        for sid in children.get(queue.pop(), []):
            ids.add(sid)
            queue.append(sid)
    return ids


class Port:
    def __init__(self, root, depth=3, children=8, jobs=16):
        self.root = root
        self.store = Store(root / "port.db")
        self.depth, self.children, self.jobs = depth, children, jobs
        self.tasks = {}
        self.reserved = 0
        self.changed = asyncio.Event()
        self.stopping = asyncio.Event()
        self.registry = asyncio.Lock()
        self.cancelling = set()

    def notify(self):
        self.changed.set()
        self.changed = asyncio.Event()

    def record(self, sid, number, kind, text):
        if not isinstance(text, str) or len(text) > 500000:
            raise PortError("Invalid or oversized provider output")
        if kind == "native":
            previous = self.store.get(sid)["native_id"]
            if previous and previous != text:
                raise PortError("Provider returned a different session ID on resume")
        self.store.emit(sid, number, kind, text)
        self.notify()

    async def drive(self, session, number, prompt):
        sid = session["id"]
        try:
            answer = await providers.run(
                session, prompt, lambda k, t: self.record(sid, number, k, t)
            )
            if not isinstance(answer, str) or len(answer) > 500000:
                raise PortError("Invalid or oversized provider answer")
            self.store.finish(sid, number, "completed", answer=answer)
        except asyncio.CancelledError:
            self.store.finish(sid, number, "interrupted", error="Turn interrupted")
        except Exception as e:  # noqa: BLE001 - malformed provider replies fail only this turn
            self.store.finish(sid, number, "failed", error=(str(e) or type(e).__name__)[:4096])
        finally:
            self.notify()

    def send(self, session, prompt):
        check_prompt(prompt)
        sid, number = session["id"], session["turn"] + 1
        if session["closed"]:
            raise PortError("Session closed")
        if session["status"] == "running":
            raise PortError("Turn already running. Wait or interrupt first.")
        if len(self.tasks) + self.reserved >= self.jobs:
            raise PortError("Concurrent turn limit reached")
        if session["native_id"] and self.store.adopted(sid):
            item = native.resolve(session["provider"] + ":" + session["native_id"])
            if item.status != "saved" or item.cwd != session["cwd"]:
                raise PortError("Native session is open, unverifiable or has changed workspace")
        self.store.start(sid, number, prompt)
        task = asyncio.create_task(self.drive(session, number, prompt))
        self.tasks[sid] = task

        def done(finished):
            if self.tasks.get(sid) is finished:
                self.tasks.pop(sid)
            # Cancellation between create_task and the coroutine's first instruction.
            if finished.cancelled() and self.store.turn(sid, number)["status"] == "running":
                self.store.finish(sid, number, "interrupted", error="Turn interrupted")
                self.notify()

        task.add_done_callback(done)
        self.notify()
        return self.store.get(sid)

    @staticmethod
    def check_name(name, rows):
        if name is not None:
            if not re.fullmatch(r"[A-Za-z0-9][\w.-]{0,62}", name) or re.fullmatch(
                r"[0-9a-f]{12}", name
            ):
                raise PortError("Invalid name. Use a short label such as review-1.")
            if any(r["name"] == name for r in rows):
                raise PortError(f"Session name already in use: {name}")

    def ancestor(self, scope):
        if scope is None:
            return None
        row = self.store.get(scope)
        if row["closed"] or scope != row["id"]:
            raise PortError("Inactive parent")
        return row

    async def create(
        self, scope, provider, cwd=None, name=None, prompt=None, model=None, worktree=False
    ):
        if provider not in PROVIDERS:
            raise PortError(f"Unknown provider. Choose from {', '.join(PROVIDERS)}")
        if model is not None and (
            not isinstance(model, str) or not re.fullmatch(r"[a-zA-Z0-9][\w.:/-]{0,127}", model)
        ):
            raise PortError("Invalid model")
        if prompt is not None:
            check_prompt(prompt)
        parent = self.ancestor(scope)
        if parent:
            if cwd is not None:
                raise PortError("Child sessions inherit the parent workspace")
            cwd = parent["cwd"]
            lineage = parent
            for _ in range(self.depth):
                if not lineage["parent"]:
                    break
                lineage = self.store.get(lineage["parent"])
            else:
                raise PortError("Delegation depth limit reached")
        if not cwd or not Path(cwd).is_absolute() or not Path(cwd).is_dir():
            raise PortError("Specify an existing absolute working directory")
        rows = self.store.sessions()
        if parent and sum(r["parent"] == scope for r in rows) >= self.children:
            raise PortError("Child session limit reached")
        self.check_name(name, rows)
        if prompt and len(self.tasks) + self.reserved >= self.jobs:
            raise PortError("Concurrent turn limit reached")
        sid = secrets.token_hex(6)
        branch = None
        if worktree:
            branch = "agp/" + sid
            path = self.root / "worktrees" / sid
            path.parent.mkdir(exist_ok=True)
            # A send on an existing session can race with Git. Reserve the
            # job slot before creating anything on disk.
            self.reserved += int(prompt is not None)
            try:
                await git(cwd, "worktree", "add", "-b", branch, str(path), "HEAD")
            finally:
                self.reserved -= int(prompt is not None)
            cwd = path
        session = self.store.create(sid, name, scope, provider, model, cwd, branch)
        if prompt:
            return self.send(session, prompt)
        return session

    async def poll(self, query, timeout):
        if not 0 <= timeout <= LONG_POLL:
            raise PortError(f"timeout must be between 0 and {LONG_POLL}")
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            result, ready = query()
            if ready or timeout == 0 or self.stopping.is_set():
                return result
            try:
                await asyncio.wait_for(
                    self.changed.wait(), deadline - asyncio.get_running_loop().time()
                )
            except asyncio.TimeoutError:
                return query()[0]

    async def cancel(self, ids):
        tasks = [self.tasks[sid] for sid in ids if sid in self.tasks]
        for task in tasks:
            if task not in self.cancelling:
                self.cancelling.add(task)
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.cancelling.difference_update(tasks)

    def owners(self):
        return {
            r["provider"] + ":" + r["native_id"]: r["id"]
            for r in self.store.sessions()
            if r["native_id"]
        }

    async def external(self, op, args):
        if op == "discover":
            rows = await asyncio.to_thread(
                native.scan, args.get("provider"), saved=args.get("all", False)
            )
            owners = self.owners()
            return [r.summary() for r in rows if r.ref not in owners]
        if op == "inspect":
            item = await asyncio.to_thread(native.resolve, args["session"])
            return await asyncio.to_thread(
                native.inspect, item, limit=args.get("limit", 30), after=args.get("after")
            )
        async with self.registry:
            item = native.resolve(args["session"])
            owner = self.owners().get(item.ref)
            if owner:
                if op == "adopt":
                    return self.store.get(owner)
                raise PortError(f"Use managed session {owner}")
            if op == "adopt":
                if item.status != "saved":
                    raise PortError(
                        "Session is open or ownership is uncertain. Release it in the provider first."
                    )
                if not item.summary()["adoptable"]:
                    raise PortError(
                        "Native transcript or original working directory is unavailable"
                    )
                name = args.get("name")
                self.check_name(name, self.store.sessions())
                return self.store.create(
                    secrets.token_hex(6),
                    name,
                    None,
                    item.provider,
                    None,
                    item.cwd,
                    None,
                    native_id=item.native_id,
                )
        if op == "native_send":
            check_prompt(args["prompt"])
            return await control(item, args["prompt"])
        return await control(item)

    async def dispatch(self, op, scope=None, **args):
        if self.stopping.is_set():
            raise PortError("Daemon stopping")
        if op in ("discover", "inspect", "adopt", "native_send", "native_interrupt"):
            if scope is not None:
                raise PortError("Native sessions are only accessible to the operator")
            return await self.external(op, args)
        if op == "new":
            async with self.registry:
                if self.stopping.is_set():
                    raise PortError("Daemon stopping")
                return await self.create(scope, **args)
        if op == "status":
            return {
                "pid": os.getpid(),
                "running": len(self.tasks),
                "home": str(self.root),
                "max_depth": self.depth,
                "max_children": self.children,
                "max_jobs": self.jobs,
            }
        if op == "stop" and scope is None:
            self.stopping.set()
            async with self.registry:
                await self.cancel(list(self.tasks))
            return "Stopped"
        parent = self.ancestor(scope)
        if op == "list":
            rows = self.store.sessions(args.get("all", False))
            if parent:
                visible = descendants(rows, scope) - {scope}
                rows = [r for r in rows if r["id"] in visible]
            return rows

        row = self.store.get(args["session"])
        sid = row["id"]
        if parent and sid not in descendants(self.store.sessions(True), scope) - {scope}:
            raise PortError("Only child sessions and their descendants are accessible")
        if op == "show":
            return row
        if op == "send":
            return self.send(row, args["prompt"])
        if op == "diff":
            return await diff(row["cwd"])
        if op == "wait":
            number = args.get("turn", row["turn"])

            def query():
                turn = self.store.turn(sid, number)
                return turn, turn["status"] != "running"

            return await self.poll(query, args.get("timeout", 0))
        if op == "events":
            after, limit = args.get("after", 0), args.get("limit", 100)
            if (
                not isinstance(limit, int)
                or not 1 <= limit <= 500
                or not isinstance(after, int)
                or after < 0
            ):
                raise PortError("Expected a nonnegative cursor and limit from 1 to 500")

            def events():
                page = self.store.events(sid, after, limit, args.get("tail", False))
                return page, bool(page) or bool(self.store.get(sid)["closed"])

            return await self.poll(events, args.get("timeout", 0))
        if op == "interrupt":
            async with self.registry:
                ids = descendants(self.store.sessions(), sid) if args.get("tree") else {sid}
                await self.cancel(ids)
            return self.store.get(sid)
        if op == "close":
            async with self.registry:
                if sid in self.tasks or any(r["parent"] == sid for r in self.store.sessions()):
                    raise PortError("Interrupt running turns and close child sessions first")
                if not self.store.get(sid)["closed"]:
                    self.store.close(sid)
                    self.notify()
                return self.store.get(sid)
        raise PortError("Unknown operation")

    async def handle(self, directory):
        try:
            try:
                req = json.loads((directory / "in").read_bytes())
                result = await self.dispatch(**req)
                response = frame({"result": result})
            except (PortError, ValueError, TypeError, KeyError, asyncio.TimeoutError) as e:
                response = frame({"error": str(e) or "Invalid request"})
            except Exception:
                logging.getLogger(__name__).exception("Request failed")
                response = frame({"error": "Internal error. Check daemon.log"})
            transport.respond(directory, response)
        except OSError:
            # A client can detach while a wait or worktree creation is pending.
            pass


async def serve(depth, children, jobs):
    os.umask(0o077)
    root = ensure_home()
    with (root / "lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        port = Port(root, depth, children, jobs)
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, port.stopping.set)
        await transport.listen(root, port)
        async with port.registry:
            await port.cancel(list(port.tasks))
        port.store.db.close()


def main():
    parser = argparse.ArgumentParser()
    for name, default in [("depth", 3), ("children", 8), ("jobs", 16)]:
        parser.add_argument(
            "--" + name, type=int, default=int(os.getenv("AGP_MAX_" + name.upper(), default))
        )
    args = parser.parse_args()
    if args.depth < 0 or args.children < 0 or args.jobs < 1:
        parser.error("depth and children must be nonnegative and jobs must be positive")
    asyncio.run(serve(**vars(args)))


if __name__ == "__main__":
    main()
