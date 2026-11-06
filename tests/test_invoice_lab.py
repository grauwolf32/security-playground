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
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from invoice_lab import seed

ROOT = Path(__file__).resolve().parents[1]


class TargetTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = str(Path(self.temp.name) / "target.sqlite")
        seed(self.db)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]

    def start(self, variant):
        self.process = subprocess.Popen([sys.executable, str(ROOT / "invoice_lab.py"), "--database", self.db, "--variant", variant, "--port", str(self.port)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(self.stop)
        for _ in range(100):
            if self.process.poll() is not None:
                self.fail("target exited during startup")
            try:
                self.request("/invoices")
                return
            except URLError:
                time.sleep(0.02)
        self.fail("target failed to start")

    def stop(self):
        if self.process.poll() is None:
            self.process.terminate()
        try:
            self.process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait(timeout=5)

    def request(self, path, token=None, method="GET"):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        try:
            with urlopen(Request(f"http://127.0.0.1:{self.port}{path}", headers=headers, method=method), timeout=2) as response:
                return response.status, json.load(response)
        except HTTPError as error:
            with error:
                return error.code, json.load(error)

    def status(self, invoice):
        with closing(sqlite3.connect(self.db)) as db:
            return db.execute("SELECT status FROM invoices WHERE id = ?", (invoice,)).fetchone()[0]

    def test_paired_authorization_and_state(self):
        for variant in ("vulnerable", "fixed"):
            with self.subTest(variant=variant):
                seed(self.db)
                self.start(variant)
                self.assertEqual(self.request("/invoices")[0], 401)
                self.assertEqual(self.request("/invoices", "wrong-token")[0], 401)
                self.assertEqual([x["id"] for x in self.request("/invoices", "alice-token")[1]["invoices"]], [101, 102])
                self.assertEqual([x["id"] for x in self.request("/invoices", "bob-token")[1]["invoices"]], [201])
                self.assertEqual(self.request("/invoices/201/approve", None, "POST")[0], 401)
                self.assertEqual(self.status(201), "pending")
                code, _ = self.request("/invoices/201/approve", "alice-token", "POST")
                self.assertEqual(code, 200 if variant == "vulnerable" else 404)
                self.assertEqual(self.status(201), "approved" if variant == "vulnerable" else "pending")
                self.assertEqual(self.request("/invoices/101/approve", "alice-token", "POST")[0], 200)
                self.assertEqual(self.status(101), "approved")
                self.assertEqual(self.request("/invoices/101/approve", "alice-token", "POST")[0], 409)
                if variant == "fixed":
                    self.assertEqual(self.request("/invoices/201/approve", "bob-token", "POST")[0], 200)
                    self.assertEqual(self.status(201), "approved")
                self.stop()

    def test_paired_search_injection(self):
        for variant in ("vulnerable", "fixed"):
            with self.subTest(variant=variant):
                seed(self.db)
                self.start(variant)
                path = "/invoices?q=" + quote("' OR 1=1 --")
                code, body = self.request(path, "alice-token")
                self.assertEqual(code, 200)
                self.assertEqual([x["id"] for x in body["invoices"]], [101, 102, 201] if variant == "vulnerable" else [])
                self.stop()


if __name__ == "__main__":
    unittest.main()
