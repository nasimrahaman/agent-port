"""Operator-initiated delivery to an existing local Claude Code process."""

import os
import re
import secrets
import socket
import stat
import struct
import subprocess
import time
from contextlib import suppress
from pathlib import Path

from . import native
from .common import PortError, frame


def _current(item):
    # A running Claude process can switch conversations without changing PID.
    rows = [
        r
        for r in native.claude_live(native.provider_home("claude"))
        if r.native_id == item.native_id
    ]
    if len(rows) != 1 or rows[0].status != "open" or rows[0].peer != item.peer:
        raise PortError("Claude registration changed. Refresh with agp discover.")
    return rows[0]


def _post(item, prompt):
    peer = item.peer
    if not peer.inbox:
        raise PortError("Open Claude session has no supported inbox. Check its /status.")
    path = Path(peer.inbox)
    uid = os.geteuid()
    payload = frame({"type": "user", "message": {"role": "user", "content": prompt}})
    if len(payload) > 1_000_000:
        raise PortError("Message exceeds the Claude inbox size limit")
    try:
        if not path.is_absolute() or path.name != f"{peer.pid}.sock" or ".." in path.parts:
            raise PortError("Invalid Claude inbox path")
        parent, endpoint = path.parent.lstat(), path.lstat()
        if (
            not stat.S_ISDIR(parent.st_mode)
            or not stat.S_ISSOCK(endpoint.st_mode)
            or parent.st_uid != uid
            or endpoint.st_uid != uid
            or parent.st_mode & 0o077
        ):
            raise PortError("Claude inbox must be a same-user socket in a private directory")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(3)
            conn.connect(str(path))
            if hasattr(socket, "SO_PEERCRED"):
                creds = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
                pid, owner, _ = struct.unpack("iII", creds)
                if (pid, owner) != (peer.pid, uid):
                    raise PortError("Claude inbox belongs to a different process")
            _current(item)
            # Post as a peer. Never read credentials or claim the receiver's identity.
            conn.sendall(payload)
    except OSError as exc:
        raise PortError(
            f"Claude inbox send failed ({type(exc).__name__}). Inspect before retrying."
        ) from exc


def _tmux(*args, data=b""):
    try:
        return (
            subprocess.run(
                ["tmux", "-N", *args],
                input=data,
                capture_output=True,
                timeout=3,
                check=True,
            )
            .stdout.decode()
            .rstrip("\n")
        )
    except (OSError, UnicodeError, subprocess.SubprocessError) as exc:
        raise PortError("tmux command failed. Inspect the original pane before retrying.") from exc


def _foreground(pid, tty):
    try:
        proc = Path(f"/proc/{pid}")
        fields = (proc / "stat").read_text().rsplit(") ", 1)[1].split()
        # /proc fields 5 and 8 are the process group and terminal foreground group.
        return fields[2] == fields[5] and os.path.samefile(proc / "fd/0", tty)
    except (IndexError, OSError):
        return False


def _check_pane(item, pane, expected):
    current = _current(item)
    if current.kind != "interactive" or current.state != "idle":
        raise PortError("--tmux requires an idle interactive Claude session")
    # Validate the configured tmux server's actual pane, not just its numeric ID.
    details = _tmux(
        "display-message",
        "-p",
        "-t",
        pane,
        "#{session_name}:#{window_id}.#{pane_id}\t#{pane_current_command}\t#{pane_tty}\t"
        "#{pane_in_mode}#{synchronize-panes}#{pane_dead}\t#{cursor_y}\t#{pane_width}",
    ).split("\t")
    if len(details) != 6 or details[0] != item.peer.tmux or details[3] != "000":
        raise PortError("Unverified, inactive or synchronized tmux pane")
    _, command, tty, _, y, width = details
    if command not in ("claude", "claude.exe") or not _foreground(item.peer.pid, tty):
        raise PortError("Cannot verify foreground Claude process in tmux (requires Linux /proc)")
    if not y.isdigit() or not width.isdigit():
        raise PortError("Cannot verify tmux cursor position")
    line = _tmux("capture-pane", "-p", "-t", pane, "-S", y, "-E", y).strip()
    if not line.startswith("❯") or line[1:].strip() != expected:
        raise PortError("Unexpected Claude input or dialog. Check the pane before retrying.")
    return int(width)


def _paste(item, prompt):
    match = re.fullmatch(r".+:@\d+\.(%\d+)", item.peer.tmux or "")
    if not match:
        raise PortError("No registered tmux pane for this Claude session")
    pane = match[1]
    if not prompt.isprintable() or prompt.lstrip().startswith(("/", "!")):
        raise PortError("--tmux accepts a single line of plain text without commands")
    width = _check_pane(item, pane, "")
    if len(prompt.encode()) > width - 4:
        raise PortError(
            "Message must fit one tmux input row. Use the Claude inbox for longer text."
        )
    # Keep the prompt out of command arguments and delete the temporary paste buffer.
    name = "agp-" + secrets.token_hex(12)
    try:
        _tmux("load-buffer", "-b", name, "-", data=prompt.encode())
        _tmux("paste-buffer", "-p", "-d", "-b", name, "-t", pane)
    except PortError:
        with suppress(PortError):
            _tmux("delete-buffer", "-b", name)
        raise
    # Wait for the TUI to render. Enter is only safe if the exact draft is visible.
    time.sleep(0.25)
    _check_pane(item, pane, prompt.strip())
    _tmux("send-keys", "-t", pane, "Enter")


def send(item, prompt, *, tmux=False):
    if item.provider != "claude" or item.status != "open" or not item.peer:
        raise PortError("Live Claude input requires a verified open Claude session")
    if tmux:
        _paste(item, prompt)
    else:
        _post(item, prompt)
    return {
        "id": item.ref,
        "action": "posted",
        "transport": "tmux" if tmux else "inbox",
        "confirmed": False,
    }
