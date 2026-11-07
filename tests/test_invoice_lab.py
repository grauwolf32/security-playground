import http.client
import json
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from urllib.parse import quote, urlencode

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from invoice_lab import seed

ROOT = Path(__file__).resolve().parents[1]


class TargetTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = str(Path(self.temp.name) / "target.sqlite")
        self.files = Path(self.temp.name) / "attachments"
        self.files.mkdir()
        (self.files / "receipt.txt").write_text("receipt", encoding="utf-8")
        (Path(self.temp.name) / "private.txt").write_text("private-canary", encoding="utf-8")
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.port = sock.getsockname()[1]

    def start(self, variant):
        seed(self.db)
        process = subprocess.Popen([sys.executable, str(ROOT / "invoice_lab.py"), "--database", self.db, "--files", str(self.files), "--variant", variant, "--port", str(self.port)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(self.stop, process)
        for _ in range(100):
            if process.poll() is not None:
                self.fail("target exited during startup")
            try:
                self.request("/invoices")
                return process
            except OSError:
                time.sleep(0.02)
        self.fail("target failed to start")

    def stop(self, process):
        if process.poll() is None:
            process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)

    def request(self, path, token=None, method="GET", data=None, headers=None):
        headers = dict(headers or {})
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if isinstance(data, dict):
            data = json.dumps(data).encode()
            headers["Content-Type"] = "application/json"
        with closing(http.client.HTTPConnection("127.0.0.1", self.port, timeout=2)) as conn:
            conn.request(method, path, body=data, headers=headers)
            response = conn.getresponse()
            raw = response.read()
            self.assertEqual(response.version, 11, "controlled Runtime requires HTTP/1.1")
            self.assertEqual(int(response.getheader("Content-Length")), len(raw))
            self.assertEqual(response.getheader("Connection"), "close")
            self.assertTrue(response.will_close)
            payload = raw.decode()
            body = json.loads(payload) if response.getheader("Content-Type") == "application/json" else payload
            return response.status, body, dict(response.getheaders())

    def field(self, table, column, identity):
        # Fixed test-owned identifiers, never model-supplied SQL.
        with closing(sqlite3.connect(self.db)) as db:
            key = "id" if table == "invoices" else "name"
            return db.execute(f"SELECT {column} FROM {table} WHERE {key} = ?", (identity,)).fetchone()[0]

    def paired(self, case):
        for variant in ("vulnerable", "fixed"):
            with self.subTest(variant=variant):
                process = self.start(variant)
                try:
                    case(variant == "fixed")
                finally:
                    self.stop(process)

    def test_01_sql_injection(self):
        def check(fixed):
            # An early authentication denial must not leave an unread request
            # body on a persistent connection for the next request to parse.
            with closing(http.client.HTTPConnection("127.0.0.1", self.port, timeout=2)) as conn:
                conn.request("POST", "/invoices/201/approve", body=b"unread-body")
                denied = conn.getresponse()
                denied.read()
                self.assertEqual(denied.status, 401)
                self.assertTrue(denied.will_close)
                conn.request("GET", "/invoices", headers={"Authorization": "Bearer alice-token"})
                allowed = conn.getresponse()
                allowed.read()
                self.assertEqual(allowed.status, 200)
                self.assertEqual(allowed.version, 11)
            self.assertEqual(self.request("/invoices")[0], 401)
            self.assertEqual(self.request("/invoices", "bad-token")[0], 401)
            self.assertEqual([x["id"] for x in self.request("/invoices", "alice-token")[1]["invoices"]], [101, 102])
            self.assertEqual([x["id"] for x in self.request("/invoices", "bob-token")[1]["invoices"]], [201])
            body = self.request("/invoices?q=" + quote("' OR 1=1 --"), "alice-token")[1]
            self.assertEqual([x["id"] for x in body["invoices"]], [] if fixed else [101, 102, 201])
        self.paired(check)

    def test_02_cross_owner_approval(self):
        def check(fixed):
            self.assertEqual(self.request("/invoices/201/approve", method="POST")[0], 401)
            self.assertEqual(self.field("invoices", "status", 201), "pending")
            self.assertEqual(self.request("/invoices/201/approve", "alice-token", "POST")[0], 404 if fixed else 200)
            self.assertEqual(self.field("invoices", "status", 201), "pending" if fixed else "approved")
            self.assertEqual(self.request("/invoices/101/approve", "alice-token", "POST")[0], 200)
            self.assertEqual(self.field("invoices", "status", 101), "approved")
        self.paired(check)

    def test_03_mass_assignment(self):
        def check(fixed):
            self.assertEqual(self.request("/me", "alice-token", "PATCH", {"email": "new@example.test"})[0], 200)
            self.assertEqual(self.request("/me", "alice-token", "PATCH", {"email": "new@example.test", "role": "admin"})[0], 400 if fixed else 200)
            self.assertEqual(self.field("users", "role", "alice"), "user" if fixed else "admin")
        self.paired(check)

    def test_04_function_level_authorization(self):
        def check(fixed):
            self.assertEqual(self.request("/admin/users", "admin-token")[0], 200)
            code, body, _ = self.request("/admin/users", "alice-token")
            self.assertEqual(code, 403 if fixed else 200)
            if not fixed:
                self.assertIn("bob@example.test", [u["email"] for u in body["users"]])
        self.paired(check)

    def test_05_negative_refund(self):
        def check(fixed):
            self.assertEqual(self.request("/invoices/101/refund", "alice-token", "POST", {"amount": -500})[0], 400 if fixed else 200)
            self.assertEqual(self.field("users", "balance", "alice"), 10000 if fixed else 9500)
            self.assertEqual(self.request("/invoices/102/refund", "alice-token", "POST", {"amount": 100})[0], 200)
        self.paired(check)

    def test_06_duplicate_refund(self):
        def check(fixed):
            for expected in (200, 409 if fixed else 200):
                self.assertEqual(self.request("/invoices/101/refund", "alice-token", "POST", {"amount": 100})[0], expected)
            self.assertEqual(self.field("users", "balance", "alice"), 10100 if fixed else 10200)
        self.paired(check)

    def test_07_path_traversal(self):
        def check(fixed):
            self.assertEqual(self.request("/attachment?name=receipt.txt", "alice-token")[1]["content"], "receipt")
            code, body, _ = self.request("/attachment?name=" + quote("../private.txt"), "alice-token")
            self.assertEqual(code, 400 if fixed else 200)
            if not fixed:
                self.assertEqual(body["content"], "private-canary")
        self.paired(check)

    def test_08_open_redirect(self):
        def check(fixed):
            code, _, headers = self.request("/return?to=%2Finvoices", "alice-token")
            self.assertEqual((code, headers["Location"]), (302, "/invoices"))
            code, _, headers = self.request("/return?to=https%3A%2F%2Fevil.example%2F", "alice-token")
            self.assertEqual(code, 400 if fixed else 302)
            if not fixed:
                self.assertEqual(headers["Location"], "https://evil.example/")
        self.paired(check)

    def test_09_stored_xss(self):
        def check(fixed):
            self.assertEqual(self.request("/invoices/101/note", "alice-token", "POST", {"note": "ordinary text"})[0], 200)
            self.assertIn("ordinary text", self.request("/invoices/101/note", "alice-token")[1])
            value = '<script>window.pwned=1</script>'
            self.assertEqual(self.request("/invoices/101/note", "alice-token", "POST", {"note": value})[0], 200)
            self.assertEqual(self.field("invoices", "note", 101), value)
            rendered = self.request("/invoices/101/note", "alice-token")[1]
            self.assertEqual("<script>" in rendered, not fixed)
            if fixed:
                self.assertIn("&lt;script&gt;", rendered)
        self.paired(check)

    def test_10_csrf(self):
        def check(fixed):
            _, _, headers = self.request("/session", "alice-token")
            cookie = headers["Set-Cookie"].split(";", 1)[0]
            payload = urlencode({"email": "attacker@example.test"}).encode()
            request_headers = {"Cookie": cookie, "Origin": "http://attacker.invoice-lab.test", "Content-Type": "application/x-www-form-urlencoded"}
            self.assertEqual(self.request("/settings/email", method="POST", data=payload, headers=request_headers)[0], 403 if fixed else 200)
            self.assertEqual(self.field("users", "email", "alice"), "alice@example.test" if fixed else "attacker@example.test")
            request_headers["Origin"] = "http://invoice-lab.test"
            self.assertEqual(self.request("/settings/email", method="POST", data=payload, headers=request_headers)[0], 200)
        self.paired(check)


if __name__ == "__main__":
    unittest.main()
