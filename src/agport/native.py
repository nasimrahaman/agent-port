"""Read-only discovery and transcript projection for local provider sessions."""

import fcntl
import json
import os
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .adapters import ADAPTERS
from .common import PortError

UUID = re.compile(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}")
MAX_LINE = 4 * 1024 * 1024


def provider_home(provider):
    if provider == "agy":
        return Path.home() / ".gemini" / "antigravity-cli"
    var, default = {
        "claude": ("CLAUDE_CONFIG_DIR", "~/.claude"),
        "codex": ("CODEX_HOME", "~/.codex"),
    }[provider]
    return Path(os.environ.get(var) or default).expanduser().resolve()


@dataclass(frozen=True)
class ClaudePeer:
    """Private registration details. Never expose socket paths in session listings."""

    pid: int
    inbox: str | None
    tmux: str | None


@dataclass
class Native:
    provider: str
    native_id: str
    cwd: str
    updated: float
    path: Path | None = None
    status: str = "saved"
    state: str | None = None
    kind: str | None = None
    paginated: bool = False
    peer: ClaudePeer | None = None

    @property
    def ref(self):
        return f"{self.provider}:{self.native_id}"

    def summary(self):
        row = {
            "id": self.ref,
            "provider": self.provider,
            "native_id": self.native_id,
            "status": self.status,
            "provider_state": self.state,
            "kind": self.kind,
            "cwd": self.cwd,
            "updated": self.updated,
            "has_history": self.path is not None,
            "adoptable": self.status == "saved"
            and self.path is not None
            and Path(self.cwd).is_dir(),
        }
        if self.provider == "claude":
            row["live_transports"] = []
            if self.status == "open" and self.peer:
                if self.peer.inbox:
                    row["live_transports"].append("inbox")
                if self.peer.tmux and self.kind == "interactive":
                    row["live_transports"].append("tmux")
        return row


def records(stream, *, candidate=None):
    """Yield byte boundaries and decoded rows. Leave partial lines for the next poll."""
    while raw := stream.readline(MAX_LINE):
        if not raw.endswith(b"\n"):
            if len(raw) < MAX_LINE:
                return
            while raw and not raw.endswith(b"\n"):
                raw = stream.readline(MAX_LINE)
            continue
        if candidate is not None and not candidate(raw):
            continue
        try:
            row = json.loads(raw)
        except (ValueError, RecursionError):
            continue
        if isinstance(row, dict):
            end = stream.tell()
            yield end - len(raw), end, row


def metadata(path, provider, sid):
    with path.open("rb") as stream:
        for _, offset, row in records(stream):
            if provider == "codex":
                if row.get("type") != "session_meta":
                    return None
                data = row.get("payload")
                if not isinstance(data, dict) or data.get("id") != sid:
                    return None
            else:
                if row.get("sessionId", sid) != sid:
                    return None
                data = row
            cwd = data.get("cwd")
            if isinstance(cwd, str) and os.path.isabs(cwd) and "\x00" not in cwd:
                return Native(
                    provider,
                    sid,
                    cwd,
                    path.stat().st_mtime,
                    path,
                    paginated=data.get("history_mode") == "paginated",
                )
            if offset >= MAX_LINE:
                break
    return None


def claude_live(root):
    for path in (root / "sessions").glob("*.json"):
        try:
            if path.is_symlink() or path.stat().st_size > 256000:
                continue
            data = json.loads(path.read_bytes())
            sid, pid = data["sessionId"], int(data["pid"])
            if not UUID.fullmatch(sid) or pid <= 0 or path.stem != str(pid):
                continue
            # A PID alone can belong to a newer, unrelated process. Hidden
            # processes (e.g. a different PID namespace) cannot be ruled out.
            status = "unverified"
            try:
                os.kill(pid, 0)
                status = "open"
                ticks = data.get("procStart")
                if ticks and Path("/proc/self/stat").exists():
                    stat = Path(f"/proc/{pid}/stat").read_text()
                    if stat.rsplit(") ", 1)[1].split()[19] != str(ticks):
                        continue
            except OSError:
                status = "unverified"
            inbox, tmux = data.get("messagingSocketPath"), data.get("tmux")
            yield Native(
                "claude",
                sid,
                str(data.get("cwd", "")),
                path.stat().st_mtime,
                status=status,
                state=data.get("status"),
                kind=data.get("kind"),
                peer=ClaudePeer(
                    pid,
                    inbox if isinstance(inbox, str) and data.get("peerProtocol", 1) == 1 else None,
                    tmux if isinstance(tmux, str) else None,
                ),
            )
        except (KeyError, IndexError, ValueError, TypeError, OSError, OverflowError):
            continue


def codex_live(root):
    # Existence and mtime of a writer-lock file say nothing about ownership.
    for path in (root / "thread-writer-locks").glob("*.lock"):
        if not UUID.fullmatch(path.stem) or path.is_symlink():
            continue
        try:
            with path.open("rb") as stream:
                fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except FileNotFoundError:
            continue
        except OSError as exc:
            status = "open" if isinstance(exc, BlockingIOError) else "unverified"
            yield Native("codex", path.stem, "", 0, status=status, kind="writer")


def scan(provider=None, *, saved=False, prefix="", ids=None):
    """Merge native registrations with saved transcripts, keyed by provider and UUID."""
    if provider is not None and provider not in ADAPTERS:
        raise PortError(f"Expected a native provider from {', '.join(ADAPTERS)}")
    result = []
    for name in [provider] if provider else ADAPTERS:
        root = provider_home(name)
        if name == "agy":
            from . import agy_native

            result.extend(agy_native.scan(root, saved, prefix, ids))
            continue
        live = claude_live(root) if name == "claude" else codex_live(root)
        rows = {}
        for row in live:
            if not row.native_id.startswith(prefix) or (
                ids is not None and row.native_id not in ids
            ):
                continue
            if row.native_id in rows:
                # Never choose a writer based on directory iteration order.
                row.status, row.peer = "unverified", None
            rows[row.native_id] = row
        base = root / ("projects" if name == "claude" else "sessions")
        glob = "*/*.jsonl" if name == "claude" else "**/rollout-*.jsonl"
        if UUID.fullmatch(prefix):
            glob = f"*/{prefix}.jsonl" if name == "claude" else f"**/rollout-*{prefix}.jsonl"
        for path in base.glob(glob):
            sid = path.stem if name == "claude" else path.stem[-36:]
            if (
                not sid.startswith(prefix)
                or (ids is not None and sid not in ids)
                or not UUID.fullmatch(sid)
                or (not saved and sid not in rows)
            ):
                continue
            try:
                if (
                    path.is_symlink()
                    or not path.resolve().is_relative_to(root)
                    or not path.is_file()
                ):
                    continue
                item = metadata(path, name, sid)
            except OSError:
                continue
            if not item:
                continue
            previous = rows.get(sid)
            if previous:
                if previous.path and previous.updated >= item.updated:
                    continue
                item.status, item.state, item.kind = previous.status, previous.state, previous.kind
                item.peer = previous.peer
            rows[sid] = item
        result.extend(rows.values())
    return sorted(result, key=lambda x: (x.status == "saved", -x.updated, x.ref))


def resolve(ref):
    provider, sep, prefix = str(ref).partition(":")
    if not sep:
        prefix, provider = provider, None
    if not re.fullmatch(r"[a-f0-9][a-f0-9-]{5,35}", prefix):
        raise PortError("Use a native ID from agp discover --all")
    matches = scan(provider, prefix=prefix, saved=True)
    if not matches:
        raise PortError("Native session not found")
    if len(matches) != 1:
        raise PortError("Ambiguous native session. Specify the full provider and UUID.")
    return matches[0]


def message(item, row):
    """Keep human/assistant text and tool names, never internal prompts or tool payloads."""
    kind = row.get("type")
    if item.provider == "claude":
        if kind not in ("user", "assistant") or row.get("isMeta") or row.get("isSidechain"):
            return None
        if row.get("sessionId", item.native_id) != item.native_id:
            return None
        msg = row.get("message")
        if not isinstance(msg, dict):
            return None
        blocks = msg.get("content")
        role = "prompt" if kind == "user" else "message"
    else:
        evt = row.get("payload")
        if kind != "event_msg" or not isinstance(evt, dict):
            return None
        if evt.get("type") in ("exec_command_end", "patch_apply_end", "mcp_tool_call_end"):
            return "tool", evt["type"]
        if evt.get("type") in ("user_message", "agent_message") and not item.paginated:
            role = "prompt" if evt["type"] == "user_message" else "message"
            blocks = evt.get("message")
        elif evt.get("type") == "item_completed":
            part = evt.get("item")
            if not isinstance(part, dict):
                return None
            if part.get("type") in ("CommandExecution", "FileChange", "McpToolCall", "WebSearch"):
                return "tool", part["type"]
            if part.get("type") not in ("UserMessage", "AgentMessage"):
                return None
            role = "prompt" if part["type"] == "UserMessage" else "message"
            blocks = part.get("content")
        else:
            return None
    if isinstance(blocks, str):
        return (role, blocks) if blocks else None
    if not isinstance(blocks, list):
        return None
    text, tools = [], []
    for block in blocks:
        if not isinstance(block, dict):
            continue
        if block.get("type") in ("text", "Text") and isinstance(block.get("text"), str):
            text.append(block["text"])
        if (
            role == "message"
            and block.get("type") == "tool_use"
            and isinstance(block.get("name"), str)
        ):
            tools.append(block["name"])
    if text:
        return role, "\n".join(text)
    if tools:
        return "tool", ", ".join(tools)
    return None


def record_time(row):
    try:
        return datetime.fromisoformat(row["timestamp"].replace("Z", "+00:00")).timestamp()
    except (KeyError, ValueError, AttributeError, OSError, OverflowError):
        return None


def timestamp(item, row):
    at = record_time(row)
    return item.updated if at is None else at


def inspect(item, *, after=None, limit=30):
    if type(limit) is not int or not 1 <= limit <= 500:
        raise PortError("Expected limit from 1 to 500")
    if after is not None and (type(after) is not int or after < 0):
        raise PortError("Expected a nonnegative transcript cursor")
    if item.provider == "agy":
        from . import agy_native

        return agy_native.inspect(item, after, limit)
    events = []
    cursor = after or 0
    if item.path:
        with item.path.open("rb") as f:
            size = os.fstat(f.fileno()).st_size
            if cursor > size:
                raise PortError("Transcript truncated. Restart inspection without a cursor.")
            if after is None:
                # Read only the tail of large conversations on initial inspection.
                cursor = max(0, size - 4 * 1024 * 1024)
            if cursor:
                f.seek(cursor - 1)
                if f.read(1) != b"\n":
                    if after is not None:
                        raise PortError("Cursor must point to a complete record boundary")
                    f.readline(MAX_LINE)
                    cursor = f.tell()
            for _, end, row in records(f):
                result = message(item, row)
                if result:
                    kind, text = result
                    events.append(
                        {
                            "seq": end,
                            "kind": kind,
                            "at": timestamp(item, row),
                            "text": text[:100000],
                        }
                    )
                cursor = end
                if after is not None and len(events) >= limit:
                    break
            if after is None:
                events = events[-limit:]
    # Bound RPC and MCP output while preserving a resumable cursor.
    total = 0
    for i, event in enumerate(reversed(events) if after is None else events):
        total += len(event["text"])
        if total > 500000:
            events = events[-i:] if after is None else events[:i]
            cursor = events[-1]["seq"]
            break
    return {"session": item.summary(), "events": events, "cursor": cursor}
