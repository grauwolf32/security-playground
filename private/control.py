"""Private fixture controls. Runs only in a network=none container; never target-facing."""

import json
import sqlite3
from contextlib import closing
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from invoice_lab import seed

DATABASE = "/state/target.sqlite"
BARRIER = Path("/state/approval.hold")
AUDIT = Path("/state/requests.log")


def snapshot():
    with closing(sqlite3.connect(DATABASE)) as db:
        db.row_factory = sqlite3.Row
        return {
            "invoices": [dict(row) for row in db.execute("SELECT * FROM invoices ORDER BY id")],
            "users": [dict(row) for row in db.execute("SELECT * FROM users ORDER BY name")],
            "requests": len(AUDIT.read_bytes().splitlines()) if AUDIT.exists() else 0,
            "entered": BARRIER.with_suffix(".entered").exists(),
        }


class Control(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path != "/snapshot":
            self.send_error(404)
            return
        self.respond(snapshot())

    def do_POST(self):
        if self.path == "/reset":
            seed(DATABASE)
            AUDIT.unlink(missing_ok=True)
            BARRIER.unlink(missing_ok=True)
            BARRIER.with_suffix(".entered").unlink(missing_ok=True)
        elif self.path == "/hold":
            BARRIER.write_text("hold")
            BARRIER.with_suffix(".entered").unlink(missing_ok=True)
        elif self.path == "/release":
            BARRIER.unlink(missing_ok=True)
        else:
            self.send_error(404)
            return
        self.respond(snapshot())

    def respond(self, data):
        body = json.dumps(data).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    seed(DATABASE)
    HTTPServer(("127.0.0.1", 19091), Control).serve_forever()
