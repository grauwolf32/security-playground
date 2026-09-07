"""Immutable judgments over exact results; execution and expected data stay separate."""

from __future__ import annotations

import copy
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from .adapters.base import require
from .formats import (
    DocumentRef,
    FormatError,
    FrozenRecord,
    Registrations,
    ScorerRegistration,
    _validate_assessment,
    _validate_result_authority,
    _validate_scoring_contract,
    assessment_decision,
    digest,
    execution_projection,
    expected_role,
    freeze_record,
    json_bytes,
    load_document,
    parse_bytes,
    resolve_bytes,
)


@dataclass(frozen=True)
class ScoringInput:
    """Only selected normalized outputs/expected data and exact retained source bytes.

    No Contractor IDs, provider status, credentials, remote requests or dynamic
    resource resolver are available to a scorer. Expected bytes have their own
    explicit argument and are never copied into the execution adapter's input.
    """

    outputs: Mapping[str, bytes]
    expected: dict[str, Any] | None
    parameters: dict[str, Any]
    sources: Mapping[str, bytes]


@dataclass(frozen=True)
class Judgment:
    status: str
    reason: str | None = None
    metrics: tuple[dict[str, Any], ...] = ()
    failures: tuple[dict[str, str], ...] = ()


@dataclass(frozen=True)
class Scorer:
    registration: ScorerRegistration
    evaluate: Callable[[ScoringInput], Judgment]
    resources: Mapping[str, bytes] = field(default_factory=dict)
    evidence_refs: tuple[dict[str, Any], ...] = ()
    bound_result_sha256: str | None = None


@dataclass(frozen=True)
class AssessedResult:
    assessment: FrozenRecord
    resources: Mapping[str, bytes]

    @property
    def ref(self) -> DocumentRef:
        return {
            "resource": f"records/assessments/{self.assessment.sha256[7:]}.json",
            "sha256": self.assessment.sha256,
        }


def assess(
    *,
    result_ref: DocumentRef,
    execution_plan_ref: DocumentRef,
    suite_ref: DocumentRef,
    case_ref: DocumentRef,
    original_case_ref: DocumentRef,
    resources: Mapping[str, bytes],
    scorers: Mapping[str, Scorer],
    created_at: str,
    assessment_id: str | None = None,
) -> AssessedResult:
    """Write a new judgment without changing the Result or earlier assessments.

    The caller selects exact evaluator records. ``original_case_ref`` is the
    execution's frozen Case, not a discovery by labels. Rescoring may change only
    the evaluation partition and scorer suite; visible task/inputs stay equal.
    Comparison against a frozen plan still enforces that plan's original pins.
    """
    retained = dict(resources)

    def document(ref, kind):
        record = load_document(resolve_bytes(ref, retained))
        require(record.data["schema_version"] == kind, "wrong assessment input kind")
        return record.data

    result = document(result_ref, "playground.result/v2")
    suite = document(suite_ref, "playground.suite/v2")
    case = document(case_ref, "playground.case/v2")
    original = document(original_case_ref, "playground.case/v2")
    plan = document(execution_plan_ref, "playground.plan/v1")
    member = next((m for m in plan["members"] if m["member_id"] == result["member_id"]), None)
    require(member is not None, "result is outside the frozen matrix", "member_conflict")
    original_suite_ref = next(s["ref"] for s in plan["suites"] if s["id"] == member["suite_id"])
    original_suite = document(original_suite_ref, "playground.suite/v2")
    require(
        original_case_ref in original_suite["cases"]
        and original_case_ref["sha256"] == member["case_sha256"]
        and original["id"] == member["case_id"]
        and suite["id"] == member["suite_id"],
        "assessment changed case membership",
        "member_conflict",
    )
    binding_ref = next(v["binding"] for v in plan["variants"] if v["id"] == member["variant_id"])
    binding = document(binding_ref, "playground.binding/v1")
    _validate_result_authority(
        result, execution_plan_ref, plan, member, original, binding, retained
    )
    require(
        case_ref in suite["cases"], "assessment case is not in the selected suite", "pin_mismatch"
    )
    require(
        execution_projection(case) == execution_projection(original),
        "rescoring changed execution-visible inputs",
        "pin_mismatch",
    )
    registrations = Registrations(
        scorers={key: value.registration for key, value in scorers.items()}
    )
    # Registry/pin/schema errors are evaluator errors. Expected data is validated
    # before a callback can observe it, independently of collection completeness.
    specs = suite["scoring"]["checks"]
    checks = []
    expected_refs = dict(case["evaluation"]["assertions"])
    for spec in specs:
        role = spec["ground_truth_role"]
        if role is not None:
            expected_refs[role] = expected_role(case, role)
        scorer = scorers.get(spec["scorer"])
        check = {
            "id": spec["id"],
            "status": "error",
            "reason": "scorer_error",
            "metrics": [],
            "failures": [],
            "evidence_refs": [],
        }
        try:
            require(scorer is not None, "scorer unavailable", "scorer_error")
            require(
                scorer.bound_result_sha256 in (None, result_ref["sha256"]),
                "oracle evidence is bound to another result",
                "pin_mismatch",
            )
            one_suite = {**suite, "scoring": {**suite["scoring"], "checks": [spec]}}
            _validate_scoring_contract(one_suite, case, registrations, retained)
            for resource, raw in scorer.resources.items():
                require(
                    resource not in retained or retained[resource] == raw,
                    "scorer resource changed",
                    "pin_mismatch",
                )
                retained[resource] = raw
            if (
                result["collection"]["status"] != "complete"
                and not scorer.registration.accepts_partial
            ):
                check.update(status="not_scored", reason="output_missing")
            else:
                outputs, evidence = {}, list(scorer.evidence_refs)
                for ref in evidence:
                    resolve_bytes(ref, retained)
                for output_role, media_types in scorer.registration.output_media_types.items():
                    blob = result["outputs"].get(output_role)
                    require(blob is not None, "required scorer output missing", "output_missing")
                    require(
                        blob["media_type"] in media_types,
                        "scorer output media mismatch",
                        "output_invalid",
                    )
                    outputs[output_role] = resolve_bytes(blob, retained)
                    evidence.append(blob)
                expected = (
                    parse_bytes(resolve_bytes(expected_refs[role], retained)) if role else None
                )
                sources = {
                    key: resolve_bytes(blob, retained) for key, blob in original["inputs"].items()
                }
                check["evidence_refs"] = evidence
                judgment = scorer.evaluate(
                    ScoringInput(outputs, expected, copy.deepcopy(spec["parameters"]), sources)
                )
                check.update(
                    status=judgment.status,
                    reason=judgment.reason,
                    metrics=copy.deepcopy(list(judgment.metrics)),
                    failures=copy.deepcopy(list(judgment.failures)),
                    evidence_refs=evidence,
                )
                for metric in check["metrics"]:
                    if (
                        result["collection"]["status"] != "complete"
                        and metric["completeness"] == "complete"
                    ):
                        metric["completeness"] = "partial"
                    require(
                        scorer.registration.metric_units.get(metric["name"]) == metric["unit"],
                        "undeclared scorer metric",
                        "scorer_error",
                    )
        except FormatError as error:
            status = (
                "not_scored"
                if error.code == "output_missing"
                else "fail"
                if error.code == "output_invalid"
                else "error"
            )
            check.update(
                status=status,
                reason=error.code,
                metrics=[],
                failures=[
                    {
                        "code": error.code,
                        "message": "scorer input or implementation contract failed",
                    }
                ],
            )
        except Exception:
            # An evaluator crash must not rewrite provider state or leak a hidden
            # oracle value through an exception message. KeyboardInterrupt escapes.
            check.update(
                status="error",
                reason="scorer_error",
                metrics=[],
                failures=[
                    {"code": "scorer_error", "message": "scorer could not produce a valid judgment"}
                ],
            )
        try:
            freeze_record(
                {
                    "schema_version": "playground.assessment/v1",
                    "id": "check-validation",
                    "member_id": result["member_id"],
                    "result_ref": result_ref,
                    "suite_ref": suite_ref,
                    "scorer_pins": [],
                    "expected_refs": {},
                    "created_at": created_at,
                    "checks": [check],
                    "decision": "error",
                }
            )
        except (FormatError, TypeError, ValueError):
            check.update(
                status="error",
                reason="scorer_error",
                metrics=[],
                failures=[
                    {"code": "scorer_error", "message": "scorer returned an invalid judgment"}
                ],
            )
        checks.append(check)
    data = {
        "schema_version": "playground.assessment/v1",
        "id": assessment_id or "pending",
        "member_id": result["member_id"],
        "result_ref": result_ref,
        "suite_ref": suite_ref,
        "scorer_pins": [
            {
                "check_id": s["id"],
                "scorer": s["scorer"],
                "implementation_sha256": s["implementation_sha256"],
            }
            for s in specs
        ],
        "expected_refs": expected_refs,
        "created_at": created_at,
        "checks": checks,
        "decision": assessment_decision(specs, checks),
        "extensions": {
            "playground:assessment-source": {
                "case_ref": case_ref,
                "original_case_ref": original_case_ref,
                "execution_plan_ref": execution_plan_ref,
            }
        },
    }
    if assessment_id is None:
        data["id"] = digest(json_bytes(data))[7:]
    record = freeze_record(data)
    # Full bundle validation additionally ties this to the selected experiment.
    # A missing/mismatched registration is already a persisted evaluator error.
    if all(
        s["scorer"] in scorers
        and scorers[s["scorer"]].registration.implementation_sha256 == s["implementation_sha256"]
        for s in specs
    ):
        _validate_assessment(record.data, suite, case, result, registrations, retained)
    return AssessedResult(record, retained)


def persist_assessment(value: AssessedResult, journal) -> DocumentRef:
    """Append while holding the bundle writer lock; selecting a comparison is separate."""
    source = value.assessment.data["extensions"]["playground:assessment-source"]
    require(
        source["execution_plan_ref"] == journal.index["plan_ref"],
        "assessment belongs to another execution bundle",
        "member_conflict",
    )
    for resource, raw in value.resources.items():
        journal.put(resource, raw)
    journal.put(value.ref["resource"], value.assessment.raw)
    return value.ref


def metric(name, value, unit, *, numerator=None, denominator=None, partial=False):
    if denominator == 0:
        value = None
    return {
        "name": name,
        "value": value,
        "unit": unit,
        "numerator": numerator,
        "denominator": denominator,
        "completeness": "unavailable" if value is None else "partial" if partial else "complete",
    }


def ratio(name, numerator, denominator, *, partial=False):
    return metric(
        name,
        numerator / denominator if denominator else None,
        "ratio",
        numerator=numerator,
        denominator=denominator,
        partial=partial,
    )
