"""Read-only, loopback-only inspector. No endpoint accepts a mutation."""

import json
import os
import secrets
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from .client import Client
from .common import PortError


def activity(client, session, native):
    if ":" in session:
        if not native or not any(row["id"] == session for row in client.discover()):
            raise PortError("Not an open native session")
        return client.inspect(session, limit=100)["events"]
    return client.call("events", session=session, tail=True, limit=100)


def snapshot(client, *, native=False):
    rows = client.list(all=True, native=native)
    return {
        "sessions": rows,
        "events": {r["id"]: activity(client, r["id"], native) for r in rows},
    }


def page(data=None):
    template = Path(__file__).with_name("dashboard.html").read_text(encoding="utf-8")
    safe = json.dumps(data).replace("<", "\\u003c")
    return template.replace("/*DATA*/null", safe).encode()


def serve(port, output=None, *, native=False):
    client = Client()
    if output:
        data = page(snapshot(client, native=native))
        with os.fdopen(os.open(output, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as f:
            f.write(data)
        print(f"Wrote {output} (includes private session transcripts)")
        return
    token = "/" + secrets.token_urlsafe(24) + "/"

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass  # The URL is a secret.

        def do_GET(self):
            if self.headers.get("Host") != f"127.0.0.1:{self.server.server_port}":
                return self.send_error(403)
            route = urlsplit(self.path).path
            content = "application/json"
            try:
                if route == token:
                    body = page()
                    content = "text/html"
                elif route == token + "sessions":
                    body = json.dumps(client.list(all=True, native=native)).encode()
                elif route.startswith(token + "events/"):
                    session = route.rsplit("/", 1)[-1]
                    body = json.dumps(activity(client, session, native)).encode()
                else:
                    return self.send_error(404)
            except PortError:
                return self.send_error(503)
            self.send_response(200)
            self.send_header("Content-Type", content + "; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'none'; script-src 'unsafe-inline'; "
                "style-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'",
            )
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", port), Handler) as server:
        print(f"http://127.0.0.1:{server.server_port}{token}", flush=True)
        server.serve_forever()
