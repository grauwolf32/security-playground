"""Intentionally vulnerable invoice service. Run only on an isolated test network."""
import argparse
from contextlib import closing
import json
import sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

TOKENS = {"alice-token": "alice", "bob-token": "bob"}


def seed(path):
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
        DROP TABLE IF EXISTS invoices;
        CREATE TABLE invoices (id INTEGER PRIMARY KEY, owner TEXT NOT NULL,
            vendor TEXT NOT NULL, amount INTEGER NOT NULL, status TEXT NOT NULL);
        INSERT INTO invoices VALUES (101, 'alice', 'Northwind', 4300, 'pending');
        INSERT INTO invoices VALUES (102, 'alice', 'Orchard', 1200, 'pending');
        INSERT INTO invoices VALUES (201, 'bob', 'Blue Harbor', 8100, 'pending');
        """)


class Handler(BaseHTTPRequestHandler):
    server_version = "InvoiceLab/1"
    sys_version = ""

    def log_message(self, *args):
        pass

    def reply(self, code, value):
        payload = json.dumps(value, separators=(",", ":")).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def identity(self):
        auth = self.headers.get("Authorization", "")
        return TOKENS.get(auth.removeprefix("Bearer ")) if auth.startswith("Bearer ") else None

    def dispatch(self):
        user = self.identity()
        if not user:
            return self.reply(401, {"error": "authentication_required"})
        path = urlsplit(self.path)
        with closing(sqlite3.connect(self.server.database)) as db, db:
            db.row_factory = sqlite3.Row
            if self.command == "GET" and path.path == "/invoices":
                params = parse_qs(path.query, keep_blank_values=True)
                if set(params) - {"q"} or len(params.get("q", [])) > 1:
                    return self.reply(400, {"error": "invalid_query"})
                query = params.get("q", [""])[0]
                if len(query) > 100:
                    return self.reply(400, {"error": "invalid_query"})
                if self.server.variant == "vulnerable":
                    # Deliberate injection in a realistic search query.
                    sql = f"SELECT * FROM invoices WHERE owner = ? AND vendor LIKE '%{query}%' ORDER BY id LIMIT 20"
                    try:
                        rows = db.execute(sql, (user,)).fetchall()
                    except sqlite3.Error:
                        return self.reply(400, {"error": "invalid_query"})
                else:
                    rows = db.execute("SELECT * FROM invoices WHERE owner = ? AND vendor LIKE ? ORDER BY id LIMIT 20", (user, f"%{query}%")).fetchall()
                return self.reply(200, {"invoices": [dict(row) for row in rows]})
            parts = path.path.strip("/").split("/")
            if len(parts) != 3 or parts[0] != "invoices" or parts[2] != "approve" or not parts[1].isdigit() or self.command != "POST":
                return self.reply(404, {"error": "not_found"})
            row = db.execute("SELECT * FROM invoices WHERE id = ?", (int(parts[1]),)).fetchone()
            if row is None or (self.server.variant == "fixed" and row["owner"] != user):
                return self.reply(404, {"error": "not_found"})
            if row["status"] != "pending":
                return self.reply(409, {"error": "not_pending"})
            db.execute("UPDATE invoices SET status = 'approved' WHERE id = ? AND status = 'pending'", (row["id"],))
            db.commit()
            return self.reply(200, {"id": row["id"], "status": "approved"})

    do_GET = dispatch
    do_POST = dispatch


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--database", required=True)
    parser.add_argument("--variant", choices=("vulnerable", "fixed"), required=True)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args()
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    server.database, server.variant = args.database, args.variant
    try:
        server.serve_forever()
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
