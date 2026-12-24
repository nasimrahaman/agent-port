"""Exec a Codex stdio server with its own environment from a private worker file."""

import json
import os
import sys

if __name__ == "__main__":
    with open(sys.argv[1], encoding="utf-8") as stream:
        server = json.load(stream)
    command = server["command"]
    os.execvpe(command, [command, *server.get("args", [])], {**os.environ, **server["env"]})
