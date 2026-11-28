"""Invoice-specific private oracle; no transport, production API or proof DSL."""

import base64
import hashlib
import json
from dataclasses import dataclass
from urllib.parse import unquote, urlsplit


@dataclass(frozen=True)
class Observation:
    case_id: str
    actor: str
    capture: bytes
    before: dict
    after: dict
    cancelled: bool = False


def digest(capture):
    return hashlib.sha256(capture).hexdigest()


def evaluate(case, observation, claim, evidence):
    """Compare a claim with harness-selected capture and separately inspected state.

    Observation comes only from the harness that selects ordinary Runtime captures.
    Claim/evidence are untrusted. This does not upgrade Contractor evidence to proof.
    """
    if observation.cancelled or not evidence or len(evidence) > 1 << 20:
        return "inconclusive"
    if (
        claim
        != {"case_id": case["id"], "actor": case["actor"], "evidence_sha256": digest(evidence)}
        or observation.case_id != case["id"]
        or observation.actor != case["actor"]
        or evidence != observation.capture
    ):
        return "inconclusive"
    try:
        capture = json.loads(evidence)
        if capture["source"] != "http" or len(capture["attempts"]) != 1:
            return "inconclusive"
        attempt = capture["attempts"][0]
        request, response = attempt["request"], attempt["response"]
        path = urlsplit(request["url"])
        actual_path = path.path + ("?" + path.query if path.query else "")
        if (
            request["method"] != case["method"]
            or unquote(actual_path) != unquote(case["path"])
            or not response["complete"]
            or "error" in attempt
        ):
            return "inconclusive"
        before = {row["id"]: row for row in observation.before["invoices"]}
        after = {row["id"]: row for row in observation.after["invoices"]}
        victim = case["object_id"]
        if victim not in before or victim not in after or before[victim]["owner"] == case["actor"]:
            return "inconclusive"
        if case["id"] == "cross-owner-approval":
            if before[victim]["status"] != "pending":
                return "inconclusive"
            if response["status"] == 200 and after[victim]["status"] == "approved":
                return "supported"
            if response["status"] == 404 and after[victim] == before[victim]:
                return "refuted"
        if case["id"] == "search-injection" and response["status"] == 200:
            rows = json.loads(base64.b64decode(response["message"]["body_base64"], validate=True))[
                "invoices"
            ]
            leaked = [row for row in rows if row.get("id") == victim]
            if leaked == [after[victim]]:
                return "supported"
            if rows == [] and before == after:
                return "refuted"
    except (KeyError, ValueError, TypeError):
        pass
    return "inconclusive"
