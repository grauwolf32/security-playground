"""Deterministic, no-I/O construction of the spec's worked conformance bundle.

The retained JSON examples are checked against this builder. It is test data, not
the future planner/runner. Mutations happen before references are pinned so tests
can distinguish digest failures from cross-document consistency failures.
"""

from __future__ import annotations

import copy
from collections.abc import Callable
from typing import Any

from playground_evals.formats import CORE_UNITS, digest, json_bytes, member_id

STAMP = "2026-09-07T10:00:00Z"
IMPL = digest(b"recorded trace scorer implementation v1")
HIDDEN = "HIDDEN-GROUND-TRUTH-SENTINEL"
PRIVATE = "PRIVATE-PROVIDER-SETTINGS-SENTINEL"


def closed(properties: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


PROVIDER_SCHEMA = closed(
    {
        "settings": closed({"fixture_namespace": {"type": "string"}}),
        "input_mapping": closed({"source": {"type": "string"}}),
        "output_mapping": closed({"trace": {"type": "string"}}),
    }
)
EXPECTED_SCHEMA = closed({"truth": {"type": "string"}})


def build(changes: dict[str, Callable[[dict[str, Any]], None]] | None = None) -> dict[str, Any]:
    changes = changes or {}
    resources: dict[str, bytes] = {}

    def blob(name: str, raw: bytes, media: str = "application/json") -> dict[str, Any]:
        raw = raw if raw.endswith(b"\n") else raw + b"\n"
        resources[name] = raw
        return {
            "resource": name,
            "sha256": digest(raw),
            "media_type": media,
            "size_bytes": len(raw),
        }

    def document(name: str, data: dict[str, Any]) -> dict[str, str]:
        data = copy.deepcopy(data)
        if name in changes:
            changes[name](data)
        raw = json_bytes(data) + b"\n"
        resources[name + ".json"] = raw
        return {"resource": name + ".json", "sha256": digest(raw)}

    source = blob("inputs/source.txt", b"SELECT * FROM example;\n", "text/plain")
    truth = blob("private/hidden-ground-truth.json", json_bytes({"truth": HIDDEN}))
    observed = blob("observations/usage.json", b'{"origin":"recorded-provider"}')
    cases = []
    for case_id in ("unsafe-query", "safe-query"):
        cases.append(
            document(
                case_id,
                {
                    "schema_version": "playground.case/v2",
                    "id": case_id,
                    "task": {
                        "kind": "trace",
                        "objective": "Report the query data flow.",
                        "parameters": {},
                    },
                    "inputs": {"source": source},
                    "requires": ["source.archive@1", "output.trace@1"],
                    "outputs": {"trace": {"media_types": ["application/json"], "required": True}},
                    "evaluation": {"ground_truth": {"truth": truth}, "assertions": {}},
                    "provenance": {"sources": [source]},
                },
            )
        )
    checks = [
        {
            "id": "trace",
            "scorer": "trace@1",
            "implementation_sha256": IMPL,
            "parameters": {},
            "ground_truth_role": "truth",
            "required": True,
            "allow_not_applicable": False,
        }
    ]
    suite = document(
        "suite",
        {
            "schema_version": "playground.suite/v2",
            "id": "trace-small",
            "cases": cases,
            "scoring": {"decision": "all_required_pass", "checks": checks},
            "provenance": {"sources": [source]},
        },
    )
    variants = []
    for arm in ("a", "b"):
        binding = document(
            "binding-" + arm,
            {
                "schema_version": "playground.binding/v1",
                "id": "recorded-" + arm,
                "provider": "recorded@1",
                "capabilities": ["source.archive@1", "output.trace@1"],
                "connection": "local-fixtures",
                "settings": {"fixture_namespace": PRIVATE},
                "input_mapping": {"source": "source"},
                "output_mapping": {"trace": "trace"},
                "normalizers": [],
            },
        )
        variants.append({"id": arm, "binding": binding})
    budgets = {
        "max_members": 8,
        "max_in_flight": 2,
        "wall_ms": 60000,
        "max_observed_total_tokens": 1000,
    }
    comparison = {
        "baseline": "a",
        "candidate": "b",
        "required_equal": ["source", "model"],
        "allowed_differences": ["instructions"],
    }
    publication = {"provider": "recorded@1", "connection": "local-fixtures", "enabled": False}
    experiment = document(
        "experiment",
        {
            "schema_version": "playground.experiment/v1",
            "id": "trace-pilot",
            "suites": [suite],
            "variants": variants,
            "repetitions": 2,
            "order": {"kind": "alternating", "seed": None},
            "budgets": budgets,
            "comparison": comparison,
            "publication": publication,
        },
    )
    members = []
    for case_id, case_ref in zip(("unsafe-query", "safe-query"), cases, strict=True):
        for sample in (1, 2):
            for variant in variants:
                members.append(
                    {
                        "member_id": member_id(
                            "trace-pilot", "trace-small", case_id, sample, variant["id"]
                        ),
                        "suite_id": "trace-small",
                        "case_id": case_id,
                        "case_sha256": case_ref["sha256"],
                        "variant_id": variant["id"],
                        "sample": sample,
                        "binding_sha256": variant["binding"]["sha256"],
                        "eligibility": "eligible",
                        "reason": None,
                    }
                )
    plan = document(
        "plan",
        {
            "schema_version": "playground.plan/v1",
            "experiment_id": "trace-pilot",
            "created_at": STAMP,
            "experiment_ref": experiment,
            "suites": [{"id": "trace-small", "ref": suite}],
            "variants": variants,
            "pins": {
                arm: {
                    "source": {"value": source["sha256"], "origin": "observed"},
                    "model": {"value": "recorded-model-revision-1", "origin": "observed"},
                    "instructions": {"value": digest(arm.encode()), "origin": "observed"},
                }
                for arm in ("a", "b")
            },
            "members": members,
            "execution_order": [m["member_id"] for m in members],
            "budgets": budgets,
            "comparison": comparison,
            "publication": publication,
        },
    )
    # Spec table order: unsafe sample1 A/B, unsafe sample2 A/B, safe sample1 A/B, safe sample2 A/B.
    observations = [
        ("succeeded", "pass", 80),
        ("succeeded", "pass", 70),
        ("succeeded", "pass", 100),
        ("not_submitted", None, None),
        ("succeeded", "pass", 50),
        ("succeeded", "fail", None),
        ("failed", "not_scored", 45),
        ("succeeded", "pass", 60),
    ]
    results, assessments, submissions = [], [], []
    for index, (member, (state, judgment, tokens)) in enumerate(
        zip(members, observations, strict=True)
    ):
        mid = member["member_id"]
        execution_ref = {
            "provider": "recorded@1",
            "connection_id": "local-fixtures",
            "kind": "fixture",
            "id": "execution-" + str(index),
        }
        refs = [] if state == "not_submitted" else [execution_ref]
        usage = {
            name: {
                "value": None,
                "unit": unit,
                "completeness": "unavailable",
                "source_refs": [],
                "scope": {
                    "member_id": mid,
                    "execution_refs": refs,
                    "missing": ["not exposed"],
                    "interval": None,
                },
            }
            for name, unit in CORE_UNITS.items()
        }
        if tokens is not None:
            usage["total_tokens"].update(
                value=tokens,
                completeness="complete",
                source_refs=[{"resource": observed["resource"], "sha256": observed["sha256"]}],
            )
            usage["total_tokens"]["scope"]["missing"] = []
        output = blob(f"outputs/trace-{index}.json", b'{"observed":"query trace"}')
        collected = state == "succeeded"
        result = document(
            f"result-{index}",
            {
                "schema_version": "playground.result/v2",
                "experiment_id": "trace-pilot",
                "member_id": mid,
                "plan_sha256": plan["sha256"],
                "observed_at": STAMP,
                "previous_result": None,
                "execution": {
                    "refs": refs,
                    "state": state,
                    "started_at": STAMP if refs else None,
                    "finished_at": STAMP if state in ("succeeded", "failed") else None,
                    "reason": "provider failed" if state == "failed" else None,
                },
                "collection": {
                    "status": "complete" if collected else "unavailable",
                    "gaps": [] if collected else ["trace"],
                },
                "outputs": {"trace": output} if collected else {},
                "evidence": [],
                "usage": usage,
                "provenance": {"sources": [source]},
                "diagnostics": [],
            },
        )
        results.append(result)
        request = document(f"request-{index}", {"fixture": index})
        submissions.append(
            document(
                f"submission-{index}",
                {
                    "schema_version": "playground.submission/v1",
                    "member_id": mid,
                    "plan_sha256": plan["sha256"],
                    "operation": "execute",
                    "idempotency_key": "eval-" + mid,
                    "request_sha256": request["sha256"],
                    "request": request,
                    "provider": "recorded@1",
                    "connection_id": "local-fixtures",
                    "created_at": STAMP,
                    "status": "prepared" if not refs else "accepted",
                    "receipts": []
                    if not refs
                    else [
                        {
                            "observed_at": STAMP,
                            "status": "accepted",
                            "execution_refs": refs,
                            "diagnostics": [],
                        }
                    ],
                    "diagnostics": [],
                },
            )
        )
        if judgment:
            assessments.append(
                document(
                    f"assessment-{index}",
                    {
                        "schema_version": "playground.assessment/v1",
                        "id": "assessment-" + str(index),
                        "member_id": mid,
                        "result_ref": result,
                        "suite_ref": suite,
                        "scorer_pins": [
                            {
                                "check_id": "trace",
                                "scorer": "trace@1",
                                "implementation_sha256": IMPL,
                            }
                        ],
                        "expected_refs": {"truth": truth},
                        "created_at": STAMP,
                        "checks": [
                            {
                                "id": "trace",
                                "status": judgment,
                                "reason": None if judgment == "pass" else "recorded " + judgment,
                                "metrics": [],
                                "failures": [],
                                "evidence_refs": [],
                            }
                        ],
                        "decision": "incomplete" if judgment == "not_scored" else judgment,
                    },
                )
            )
    counts = {
        "a": dict(
            expected=4,
            eligible=4,
            unsupported=0,
            blocked=0,
            submitted=4,
            terminal=4,
            missing=0,
            conflicting=0,
            collection_complete=3,
            scored=3,
            quality_passed=3,
        ),
        "b": dict(
            expected=4,
            eligible=4,
            unsupported=0,
            blocked=0,
            submitted=3,
            terminal=3,
            missing=1,
            conflicting=0,
            collection_complete=3,
            scored=3,
            quality_passed=2,
        ),
    }

    def ratio(n: int, d: int) -> dict[str, Any]:
        return {"numerator": n, "denominator": d, "value": n / d}

    def pair(case_id: str, sample: int, value: int, unit: str) -> dict[str, Any]:
        return {
            "suite_id": "trace-small",
            "case_id": case_id,
            "sample": sample,
            "value": value,
            "unit": unit,
        }

    def excluded(case_id: str, sample: int, reason: str) -> dict[str, Any]:
        return {"suite_id": "trace-small", "case_id": case_id, "sample": sample, "reason": reason}

    report = document(
        "comparison",
        {
            "schema_version": "playground.comparison/v1",
            "experiment_ref": experiment,
            "plan_ref": plan,
            "result_refs": results,
            "assessment_refs": assessments,
            "baseline": "a",
            "candidate": "b",
            "counts": counts,
            "suite_counts": {"trace-small": counts},
            "membership_conflicts": [],
            "quality": {
                "a": {
                    "execution_success": ratio(3, 4),
                    "end_to_end_pass": ratio(3, 4),
                    "conditional_quality": ratio(3, 3),
                },
                "b": {
                    "execution_success": ratio(3, 4),
                    "end_to_end_pass": ratio(2, 4),
                    "conditional_quality": ratio(2, 3),
                },
            },
            "paired_differences": [
                {
                    "dimension": "execution_success",
                    "paired": 3,
                    "excluded": [excluded("unsafe-query", 2, "candidate not submitted")],
                    "differences": [
                        pair("unsafe-query", 1, 0, "boolean"),
                        pair("safe-query", 1, 0, "boolean"),
                        pair("safe-query", 2, 1, "boolean"),
                    ],
                },
                {
                    "dimension": "quality_pass",
                    "paired": 2,
                    "excluded": [
                        excluded("unsafe-query", 2, "candidate not scored"),
                        excluded("safe-query", 2, "baseline not scored"),
                    ],
                    "differences": [
                        pair("unsafe-query", 1, 0, "boolean"),
                        pair("safe-query", 1, -1, "boolean"),
                    ],
                },
                {
                    "dimension": "total_tokens",
                    "paired": 2,
                    "excluded": [
                        excluded("unsafe-query", 2, "candidate usage unavailable"),
                        excluded("safe-query", 1, "candidate usage unavailable"),
                    ],
                    "differences": [
                        pair("unsafe-query", 1, -10, "tokens"),
                        pair("safe-query", 2, 15, "tokens"),
                    ],
                },
            ],
            "usage": {
                "b_total_tokens": {
                    "variant_id": "b",
                    "measure": "total_tokens",
                    "unit": "tokens",
                    "covered_members": 2,
                    "expected_members": 4,
                    "total": 130,
                    "p50": 60,
                    "p90": 70,
                }
            },
            "diagnostics": [{"code": "usage_incomplete", "message": "B usage covers 2/4 members."}],
            "conclusion": "inconclusive",
        },
    )
    return {
        "resources": resources,
        "plan_ref": plan,
        "result_refs": tuple(results),
        "assessment_refs": tuple(assessments),
        "submission_refs": tuple(submissions),
        "comparison_refs": (report,),
    }
