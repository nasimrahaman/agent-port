"""One SQLite writer. Each state change and its event commit together."""

import json
import sqlite3
import time
from decimal import Decimal
from pathlib import Path

from .adapters import ADAPTERS
from .common import DEFAULT_BACKENDS, DEFAULT_PERMISSION_MODE, PortError, select_backend
from .permissions import TRACKED

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY, name TEXT, parent TEXT REFERENCES sessions(id),
    provider TEXT NOT NULL, model TEXT, cwd TEXT NOT NULL, branch TEXT,
    native_id TEXT, created REAL NOT NULL, closed REAL, backend TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS live_names ON sessions(name) WHERE closed IS NULL;
CREATE INDEX IF NOT EXISTS descendants ON sessions(parent);
CREATE TABLE IF NOT EXISTS budget_usage (
    session TEXT REFERENCES sessions(id), turn INTEGER, tokens TEXT, cost_usd TEXT,
    PRIMARY KEY (session, turn)
);
CREATE TABLE IF NOT EXISTS session_options (
    session TEXT PRIMARY KEY REFERENCES sessions(id), settings TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS turns (
    session TEXT REFERENCES sessions(id), turn INTEGER, prompt TEXT NOT NULL,
    status TEXT NOT NULL, answer TEXT, error TEXT, started REAL NOT NULL, finished REAL,
    effort TEXT, operation TEXT NOT NULL DEFAULT 'send', context TEXT, permissions TEXT,
    PRIMARY KEY (session, turn)
);
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY, session TEXT REFERENCES sessions(id), turn INTEGER,
    at REAL NOT NULL, kind TEXT NOT NULL, text TEXT NOT NULL, data TEXT, visibility TEXT
);
CREATE INDEX IF NOT EXISTS history ON events(session, seq);
CREATE INDEX IF NOT EXISTS turn_usage ON events(session, turn, seq) WHERE kind='usage';
CREATE INDEX IF NOT EXISTS turn_steers ON events(session, turn, seq) WHERE kind GLOB 'steer*';
CREATE INDEX IF NOT EXISTS pending ON turns(session, turn) WHERE status='queued';
"""


# The highest reserved number can be a future turn. Only a dispatched turn
# (or a cancelled reservation) can supply the session's current status.
SUMMARY = """
    SELECT s.*, coalesce(t.turn, 0) AS turn,
      t.operation, t.permissions,
      (SELECT count(*) FROM turns WHERE session=s.id AND status='queued') AS queued,
      (SELECT context FROM turns WHERE session=s.id AND context IS NOT NULL
       ORDER BY turn DESC LIMIT 1) AS context,
      CASE WHEN s.closed IS NOT NULL THEN 'closed'
           ELSE coalesce(t.status, 'idle') END AS status,
      coalesce(s.closed, t.finished, t.started, s.created) AS updated
    FROM sessions s LEFT JOIN turns t ON t.session=s.id AND
      t.turn=(SELECT max(turn) FROM turns WHERE session=s.id AND status!='queued')
"""


def decode(row):
    result = dict(row)
    if permissions := result.pop("permissions", None):
        result.update(json.loads(permissions))
    if result.get("context"):
        result["context"] = json.loads(result["context"])
    else:
        result.pop("context", None)
    if result.get("operation") != "compact":
        result.pop("operation", None)
    return result


def session_record(row, settings=None):
    result = decode(row)
    if not result["queued"]:
        del result["queued"]
    if settings:
        result.update(settings)
    # Keep instructions and schemas out of lists even for idle sessions.
    saved = result.pop("settings", None)
    if saved and (mode := json.loads(saved).get("permission_mode")):
        result["permission_mode"] = mode
    if result["provider"] in ADAPTERS and result["closed"] is None:
        # Older sessions may have no saved mode. Leave historical turn records intact.
        result.setdefault("permission_mode", DEFAULT_PERMISSION_MODE)
    if result.get("permission_mode") in TRACKED:
        result.setdefault("effective_permission_mode", "unknown")
    return result


class Store:
    def __init__(self, path: Path):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        if "backend" not in {r["name"] for r in self.db.execute("PRAGMA table_info(sessions)")}:
            # Port 0.1.0 stored only the provider. Keep its original launch interfaces.
            with self.db:
                self.db.execute("BEGIN")
                self.db.execute(
                    "ALTER TABLE sessions ADD COLUMN backend TEXT NOT NULL DEFAULT 'exec'"
                )
                for provider, backend in DEFAULT_BACKENDS.items():
                    self.db.execute(
                        "UPDATE sessions SET backend=? WHERE provider=?", (backend, provider)
                    )
        columns = {r["name"] for r in self.db.execute("PRAGMA table_info(turns)")}
        if "effort" not in columns:
            self.db.execute("ALTER TABLE turns ADD COLUMN effort TEXT")
        if "operation" not in columns:
            self.db.execute("ALTER TABLE turns ADD COLUMN operation TEXT NOT NULL DEFAULT 'send'")
        if "context" not in columns:
            self.db.execute("ALTER TABLE turns ADD COLUMN context TEXT")
        if "permissions" not in columns:
            self.db.execute("ALTER TABLE turns ADD COLUMN permissions TEXT")
        # NULL visibility keeps legacy rows and lifecycle events in both views.
        columns = {r["name"] for r in self.db.execute("PRAGMA table_info(events)")}
        for column in ("data", "visibility"):
            if column not in columns:
                self.db.execute(f"ALTER TABLE events ADD COLUMN {column} TEXT")
        self.db.execute(
            "CREATE INDEX IF NOT EXISTS measured ON turns(session, turn) WHERE context IS NOT NULL"
        )
        for row in self.db.execute(
            "SELECT session,turn FROM turns WHERE status IN ('running','queued') ORDER BY turn"
        ).fetchall():
            self.finish(*row, "interrupted", error="Daemon restarted during turn")

    def get(self, ref):
        row = self.db.execute(
            SUMMARY + " WHERE id=? OR (name=? AND closed IS NULL)", (ref, ref)
        ).fetchone()
        if not row:
            raise PortError(f"No session {ref!r}")
        # Keep potentially large instructions and schemas out of list and overview.
        options = self.db.execute(
            "SELECT settings FROM session_options WHERE session=?", (row["id"],)
        ).fetchone()
        settings = json.loads(options[0]) if options else {}
        if settings.get("skills"):
            # Older assignments granted access to the text reader only.
            settings.setdefault("skill_mode", "mcp")
        return session_record(row, settings)

    def sessions(self, include_closed=False):
        sql = (
            f"SELECT s.*, opt.settings FROM ({SUMMARY}) AS s "
            # The latest turn already includes the requested mode on new journals.
            "LEFT JOIN session_options opt ON opt.session=s.id AND s.permissions IS NULL"
        )
        if not include_closed:
            sql += " WHERE closed IS NULL"
        return [session_record(row) for row in self.db.execute(sql + " ORDER BY created")]

    def key_references(self):
        for row in self.db.execute("SELECT settings FROM session_options"):
            if name := json.loads(row[0]).get("api_key_env"):
                yield name

    def log(self, sid, number, kind, text, *, data=None, visibility=None):
        return self.db.execute(
            "INSERT INTO events(session,turn,at,kind,text,data,visibility) VALUES(?,?,?,?,?,?,?)",
            (sid, number, time.time(), kind, text, data, visibility),
        ).lastrowid

    def create(
        self,
        sid,
        name,
        parent,
        provider,
        model,
        cwd,
        branch,
        *,
        native_id=None,
        backend=None,
        options=None,
    ):
        backend = select_backend(provider, backend)
        # Pin the choice at registration for new, adopted and implicitly adopted sessions.
        if provider in ADAPTERS:
            options = {"permission_mode": DEFAULT_PERMISSION_MODE, **(options or {})}
        with self.db:
            self.db.execute(
                "INSERT INTO sessions(id,name,parent,provider,model,cwd,branch,created,native_id,backend) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    sid,
                    name,
                    parent,
                    provider,
                    model,
                    str(cwd),
                    branch,
                    time.time(),
                    native_id,
                    backend,
                ),
            )
            if options:
                self.db.execute(
                    "INSERT INTO session_options VALUES(?,?)", (sid, json.dumps(options))
                )
            self.log(sid, 0, "created", provider)
            if native_id:
                self.log(sid, 0, "adopted", native_id)
        return self.get(sid)

    def adopted(self, sid):
        return (
            self.db.execute(
                "SELECT 1 FROM events WHERE session=? AND kind='adopted' LIMIT 1", (sid,)
            ).fetchone()
            is not None
        )

    def usage_totals(self, sid, *, turn=None):
        # Antigravity can recover from older baselines using its turn count.
        # Other providers need the preceding dispatched turn's report. A
        # cancelled queue reservation has a turn number but no prompt event.
        condition = ""
        if turn is not None:
            condition = (
                " AND turn=(SELECT turn FROM events WHERE session=? AND kind='prompt' "
                "AND turn<=? ORDER BY seq DESC LIMIT 1)"
            )
        row = self.db.execute(
            "SELECT text FROM events WHERE session=? AND kind='usage' AND text!=''"
            + condition
            + " ORDER BY seq DESC LIMIT 1",
            (sid,) if turn is None else (sid, sid, turn),
        ).fetchone()
        return json.loads(row[0]).get("cumulative", {}) if row else {}

    def charge(self, sid, number, tokens, cost):
        # A report replaces the previous snapshot, including after a partial
        # model event. Keep exact decimal amounts out of SQLite REAL columns.
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO budget_usage VALUES (?, ?, ?, ?)",
                (
                    sid,
                    number,
                    str(tokens) if tokens is not None else None,
                    str(cost) if cost is not None else None,
                ),
            )

    def budget_totals(self, sid):
        """Include closed children. A missing final observation is never free."""
        rows = self.db.execute(
            """WITH RECURSIVE family(id) AS (
                SELECT ? UNION ALL SELECT s.id FROM sessions s JOIN family f ON s.parent=f.id
            )
            SELECT b.tokens,b.cost_usd,t.status FROM family f
            JOIN budget_usage b ON b.session=f.id
            JOIN turns t ON t.session=b.session AND t.turn=b.turn""",
            (sid,),
        )
        tokens, cost = 0, Decimal(0)
        unknown = set()
        for token_count, usd, status in rows:
            if token_count is not None:
                tokens += int(token_count)
            elif status != "running":
                unknown.add("tokens")
            if usd is not None:
                cost += Decimal(usd)
            elif status != "running":
                unknown.add("cost_usd")
        return {"tokens": tokens, "cost_usd": cost}, unknown

    def effort_default(self, sid):
        row = self.db.execute(
            "SELECT text FROM events WHERE session=? AND kind='effort_default' "
            "ORDER BY seq DESC LIMIT 1",
            (sid,),
        ).fetchone()
        return json.loads(row[0]) if row else {}

    def close(self, sid):
        with self.db:
            self.db.execute("UPDATE sessions SET closed=? WHERE id=?", (time.time(), sid))
            self.log(sid, 0, "closed", "")

    def enqueue(self, sid, number, prompt, effort):
        with self.db:
            self.db.execute(
                "INSERT INTO turns(session,turn,prompt,status,started,effort) "
                "VALUES(?,?,?,'queued',?,?)",
                (sid, number, prompt, time.time(), effort),
            )
            self.log(sid, number, "queued", prompt)

    def next_queued(self, sid):
        return self.db.execute(
            "SELECT turn,prompt,effort FROM turns WHERE session=? AND status='queued' "
            "ORDER BY turn LIMIT 1",
            (sid,),
        ).fetchone()

    def cancel_queue(self, sid, reason):
        with self.db:
            rows = self.db.execute(
                "SELECT turn FROM turns WHERE session=? AND status='queued' ORDER BY turn",
                (sid,),
            ).fetchall()
            self.db.execute(
                "UPDATE turns SET status='interrupted', finished=?, error=? "
                "WHERE session=? AND status='queued'",
                (time.time(), reason, sid),
            )
            for row in rows:
                self.log(sid, row["turn"], "interrupted", reason)

    def start(self, sid, number, prompt, *, effort=None, operation="send", permission_mode=None):
        permissions = {"permission_mode": permission_mode}
        if permission_mode in TRACKED:
            permissions["effective_permission_mode"] = "unknown"
        with self.db:
            result = self.db.execute(
                "INSERT INTO turns(session,turn,prompt,status,started,effort,operation,permissions) "
                "VALUES(?,?,?,'running',?,?,?,?) "
                "ON CONFLICT(session,turn) DO UPDATE SET status='running',started=excluded.started,"
                "effort=excluded.effort,permissions=excluded.permissions "
                "WHERE turns.status='queued' AND turns.prompt=excluded.prompt",
                (
                    sid,
                    number,
                    prompt,
                    time.time(),
                    effort,
                    operation,
                    json.dumps(permissions) if permission_mode else None,
                ),
            )
            if not result.rowcount:
                raise PortError(f"Turn {number} already reserved or dispatched")
            self.log(sid, number, "prompt", prompt)

    def measure(self, sid, number, usage):
        with self.db:
            self.db.execute(
                "UPDATE turns SET context=? WHERE session=? AND turn=?",
                (json.dumps({**usage, "turn": number}), sid, number),
            )

    def emit(self, sid, number, kind, text, *, data=None, visibility=None):
        with self.db:
            if kind == "native":
                self.db.execute("UPDATE sessions SET native_id=? WHERE id=?", (text, sid))
            if kind == "permission":
                self.db.execute(
                    "UPDATE turns SET permissions=? WHERE session=? AND turn=?", (text, sid, number)
                )
            return self.log(sid, number, kind, text, data=data, visibility=visibility)

    def steers(self, sid, number):
        states = {}
        for event in self.db.execute(
            "SELECT seq,kind,CASE WHEN kind!='steer' THEN text END AS ref FROM events "
            "WHERE session=? AND turn=? AND kind GLOB 'steer*' ORDER BY seq",
            (sid, number),
        ):
            if event["kind"] == "steer":
                states[event["seq"]] = "pending"
            else:
                states[int(event["ref"])] = event["kind"].removeprefix("steer_")
        return states

    def finish(self, sid, number, status, answer=None, error=None):
        with self.db:
            # A crash can happen between the durable request and its acknowledgement.
            for seq, delivery in self.steers(sid, number).items():
                if delivery == "pending":
                    self.log(sid, number, "steer_unconfirmed", str(seq))
            self.db.execute(
                "UPDATE turns SET status=?, answer=?, error=?, finished=? WHERE session=? AND turn=?",
                (status, answer, error, time.time(), sid, number),
            )
            self.log(sid, number, status, error or "")

    def turn(self, sid, number):
        row = self.db.execute(
            "SELECT t.*, (SELECT text FROM events WHERE session=t.session AND turn=t.turn "
            "AND kind='usage' AND text!='' ORDER BY seq DESC LIMIT 1) AS usage "
            "FROM turns t WHERE session=? AND turn=?",
            (sid, number),
        ).fetchone()
        if not row:
            raise PortError(f"No turn {number} in {sid}")
        result = decode(row)
        if steers := self.steers(sid, number):
            result["steers"] = [{"seq": seq, "delivery": state} for seq, state in steers.items()]
        if usage := result.pop("usage"):
            result["usage"] = json.loads(usage)
            result["usage"].pop("cumulative", None)
        return result

    def brief(self, sid, number):
        """Read only previews and signals from one turn, newest event first."""
        turn = self.db.execute(
            "SELECT status, substr(prompt,1,512) AS prompt, substr(answer,1,512) AS answer, "
            "substr(error,1,512) AS error FROM turns WHERE session=? AND turn=?",
            (sid, number),
        ).fetchone()
        events = self.db.execute(
            "SELECT turn, kind, at, substr(text,1,4096) AS text FROM events "
            "WHERE session=? AND (visibility IS NULL OR visibility='summary') ORDER BY seq DESC",
            (sid,),
        )
        recent = {}
        for event in events:
            if event["kind"] == "queued":
                continue
            if event["turn"] != number or event["kind"] == "prompt":
                break
            kind = event["kind"]
            if kind in ("report", "denied", "tool", "message"):
                recent.setdefault(kind, event)
        return turn, recent

    def events(self, sid, after, limit, tail=False, detail="summary"):
        if detail not in ("summary", "full"):
            raise PortError("Expected detail=summary or full")
        order = "DESC" if tail else "ASC"
        fields = "seq,session,turn,at,kind,text"
        if detail == "full":
            fields += ",data"
        rows = self.db.execute(
            f"SELECT {fields} FROM events WHERE session=? AND seq>? "
            f"AND (visibility IS NULL OR visibility=?) ORDER BY seq {order} LIMIT ?",
            (sid, after, detail, limit),
        )
        result = []
        size = 0
        for row in rows:
            event = dict(row)
            size += len(event["text"])
            if detail == "full":
                data = {"version": 1}
                if event["data"]:
                    size += len(event["data"])
                    data.update(json.loads(event["data"]))
                if event["kind"] in ("message", "prompt"):
                    data.update(
                        role="assistant" if event["kind"] == "message" else "user",
                        text=event["text"],
                    )
                    size += len(event["text"])
                elif event["kind"] == "usage" and event["text"]:
                    usage = json.loads(event["text"])
                    usage.pop("cumulative", None)
                    if "cache_read_tokens" in usage:
                        usage.setdefault("cached_tokens", usage["cache_read_tokens"])
                    if "thinking_tokens" in usage:
                        usage.setdefault("reasoning_tokens", usage["thinking_tokens"])
                    data.update(scope="turn", **usage)
                event["data"] = data
            if result and size > 1_000_000:
                break
            result.append(event)
        return result[::-1] if tail else result
