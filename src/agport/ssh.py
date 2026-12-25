"""Run the CLI or a single SDK request on an SSH host. No listener or retries."""

import json
import os
import re
import shlex
import subprocess
import sys

from .common import MAX_FRAME, PortError, frame
from .transport import REPLY_TIMEOUT


def validate_host(host):
    # A destination is one operand, never SSH flags or a shell expression.
    if not isinstance(host, str) or not re.fullmatch(
        r"(?:[\w.][\w.+-]*@)?[\w.:\[][\w.:%\[\]-]*", host, re.ASCII
    ):
        raise PortError("Expected an SSH alias, hostname or [user@]host")
    if os.getenv("AGP_PARENT"):
        raise PortError("AGP_PARENT is local to this port. Use SSH from an operator shell.")


def command(host, args, *, tty=False):
    validate_host(host)
    # OpenSSH hands the command to the login shell as a single string.
    return [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-t" if tty else "-T",
        "--",
        host,
        shlex.join(["agp", *args]),
    ]


def run_cli(host, args):
    """Replace the local process to preserve stdio, signals and SSH exit status."""
    tty = args[:1] == ["attach"] and any(flag in args for flag in ("-i", "--interactive"))
    os.execvp("ssh", command(host, args, tty=tty))


def remote_request(host, op, parent, autostart, args):
    # Paths remain relative until Client.call runs at the destination. Keep the
    # entire request (including prompts) out of SSH and shell command lines.
    data = frame(
        {"op": op, "parent": parent, "autostart": autostart, "args": args},
        default=os.fspath,
    )
    hint = "Check remote session state before retrying."
    try:
        proc = subprocess.run(
            command(host, ["_ssh_request"]),
            input=data,
            capture_output=True,
            timeout=REPLY_TIMEOUT + 15,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise PortError(f"SSH request to {host} timed out. {hint}") from exc
    except OSError as exc:
        raise PortError(f"Cannot run ssh: {exc}") from exc
    if proc.returncode:
        reason = proc.stderr[-1024:].decode(errors="replace").strip()
        if proc.returncode != 255:
            hint = f"Check that a compatible agp is on the remote PATH. {hint}"
        raise PortError(f"SSH to {host} exited {proc.returncode}: {reason} {hint}")
    try:
        if len(proc.stdout) > MAX_FRAME:
            raise ValueError
        reply = json.loads(proc.stdout)
        if isinstance(reply, dict):
            if reply.keys() == {"error"} and isinstance(reply["error"], str):
                raise PortError(reply["error"])
            if reply.keys() == {"result"}:
                return reply["result"]
    except (ValueError, RecursionError):
        pass
    raise PortError(f"Invalid agp reply from {host}. {hint}")


def respond():
    """Handle one private SDK frame on stdin via the ordinary local client."""
    from .client import Client

    try:
        data = sys.stdin.buffer.readline(MAX_FRAME + 1)
        if len(data) > MAX_FRAME or not data.endswith(b"\n"):
            raise PortError("Invalid SSH request frame")
        body = json.loads(data)
        client = Client(parent=body["parent"], autostart=body["autostart"])
        result = client.call(body["op"], **body["args"])
        reply = frame({"result": result})
    except (PortError, OSError, ValueError, TypeError, KeyError, RecursionError) as exc:
        reply = frame({"error": str(exc)[:4096]})
    sys.stdout.buffer.write(reply)
