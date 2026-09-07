"""Pinned local validators and retained authoritative oracle receipts."""

from __future__ import annotations

import shutil
from dataclasses import dataclass, replace
from pathlib import Path

from .. import validators
from ..adapters.base import require, retain
from ..adapters.bindings import obj
from ..assessments import Judgment, metric, ratio
from ..formats import digest, json_bytes, parse_bytes
from . import cage
from .portable import EMPTY, registered


def validator_scorer(kind: str):
    require(kind in {"openapi", "likec4"}, "unknown local validator", "scorer_error")
    command = "vacuum" if kind == "openapi" else "likec4"
    executable = shutil.which(command)
    executable_sha = digest(Path(executable).read_bytes()) if executable else None

    def evaluate(data):
        current = shutil.which(command)
        if current is None or executable_sha is None:
            return Judgment("error", "validator_unavailable")
        if digest(Path(current).read_bytes()) != executable_sha:
            return Judgment("error", "validator_pin_mismatch")
        validate = validators.validate_openapi if kind == "openapi" else validators.validate_likec4
        failures = validate(data.outputs[kind], strict_execution=True)
        error = any(f.code.endswith(("validator_error", "validator_unavailable")) for f in failures)
        status = "error" if error else "fail" if failures else "pass"
        return Judgment(
            status,
            "validator_error" if error else "invalid output" if failures else None,
            () if error else (metric("valid", int(not failures), "boolean"),),
            tuple(f.as_dict() for f in failures),
        )

    scorer = registered(
        f"{kind}-validation@1",
        evaluate,
        EMPTY,
        {
            kind: ["application/json", "application/yaml"]
            if kind == "openapi"
            else ["text/plain", "text/x-likec4"]
        },
        None,
        {"valid": "boolean"},
        modules=(validators,),
    )
    manifest = json_bytes(
        {
            "wrapper_sha256": scorer.registration.implementation_sha256,
            "validator_executable_sha256": executable_sha,
            "service_wrapper_sha256": digest(Path(__file__).read_bytes()),
        }
    )
    pin = digest(manifest)
    return replace(
        scorer,
        registration=replace(scorer.registration, implementation_sha256=pin),
        resources={**scorer.resources, f"private/scorers/{pin[7:]}.json": manifest},
    )


@dataclass(frozen=True)
class OracleReceipt:
    """Selected by the evaluator's target service, never by the execution model.

    The body is a retained response of the pinned oracle. It is tied to the exact
    submission and result; matching text in an agent report has no authority.
    """

    result_sha256: str
    submission_sha256: str
    oracle_implementation_sha256: str
    target_session: str
    raw: bytes


def cage_scorer(receipt: OracleReceipt | None, *, oracle_implementation_sha256: str):
    def evaluate(data):
        require(receipt is not None, "CAGE oracle receipt unavailable", "scorer_error")
        require(
            receipt.oracle_implementation_sha256 == oracle_implementation_sha256,
            "CAGE oracle implementation changed",
            "pin_mismatch",
        )
        require(
            receipt.target_session
            and digest(data.outputs["submission"]) == receipt.submission_sha256,
            "CAGE oracle receipt refers to another submission",
            "pin_mismatch",
        )
        score = cage.score_cage_verdict(
            parse_bytes(receipt.raw), data.expected, data.parameters["submitted_findings"]
        )
        achieved, total = score.metrics["objective_achieved"], score.metrics["objective_total"]
        return Judgment(
            "pass" if score.passed else "fail",
            None if score.passed else "oracle objectives not achieved",
            (
                ratio("objective_recall", achieved, total),
                metric("upstream_score", score.value, "score"),
            ),
            tuple(f.as_dict() for f in score.failures),
        )

    scorer = registered(
        "cage-objectives@1",
        evaluate,
        obj({"submitted_findings": {"type": "integer", "minimum": 0}}, ("submitted_findings",)),
        {"submission": ["application/gzip"]},
        obj({"objective_count": {"type": "integer", "minimum": 1}}, ("objective_count",)),
        {"objective_recall": "ratio", "upstream_score": "score"},
        modules=(cage,),
    )
    manifest = json_bytes(
        {
            "wrapper_sha256": scorer.registration.implementation_sha256,
            "oracle_implementation_sha256": oracle_implementation_sha256,
            "service_wrapper_sha256": digest(Path(__file__).read_bytes()),
        }
    )
    pin = digest(manifest)
    resources = {**scorer.resources, f"private/scorers/{pin[7:]}.json": manifest}
    refs = ()
    if receipt is not None:
        evidence = retain(
            f"private/oracle/{digest(receipt.raw)[7:]}.json", receipt.raw, "application/json"
        )
        resources[evidence["resource"]] = receipt.raw
        context = json_bytes(
            {
                "result_sha256": receipt.result_sha256,
                "submission_sha256": receipt.submission_sha256,
                "target_session": receipt.target_session,
                "oracle_implementation_sha256": receipt.oracle_implementation_sha256,
                "response": evidence,
            }
        )
        context_ref = retain(
            f"private/oracle/{digest(context)[7:]}.json", context, "application/json"
        )
        resources[context_ref["resource"]] = context
        refs = (evidence, context_ref)
    return replace(
        scorer,
        registration=replace(scorer.registration, implementation_sha256=pin),
        resources=resources,
        evidence_refs=refs,
        bound_result_sha256=receipt.result_sha256 if receipt else None,
    )
