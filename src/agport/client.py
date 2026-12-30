"""Synchronous SDK. Sending a turn returns immediately unless wait=True."""

import math
import os
import time
from pathlib import Path

from . import session_skills
from .common import LONG_POLL, OVERVIEW_BYTES, PortError, TurnError
from .upgrade import request


class NativeWaitTimeout(TimeoutError):
    """Keep the original dispatch acknowledgement when observation times out."""

    def __init__(self, result):
        hint = f" --turn-id {result['turn_id']}" if result["turn_id"] else ""
        super().__init__(
            f"No matching final reply from {result['session']}{hint}. Inspect before resending."
        )
        self.record = {
            "session": result["session"],
            "turn_id": result["turn_id"],
            "after": result["after"],
            "status": "timeout",
            "error": str(self),
        }


def resolve_paths(op, args, parent):
    """Resolve filesystem arguments on the host running the daemon client."""
    cwd = args.get("cwd")
    if op in ("new", "overview", "search") and (cwd is not None or (op == "new" and not parent)):
        args["cwd"] = str(Path(cwd or ".").expanduser().resolve())
    if op == "adopt" and "skills" in args:
        args["skills"] = session_skills.paths(args["skills"])
    if op != "new" or not args.get("options"):
        return
    options = args["options"] = args["options"].copy()
    if "skills" in options:
        options["skills"] = session_skills.paths(options["skills"], scoped=bool(parent))
    if "add_dirs" in options:
        dirs = options["add_dirs"]
        if not isinstance(dirs, (list, tuple)) or not all(
            isinstance(d, (str, os.PathLike)) for d in dirs
        ):
            raise PortError("add_dirs must be a list of directory paths")
        options["add_dirs"] = [str(Path(d).expanduser().resolve()) for d in dirs]
    for key, label in (("api_key_file", "an API key"), ("mcp_config", "an MCP config")):
        if key in options:
            path = options[key]
            if not isinstance(path, (str, os.PathLike)) or not path:
                raise PortError(f"Expected {label} file path")
            options[key] = str(Path(path).expanduser().absolute())


class Client:
    def __init__(self, *, parent=None, autostart=True, remote=None):
        """Use the local port, or run requests on a [user@]host via system SSH."""
        if remote is not None:
            from .ssh import validate_host

            validate_host(remote)
        self.remote = remote
        self.parent = parent or os.getenv("AGP_PARENT") or None
        self.autostart = autostart and not self.parent

    def call(self, op, **args):
        if self.remote is not None:
            from .ssh import remote_request

            return remote_request(self.remote, op, self.parent, self.autostart, args)
        resolve_paths(op, args, self.parent)
        try:
            return request({"op": op, **args, "scope": self.parent}, self.autostart)
        except OSError as e:
            raise PortError(f"Daemon connection failed: {e}") from e

    def providers(self, *, check=False):
        """Optionally check local CLI versions and sign-in state without sending prompts."""
        rows = self.call("providers", check=check)
        if check and any("ready" not in row for row in rows.values()):
            # Earlier daemons silently ignore extra arguments.
            raise PortError(
                "The running daemon does not support provider checks. "
                "Check agp status and retry after the daemon upgrade."
            )
        return rows

    def create(
        self,
        provider,
        *,
        name=None,
        cwd=None,
        model=None,
        prompt=None,
        worktree=False,
        backend=None,
        effort=None,
        instructions=None,
        skills=None,
        skill_mode=None,
        mcp=None,
        strict_mcp=None,
        allowed_mcp_tools=None,
        denied_mcp_tools=None,
        output_schema=None,
        max_runtime=None,
        max_tokens=None,
        max_cost_usd=None,
        max_session_tokens=None,
        max_session_cost_usd=None,
        max_children=None,
        no_agp_tools=None,
        add_dirs=None,
        endpoint=None,
        base_url=None,
        api_key_env=None,
        api_key_file=None,
        allow_endpoints=None,
        permission_mode=None,
        sandbox=None,
        builtin_tools=None,
        approved_tools=None,
        allowed_tools=None,
        disallowed_tools=None,
        tool_permission=None,
        mcp_config=None,
    ):
        options = {
            "permission_mode": permission_mode,
            "sandbox": sandbox,
            "builtin_tools": builtin_tools,
            "approved_tools": approved_tools,
            "allowed_tools": allowed_tools,
            "disallowed_tools": disallowed_tools,
            "tool_permission": tool_permission,
            "mcp_config": mcp_config,
            "endpoint": endpoint,
            "base_url": base_url,
            "api_key_env": api_key_env,
            "api_key_file": api_key_file,
            "allow_endpoints": allow_endpoints,
            "effort": effort,
            "instructions": instructions,
            "skills": skills,
            "skill_mode": skill_mode,
            "mcp": mcp,
            "strict_mcp": strict_mcp,
            "allowed_mcp_tools": allowed_mcp_tools,
            "denied_mcp_tools": denied_mcp_tools,
            "output_schema": output_schema,
            "max_runtime": max_runtime,
            "max_tokens": max_tokens,
            "max_cost_usd": max_cost_usd,
            "max_session_tokens": max_session_tokens,
            "max_session_cost_usd": max_session_cost_usd,
            "max_children": max_children,
            "no_agp_tools": no_agp_tools,
            "add_dirs": add_dirs,
        }
        options = {k: v for k, v in options.items() if v is not None}
        return self.call(
            "new",
            provider=provider,
            name=name,
            cwd=cwd,
            model=model,
            prompt=prompt,
            worktree=worktree,
            backend=backend,
            **({"options": options} if options else {}),
        )

    def list(self, *, all=False, native=False):
        rows = self.call("list", all=all)
        if native:
            rows.extend(self.discover())
        return rows

    def discover(self, *, provider=None, all=False):
        return self.call("discover", provider=provider, all=all)

    def overview(
        self,
        *,
        managed=False,
        all=False,
        attention=False,
        provider=None,
        cwd=None,
        limit=20,
        offset=0,
        max_bytes=OVERVIEW_BYTES,
    ):
        """Return a bounded page of visible session progress, attention first."""
        return self.call(
            "overview",
            managed=managed,
            all=all,
            attention=attention,
            provider=provider,
            cwd=cwd,
            limit=limit,
            offset=offset,
            max_bytes=max_bytes,
        )

    def report(self, state, summary):
        """Publish a progress update for this managed agent's running turn."""
        return self.call("report", state=state, summary=summary)

    def search(
        self, query, *, provider=None, cwd=None, since=None, open=False, managed=False, limit=20
    ):
        """Find the newest matching prompt or reply in each visible conversation."""
        return self.call(
            "search",
            query=query,
            provider=provider,
            since=since,
            open=open,
            managed=managed,
            cwd=cwd,
            limit=limit,
        )

    def inspect(self, ref, *, after=None, limit=30):
        return self.call("inspect", session=ref, after=after, limit=limit)

    def adopt(
        self,
        ref,
        *,
        name=None,
        backend=None,
        permission_mode=None,
        skills=None,
        skill_mode=None,
        mcp=None,
        strict_mcp=None,
        allowed_mcp_tools=None,
        denied_mcp_tools=None,
    ):
        # Older daemons ignore unknown adoption arguments. Check before
        # recording an owner with fewer restrictions than the caller requested.
        if strict_mcp or allowed_mcp_tools is not None or denied_mcp_tools is not None:
            provider = self.providers().get(ref.partition(":")[0], {})
            target = provider.get("backends", {}).get(backend or provider.get("default"), {})
            if "allowed_mcp_tools" not in target.get("session_options", []):
                raise PortError("MCP controls unavailable. Check the daemon version and backend")
        return self.call(
            "adopt",
            session=ref,
            name=name,
            permission_mode=permission_mode,
            backend=backend,
            skills=skills,
            skill_mode=skill_mode,
            mcp=mcp,
            strict_mcp=strict_mcp,
            allowed_mcp_tools=allowed_mcp_tools,
            denied_mcp_tools=denied_mcp_tools,
        )

    def context(self, session):
        """Read the latest observed token counts without starting a turn."""
        return self.call("context", session=session)

    def compact(self, session, *, instructions=None, wait=False, timeout=None):
        """Start manual compaction as a numbered turn. Claude accepts focus instructions."""
        if ":" in session:
            raise PortError("Compaction requires a managed ID or name. Adopt saved sessions first.")
        if timeout is not None and (not wait or not math.isfinite(timeout) or timeout < 0):
            raise PortError("Compaction timeout requires wait and finite nonnegative seconds")
        row = self.call("compact", session=session, instructions=instructions)
        return self.wait(row["id"], row["turn"], timeout) if wait else row

    def steer(self, session, prompt, *, turn=None):
        """Submit a correction to a running managed turn. Inspect delivery on wait."""
        return self.send(session, prompt, steer=True, turn=turn)

    def queue(self, session, prompt, *, turn=None, effort=None):
        """Reserve a separate follow-up, starting immediately if idle."""
        return self.send(session, prompt, queue=True, turn=turn, effort=effort)

    def send(
        self,
        session,
        prompt,
        *,
        effort=None,
        allow_live=True,
        tmux=False,
        wait=False,
        timeout=None,
        steer=False,
        queue=False,
        new_turn=False,
        turn=None,
    ):
        """Dispatch once. With wait=True collect the resulting managed or external turn."""
        if timeout is not None and (not math.isfinite(timeout) or timeout < 0):
            raise ValueError("timeout must be finite and nonnegative")
        if timeout is not None and not wait:
            allow_live = False
        if sum(map(bool, (steer, queue, new_turn))) > 1:
            raise PortError("Choose only one of --steer, --queue or --new-turn")
        if (steer or queue or new_turn or turn is not None) and (tmux or ":" in session):
            raise PortError("Delivery modes and --turn require a managed session ID or name")
        if steer and effort is not None:
            raise PortError("Cannot change effort during a running turn")
        if new_turn and turn is not None:
            raise PortError("--new-turn requires an idle session. Omit --turn.")
        if effort is not None and (tmux or ":" in session):
            raise PortError("Per-turn effort requires a managed session ID or name")
        if tmux:
            if not allow_live or not session.startswith("claude:"):
                raise PortError("--tmux requires a live claude:ID. Use --wait with --timeout.")
            row = self.call("send_tmux", session=session, prompt=prompt, watch=wait)
        elif ":" in session:
            row = self.call(
                "send_ref", session=session, prompt=prompt, allow_live=allow_live, watch=wait
            )
        else:
            # Distinct operations keep older daemons from ignoring a delivery
            # constraint and starting a prompt with the wrong semantics.
            args = {}
            op = "send"
            if effort is not None:
                op = "send_with_effort"
                args["effort"] = effort
            if turn is not None:
                op = "send_active"
                args["turn"] = turn
            if steer:
                op = "steer"
            elif queue:
                op = "queue"
            elif new_turn:
                op = "send_new_turn"
            row = self.call(op, session=session, prompt=prompt, **args)
        if not wait or row.get("action") == "rejected":
            return row
        if "turn" in row:
            result = self.wait(row["id"], turn=row["turn"], timeout=timeout)
            if "action" in row:
                result["action"] = row["action"]
            if "seq" in row:
                result["seq"] = row["seq"]
            return result
        if "watch" not in row:
            raise PortError(
                "Live dispatch acknowledged by an older daemon. Inspect before retrying."
            )
        anchor = row.pop("watch")
        if row["action"] == "posted":
            anchor["expect"] = prompt
        else:
            anchor["turn_id"] = row["turn_id"]
        try:
            result = self._native_wait(row["id"], timeout, **anchor)
        except NativeWaitTimeout as exc:
            exc.record.update(row)
            raise
        return {**row, **result}

    def native_send(self, ref, prompt):
        return self.call("native_send", session=ref, prompt=prompt)

    def native_interrupt(self, ref):
        return self.call("native_interrupt", session=ref)

    def _native_wait(self, session, timeout, **args):
        deadline = time.monotonic() + timeout if timeout is not None else None
        while True:
            delay = (
                LONG_POLL
                if deadline is None
                else min(LONG_POLL, max(0, deadline - time.monotonic()))
            )
            result = self.call("native_wait", session=session, timeout=delay, **args)
            if result["status"] != "running":
                return result
            session = result["session"]
            if deadline is not None and time.monotonic() >= deadline:
                raise NativeWaitTimeout(result)
            args.pop("next", None)
            for key in ("turn_id", "after", "file_id"):
                args[key] = result[key]
            if "expect" not in args:
                args["busy"] = result["busy"]

    def wait(self, session, turn=None, timeout=None, *, next=False, turn_id=None, after=None):
        """Return a managed turn or observe a provider-prefixed transcript without adopting."""
        if timeout is not None and (not math.isfinite(timeout) or timeout < 0):
            raise ValueError("timeout must be finite and nonnegative")
        if ":" in session:
            if turn is not None:
                raise PortError("--turn is for managed sessions. Use --turn-id for Codex.")
            return self._native_wait(session, timeout, next=next, turn_id=turn_id, after=after)
        if next or turn_id is not None or after is not None:
            raise PortError("--next, --after and --turn-id require a native reference")
        deadline = time.monotonic() + timeout if timeout is not None else None
        while True:
            delay = (
                LONG_POLL
                if deadline is None
                else min(LONG_POLL, max(0, deadline - time.monotonic()))
            )
            args = {"turn": turn} if turn is not None else {}
            result = self.call("wait", session=session, timeout=delay, **args)
            if result["status"] not in ("running", "queued"):
                return result
            session, turn = result["session"], result["turn"]
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError(f"{session} turn {turn} is still {result['status']}")


class Session:
    def __init__(self, ref, *, client=None):
        self.client = client or Client()
        self.id = self.client.call("show", session=ref)["id"]
        self._turn = None

    @classmethod
    def create(cls, provider, *, client=None, **options):
        client = client or Client()
        row = client.create(provider, **options)
        session = cls(row["id"], client=client)
        session._turn = row["turn"] or None
        return session

    @classmethod
    def adopt(
        cls,
        ref,
        *,
        name=None,
        client=None,
        backend=None,
        permission_mode=None,
        skills=None,
        skill_mode=None,
        mcp=None,
        strict_mcp=None,
        allowed_mcp_tools=None,
        denied_mcp_tools=None,
    ):
        client = client or Client()
        row = client.adopt(
            ref,
            name=name,
            backend=backend,
            permission_mode=permission_mode,
            skills=skills,
            skill_mode=skill_mode,
            mcp=mcp,
            strict_mcp=strict_mcp,
            allowed_mcp_tools=allowed_mcp_tools,
            denied_mcp_tools=denied_mcp_tools,
        )
        return cls(row["id"], client=client)

    def spawn(self, provider, **options):
        """Delegate to a child of this session, inheriting its workspace."""
        child_client = Client(parent=self.id, remote=self.client.remote)
        return Session.create(provider, client=child_client, **options)

    def info(self):
        return self.client.call("show", session=self.id)

    def context(self):
        return self.client.context(self.id)

    def compact(self, instructions=None):
        self._turn = self.client.compact(self.id, instructions=instructions)["turn"]
        return self._turn

    def send(self, prompt, *, effort=None, new_turn=False, turn=None):
        """Start, steer or queue. Return the number to wait on."""
        row = self.client.send(self.id, prompt, effort=effort, new_turn=new_turn, turn=turn)
        if row.get("action") == "rejected":
            raise PortError(row["error"])
        self._turn = row["turn"]
        return self._turn

    def steer(self, prompt, *, turn=None):
        """Correct the running prompt without starting another AGP turn."""
        row = self.client.steer(self.id, prompt, turn=turn)
        self._turn = row["turn"]
        return row

    def queue(self, prompt, *, turn=None, effort=None):
        """Queue a follow-up. wait() on this handle now targets its reserved turn."""
        row = self.client.queue(self.id, prompt, turn=turn, effort=effort)
        self._turn = row["turn"]
        return row

    def wait(self, timeout=None, *, turn=None):
        """Wait for this handle's last send, or the latest turn for a fresh handle."""
        result = self.client.wait(self.id, self._turn if turn is None else turn, timeout)
        if result["status"] != "completed":
            raise TurnError(result)
        return result["answer"]

    def events(self, *, after=0, follow=False, detail="summary"):
        """Yield journal entries. With follow=True stay attached across turns until close."""
        while True:
            page = self.client.call(
                "events",
                session=self.id,
                after=after,
                timeout=LONG_POLL if follow else 0,
                detail=detail,
            )
            for event in page:
                yield event
                after = event["seq"]
                if event["kind"] == "closed":
                    return
            if not page and (not follow or self.info()["closed"]):
                return

    def diff(self):
        return self.client.call("diff", session=self.id)

    def interrupt(self, *, tree=False):
        return self.client.call("interrupt", session=self.id, tree=tree)

    def close(self):
        return self.client.call("close", session=self.id)
