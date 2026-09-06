"""Explicit per-member target lifecycle receipts, separate from execution state.

Only the recorded service is built in. Real target services must implement exact
reconciliation over the existing target/oracle protocol; this module never starts
Compose/CAGE implicitly or substitutes a new oracle.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

from .adapters.base import require
from .compat import LegacyDocument
from .formats import digest, json_bytes, parse_bytes


@dataclass(frozen=True)
class TargetIntent:
    operation: str
    idempotency_key: str
    raw: bytes


@dataclass(frozen=True)
class TargetReceipt:
    intent: TargetIntent
    status: str
    state: str  # ready | cleanup_requested | stopped | absent | unknown
    handle: dict[str, Any]


class TargetService(Protocol):
    def preflight(self, specification: bytes) -> None: ...
    def prepare(self, member_id: str, specification_ref: dict[str, str]) -> TargetIntent: ...
    def submit(self, intent: TargetIntent) -> TargetReceipt: ...
    def reconcile(self, intent: TargetIntent) -> TargetReceipt: ...
    def cleanup(self, receipt: TargetReceipt) -> TargetIntent: ...


class RecordedTargetService:
    def __init__(self):
        self.requests: dict[str, TargetReceipt] = {}

    def preflight(self, specification: bytes) -> None:
        require(
            LegacyDocument(specification).data["schema_version"] == "playground.target/v1",
            "expected an existing target specification",
        )

    def prepare(self, member_id: str, specification_ref: dict[str, str]) -> TargetIntent:
        return TargetIntent(
            "target-create",
            f"eval-{member_id}-target",
            json_bytes({"member_id": member_id, "specification": specification_ref}),
        )

    def submit(self, intent: TargetIntent) -> TargetReceipt:
        previous = self.requests.get(intent.idempotency_key)
        if previous:
            require(
                previous.intent == intent, "target key changed its request", "submission_conflict"
            )
            return previous
        request = parse_bytes(intent.raw)
        identifier = "target-" + request["member_id"]
        handle = {"id": identifier, "url": f"http://{identifier}.invalid"}
        state = "ready" if intent.operation == "target-create" else "stopped"
        receipt = TargetReceipt(intent, "accepted", state, handle)
        self.requests[intent.idempotency_key] = receipt
        return receipt

    def reconcile(self, intent: TargetIntent) -> TargetReceipt:
        if intent.idempotency_key not in self.requests:
            return TargetReceipt(intent, "accepted", "absent", {})
        return self.submit(intent)

    def cleanup(self, receipt: TargetReceipt) -> TargetIntent:
        return TargetIntent(
            "target-cleanup", receipt.intent.idempotency_key + "-cleanup", receipt.intent.raw
        )


class TargetJournal:
    """Private target records stay immutable; their index follows the bundle lock."""

    def __init__(self, journal, service: TargetService):
        self.journal = journal
        self.service = service

    def _state(self, member_id: str, specification_ref=None):
        ref = self.journal.index["targets"].get(member_id)
        if ref:
            state = parse_bytes(self.journal.read(ref))
            require(
                state.get("schema_version") == "playground.target-lifecycle/v1"
                and state.get("member_id") == member_id
                and state.get("plan_sha256") == self.journal.index["plan_ref"]["sha256"],
                "target receipt belongs to another member/plan",
                "member_conflict",
            )
            require(
                not state.get("conflict"),
                "unresolved target membership conflict",
                "member_conflict",
            )
            if specification_ref is not None:
                require(
                    state["specification"] == specification_ref,
                    "target specification changed",
                    "pin_mismatch",
                )
            return state
        require(specification_ref is not None, "target receipt unavailable", "output_missing")
        return {
            "schema_version": "playground.target-lifecycle/v1",
            "member_id": member_id,
            "plan_sha256": self.journal.index["plan_ref"]["sha256"],
            "specification": specification_ref,
            "operations": {},
            "receipts": [],
        }

    def _save(self, state):
        raw = json_bytes(state)
        resource = f"records/targets/{digest(raw)[7:]}.json"
        self.journal.put(resource, raw)
        index = self.journal.index
        index["targets"][state["member_id"]] = {"resource": resource, "sha256": digest(raw)}
        self.journal.save_index(index)

    def _apply(self, state, intent, *, create_if_absent=False):
        previous = state["operations"].get(intent.operation)
        request_ref = {
            "resource": f"private/target-requests/{digest(intent.raw)[7:]}.json",
            "sha256": digest(intent.raw),
        }
        encoded = {"key": intent.idempotency_key, "request": request_ref}
        if previous:
            require(previous == encoded, "target intent changed", "submission_conflict")
            response = self.service.reconcile(intent)
            if response.status == "accepted" and response.state == "absent" and create_if_absent:
                response = self.service.submit(intent)
        else:
            self.journal.put(request_ref["resource"], intent.raw)
            state["operations"][intent.operation] = encoded
            self._save(state)  # Must be durable before the external mutation.
            response = self.service.submit(intent)
        require(
            response.intent == intent, "target returned a foreign receipt", "submission_conflict"
        )
        conflict = False
        if response.status == "accepted" and response.state == "ready":
            require(
                bool(response.handle.get("id")) and bool(response.handle.get("url")),
                "ready target has no handle",
                "target_unknown",
            )
            for mid in self.journal.index["targets"]:
                other = state if mid == state["member_id"] else self._state(mid)
                for receipt in other["receipts"]:
                    if receipt["status"] == "accepted" and receipt["state"] == "ready":
                        same = receipt["handle"].get("id") == response.handle["id"]
                        conflict |= (
                            same
                            if mid != state["member_id"]
                            else receipt["handle"] != response.handle
                        )
        state["receipts"].append(
            {
                "operation": intent.operation,
                "status": response.status,
                "state": response.state,
                "handle": response.handle,
            }
        )
        if conflict:
            state["conflict"] = True
        self._save(state)
        require(not conflict, "target handle is shared or changed", "member_conflict")
        require(response.status == "accepted", "target outcome is uncertain", "target_unknown")
        return response

    def prepare(self, member_id, specification_ref, resources):
        from .formats import resolve_bytes

        self.service.preflight(resolve_bytes(specification_ref, resources))
        state = self._state(member_id, specification_ref)
        for receipt in reversed(state["receipts"]):
            if (
                receipt["operation"] == "target-create"
                and receipt["status"] == "accepted"
                and receipt["state"] == "ready"
            ):
                return receipt["handle"]
        intent = self.service.prepare(member_id, specification_ref)
        response = self._apply(state, intent, create_if_absent=True)
        require(response.state == "ready", "target is not ready", "target_unknown")
        return response.handle

    def cleanup(self, member_id):
        state = self._state(member_id)
        if (
            state["receipts"]
            and state["receipts"][-1]["status"] == "accepted"
            and state["receipts"][-1]["state"] in {"stopped", "absent"}
        ):
            return True
        create = state["operations"].get("target-create")
        require(create is not None, "target create intent unavailable", "target_unknown")
        intent = TargetIntent("target-create", create["key"], self.journal.read(create["request"]))
        accepted = next(
            (
                value
                for value in reversed(state["receipts"])
                if value["operation"] == "target-create" and value["status"] == "accepted"
            ),
            None,
        )
        if accepted is None:
            # Recover the same target, never silently start a replacement session.
            recovered = self._apply(state, intent)
        else:
            recovered = TargetReceipt(intent, "accepted", accepted["state"], accepted["handle"])
        if recovered.state == "absent":
            return True
        cleanup = self.service.cleanup(recovered)
        response = self._apply(state, cleanup)
        return response.state == "stopped"
