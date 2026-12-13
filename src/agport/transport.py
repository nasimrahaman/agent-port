"""Local RPC over a private POSIX FIFO.

Only a short random request ID ever enters the shared pipe. Each write fits
in PIPE_BUF so unrelated clients cannot interleave, even for long prompts.
Each caller owns the temporary message files and a private completion pipe.
"""

import asyncio
import errno
import fcntl
import json
import os
import re
import secrets
import selectors
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

from .common import PortError, frame

REPLY_TIMEOUT = 75


def start(root, *args, pass_fds=()):
    with (root / "daemon.log").open("ab") as log:
        proc = subprocess.Popen(
            [sys.executable, "-m", "agport.daemon", *args],
            pass_fds=pass_fds,
            cwd=root,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            env=dict(os.environ, AGP_HOME=str(root)),
            start_new_session=True,
        )
    threading.Thread(target=proc.wait, daemon=True).start()


def submit(root, ticket, autostart, channel):
    deadline = time.monotonic() + 5
    next_start = 0
    while True:
        try:
            fd = os.open(root / channel, os.O_WRONLY | os.O_NONBLOCK)
        except OSError as e:
            if e.errno not in (errno.ENOENT, errno.ENXIO):
                raise
            if not autostart:
                raise PortError("Daemon is not running") from None
            if time.monotonic() >= next_start:
                start(root)
                next_start = time.monotonic() + 1
        else:
            try:
                os.write(fd, (ticket + "\n").encode())
                return
            except BlockingIOError:
                pass
            finally:
                os.close(fd)
        if time.monotonic() > deadline:
            raise PortError(f"Daemon unavailable. See {root / 'daemon.log'}")
        time.sleep(0.025)


def exchange(root, body, autostart=False, *, channel="requests", gate=None):
    ticket = secrets.token_hex(16)
    directory = root / ("rpc-" + ticket)
    directory.mkdir(mode=0o700)
    try:
        (directory / "in").write_bytes(frame(body))
        os.mkfifo(directory / "done", 0o600)
        done = os.open(directory / "done", os.O_RDWR | os.O_NONBLOCK)
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(done, selectors.EVENT_READ)
                submit(root, ticket, autostart, channel)
                if gate is not None:
                    # A long poll must never block another client's submission.
                    fcntl.flock(gate, fcntl.LOCK_UN)
                if not selector.select(REPLY_TIMEOUT):
                    raise PortError("Daemon did not reply. Check session state before retrying.")
            reply = json.loads((directory / "out").read_bytes())
        finally:
            os.close(done)
    finally:
        shutil.rmtree(directory, ignore_errors=True)
    if "error" in reply:
        raise PortError(reply["error"])
    return reply["result"]


def respond(directory: Path, response: bytes):
    (directory / "out").write_bytes(response)
    fd = os.open(directory / "done", os.O_WRONLY | os.O_NONBLOCK)
    try:
        os.write(fd, b".")
    finally:
        os.close(fd)


async def listen(root, port):
    path = root / "requests"
    path.unlink(missing_ok=True)
    os.mkfifo(path, 0o600)
    fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)
    loop = asyncio.get_running_loop()
    requests = set()
    buffer = bytearray()

    def on_readable():
        buffer.extend(os.read(fd, 4096))
        while b"\n" in buffer:
            ticket, _, rest = buffer.partition(b"\n")
            buffer[:] = rest
            if re.fullmatch(rb"[0-9a-f]{32}", ticket):
                task = asyncio.create_task(port.handle(root / ("rpc-" + ticket.decode())))
                requests.add(task)
                task.add_done_callback(requests.discard)

    loop.add_reader(fd, on_readable)
    try:
        # Some restricted hosts disallow the socketpair wakeup used by
        # asyncio's child watcher. Bound its latency, even with no clients.
        while not port.stopping.is_set():
            try:
                await asyncio.wait_for(port.stopping.wait(), 0.25)
            except asyncio.TimeoutError:
                pass
    finally:
        loop.remove_reader(fd)
        os.close(fd)
        path.unlink(missing_ok=True)
        port.notify()
        await asyncio.gather(*requests, return_exceptions=True)
