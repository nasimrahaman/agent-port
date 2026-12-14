"""Negotiate once before submitting a command. Never replay a user's request."""

import fcntl
import json
import os
import time
from contextlib import contextmanager

from packaging.version import InvalidVersion, Version

from . import __version__
from .common import PortError, ensure_home
from .transport import REPLY_TIMEOUT, exchange, start


def newer(candidate, current):
    if not isinstance(candidate, str) or not isinstance(current, str):
        return False
    try:
        return Version(candidate) > Version(current)
    except InvalidVersion:
        return False


def legacy(status):
    # 0.1.0 through 0.3.1 have no version field. Only recognize their status shape.
    return set(status) - {"processes"} == {
        "pid",
        "running",
        "home",
        "max_depth",
        "max_children",
        "max_jobs",
    }


def needs_upgrade(status):
    return legacy(status) or newer(__version__, status.get("daemon_version"))


@contextmanager
def submission(root):
    with (root / "submit.lock").open("a") as gate:
        fcntl.flock(gate, fcntl.LOCK_EX)
        # Recover a legacy listener if the upgrading client died during its check.
        paused = root / "requests.paused"
        if paused.is_fifo() and not (root / "requests").exists():
            paused.rename(root / "requests")
        yield gate


def watcher(root, pid, *, launch=False):
    # The detached process inherits this flock, so even simultaneous clients
    # leave only one waiter. A crash releases it without a stale pending flag.
    with (root / "upgrade.lock").open("a+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            lock.seek(0)
            matches = lock.read() == str(pid)
            if matches or not launch:
                return matches
            # A stopped daemon's watcher may still be asleep. Under submit.lock
            # only this caller can create a watcher for the new PID.
            (root / "upgrade.lock").unlink()
            return watcher(root, pid, launch=True)
        if launch:
            lock.truncate(0)
            lock.write(str(pid))
            lock.flush()
            start(root, "--upgrade-from", str(pid), pass_fds=(lock.fileno(),))
        return launch


def outstanding(root):
    # A legacy client can have submitted work before the listener was paused.
    # Abandoned ticket directories must not block upgrades forever.
    for path in root.glob("rpc-*/in"):
        try:
            if (path.parent / "out").exists() or time.time() - path.stat().st_mtime > REPLY_TIMEOUT:
                continue
            # Shutdown wakes these read-only long polls. An ongoing log tail
            # should not indefinitely prevent a legacy daemon from upgrading.
            body = json.loads(path.read_bytes())
            if not isinstance(body, dict) or body.get("op") not in ("events", "wait"):
                return True
        except FileNotFoundError:
            continue
        except ValueError:
            return True  # A writer may still be assembling its ticket.
    return False


def retire_legacy(root, pid):
    # Old daemons only have an unconditional stop. Fence off old clients that
    # don't take submit.lock, drain submitted requests and recheck the same PID.
    public = root / "requests"
    paused = root / "requests.paused"
    retired = False
    public.rename(paused)
    try:
        if outstanding(root):
            return False
        last = exchange(root, {"op": "status"}, channel=paused.name)
        if not legacy(last) or last["pid"] != pid or last["running"]:
            return False
        exchange(root, {"op": "stop"}, channel=paused.name)
        retired = True
    finally:
        if retired:
            paused.unlink()
        else:
            paused.rename(public)
    return True


def replace_if_idle(root, status):
    if status["running"]:
        return False
    pid = status["pid"]
    listener = root / "requests"
    # Pin the FIFO's inode until handoff. Writing the retirement ticket itself
    # can change ctime, and an unlinked pipe's inode number could be reused.
    original = os.open(listener, os.O_WRONLY | os.O_NONBLOCK)
    try:
        if "daemon_version" in status:
            if not exchange(root, {"op": "retire", "pid": pid, "client_version": __version__}):
                return False
        elif not retire_legacy(root, pid):
            return False
        wait_for_exit(root, original)
    finally:
        os.close(original)
    return exchange(root, {"op": "status"}, autostart=True)


def wait_for_exit(root, original):
    # Acknowledgement precedes worker cleanup and closing the SQLite journal.
    deadline = time.monotonic() + 20
    with (root / "lock").open("a") as lock:
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                # Another installation may have won the startup race while
                # the old process released its lock. Never stop that winner.
                try:
                    if not os.path.samefile(root / "requests", original):
                        break
                except FileNotFoundError:
                    pass
                if time.monotonic() >= deadline:
                    raise PortError("Timed out waiting for the old daemon to exit")
                time.sleep(0.025)


def upgrade_when_idle(pid):
    root = ensure_home()
    while True:
        time.sleep(0.5)
        with submission(root):
            try:
                status = exchange(root, {"op": "status"})
            except PortError:
                return  # An explicit stop must not resurrect the daemon.
            if status["pid"] != pid or not needs_upgrade(status):
                return
            if replace_if_idle(root, status):
                return


def request(body, autostart):
    root = ensure_home()
    with submission(root) as gate:
        if body["op"] == "stop":
            return exchange(root, body)
        negotiate = autostart and body.get("scope") is None
        if negotiate or body["op"] == "status":
            status = exchange(root, {"op": "status"}, autostart=negotiate)
            if negotiate and needs_upgrade(status):
                replacement = replace_if_idle(root, status)
                if replacement:
                    status = replacement
                else:
                    watcher(root, status["pid"], launch=True)
            if body["op"] == "status":
                return {
                    "client_version": __version__,
                    "daemon_version": status.get("daemon_version", "legacy"),
                    "upgrade_pending": watcher(root, status["pid"]),
                    **status,
                }
        return exchange(root, body, gate=gate)
