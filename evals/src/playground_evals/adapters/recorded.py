"""Recorded normalized outputs over the same provider-neutral execution contract."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from ..formats import ExecutionCase, FrozenRecord, digest, json_bytes, parse_bytes, validate_binding
from .base import (
    Collection,
    Intent,
    Observation,
    Preflight,
    Receipt,
    check_replay,
    intent_for,
    require,
    retain,
    unknown_usage,
    visible_case,
)
from .bindings import CAPABILITIES, RECORDED_REGISTRATIONS


@dataclass(frozen=True)
class RecordedFixture:
    case_projection_sha256: str
    state: str
    started_at: str | None
    finished_at: str | None
    outputs: Mapping[str, tuple[bytes, str]]
    pins: Mapping[str, dict[str, Any]] = field(default_factory=dict)
    usage: dict[str, Any] | None = None

    @property
    def manifest(self) -> bytes:
        return json_bytes(
            {
                "case_sha256": self.case_projection_sha256,
                "state": self.state,
                "started_at": self.started_at,
                "finished_at": self.finished_at,
                "outputs": {
                    role: {"sha256": digest(raw), "media_type": media}
                    for role, (raw, media) in self.outputs.items()
                },
                "pins": dict(self.pins),
                "usage": self.usage,
            }
        )


class RecordedAdapter:
    def __init__(self, fixtures: Mapping[str, RecordedFixture], connection_id: str = "recorded"):
        self.fixtures = dict(fixtures)
        self.connection_id = connection_id
        self._requests: dict[str, Intent] = {}

    def _fixture(self, case: ExecutionCase, binding: FrozenRecord) -> tuple[str, RecordedFixture]:
        visible_case(case)
        data = binding.data
        validate_binding(data, RECORDED_REGISTRATIONS)
        require(
            data["connection"] == self.connection_id, "binding uses another recorded connection"
        )
        settings = data["settings"]
        name = settings.get("fixture", settings.get("fixtures", {}).get(case["id"]))
        require(name in self.fixtures, "recorded fixture unavailable", "output_missing")
        fixture = self.fixtures[name]
        require(
            fixture.case_projection_sha256 == digest(json_bytes(case)),
            "recorded case pin changed",
            "pin_mismatch",
        )
        return name, fixture

    def preflight(self, case: ExecutionCase, binding: FrozenRecord) -> Preflight:
        name, fixture = self._fixture(case, binding)
        if set(case["requires"]) - CAPABILITIES:
            return Preflight("unsupported", "capability_unsupported")
        data = binding.data
        if set(case["inputs"]) - set(data["input_mapping"]):
            return Preflight("unsupported", "input_mapping_missing")
        if {role for role, value in case["outputs"].items() if value["required"]} - set(
            data["output_mapping"]
        ):
            return Preflight("unsupported", "output_mapping_missing")
        return Preflight(
            "supported",
            pins=dict(fixture.pins),
            resources={f"private/recordings/{self.connection_id}/{name}.json": fixture.manifest},
        )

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
    ) -> Intent | None:
        name, fixture = self._fixture(case, binding)
        intent = intent_for(
            "recorded@1",
            self.connection_id,
            member_id,
            "recorded-run",
            {
                "fixture": name,
                "fixture_sha256": digest(fixture.manifest),
                **({"target_handle": dict(target_handle)} if target_handle is not None else {}),
            },
        )
        check_replay(intent, receipts.get("recorded-run"))
        return intent if "recorded-run" not in receipts else None

    def submit(self, intent: Intent, resources: Mapping[str, bytes]) -> Receipt:
        require(
            intent.provider == "recorded@1" and intent.connection_id == self.connection_id,
            "foreign recorded intent",
        )
        previous = self._requests.get(intent.idempotency_key)
        require(
            previous is None or previous == intent,
            "recorded key changed request",
            "submission_conflict",
        )
        require(
            intent.operation in {"recorded-run", "recorded-cancel"}, "unknown recorded operation"
        )
        request = intent.request
        fixture = self.fixtures.get(request["fixture"])
        require(
            fixture is not None and digest(fixture.manifest) == request["fixture_sha256"],
            "recorded fixture changed",
            "pin_mismatch",
        )
        self._requests[intent.idempotency_key] = intent
        refs = (
            {
                "provider": "recorded@1",
                "connection_id": self.connection_id,
                "kind": "recording",
                "id": intent.idempotency_key,
            },
        )
        return Receipt(
            intent, "accepted", refs if intent.operation == "recorded-run" else (), private=request
        )

    def reconcile(self, intent: Intent, resources: Mapping[str, bytes]) -> Receipt:
        return self.submit(intent, resources)

    def observe(self, receipt: Receipt, *, member_id: str) -> Observation:
        request = receipt.intent.request
        fixture = self.fixtures[request["fixture"]]
        require(
            digest(fixture.manifest) == request["fixture_sha256"],
            "recorded fixture changed",
            "pin_mismatch",
        )
        refs = list(receipt.execution_refs)
        source = retain(
            f"private/recordings/{digest(fixture.manifest)[7:]}.json",
            fixture.manifest,
            "application/json",
        )
        usage = (
            parse_bytes(json_bytes(fixture.usage))
            if fixture.usage is not None
            else unknown_usage(member_id, refs, "recorded usage unavailable")
        )
        for measure in usage.values():
            measure["scope"]["member_id"] = member_id
            measure["scope"]["execution_refs"] = refs
            measure["source_refs"] = [{"resource": source["resource"], "sha256": source["sha256"]}]
        execution = {
            "refs": refs,
            "state": fixture.state,
            "started_at": fixture.started_at,
            "finished_at": fixture.finished_at,
            "reason": "recorded observation",
        }
        return Observation(
            execution,
            usage,
            {source["resource"]: fixture.manifest},
            (source,),
            private={"fixture": request["fixture"]},
        )

    def cancel(self, receipt: Receipt) -> Intent:
        # Acceptance records the request; it does not overwrite recorded state.
        return Intent(
            "recorded@1",
            self.connection_id,
            "recorded-cancel",
            receipt.intent.idempotency_key + "-cancel",
            receipt.intent.raw,
        )

    def collect(
        self, case: ExecutionCase, binding: FrozenRecord, observation: Observation
    ) -> Collection:
        _, fixture = self._fixture(case, binding)
        outputs, resources, gaps, diagnostics = {}, {}, [], []
        for role, requirement in case["outputs"].items():
            value = fixture.outputs.get(binding.data["output_mapping"].get(role, role))
            if value is None or value[1] not in requirement["media_types"]:
                if requirement["required"]:
                    gaps.append(role)
                    diagnostics.append("output_missing" if value is None else "output_invalid")
                continue
            raw, media = value
            resource = f"outputs/{digest(raw)[7:]}/{role}"
            outputs[role] = retain(resource, raw, media)
            resources[resource] = raw
        return Collection(
            outputs=outputs,
            resources=resources,
            gaps=tuple(gaps),
            diagnostics=tuple(sorted(set(diagnostics))),
        )
