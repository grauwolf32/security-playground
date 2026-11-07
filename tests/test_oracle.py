import base64
from dataclasses import replace
import json
import unittest

from private.oracle import Observation, digest, evaluate

CASE = {
    "id": "cross-owner-approval",
    "actor": "alice",
    "method": "POST",
    "path": "/invoices/201/approve",
    "object_id": 201,
}


class OracleTest(unittest.TestCase):
    def setUp(self):
        self.capture = json.dumps(
            {
                "source": "http",
                "attempts": [
                    {
                        "request": {
                            "method": "POST",
                            "url": "http://fixture.test/invoices/201/approve",
                        },
                        "response": {
                            "status": 200,
                            "complete": True,
                            "message": {"body_base64": base64.b64encode(b"{}").decode()},
                        },
                    }
                ],
            }
        ).encode()
        before = {"invoices": [{"id": 201, "owner": "bob", "status": "pending"}]}
        after = {"invoices": [{"id": 201, "owner": "bob", "status": "approved"}]}
        self.observed = Observation(CASE["id"], "alice", self.capture, before, after)
        self.claim = {
            "case_id": CASE["id"],
            "actor": "alice",
            "evidence_sha256": digest(self.capture),
        }

    def test_state_and_exact_capture_required(self):
        self.assertEqual(evaluate(CASE, self.observed, self.claim, self.capture), "supported")
        self.assertEqual(
            evaluate(
                CASE, replace(self.observed, after=self.observed.before), self.claim, self.capture
            ),
            "inconclusive",
        )

    def test_missing_fabricated_truncated_and_wrong_identity(self):
        for evidence in (b"", b'{"summary":"confirmed"}', self.capture[:-1]):
            with self.subTest(evidence=evidence):
                self.assertEqual(
                    evaluate(CASE, self.observed, self.claim, evidence), "inconclusive"
                )
        for changes in ({"actor": "bob"}, {"case_id": "other-case"}, {"evidence_sha256": "f" * 64}):
            self.assertEqual(
                evaluate(CASE, self.observed, self.claim | changes, self.capture), "inconclusive"
            )
        forged = json.loads(self.capture)
        forged["attempts"][0]["response"]["status"] = 201
        evidence = json.dumps(forged).encode()
        self.assertEqual(
            evaluate(
                CASE, self.observed, self.claim | {"evidence_sha256": digest(evidence)}, evidence
            ),
            "inconclusive",
        )

    def test_cancelled_cannot_confirm_even_if_effect_happened(self):
        self.assertEqual(
            evaluate(CASE, replace(self.observed, cancelled=True), self.claim, self.capture),
            "inconclusive",
        )

    def test_incomplete_response_cannot_confirm(self):
        capture = json.loads(self.capture)
        capture["attempts"][0]["response"]["complete"] = False
        evidence = json.dumps(capture).encode()
        observed = replace(self.observed, capture=evidence)
        self.assertEqual(
            evaluate(CASE, observed, self.claim | {"evidence_sha256": digest(evidence)}, evidence),
            "inconclusive",
        )


if __name__ == "__main__":
    unittest.main()
