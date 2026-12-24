"""Read-only projection of Antigravity 1.6's local SQLite conversations."""

import fcntl
import json
import sqlite3
from contextlib import closing, suppress
from urllib.parse import unquote, urlsplit

from .common import PortError
from .native import MAX_LINE, UUID, Native


def database(path):
    if not path.is_file() or path.is_symlink():
        raise OSError("Missing conversation database")
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.1)
    db.execute("PRAGMA trusted_schema=OFF")
    db.execute("PRAGMA query_only=ON")
    return closing(db)


def presence(path):
    # The CLI leaves empty files behind after releasing its writer lock.
    try:
        if path.is_symlink() or (path.exists() and not path.is_file()):
            return "unverified"
        with path.open("rb") as stream:
            fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return "open"
    except FileNotFoundError:
        return "saved"
    except OSError:
        return "unverified"
    return "saved"


def scan(root, saved, prefix, ids):
    locks = root / "presence"
    folder = root / "conversations"
    if locks.is_symlink() or folder.is_symlink():
        return
    summaries = {}

    def include(sid):
        return (
            isinstance(sid, str)
            and UUID.fullmatch(sid)
            and sid.startswith(prefix)
            and (ids is None or sid in ids)
        )

    # An agy worker may hold a lock before writing its first summary.
    visible = {
        p.stem: status
        for p in ([locks / (prefix + ".lock")] if UUID.fullmatch(prefix) else locks.glob("*.lock"))
        if include(p.stem) and (status := presence(p)) != "saved"
    }
    if saved or visible:
        with suppress(OSError, sqlite3.Error), database(root / "conversation_summaries.db") as db:
            query = "SELECT conversation_id,workspace_uris,status,not_fully_idle FROM conversation_summaries"
            params = ()
            if UUID.fullmatch(prefix):
                query += " WHERE conversation_id=?"
                params = (prefix,)
            for sid, uris, state, busy in db.execute(query, params):
                if not include(sid) or (not saved and sid not in visible):
                    continue
                try:
                    uri = urlsplit(json.loads(uris)[0])
                    cwd = unquote(uri.path)
                    if uri.scheme != "file" or uri.netloc or not cwd.startswith("/") or "\0" in cwd:
                        continue
                except (TypeError, ValueError, IndexError, KeyError, AttributeError):
                    continue
                summaries[sid] = (
                    cwd,
                    "idle" if state == "CASCADE_RUN_STATUS_IDLE" and not busy else "busy",
                )
    for sid in visible.keys() | summaries.keys():
        cwd, state = summaries.get(sid, ("", None))
        status = visible.get(sid) or presence(locks / (sid + ".lock"))
        if status == "saved" and state != "idle":
            status = "unverified"
        path = folder / (sid + ".db")
        if path.is_symlink() or not path.is_file():
            if status != "open":
                continue
            path = None
        with suppress(OSError):
            updated = path.stat().st_mtime if path else (locks / (sid + ".lock")).stat().st_mtime
            yield Native("agy", sid, cwd, updated, path, status, state, "conversation")


def varint(data, offset):
    value = 0
    for shift in range(0, 70, 7):
        byte = data[offset]
        offset += 1
        value |= (byte & 127) << shift
        if byte < 128:
            return value, offset
    raise ValueError("Invalid varint")


def field(data, wanted):
    """Read one protobuf field. Never flatten arbitrary payloads into a transcript."""
    if not isinstance(data, bytes):
        return None
    pos = 0
    while pos < len(data):
        tag, pos = varint(data, pos)
        wire = tag & 7
        if wire == 0:
            value, pos = varint(data, pos)
        elif wire in (1, 2, 5):
            if wire == 2:
                length, pos = varint(data, pos)
            else:
                length = 8 if wire == 1 else 4
            if pos + length > len(data):
                raise ValueError("Truncated field")
            value = data[pos : pos + length] if tag >> 3 == wanted else None
            pos += length
        else:
            raise ValueError("Unsupported wire type")
        if tag >> 3 == wanted:
            return value
    return None


def projection(kind, payload):
    if kind == 14:  # UserInput.user_text
        return "prompt", field(field(payload, 19), 2)
    if kind == 15:  # AgentResponse text or tool name, never arguments or reasoning
        body = field(payload, 20)
        if name := field(field(body, 7), 2):
            return "tool", name
        return "message", field(body, 1)
    return None, None


def events(item, *, after=0, newest_first=False):
    if not item.path:
        return
    try:
        with database(item.path) as db:
            query = (
                "SELECT idx,step_type,step_payload,metadata FROM steps "
                "WHERE idx>=? AND status=3 AND step_type IN (14,15) AND step_format=0 "
                "AND length(step_payload)<=? AND length(metadata)<=? ORDER BY idx"
            )
            params = (after, MAX_LINE, MAX_LINE)
            if newest_first:
                query += " DESC LIMIT 1024"
            rows = db.execute(query, params)
            for index, step, payload, metadata in rows:
                try:
                    kind, raw = projection(step, payload)
                    if not kind or not isinstance(raw, bytes) or not raw:
                        continue
                    at = field(field(metadata, 1), 1)
                    text = raw.decode("utf-8")
                    if not isinstance(at, int) or at <= 0:
                        at = item.updated
                    yield {"seq": index + 1, "kind": kind, "text": text, "at": at}
                except (ValueError, TypeError, IndexError):
                    continue
    except (OSError, sqlite3.Error):
        raise PortError(
            "Antigravity transcript is unavailable or has an unsupported format"
        ) from None


def context_usage(item):
    from .context import snapshot

    if item.path:
        with (
            suppress(OSError, sqlite3.Error, ValueError, IndexError, TypeError),
            database(item.path) as db,
        ):
            for row in db.execute(
                "SELECT metadata FROM steps WHERE step_type=15 AND status=3 "
                "AND length(metadata)<=? ORDER BY idx DESC LIMIT 32",
                (MAX_LINE,),
            ):
                with suppress(ValueError, IndexError):
                    usage = field(row[0], 9)
                    inputs, outputs = field(usage, 2), field(usage, 3)
                    if isinstance(inputs, int) and isinstance(outputs, int):
                        return snapshot(inputs + outputs, None, "agy_usage", at=item.updated)
    return None


def inspect(item, after, limit):
    page = []
    total = 0
    for event in events(item, after=after or 0, newest_first=after is None):
        event["text"] = event["text"][:100000]
        total += len(event["text"])
        if total > 500000:
            break
        page.append(event)
        if len(page) >= limit:
            break
    if after is None:
        page.reverse()
    return {
        "session": item.summary(),
        "events": page,
        "cursor": page[-1]["seq"] if page else after or 0,
    }
