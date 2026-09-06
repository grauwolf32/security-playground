"""Provider-neutral execution boundary; expected data never enters this module."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

from ..formats import (
    CORE_UNITS,
    ExecutionCase,
    FormatError,
    FrozenRecord,
    digest,
    freeze_record,
    json_bytes,
    parse_bytes,
)


def require(condition: bool, message: str, code: str = "invalid_document") -> None:
    if not condition:
        raise FormatError(code, message)


def visible_case(case: ExecutionCase) -> ExecutionCase:
    """Reject accidentally supplied hidden data rather than filtering it after use."""
    require(
        set(case) == {"id", "task", "inputs", "requires", "outputs"},
        "adapter requires only the execution projection",
    )
    freeze_record(
        {
            "schema_version": "playground.case/v2",
            **case,
            "evaluation": {"ground_truth": {}, "assertions": {}},
            "provenance": {"sources": []},
        }
    )
    return case


@dataclass(frozen=True)
class Preflight:
    status: str  # supported | unsupported | blocked
    reason: str | None = None
    pins: dict[str, dict[str, Any]] = field(default_factory=dict)
    resources: dict[str, bytes] = field(default_factory=dict)


@dataclass(frozen=True)
class Intent:
    """One exact private mutation request, to be journaled before submit/reconcile.

    Multi-step providers prepare the next intent from already persisted receipts.
    The runner owns durable storage; adapters never perform hidden setup mutations.
    """

    provider: str
    connection_id: str
    operation: str
    idempotency_key: str
    raw: bytes

    @property
    def sha256(self) -> str:
        return digest(self.raw)

    @property
    def request(self) -> dict[str, Any]:
        value = parse_bytes(self.raw)
        require(isinstance(value, dict), "intent request must be an object")
        return value

    @property
    def ref(self) -> dict[str, str]:
        return {"resource": f"private/requests/{self.sha256[7:]}.json", "sha256": self.sha256}


@dataclass(frozen=True)
class Receipt:
    intent: Intent
    status: str  # accepted | uncertain | rejected | unknown
    execution_refs: tuple[dict[str, str], ...] = ()
    private: dict[str, Any] = field(default_factory=dict)
    diagnostics: tuple[str, ...] = ()


@dataclass(frozen=True)
class Observation:
    execution: dict[str, Any]
    usage: dict[str, Any]
    resources: dict[str, bytes]
    sources: tuple[dict[str, Any], ...]
    diagnostics: tuple[str, ...] = ()
    private: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Collection:
    outputs: dict[str, dict[str, Any]] = field(default_factory=dict)
    evidence: tuple[dict[str, Any], ...] = ()
    resources: dict[str, bytes] = field(default_factory=dict)
    gaps: tuple[str, ...] = ()
    diagnostics: tuple[str, ...] = ()

    @property
    def status(self) -> str:
        return "complete" if not self.gaps else "partial" if self.outputs else "unavailable"


def retain(resource: str, raw: bytes, media_type: str) -> dict[str, Any]:
    return {
        "resource": resource,
        "sha256": digest(raw),
        "size_bytes": len(raw),
        "media_type": media_type,
    }


def unknown_usage(member_id: str, refs: list[dict[str, str]], reason: str) -> dict[str, Any]:
    return {
        name: {
            "value": None,
            "unit": unit,
            "completeness": "unavailable",
            "source_refs": [],
            "scope": {
                "member_id": member_id,
                "execution_refs": refs,
                "missing": [reason],
                "interval": None,
            },
        }
        for name, unit in CORE_UNITS.items()
    }


def result_record(
    *,
    experiment_id: str,
    member_id: str,
    plan_sha256: str,
    observed_at: str,
    observation: Observation,
    collection: Collection,
    previous_result=None,
) -> FrozenRecord:
    """Combine observed execution and collection without any quality judgment."""
    return freeze_record(
        {
            "schema_version": "playground.result/v2",
            "experiment_id": experiment_id,
            "member_id": member_id,
            "plan_sha256": plan_sha256,
            "observed_at": observed_at,
            "previous_result": previous_result,
            "execution": observation.execution,
            "collection": {"status": collection.status, "gaps": list(collection.gaps)},
            "outputs": collection.outputs,
            "evidence": list(collection.evidence),
            "usage": observation.usage,
            "provenance": {"sources": list(observation.sources)},
            "diagnostics": [
                {"code": code, "message": code}
                for code in (*observation.diagnostics, *collection.diagnostics)
            ],
        }
    )


class ExecutionAdapter(Protocol):
    def preflight(self, case: ExecutionCase, binding: FrozenRecord) -> Preflight: ...

    def prepare(
        self,
        case: ExecutionCase,
        binding: FrozenRecord,
        *,
        member_id: str,
        resources: Mapping[str, bytes],
        receipts: Mapping[str, Receipt],
        labels: Mapping[str, str],
        target_handle: Mapping[str, Any] | None = None,
    ) -> Intent | None: ...

    def submit(self, intent: Intent, resources: Mapping[str, bytes]) -> Receipt: ...

    def reconcile(self, intent: Intent, resources: Mapping[str, bytes]) -> Receipt: ...

    def observe(self, receipt: Receipt, *, member_id: str) -> Observation: ...

    def cancel(self, receipt: Receipt) -> Intent: ...

    def collect(
        self,
        case: ExecutionCase,
        binding: FrozenRecord,
        observation: Observation,
    ) -> Collection: ...


def check_replay(intent: Intent, previous: Receipt | None) -> None:
    if previous is not None:
        require(
            previous.intent == intent,
            "same operation changed its request or key",
            "submission_conflict",
        )
        require(
            previous.status == "accepted",
            "reconcile prior intent before preparing next",
            "submission_unknown",
        )


def intent_for(
    provider: str, connection: str, member: str, operation: str, request: dict
) -> Intent:
    key = f"eval-{member}" + (f"-{operation}" if operation != "run-create" else "")
    require(len(key) <= 128, "provider idempotency key exceeds bound")
    return Intent(provider, connection, operation, key, json_bytes(request))


def require_observed_pins(preflight: Preflight, expected: Mapping[str, Any]) -> None:
    """Fail strict pre-submit comparison on unknown, operator-only or changed pins."""
    require(
        preflight.status == "supported",
        "provider preflight is not supported",
        "capability_unsupported",
    )
    for name, value in expected.items():
        pin = preflight.pins.get(name, {})
        require(
            value is not None and pin.get("origin") == "observed" and pin.get("value") == value,
            "required observed pin missing or changed",
            "pin_mismatch",
        )
