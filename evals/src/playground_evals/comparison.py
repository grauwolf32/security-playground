"""Reproducible comparisons over frozen membership and receipt-backed observations."""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass

from .adapters.base import require
from .adapters.bindings import obj
from .formats import (
    CORE_UNITS,
    DocumentRef,
    FrozenRecord,
    Registrations,
    _counts,
    _owned_schema,
    digest,
    freeze_record,
    json_bytes,
    load_document,
    matching_usage_scopes,
    resolve_bytes,
    validate_bundle,
)

TERMINAL = {"succeeded", "failed", "cancelled"}
FRACTION = {"type": "number", "minimum": 0, "maximum": 1}
GATES_SCHEMA = obj(
    {
        "min_candidate_end_to_end_pass": FRACTION,
        "max_quality_drop": FRACTION,
        "max_total_tokens_ratio": {"type": "number", "minimum": 0},
    },
    ("min_candidate_end_to_end_pass", "max_quality_drop"),
)
GATES_KEY = "playground:comparison-gates"


@dataclass(frozen=True)
class Comparison:
    record: FrozenRecord
    resources: Mapping[str, bytes]

    @property
    def ref(self) -> DocumentRef:
        return {
            "resource": f"records/comparisons/{self.record.sha256[7:]}.json",
            "sha256": self.record.sha256,
        }


def ordered_refs(refs):
    # Identical references repeated across pages are the same selection. Distinct
    # records for one member are rejected rather than sorted by score or date.
    unique = {(ref["sha256"], ref["resource"]): dict(ref) for ref in refs}
    return tuple(unique[key] for key in sorted(unique))


def receipt_members(submissions, results):
    owners, operations, trusted = {}, {}, defaultdict(set)
    for submission in submissions:
        mid = submission["member_id"]
        for receipt in submission["receipts"]:
            if receipt["status"] != "accepted":
                continue
            refs = receipt["execution_refs"]
            identity = tuple(sorted(json_bytes(ref) for ref in refs))
            key = (mid, submission["operation"])
            require(
                key not in operations or operations[key] == identity,
                "conflicting accepted receipts for one member operation",
                "member_conflict",
            )
            operations[key] = identity
            for ref in refs:
                require(
                    ref["provider"] == submission["provider"]
                    and ref["connection_id"] == submission["connection_id"],
                    "receipt contains a foreign execution",
                    "member_conflict",
                )
                encoded = json_bytes(ref)
                require(
                    encoded not in owners or owners[encoded] == mid,
                    "one execution is claimed by multiple members",
                    "member_conflict",
                )
                owners[encoded] = mid
                trusted[mid].add(encoded)
        require(
            not any(d["code"] == "member_conflict" for d in submission["diagnostics"]),
            "journal contains an unresolved receipt conflict",
            "member_conflict",
        )
    for mid, (_, result) in results.items():
        refs = result["execution"]["refs"]
        require(
            refs or result["execution"]["state"] in {"unknown", "not_submitted"},
            "observed execution has no authoritative reference",
            "member_conflict",
        )
        if refs:
            # An Audit receipt owns the parent; its adapter observes child Runs.
            # Generic comparison never guesses provider-specific child membership.
            require(
                json_bytes(refs[0]) in trusted[mid],
                "result has no matching execution receipt; keep it unassociated",
                "member_conflict",
            )
        if result["execution"]["state"] == "not_submitted":
            require(
                not trusted[mid],
                "unsubmitted result contradicts accepted execution",
                "member_conflict",
            )
        for ref in refs:
            encoded = json_bytes(ref)
            require(
                encoded not in owners or owners[encoded] == mid,
                "observed execution is shared across members",
                "member_conflict",
            )
            owners[encoded] = mid
    return {mid for mid, refs in trusted.items() if refs}


def pairs(plan):
    result = defaultdict(dict)
    for member in plan["members"]:
        key = (member["suite_id"], member["case_id"], member["sample"])
        result[key][member["variant_id"]] = member["member_id"]
    require(
        len(result) <= 1024, "pair detail exceeds the comparison document bound", "resource_limit"
    )
    return dict(sorted(result.items()))


def pair_identity(key):
    return {"suite_id": key[0], "case_id": key[1], "sample": key[2]}


def pair_summary(dimension, plan, results, assessments):
    arms = (plan["comparison"]["baseline"], plan["comparison"]["candidate"])
    differences, excluded = [], []
    for key, members in pairs(plan).items():
        observed = [results.get(members[arm], (None, None))[1] for arm in arms]
        values, reason = None, "result_missing"
        if all(observed):
            if dimension == "execution_success":
                reason = "execution_not_terminal"
                if all(r["execution"]["state"] in TERMINAL for r in observed):
                    values = [int(r["execution"]["state"] == "succeeded") for r in observed]
            elif dimension == "quality_pass":
                judgments = [assessments.get(members[arm], (None, None))[1] for arm in arms]
                reason = "assessment_incomplete"
                if all(a and a["decision"] in {"pass", "fail"} for a in judgments):
                    values = [int(a["decision"] == "pass") for a in judgments]
            else:
                measures = [r["usage"][dimension] for r in observed]
                reason = "usage_incomplete"
                if all(m["completeness"] == "complete" for m in measures):
                    reason = "usage_scope_mismatch"
                    if matching_usage_scopes(measures, observed):
                        values = [m["value"] for m in measures]
        if values is None:
            excluded.append({**pair_identity(key), "reason": reason})
        else:
            differences.append(
                {
                    **pair_identity(key),
                    "value": values[1] - values[0],
                    "unit": CORE_UNITS.get(dimension, "boolean"),
                }
            )
    return {
        "dimension": dimension,
        "paired": len(differences),
        "differences": differences,
        "excluded": excluded,
    }


def nearest_rank(values, fraction):
    ordered = sorted(values)
    return ordered[math.ceil(fraction * len(ordered)) - 1] if ordered else None


def usage_summary(plan, results):
    summaries, partials = {}, {}
    for variant in plan["variants"]:
        arm = variant["id"]
        members = [m["member_id"] for m in plan["members"] if m["variant_id"] == arm]
        for name, unit in CORE_UNITS.items():
            values, partial, unavailable = [], [], []
            for mid in members:
                observed = results.get(mid, (None, None))[1]
                measure = observed["usage"][name] if observed else None
                if measure and measure["completeness"] == "complete":
                    values.append(measure["value"])
                elif measure and measure["completeness"] == "partial":
                    partial.append(
                        {"member_id": mid, "value": measure["value"], "scope": measure["scope"]}
                    )
                else:
                    unavailable.append(mid)
            # Digest keys avoid ambiguous concatenation of arbitrary variant IDs.
            key = digest(json_bytes([arm, name]))[7:]
            summaries[key] = {
                "variant_id": arm,
                "measure": name,
                "unit": unit,
                "expected_members": len(members),
                "covered_members": len(values),
                "total": sum(values) if values else None,
                "p50": nearest_rank(values, 0.5),
                "p90": nearest_rank(values, 0.9),
            }
            partials[key] = {
                "variant_id": arm,
                "measure": name,
                "unit": unit,
                "observed_partial": partial,
                "unavailable_members": unavailable,
            }
    return summaries, partials


def quality_metrics(plan, assessments, registrations, resources):
    """Per-suite/check metrics do not become a universal weighted scalar."""
    arms = (plan["comparison"]["baseline"], plan["comparison"]["candidate"])
    summaries = {}
    for suite_ref in plan["suites"]:
        suite = load_document(resolve_bytes(suite_ref["ref"], resources)).data
        for check in suite["scoring"]["checks"]:
            for name in registrations.scorers[check["scorer"]].metric_units:
                identity = (suite["id"], check["id"], name)
                summaries[identity] = {
                    "suite_id": suite["id"],
                    "check_id": check["id"],
                    "metric": name,
                    "differences": [],
                    "excluded": [],
                }
    for key, members in pairs(plan).items():
        judgments = [assessments.get(members[arm], (None, None))[1] for arm in arms]
        checks = [{c["id"]: c for c in a["checks"]} if a else {} for a in judgments]
        dimensions = set().union(
            *(
                set((check_id, m["name"]) for check_id, c in side.items() for m in c["metrics"])
                for side in checks
            )
        )
        for check_id, name in sorted(dimensions):
            identity = (key[0], check_id, name)
            summary = summaries.setdefault(
                identity,
                {
                    "suite_id": key[0],
                    "check_id": check_id,
                    "metric": name,
                    "differences": [],
                    "excluded": [],
                },
            )
            observations = [
                next(
                    (m for m in side.get(check_id, {}).get("metrics", []) if m["name"] == name),
                    None,
                )
                for side in checks
            ]
            valid = (
                all(
                    m and m["completeness"] == "complete" and m["value"] is not None
                    for m in observations
                )
                and observations[0]["unit"] == observations[1]["unit"]
                and all(side[check_id]["status"] in {"pass", "fail"} for side in checks)
            )
            if valid:
                summary["differences"].append(
                    {
                        **pair_identity(key),
                        "value": observations[1]["value"] - observations[0]["value"],
                        "unit": observations[0]["unit"],
                    }
                )
            else:
                summary["excluded"].append(
                    {**pair_identity(key), "reason": "metric_missing_partial_or_not_applicable"}
                )
    # Include every expected pair of a family even when neither side emitted a metric.
    for identity, summary in summaries.items():
        present = {
            (r["suite_id"], r["case_id"], r["sample"])
            for r in summary["differences"] + summary["excluded"]
        }
        for key in pairs(plan):
            if key[0] == identity[0] and key not in present:
                summary["excluded"].append({**pair_identity(key), "reason": "metric_missing"})
        summary["excluded"].sort(key=lambda r: (r["suite_id"], r["case_id"], r["sample"]))
        summary["paired"] = len(summary["differences"])
    return [summaries[key] for key in sorted(summaries)]


def compare(
    *,
    plan_ref: DocumentRef,
    resources: Mapping[str, bytes],
    registrations: Registrations,
    result_refs=(),
    assessment_refs=(),
    submission_refs=(),
) -> Comparison:
    """Refuse conflicting selections; no latest/best result or label adjudication."""
    result_refs, assessment_refs, submission_refs = map(
        ordered_refs, (result_refs, assessment_refs, submission_refs)
    )
    validated = validate_bundle(
        plan_ref,
        resources,
        registrations,
        result_refs=result_refs,
        assessment_refs=assessment_refs,
        submission_refs=submission_refs,
    )
    plan = validated.plan.data
    results = {
        load_document(resolve_bytes(ref, resources)).data["member_id"]: (
            ref,
            load_document(resolve_bytes(ref, resources)).data,
        )
        for ref in result_refs
    }
    assessments = {
        load_document(resolve_bytes(ref, resources)).data["member_id"]: (
            ref,
            load_document(resolve_bytes(ref, resources)).data,
        )
        for ref in assessment_refs
    }
    submissions = [load_document(resolve_bytes(ref, resources)).data for ref in submission_refs]
    submitted = receipt_members(submissions, results)
    counts, quality, suite_counts = {}, {}, {}
    suite_quality = {}
    for variant in plan["variants"]:
        arm = variant["id"]
        rows = [m for m in plan["members"] if m["variant_id"] == arm]
        counts[arm], quality[arm] = _counts(rows, results, assessments, submitted)
        for suite in plan["suites"]:
            family = [m for m in rows if m["suite_id"] == suite["id"]]
            c, q = _counts(family, results, assessments, submitted)
            suite_counts.setdefault(suite["id"], {})[arm] = c
            suite_quality.setdefault(suite["id"], {})[arm] = q
    paired = [
        pair_summary(name, plan, results, assessments)
        for name in ("execution_success", "quality_pass", *CORE_UNITS)
    ]
    usage, partials = usage_summary(plan, results)
    experiment = load_document(resolve_bytes(plan["experiment_ref"], resources)).data
    gates = experiment.get("extensions", {}).get(GATES_KEY)
    if gates is not None:
        _owned_schema(gates, GATES_SCHEMA)
    conclusion, reasons = conclusion_for(plan, counts, quality, usage, paired, gates)
    from pathlib import Path

    from . import formats

    build_pin = digest(
        json_bytes(
            {
                "comparison": digest(Path(__file__).read_bytes()),
                "formats": digest(Path(formats.__file__).read_bytes()),
            }
        )
    )
    record = freeze_record(
        {
            "schema_version": "playground.comparison/v1",
            "experiment_ref": plan["experiment_ref"],
            "plan_ref": plan_ref,
            "result_refs": list(result_refs),
            "assessment_refs": list(assessment_refs),
            "baseline": plan["comparison"]["baseline"],
            "candidate": plan["comparison"]["candidate"],
            "counts": counts,
            "suite_counts": suite_counts,
            "membership_conflicts": [],
            "quality": quality,
            "paired_differences": paired,
            "usage": usage,
            "diagnostics": [{"code": code, "message": code} for code in sorted(set(reasons))],
            "conclusion": conclusion,
            "extensions": {
                "playground:comparison-build": {
                    "implementation_sha256": build_pin,
                    "algorithm": "frozen-members@1",
                    "quantiles": "nearest-rank",
                    "delta": "candidate-minus-baseline",
                },
                "playground:comparison-evidence": {"submission_refs": list(submission_refs)},
                "playground:usage-coverage": partials,
                "playground:suite-quality": suite_quality,
                "playground:quality-metrics": {
                    "summaries": quality_metrics(plan, assessments, registrations, resources)
                },
            },
        }
    )
    retained = {**resources, f"records/comparisons/{record.sha256[7:]}.json": record.raw}
    value = Comparison(record, retained)
    validate_bundle(
        plan_ref,
        retained,
        registrations,
        result_refs=result_refs,
        assessment_refs=assessment_refs,
        submission_refs=submission_refs,
        comparison_refs=(value.ref,),
    )
    return value


def conclusion_for(plan, counts, quality, usage, paired, gates):
    reasons = []
    if gates is None:
        reasons.append("comparison_gates_missing")
    if any(
        c["terminal"] < c["expected"]
        or c["scored"] < c["expected"]
        or c["collection_complete"] < c["expected"]
        for c in counts.values()
    ):
        reasons.append("comparison_incomplete")
    if reasons:
        return "inconclusive", reasons
    a, b = (plan["comparison"][key] for key in ("baseline", "candidate"))
    regressions = (
        quality[b]["end_to_end_pass"]["value"] < gates["min_candidate_end_to_end_pass"]
        or quality[a]["conditional_quality"]["value"] - quality[b]["conditional_quality"]["value"]
        > gates["max_quality_drop"]
    )
    if "max_total_tokens_ratio" in gates:
        token = {
            row["variant_id"]: row for row in usage.values() if row["measure"] == "total_tokens"
        }
        paired_tokens = next((p for p in paired if p["dimension"] == "total_tokens"), None)
        if set(token) != {a, b} or paired_tokens is None:
            return "inconclusive", ["usage_incomplete"]
        if (
            any(row["covered_members"] < row["expected_members"] for row in token.values())
            or paired_tokens["excluded"]
        ):
            return "inconclusive", ["usage_incomplete"]
        if token[a]["total"] == 0:
            return "inconclusive", ["cost_ratio_not_applicable"]
        regressions |= token[b]["total"] / token[a]["total"] > gates["max_total_tokens_ratio"]
    return ("regressions" if regressions else "pass"), []


def markdown(value: Comparison) -> str:
    data = value.record.data
    a, b = data["baseline"], data["candidate"]
    lines = [
        f"Comparison: {data['conclusion']}",
        "",
        f"Frozen plan: `{data['plan_ref']['sha256']}`",
        "",
        f"| Measure | {a} | {b} |",
        "| --- | ---: | ---: |",
    ]
    for name in data["counts"][a]:
        lines.append(f"| {name} | {data['counts'][a][name]} | {data['counts'][b][name]} |")
    for name in ("execution_success", "end_to_end_pass", "conditional_quality"):
        values = [data["quality"][arm][name] for arm in (a, b)]
        text = [
            f"{r['numerator']}/{r['denominator']}" + (" (N/A)" if r["value"] is None else "")
            for r in values
        ]
        lines.append(f"| {name} | {text[0]} | {text[1]} |")
    for suite_id, families in sorted(data["suite_counts"].items()):
        lines += ["", f"Suite: {suite_id}", "", f"| Measure | {a} | {b} |", "| --- | ---: | ---: |"]
        for name in (
            "expected",
            "submitted",
            "terminal",
            "collection_complete",
            "scored",
            "quality_passed",
        ):
            lines.append(f"| {name} | {families[a][name]} | {families[b][name]} |")
    lines += [
        "",
        "Usage includes complete observations, with failures retained. "
        "Partial values are in the JSON coverage details.",
        "",
        "| Variant | Measure | Known total | Covered / expected | p50 | p90 |",
        "| --- | --- | ---: | ---: | ---: | ---: |",
    ]
    for row in sorted(data["usage"].values(), key=lambda r: (r["variant_id"], r["measure"])):

        def display(key, row=row):
            return "N/A" if row[key] is None else str(row[key])

        lines.append(
            f"| {row['variant_id']} | {row['measure']} | {display('total')} | "
            f"{row['covered_members']}/{row['expected_members']} | "
            f"{display('p50')} | {display('p90')} |"
        )
    lines += ["", "| Paired dimension | Included | Excluded |", "| --- | ---: | ---: |"]
    for pair in data["paired_differences"]:
        lines.append(f"| {pair['dimension']} | {pair['paired']} | {len(pair['excluded'])} |")
    if data["diagnostics"]:
        lines += ["", "Diagnostics: " + ", ".join(d["code"] for d in data["diagnostics"]) + "."]
    return "\n".join(lines) + "\n"
