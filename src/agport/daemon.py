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
import time
from pathlib import Path

from . import (
    __version__,
    budgets,
    claude_live,
    context,
    journal,
    mcp_registry,
    native,
    native_wait,
    permissions,
    providers,
    session_skills,
    transport,
    upgrade,
)
from .adapters import ADAPTERS
from .common import (
    LONG_POLL,
    PortError,
    ProviderInterrupted,
    can_steer,
    capabilities,
    ensure_home,
    frame,
    select_backend,
)
from .config import host
from .control import control
from .endpoints import Endpoints
from .options import check_effort, validate_answer, validate_options
from .overview import overview, report
from .readiness import check_providers
from .search import search
from .steering import Steering
from .store import Store


async def git(cwd, *args, env):
    try:
        proc = await asyncio.create_subprocess_exec(
            "git",
            "-C",
            str(cwd),
            *args,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=dict(env, GIT_TERMINAL_PROMPT="0"),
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


async def diff(cwd, env):
    status = await git(cwd, "status", "--short", env=env)
    patch = await git(cwd, "diff", "--no-ext-diff", "--no-textconv", "HEAD", env=env)
    data = status + patch
    return data[:250000] + ("\n[truncated]" if len(data) > 250000 else "")


def check_prompt(prompt, backend=None, provider=None):
    if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 250000:
        raise PortError("Expected a nonempty prompt of at most 250000 characters")
    if (
        provider == "agy"
        and backend == "exec"
        and ("\0" in prompt or len(prompt.encode()) >= 131072)
    ):
        raise PortError(
            "agy exec prompts must be smaller than 128 KiB and contain no NUL. Use protocol for larger prompts."
        )
    if backend == "pty":
        if any((ord(c) < 32 and c not in "\t\n\r") or c == "\x7f" for c in prompt):
            raise PortError("PTY prompts cannot contain terminal control characters")
        # A cold start uses a positional argument, subject to the OS argument limit.
        if len(prompt.encode()) >= 131072:
            raise PortError(
                "PTY prompts must be smaller than 128 KiB. Use protocol for larger prompts."
            )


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
        self.journal_limits = journal.Limits.from_env()
        self.endpoints = Endpoints(root, self.store.key_references())
        self.depth, self.children, self.jobs = depth, children, jobs
        self.tasks = {}
        self.meters = {}
        self.channels = {}
        self.workers = {}
        self.retiring = set()
        self.reserved = 0
        self.changed = asyncio.Event()
        self.stopping = asyncio.Event()
        self.registry = asyncio.Lock()
        self.cancelling = set()
        self.posting = set()
        self.provider_check = None

    def notify(self):
        self.changed.set()
        self.changed = asyncio.Event()

    def record(self, sid, number, kind, text, *, data=None):
        if not isinstance(text, str) or len(text) > 500000:
            raise PortError("Invalid or oversized provider output")
        if (
            kind not in ("usage", "permission")
            and not kind.startswith("steer_")
            and (worker := self.workers.get(sid))
        ):
            text = worker.endpoint.redact(text)
        if kind == "native":
            previous = self.store.get(sid)["native_id"]
            if previous and previous != text:
                raise PortError("Provider returned a different session ID on resume")
        visibility = (
            "summary" if self.journal_limits.turn and kind in ("tool", "tool_output") else None
        )
        seq = self.store.emit(sid, number, kind, text, visibility=visibility, data=data)
        self.notify()
        return seq

    def describe(self, row):
        worker = self.workers.get(row["id"])
        return {**row, "pid": worker.pid if worker else None}

    def stop_over_budget(self, owner, source, error):
        # A session limit covers the entire subtree. Cancel only active
        # participants, leaving other trees and idle sessions alone.
        for sid, meter in self.meters.items():
            if sid != source and owner in meter.owners and not meter.failure:
                meter.failure = error
                task = self.tasks[sid]
                if task not in self.cancelling:
                    self.cancelling.add(task)
                    task.cancel()
                    task.add_done_callback(self.cancelling.discard)

    async def release(self, sid):
        worker = self.workers.pop(sid, None)
        if worker:
            self.retiring.add(sid)
            try:
                await worker.close()
            finally:
                self.retiring.discard(sid)

    async def shutdown(self):
        await self.cancel(list(self.tasks))
        await asyncio.gather(*(self.release(sid) for sid in list(self.workers)))

    async def run_turn(self, session, number, prompt, meter=None):
        sid = session["id"]
        if session.get("skills") and not session_skills.native(session):
            # Use each provider's persistent instruction channel. The user's
            # prompt and saved instructions stay unchanged across resumes.
            guidance = session_skills.instructions(
                session["skills"], delegate=session.get("max_children") != 0
            )
            if session.get("instructions"):
                guidance += "\n\n" + session["instructions"]
            session = {**session, "instructions": guidance}
        compact = session["operation"] == "compact"
        requested = session.get("permission_mode")
        track_mode = requested in permissions.TRACKED
        observed = None
        sandbox_denied = False

        def emit(kind, text, *, data=None):
            nonlocal observed, sandbox_denied
            if (
                kind == "denied"
                and session["provider"] == "codex"
                and text == permissions.SANDBOX_DENIED
            ):
                sandbox_denied = True
            if kind == "permission":
                if not track_mode or not text or observed == text:
                    return
                observed = text
                worker.permission = text
                text = json.dumps(text)
            if kind == "context":
                self.store.measure(sid, number, text)
                return
            self.record(sid, number, kind, text, data=data)

        if session["provider"] == "echo":
            emit("message", prompt)
            return prompt
        if meter:
            available = meter.available()
            if "cost_usd" in available:
                # Claude applies its USD cap per process. Launch a fresh
                # process for each capped turn, resuming the same native ID.
                session = {**session, "turn_budget_usd": format(available["cost_usd"], "f")}
        try:
            endpoint = self.endpoints.for_session(session, lookup=self.store.get)
            endpoint.require_key()
        except PortError:
            await self.release(sid)
            raise
        if sid in self.workers and not self.workers[sid].reusable(session, endpoint):
            await self.release(sid)
        worker = self.workers.pop(sid, None)
        if worker is None:
            if (
                session["provider"] == "codex"
                and (session["backend"] == "protocol" or session_skills.native(session))
                and session["native_id"]
                and not session.get("effort")
            ):
                session = {**session, **self.store.effort_default(sid)}
            # Keep resident processes bounded. Active workers never get evicted.
            if len(self.workers) >= self.jobs:
                idle = next(key for key in self.workers if key not in self.tasks)
                await self.release(idle)
            worker = providers.Worker(endpoint)
            if session["native_id"] and session["provider"] == "agy":
                worker.totals = self.store.usage_totals(sid)
        self.workers[sid] = worker
        keep = False
        try:
            started = time.time()
            if session["backend"] == "protocol" and worker.permission:
                # Persistent protocols may only announce the policy at initialization.
                emit("permission", worker.permission)
            channel = self.channels.get(sid)
            events = journal.TurnJournal(
                self.store, session, number, endpoint, self.journal_limits, emit, self.notify, meter
            )
            if meter and meter.owners:
                self.store.charge(sid, number, None, None)
            try:
                answer = await worker.run(session, prompt, events, channel)
            finally:
                events.finish()
            if meter:
                meter.verify()
            if not isinstance(answer, str) or len(answer) > 500000:
                raise PortError("Invalid or oversized provider answer")
            answer = endpoint.redact(answer)
            # PTYs have no usage events. Codex exec reports cumulative usage,
            # so use the latest token_count in the provider's own transcript.
            # A sandbox denial can also hide the host error from the event stream.
            if (
                sandbox_denied
                or session["backend"] == "pty"
                or (
                    session["backend"] == "exec"
                    and session["provider"] == "codex"
                    and not worker.codex
                )
            ):
                native_id = self.store.get(sid)["native_id"]
                metadata = await asyncio.to_thread(
                    context.turn_metadata,
                    session["provider"],
                    native_id,
                    started,
                    requested=requested,
                )
                if metadata.usage and not worker.codex:
                    emit("context", metadata.usage)
                if not observed:
                    emit("permission", metadata.permission)
                if metadata.sandbox_error:
                    raise PortError(metadata.sandbox_error)
            if not compact and (schema := session.get("output_schema")):
                await asyncio.to_thread(validate_answer, schema, answer)
            keep = (
                session["backend"] != "exec"
                and "turn_budget_usd" not in session
                and not (channel and channel.unconfirmed)
                and worker.pid is not None
                and not (
                    compact and session["provider"] == "claude" and session.get("output_schema")
                )
            )
            return answer
        except ProviderInterrupted:
            raise
        except Exception as exc:  # noqa: BLE001 - even malformed responses may echo credentials
            raise PortError(endpoint.redact(str(exc) or type(exc).__name__)) from None
        finally:
            if not keep:
                await self.release(sid)

    async def drive(self, session, number, prompt):
        sid = session["id"]
        runtime = session.get("max_runtime")
        expired = False
        task = asyncio.current_task()

        def expire():
            nonlocal expired
            expired = True
            if channel := self.channels.get(sid):
                channel.close()
            task.cancel()

        timer = asyncio.get_running_loop().call_later(runtime, expire) if runtime else None
        completed = False
        meter = self.meters.get(sid)
        try:
            answer = await self.run_turn(session, number, prompt, meter)
            if meter and meter.failure:
                raise budgets.BudgetExceeded(meter.failure)
            if expired:
                raise asyncio.CancelledError
            self.store.finish(sid, number, "completed", answer=answer)
            completed = True
        except (asyncio.CancelledError, ProviderInterrupted):
            error = f"Maximum runtime exceeded ({runtime}s)" if expired else "Turn interrupted"
            if meter and meter.failure:
                self.store.finish(sid, number, "failed", error=meter.failure)
            else:
                self.store.finish(sid, number, "interrupted", error=error)
        except Exception as e:  # noqa: BLE001 - malformed provider replies fail only this turn
            error = (meter and meter.failure) or str(e) or type(e).__name__
            self.store.finish(sid, number, "failed", error=error[:4096])
        finally:
            self.meters.pop(sid, None)
            if timer:
                timer.cancel()
            if channel := self.channels.pop(sid, None):
                channel.close()
            if queued := self.store.next_queued(sid):
                if completed and not self.stopping.is_set() and queued["turn"] == number + 1:
                    # Hand the current job slot to the next turn without yielding.
                    # Re-read native ID, endpoint and settings after the previous run.
                    self.tasks.pop(sid)
                    try:
                        self.send(self.store.get(sid), queued["prompt"], effort=queued["effort"])
                    except PortError as exc:
                        self.store.cancel_queue(sid, f"Queued turn could not start: {exc}")
                else:
                    self.store.cancel_queue(sid, f"Queue interrupted after turn {number}")
            self.notify()

    def check_capacity(self):
        if len(self.tasks) + self.reserved >= self.jobs:
            raise PortError("Concurrent turn limit reached")

    def compact(self, session, instructions=None):
        if (
            session["provider"] == "echo"
            or not ADAPTERS[session["provider"]].compact
            or session["backend"] == "pty"
        ):
            raise PortError(
                "Compaction requires a managed Codex or Claude exec or protocol session"
            )
        if not session["native_id"]:
            raise PortError("No conversation to compact. Complete a turn first.")
        prompt = "/compact"
        if instructions is not None:
            if session["provider"] != "claude":
                raise PortError("Compaction instructions are supported only by Claude")
            check_prompt(instructions)
            prompt += " " + instructions
        return self.send(session, prompt, operation="compact")

    def send(self, session, prompt, *, source=None, effort=None, operation="send", queue=False):
        check_prompt(prompt, session["backend"], session["provider"])
        # A saved or adopted session may outlive the daemon that granted bypass.
        permissions.check_bypass(session)
        session = {**session, "operation": operation}
        if effort is not None:
            if session["backend"] == "pty" or session["provider"] == "echo":
                raise PortError("Per-turn effort requires an exec or protocol coding session")
            check_effort(session["provider"], effort)
            session = {**session, "turn_effort": effort}
        sid, number = session["id"], session["turn"] + 1
        if session["closed"]:
            raise PortError("Session closed")
        meter = None
        if budgets.enabled(session):
            meter = budgets.Meter(self.store, session, number, self.stop_over_budget)
            meter.available()
        if queue:
            if session["status"] != "running" or session["provider"] == "echo":
                raise PortError("Queue requires a running managed coding session")
            pending = session.get("queued", 0)
            if pending >= 32:
                raise PortError("Session already has 32 queued turns")
            number += pending
            self.store.enqueue(sid, number, prompt, effort)
            self.notify()
            return {"id": sid, "turn": number, "action": "queued"}
        if sid in self.retiring:
            raise PortError("Provider process is stopping. Retry after it exits.")
        if session["status"] == "running":
            raise PortError("Turn already running. Wait, interrupt or use --queue.")
        self.check_capacity()
        if (
            session["native_id"]
            and (source or self.store.adopted(sid))
            and not self.describe(session)["pid"]
        ):
            item = source or native.resolve(session["provider"] + ":" + session["native_id"])
            if item.status != "saved" or item.cwd != session["cwd"]:
                raise PortError("Native session is open, unverifiable or has changed workspace")
        self.store.start(
            sid,
            number,
            prompt,
            effort=effort or session.get("effort"),
            operation=operation,
            permission_mode=session.get("permission_mode"),
        )
        if operation == "send" and can_steer(session["provider"], session["backend"]):
            self.channels[sid] = Steering(lambda kind, text: self.record(sid, number, kind, text))
        if meter:
            self.meters[sid] = meter
        task = asyncio.create_task(self.drive(session, number, prompt))
        self.tasks[sid] = task

        def done(finished):
            if self.tasks.get(sid) is finished:
                self.tasks.pop(sid)
            # Cancellation between create_task and the coroutine's first instruction.
            if finished.cancelled() and self.store.turn(sid, number)["status"] == "running":
                self.meters.pop(sid, None)
                if channel := self.channels.pop(sid, None):
                    channel.close()
                if meter and meter.failure:
                    self.store.finish(sid, number, "failed", error=meter.failure)
                else:
                    self.store.finish(sid, number, "interrupted", error="Turn interrupted")
                self.store.cancel_queue(sid, f"Queue interrupted after turn {number}")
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
        self,
        scope,
        provider,
        cwd=None,
        name=None,
        prompt=None,
        model=None,
        worktree=False,
        backend=None,
        options=None,
    ):
        backend = select_backend(provider, backend)
        if model is not None and (
            not isinstance(model, str) or not re.fullmatch(r"[a-zA-Z0-9][\w.:/-]{0,127}", model)
        ):
            raise PortError("Invalid model")
        if prompt is not None:
            check_prompt(prompt, backend, provider)
        parent = self.ancestor(scope)
        if options is not None and not isinstance(options, dict):
            raise PortError("Expected a session options object")
        options = await validate_options(provider, backend, parent, self.children, options or {})
        if provider != "echo":
            self.endpoints.validate(provider, options, parent)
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
        if parent and sum(r["parent"] == scope for r in rows) >= min(
            self.children, parent.get("max_children", self.children)
        ):
            raise PortError("Child session limit reached")
        self.check_name(name, rows)
        if parent and budgets.enabled(parent):
            # Reject an exhausted subtree before creating a session or worktree.
            budgets.Meter(self.store, parent, parent["turn"]).available()
        if prompt:
            self.check_capacity()
        sid = secrets.token_hex(6)
        branch = None
        if worktree:
            if provider == "echo":
                self.endpoints.read()
            branch = "agp/" + sid
            path = self.root / "worktrees" / sid
            path.parent.mkdir(exist_ok=True)
            # A send on an existing session can race with Git. Reserve the
            # job slot before creating anything on disk.
            self.reserved += int(prompt is not None)
            try:
                await git(
                    cwd,
                    "worktree",
                    "add",
                    "-b",
                    branch,
                    str(path),
                    "HEAD",
                    env=self.endpoints.environment(),
                )
            finally:
                self.reserved -= int(prompt is not None)
            cwd = path
        session = self.store.create(
            sid, name, scope, provider, model, cwd, branch, backend=backend, options=options
        )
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
        for sid in ids:
            if channel := self.channels.get(sid):
                channel.close()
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

    def adopt(self, item, *, name=None, backend=None, options=None):
        if item.status != "saved":
            raise PortError(
                "Session is open or ownership is uncertain. Release it in the provider first."
            )
        if not item.summary()["adoptable"]:
            raise PortError("Native transcript or original working directory is unavailable")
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
            backend=backend,
            options=options,
        )

    async def external(self, op, args):
        if op == "context":
            item = await asyncio.to_thread(native.resolve, args["session"])
            usage = await asyncio.to_thread(context.transcript, item)
            return context.report(item.ref, usage)
        if op == "native_wait":
            return await native_wait.wait(**args)
        if op == "discover":
            rows = await asyncio.to_thread(
                native.scan, args.get("provider"), saved=args.get("all", False)
            )
            owners = self.owners()

            def summaries():
                result = []
                for item in rows:
                    if item.ref in owners:
                        continue
                    record = item.summary()
                    if item.status == "open" and (usage := context.transcript(item)):
                        record["context"] = usage
                    result.append(record)
                return result

            return await asyncio.to_thread(summaries)
        if op == "inspect":
            item = await asyncio.to_thread(native.resolve, args["session"])
            return await asyncio.to_thread(
                native.inspect, item, limit=args.get("limit", 30), after=args.get("after")
            )
        options = None
        if op == "adopt" and (args.get("skills") is not None or args.get("skill_mode") is not None):
            options = await asyncio.to_thread(
                session_skills.settings, args.get("skills"), args.get("skill_mode")
            )
        # Decide once under the same lock as explicit adoption and close. A failed
        # live request may already have reached Codex. Never retry it as a resume.
        async with self.registry:
            if self.stopping.is_set():
                raise PortError("Daemon stopping")
            item = native.resolve(args["session"])
            owner = self.owners().get(item.ref)
            if item.ref in self.posting:
                raise PortError("A live message to this session is already in progress")
            if op == "adopt":
                keys = (
                    "permission_mode",
                    "strict_mcp",
                    "mcp",
                    "allowed_mcp_tools",
                    "denied_mcp_tools",
                )
                mode = args.get("permission_mode")
                validated = await validate_options(
                    item.provider,
                    select_backend(item.provider, args.get("backend")),
                    None,
                    self.children,
                    {k: args.get(k) for k in keys},
                )
                if "mcp" in validated:
                    _, registry = self.endpoints.read()
                    selected = mcp_registry.select(registry, validated["mcp"])
                    mcp_registry.restrict(selected, validated)
                    validated["mcp"] = list(selected)
                options = {**(options or {}), **validated}
                if owner:
                    row = self.store.get(owner)
                    if mode is not None and mode != row.get("permission_mode"):
                        raise PortError("Existing session uses a different permission_mode")
                    if args.get("backend") not in (None, row["backend"]):
                        raise PortError("Existing session uses a different backend")
                    if args.get("mcp") is not None and options["mcp"] != row.get("mcp", []):
                        raise PortError("Existing session uses different MCP servers")
                    for key in ("strict_mcp", "allowed_mcp_tools", "denied_mcp_tools"):
                        if args.get(key) is not None and options.get(key) != row.get(key):
                            raise PortError(f"Existing session uses different {key}")
                    if args.get("skills") is not None and options.get("skills", []) != row.get(
                        "skills", []
                    ):
                        raise PortError("Existing session uses different skills")
                    if args.get("skill_mode") not in (None, row.get("skill_mode", "mcp")):
                        raise PortError("Existing session uses a different skill_mode")
                    return row
                return self.adopt(
                    item, name=args.get("name"), backend=args.get("backend"), options=options
                )
            if op == "send_ref":
                if owner:
                    return self.send(self.store.get(owner), args["prompt"], source=item)
                if item.status == "saved":
                    # Reject invalid or unschedulable work before registering a session.
                    check_prompt(args["prompt"])
                    self.check_capacity()
                    return self.send(self.adopt(item), args["prompt"], source=item)
                if item.status != "open":
                    raise PortError(
                        "Native session ownership is unverified. Check the original client."
                    )
                if not args.get("allow_live", True):
                    raise PortError(
                        "Live dispatch disabled. Use --wait with --timeout or agp inspect --follow."
                    )
            elif owner:
                raise PortError(f"Use managed session {owner}")
            if item.provider == "agy":
                raise PortError("Antigravity session is open. Exit it before resuming with AGP.")
            if op != "native_interrupt":
                check_prompt(args["prompt"])
            anchor = native_wait.capture(item) if args.get("watch") else None
            post = op == "send_tmux" or (item.provider == "claude" and op != "native_interrupt")
            if post:
                self.posting.add(item.ref)
        if post:
            try:
                result = await asyncio.to_thread(
                    claude_live.send, item, args["prompt"], tmux=op == "send_tmux"
                )
            finally:
                self.posting.discard(item.ref)
        else:
            result = await control(item, args["prompt"] if op != "native_interrupt" else None)
        if anchor is not None:
            result["watch"] = anchor
        return result

    async def dispatch(self, op, scope=None, **args):
        if self.stopping.is_set():
            raise PortError("Daemon stopping")
        if op == "providers":
            check = args.get("check", False)
            if not isinstance(check, bool):
                raise PortError("Expected a boolean for check")
            if not check:
                return capabilities()
            # Share simultaneous probes, but never cache a previous login state.
            if self.provider_check is None or self.provider_check.done():
                self.provider_check = asyncio.create_task(check_providers(self.endpoints))
            return await self.provider_check
        if (op == "context" and ":" in args["session"]) or op in (
            "discover",
            "inspect",
            "adopt",
            "send_ref",
            "send_tmux",
            "native_send",
            "native_interrupt",
            "native_wait",
        ):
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
                "daemon_version": __version__,
                "pid": os.getpid(),
                "running": len(self.tasks),
                "processes": sum(worker.pid is not None for worker in self.workers.values()),
                "home": str(self.root),
                "max_depth": self.depth,
                "max_children": self.children,
                "max_jobs": self.jobs,
            }
        if op == "retire" and scope is None:
            # Check and stop accepting work in the same event-loop turn. An
            # operator's earlier status snapshot alone cannot establish idleness.
            if (
                args["pid"] != os.getpid()
                or not upgrade.newer(args["client_version"], __version__)
                or self.tasks
                or self.registry.locked()
                or self.reserved
                or self.retiring
                or self.cancelling
                or self.posting
            ):
                return False
            self.stopping.set()
            return True
        if op == "stop" and scope is None:
            self.stopping.set()
            async with self.registry:
                await self.shutdown()
            return "Stopped"
        parent = self.ancestor(scope)
        if op == "read_skill":
            if not parent or session_skills.native(parent):
                raise PortError("read_skill requires a managed session using MCP skills")
            return await asyncio.to_thread(session_skills.read, parent.get("skills", []), **args)
        if op == "report":
            return report(self, parent, **args)
        if op in ("list", "search", "overview"):
            rows = self.store.sessions(op == "search" or args.pop("all", False))
            if parent:
                visible = descendants(rows, scope) - {scope}
                rows = [r for r in rows if r["id"] in visible]
                args["managed"] = True
            if op == "search":
                return await asyncio.to_thread(search, self.root / "port.db", rows, **args)
            await context.fill_missing(rows)
            if op == "overview":
                return await overview(self.store, rows, **args)
            return [self.describe(row) for row in rows]

        row = self.store.get(args["session"])
        sid = row["id"]
        if parent and sid not in descendants(self.store.sessions(True), scope) - {scope}:
            raise PortError("Only child sessions and their descendants are accessible")
        if op in ("show", "context"):
            if "context" not in row and row["native_id"] and not row["closed"]:
                usage = await asyncio.to_thread(context.lookup, row["provider"], row["native_id"])
                row = self.store.get(sid)
                if usage and "context" not in row:
                    row["context"] = usage
            if op == "context":
                return context.report(sid, row.get("context"))
            if budgets.enabled(row):
                meter = budgets.Meter(self.store, row, row["turn"])
                if budget := meter.summary():
                    row["budget"] = budget
            return self.describe(row)
        if op == "compact":
            return self.compact(row, args.get("instructions"))
        if op == "terminal":
            if parent:
                raise PortError("Only the operator can attach interactively")
            worker = self.workers.get(sid)
            if not worker or not worker.terminal or row["status"] != "running":
                raise PortError("Interactive attachment requires a running PTY turn")
            return worker.terminal.exchange(row["turn"], args)
        if op in ("send", "send_with_effort", "send_new_turn", "send_active", "steer", "queue"):
            if row["closed"]:
                raise PortError("Session closed")
            running = row["status"] == "running"
            if args.get("turn") is not None and (
                not running or type(args["turn"]) is not int or args["turn"] != row["turn"]
            ):
                raise PortError("Active turn changed. No message sent.")
            effort = args.get("effort")
            if op == "queue" and row["provider"] == "echo":
                raise PortError("Queue requires a managed coding session")
            if op != "steer" and (not running or op == "send_new_turn"):
                return {**self.send(row, args["prompt"], effort=effort), "action": "started"}
            # Decide once against the current turn. Never enqueue on an ambiguous
            # provider response, which could apply the same instruction twice.
            channel = self.channels.get(sid)
            if op != "steer" and (
                op == "queue" or effort is not None or not channel or channel.closed
            ):
                return self.send(row, args["prompt"], effort=effort, queue=True)
            if not can_steer(row["provider"], row["backend"]):
                raise PortError("Backend cannot steer. Use --queue for a follow-up.")
            if not running or not channel:
                raise PortError("Steering requires a running managed prompt turn")
            check_prompt(args["prompt"], row["backend"], row["provider"])
            result = await channel.submit(args["prompt"])
            return {"id": sid, "turn": row["turn"], **result}
        if op == "diff":
            self.endpoints.read()
            return await diff(row["cwd"], self.endpoints.environment())
        if op == "wait":
            number = args.get("turn", row["turn"])

            def query():
                turn = self.store.turn(sid, number)
                if (
                    row.get("output_schema")
                    and turn["status"] == "completed"
                    and turn.get("operation") != "compact"
                ):
                    turn["output"] = json.loads(turn["answer"])
                return turn, turn["status"] not in ("running", "queued")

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
                page = self.store.events(
                    sid, after, limit, args.get("tail", False), args.get("detail", "summary")
                )
                return page, bool(page) or bool(self.store.get(sid)["closed"])

            return await self.poll(events, args.get("timeout", 0))
        if op == "interrupt":
            async with self.registry:
                if "turn" in args and self.store.get(sid)["turn"] != args["turn"]:
                    raise PortError("Turn changed before interruption")
                ids = descendants(self.store.sessions(), sid) if args.get("tree") else {sid}
                await self.cancel(ids)
            return self.store.get(sid)
        if op == "close":
            async with self.registry:
                if sid in self.tasks or any(r["parent"] == sid for r in self.store.sessions()):
                    raise PortError("Interrupt running turns and close child sessions first")
                if not self.store.get(sid)["closed"]:
                    self.store.close(sid)
                    await self.release(sid)
                    self.notify()
                return self.store.get(sid)
        raise PortError("Unknown operation")

    async def handle(self, directory):
        try:
            try:
                req = json.loads((directory / "in").read_bytes())
                result = await self.dispatch(**req)
                if isinstance(result, dict) and "base_url" in result:
                    result = {**result, "base_url": host(result["base_url"])}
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
            await port.shutdown()
        port.store.db.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--upgrade-from", type=int, help=argparse.SUPPRESS)
    for name, default in [("depth", 3), ("children", 8), ("jobs", 16)]:
        parser.add_argument(
            "--" + name, type=int, default=int(os.getenv("AGP_MAX_" + name.upper(), default))
        )
    args = parser.parse_args()
    pid = vars(args).pop("upgrade_from")
    if pid is not None:
        return upgrade.upgrade_when_idle(pid)
    if args.depth < 0 or args.children < 0 or args.jobs < 1:
        parser.error("depth and children must be nonnegative and jobs must be positive")
    asyncio.run(serve(**vars(args)))


if __name__ == "__main__":
    main()
