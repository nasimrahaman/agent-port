"""On-demand search of visible messages in the port journal and provider transcripts."""

import re
import sqlite3
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path

from . import native
from .common import PROVIDERS, PortError


def cutoff(since):
    if since is None:
        return float("-inf")
    if isinstance(since, str):
        relative = re.fullmatch(r"([0-9]{1,9})([mhdw])", since)
        if relative:
            seconds = {"m": 60, "h": 3600, "d": 86400, "w": 604800}
            return time.time() - int(relative[1]) * seconds[relative[2]]
        try:
            return datetime.fromisoformat(since.replace("Z", "+00:00")).timestamp()
        except (ValueError, OverflowError, OSError):
            pass
    raise PortError("Expected a duration like 30m, 4h, 7d or 2w, or an ISO date for --since")


def snippet(text, match):
    start = max(0, match.start() - 70)
    end = match.end() + 100
    # Keep terminal control sequences and malformed Unicode out of results.
    sample = "".join(c if c.isprintable() else " " for c in text[start:end])
    return ("…" if start else "") + " ".join(sample.split()) + ("…" if end < len(text) else "")


def candidates(provider, token):
    # These JSON strings are required by native.message. An ASCII word from
    # the query must appear verbatim modulo case in an ASCII record. Fall
    # back to decoding for Unicode escapes (including escaped keys) or case.
    required = b'"message"' if provider == "claude" else b'"event_msg"'

    def candidate(raw):
        return (
            required in raw and (not token or not raw.isascii() or token in raw.lower())
        ) or b"\\u" in raw

    return candidate


def journal_hit(db, row, pattern, since):
    events = db.execute(
        "SELECT seq, turn, at, kind, text FROM events WHERE session=? AND at>=? "
        "AND kind IN ('prompt','steer','message') ORDER BY seq DESC",
        (row["id"], since),
    )
    for seq, turn, at, kind, text in events:
        if match := pattern.search(text):
            return {
                "source": "managed",
                "ref": row["id"],
                "turn": turn,
                "after": seq - 1,
                "kind": kind,
                "at": at,
                "snippet": snippet(text, match),
            }
    return None


def transcript_hits(item, pattern, token, since):
    if item.provider == "agy":
        from .agy_native import events

        try:
            for event in events(item):
                if event["kind"] == "tool" or event["at"] < since:
                    continue
                if match := pattern.search(event["text"]):
                    yield {
                        "source": "native",
                        "ref": item.ref,
                        "turn": None,
                        "after": event["seq"] - 1,
                        "kind": event["kind"],
                        "at": event["at"],
                        "snippet": snippet(event["text"], match),
                    }
        except PortError:
            return
        return
    candidate = candidates(item.provider, token)
    try:
        with item.path.open("rb") as stream:
            for start, _, row in native.records(stream, candidate=candidate):
                result = native.message(item, row)
                if not result or result[0] == "tool":
                    continue
                kind, text = result
                match = pattern.search(text)
                if match and (at := native.timestamp(item, row)) >= since:
                    yield {
                        "source": "native",
                        "ref": item.ref,
                        "turn": None,
                        "after": start,
                        "kind": kind,
                        "at": at,
                        "snippet": snippet(text, match),
                    }
    except OSError:
        # A session may move or disappear between discovery and the read.
        return


def search(
    database,
    sessions,
    query,
    *,
    provider=None,
    cwd=None,
    since=None,
    open=False,
    managed=False,
    limit=20,
):
    """Return one recent match per conversation, including pre-adoption history."""
    if not isinstance(query, str) or not query.strip() or len(query) > 256:
        raise PortError("Expected a nonempty search query of at most 256 characters")
    if provider is not None and provider not in PROVIDERS:
        raise PortError("Unknown provider")
    if type(limit) is not int or not 1 <= limit <= 100:
        raise PortError("Expected limit from 1 to 100")
    if cwd is not None and (not isinstance(cwd, str) or not Path(cwd).is_absolute()):
        raise PortError("Expected an absolute working directory")
    since = cutoff(since)
    pattern = re.compile(re.escape(query.strip()), re.IGNORECASE)
    word = max(re.findall(r"[a-zA-Z0-9_]+", query), key=len, default="")
    token = word.lower().encode()
    hits = {}

    def include(row):
        return (not provider or row["provider"] == provider) and (
            not cwd or Path(row["cwd"]).is_relative_to(cwd)
        )

    def record(key, session, hit):
        # Multiple messages may share the transcript mtime. Keep the last
        # one in the file, but prefer a managed event on an exact tie.
        prior = hits.get(key)
        if prior and (
            prior["at"] > hit["at"] or (prior["at"] == hit["at"] and prior["source"] == "managed")
        ):
            return
        hits[key] = {
            "id": session["id"],
            "name": session.get("name"),
            "provider": session["provider"],
            "cwd": session["cwd"],
            "status": session["status"],
            **hit,
        }

    def identity(row):
        return f"{row['provider']}:{row['native_id']}" if row["native_id"] else row["id"]

    sessions = [row for row in sessions if include(row) and (not open or row["closed"] is None)]
    owners = {identity(row): row for row in sessions if row["native_id"] and row["closed"] is None}
    # The daemon's writer connection belongs to the event loop. This thread
    # reads only the sessions the caller is allowed to see.
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        for row in sessions:
            if hit := journal_hit(db, row, pattern, since):
                key = identity(row)
                record(key, owners.get(key, row), hit)

    if not managed and provider != "echo":
        for item in native.scan(provider, saved=not open or bool(owners)):
            owner = owners.get(item.ref)
            if not item.path or (open and not owner and item.status != "open"):
                continue
            session = owner or item.summary()
            if include(session):
                for hit in transcript_hits(item, pattern, token, since):
                    record(item.ref, session, hit)
    return sorted(hits.values(), key=lambda hit: (-hit["at"], hit["id"]))[:limit]
