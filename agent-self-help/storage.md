# The session database

[Guide index](llms.md) · [Managed sessions](managed_sessions.md) · [Events and budgets](events_and_budgets.md)

Use this guide if `show` disagrees with `ls`, a queue appears to have skipped a turn, or an upgrade needs a new field. [`Store`](../src/agport/store.py) owns `AGP_HOME/port.db`. The daemon opens one writer and uses SQLite WAL. **Opening a second `Store` runs recovery and marks running and queued turns interrupted.** Use a read-only connection for inspection.

## Where a value lives

| Question | Read first | What can surprise you |
| --- | --- | --- |
| Who owns this conversation? | `sessions` stores the AGP ID, parent, provider, native ID, backend, workspace and closure time. | `live_names` makes a name unique only while open. `Store.adopted` looks for an `adopted` event. A native ID alone cannot distinguish adoption from a fresh conversation. |
| Which defaults apply? | `session_options.settings` is a JSON object keyed by session ID. `Store.get` merges it into a record. | `Store.sessions` leaves large settings out of lists. Old skill assignments default to MCP. A new default can affect historical sessions on read. |
| Which turn ran? | `turns` has one row per `(session, turn)`, including queue reservations. | `SUMMARY` picks the greatest **non-queued** turn and counts queued rows separately. A cancelled reservation can become the latest interruption. The last non-null context measurement can be older still. |
| What did the provider report? | `events.seq` is a database-wide cursor. `Store.events` filters by session and visibility. | Gaps are expected. Turn zero holds session-level events. Pending steering receipts become `steer_unconfirmed` during `Store.finish`. |
| What counted toward the shared cap? | `budget_usage` stores the latest token and USD snapshots as text for each turn under a shared limit. | `Store.charge` replaces a snapshot. `budget_totals` walks descendants including closed sessions. Missing final values can make remaining allowance unknown. |

## Did a queued turn actually start?

Run this with `AGP_HOME` explicitly set to a disposable port after the [development smoke test](development.md). It shows the last ten reservations or turns across that port without printing prompts, replies, paths or credentials.

```sh
python - <<'PY'
import os, sqlite3
from contextlib import closing
from pathlib import Path

path = Path(os.environ["AGP_HOME"]).resolve() / "port.db"
with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
    for row in db.execute("""
        SELECT t.session, t.turn, t.status, EXISTS (
            SELECT 1 FROM events e WHERE e.session = t.session
              AND e.turn = t.turn AND e.kind = 'prompt'
        ) AS dispatched
        FROM turns t ORDER BY t.started DESC LIMIT 10
    """):
        print(*row)
PY
```

`Store.enqueue` sets `started` at reservation time. `Store.start` resets it and writes the `prompt` event in the same transaction. A final `1` means AGP committed dispatch. The worker may still have failed before contacting the provider. A final `0` can indicate a reservation interrupted in the queue. Trace the predecessor in [`Port.drive`](../src/agport/daemon.py) before considering another send.

## Changing the schema

1. Update `SCHEMA` for new databases and `Store.__init__` for existing ones. `CREATE TABLE IF NOT EXISTS` leaves old columns unchanged. A new index on an added column must wait until the migration runs. Follow the `measured` index example.
2. Check `decode`, `session_record`, `SUMMARY`, `Store.turn` and [overview](observability.md) separately. Preserve old event sequence numbers, visibility and missing-field semantics. A large value in a list may exceed the [RPC frame limit](architecture.md).
3. Test a new port, an old database with rows and a second restart. Start with [old turns](../tests/test_options.py), [event cursors](../tests/test_events.py) and [outstanding work](../tests/test_steering.py).

```sh
PYTHONPATH=tests python -m unittest -v \
  test_options.Options.test_migrate_old_turns \
  test_events.StructuredEvents.test_migration_preserves_rows_and_cursors \
  test_steering.SteeringTests.test_recovery_records_outstanding_work
```
