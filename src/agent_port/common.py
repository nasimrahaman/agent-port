"""Wire conventions and private local paths shared by daemon and clients."""

import json
import os
from pathlib import Path

PROVIDERS = ("codex", "claude", "echo")
MAX_FRAME = 16 * 1024 * 1024
LONG_POLL = 15


class PortError(Exception):
    """An operation rejected by agent-port."""


class TurnError(PortError):
    """A provider failed or was interrupted. Full turn data is in .turn."""

    def __init__(self, turn):
        self.turn = turn
        super().__init__(turn["error"] or turn["status"])


def home():
    return Path(os.environ.get("AGP_HOME", "~/.agent-port")).expanduser().resolve()


def ensure_home():
    root = home()
    root.mkdir(exist_ok=True, mode=0o700, parents=True)
    st = root.stat()
    if st.st_uid != os.geteuid() or st.st_mode & 0o077:
        raise PortError(f"AGP_HOME must be private and owned by you (mode 700): {root}")
    return root


def frame(body):
    data = (json.dumps(body, ensure_ascii=False, allow_nan=False) + "\n").encode()
    if len(data) > MAX_FRAME:
        raise PortError("Message too large")
    return data
