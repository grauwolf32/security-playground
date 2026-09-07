from __future__ import annotations

import json
import random

import pytest
from portable_fixtures import EXPECTED_SCHEMA, IMPL, PROVIDER_SCHEMA, build, closed

from playground_evals.comparison import compare, markdown
from playground_evals.formats import (
    FormatError,
    ProviderRegistration,
    Registrations,
    ScorerRegistration,
    digest,
    freeze_record,
    json_bytes,
    load_document,
)

REGISTRATIONS = Registrations(
    providers={
        "recorded@1": ProviderRegistration(
            PROVIDER_SCHEMA, frozenset({"source.archive@1", "output.trace@1"})
        )
    },
    scorers={
        "trace@1": ScorerRegistration(
            IMPL, closed({}), {"trace": frozenset({"application/json"})}, EXPECTED_SCHEMA
        )
    },
)


def options(bundle):
    return {key: value for key, value in bundle.items() if key != "comparison_refs"} | {
        "registrations": REGISTRATIONS
    }


def metric(report, arm, name):
    return next(
        value
        for value in report["usage"].values()
        if value["variant_id"] == arm and value["measure"] == name
    )


def pair(report, name):
    return next(value for value in report["paired_differences"] if value["dimension"] == name)


def test_worked_example_uses_all_members_and_keeps_failed_execution_cost():
    bundle = build()
    report = compare(**options(bundle)).record.data
    golden = json.loads(bundle["resources"]["comparison.json"])
    assert report["counts"] == golden["counts"]
    assert report["quality"] == golden["quality"]
    assert report["suite_counts"] == golden["suite_counts"]
    assert report["quality"]["a"]["end_to_end_pass"]["value"] == 3 / 4
    assert report["quality"]["b"]["end_to_end_pass"]["value"] == 2 / 4
    assert report["quality"]["a"]["conditional_quality"]["value"] == 1
    assert report["quality"]["b"]["conditional_quality"]["value"] == 2 / 3
    assert pair(report, "execution_success")["paired"] == 3
    assert pair(report, "quality_pass")["paired"] == 2
    assert pair(report, "total_tokens")["paired"] == 2
    assert metric(report, "b", "total_tokens")["total"] == 130
    assert metric(report, "b", "total_tokens")["covered_members"] == 2
    assert metric(report, "a", "total_tokens")["total"] == 275  # Includes the failed Run's 45.
    assert metric(report, "a", "total_tokens")["p50"] == 50
    assert metric(report, "a", "total_tokens")["p90"] == 100
    assert report["conclusion"] == "inconclusive"
    text = markdown(compare(**options(bundle)))
    assert "3/4" in text and "2/4" in text and "N/A" in text


def test_record_and_receipt_order_does_not_change_the_comparison_bytes():
    original = options(build())
    expected = compare(**original).record.raw
    for seed in range(3):
        shuffled = dict(original)
        for key in ("result_refs", "assessment_refs", "submission_refs"):
            values = list(original[key])
            random.Random(seed).shuffle(values)
            shuffled[key] = values
        assert compare(**shuffled).record.raw == expected
    # Repeated identical page entries are still one explicit reference.
    duplicate = {
        **original,
        "submission_refs": (*original["submission_refs"], original["submission_refs"][0]),
    }
    assert compare(**duplicate).record.raw == expected


def test_distinct_result_selections_are_conflicts_even_if_one_score_is_better():
    bundle = build()
    result = load_document(bundle["resources"]["result-0.json"]).data
    result["execution"]["reason"] = "another observation"
    record = freeze_record(result)
    bundle["resources"]["other.json"] = record.raw
    bundle["result_refs"] = (
        *bundle["result_refs"],
        {"resource": "other.json", "sha256": record.sha256},
    )
    with pytest.raises(FormatError, match="member_conflict"):
        compare(**options(bundle))


def test_labels_or_results_without_receipts_do_not_prove_membership():
    bundle = build()
    bundle["submission_refs"] = ()
    with pytest.raises(FormatError, match="unassociated"):
        compare(**options(bundle))


def test_conflicting_receipts_never_select_the_best_or_last_execution():
    bundle = build(
        {
            "submission-0": lambda value: value["receipts"].append(
                {
                    **value["receipts"][0],
                    "execution_refs": [
                        {**value["receipts"][0]["execution_refs"][0], "id": "other-run"}
                    ],
                }
            )
        }
    )
    with pytest.raises(FormatError, match="member_conflict"):
        compare(**options(bundle))


def test_accepted_receipt_without_result_is_submitted_but_not_terminal():
    bundle = build()
    bundle["result_refs"] = tuple(
        ref for ref in bundle["result_refs"] if ref["resource"] != "result-0.json"
    )
    bundle["assessment_refs"] = tuple(
        ref for ref in bundle["assessment_refs"] if ref["resource"] != "assessment-0.json"
    )
    report = compare(**options(bundle)).record.data
    assert report["counts"]["a"]["submitted"] == 4
    assert report["counts"]["a"]["terminal"] == 3
    assert report["counts"]["a"]["scored"] == 2
    assert report["conclusion"] == "inconclusive"


def test_empty_observations_keep_the_matrix_and_null_denominators():
    bundle = build()
    bundle.update(result_refs=(), assessment_refs=(), submission_refs=())
    report = compare(**options(bundle)).record.data
    assert report["counts"]["a"]["expected"] == 4 and report["counts"]["b"]["missing"] == 4
    assert report["quality"]["a"]["conditional_quality"] == {
        "numerator": 0,
        "denominator": 0,
        "value": None,
    }
    assert all(row["total"] is None and row["p50"] is None for row in report["usage"].values())
    assert all(
        row["paired"] == 0 and len(row["excluded"]) == 4 for row in report["paired_differences"]
    )


def test_partial_usage_is_retained_separately_and_never_added_to_complete_total():
    def partial(result):
        result["usage"]["total_tokens"].update(
            value=25,
            completeness="partial",
            source_refs=json.loads(build()["resources"]["result-1.json"])["usage"]["total_tokens"][
                "source_refs"
            ],
        )

    bundle = build({"result-5": partial})
    report = compare(**options(bundle)).record.data
    assert metric(report, "b", "total_tokens")["total"] == 130
    detail = next(
        value
        for value in report["extensions"]["playground:usage-coverage"].values()
        if value["variant_id"] == "b" and value["measure"] == "total_tokens"
    )
    assert detail["observed_partial"][0]["value"] == 25
    assert pair(report, "total_tokens")["paired"] == 2


def complete_bundle(gates=None):
    bundle = build(
        {
            "experiment": lambda value: value.update(
                extensions={"playground:comparison-gates": gates}
            )
        }
        if gates is not None
        else {}
    )

    def replace_record(ref, data):
        record = freeze_record(data)
        bundle["resources"][ref["resource"]] = record.raw
        return {"resource": ref["resource"], "sha256": record.sha256}

    results = []
    original = [
        load_document(bundle["resources"][ref["resource"]]).data for ref in bundle["result_refs"]
    ]
    for ref, result in zip(bundle["result_refs"], original, strict=True):
        if not result["execution"]["refs"]:
            execution = {**original[0]["execution"]["refs"][0], "id": "new-recorded-3"}
            result["execution"]["refs"] = [execution]
        result["execution"].update(
            state="succeeded",
            started_at=result["observed_at"],
            finished_at=result["observed_at"],
            reason=None,
        )
        result["collection"] = {"status": "complete", "gaps": []}
        result["outputs"] = dict(original[0]["outputs"])
        for measure in result["usage"].values():
            measure["scope"]["execution_refs"] = result["execution"]["refs"]
        results.append(replace_record(ref, result))
    bundle["result_refs"] = tuple(results)
    submissions = list(bundle["submission_refs"])
    submission = load_document(bundle["resources"][submissions[3]["resource"]]).data
    submission.update(
        status="accepted",
        receipts=[
            {
                "observed_at": original[3]["observed_at"],
                "status": "accepted",
                "execution_refs": original[3]["execution"]["refs"],
                "diagnostics": [],
            }
        ],
    )
    submissions[3] = replace_record(submissions[3], submission)
    bundle["submission_refs"] = tuple(submissions)
    template = load_document(bundle["resources"]["assessment-0.json"]).data
    judgments = []
    for i, (result, ref) in enumerate(zip(original, results, strict=True)):
        value = {
            **template,
            "id": f"assessment-{i}",
            "member_id": result["member_id"],
            "result_ref": ref,
            "decision": "pass",
            "checks": [
                {
                    "id": "trace",
                    "status": "pass",
                    "reason": None,
                    "metrics": [],
                    "failures": [],
                    "evidence_refs": [],
                }
            ],
        }
        judgments.append(replace_record({"resource": f"assessment-{i}.json"}, value))
    bundle["assessment_refs"] = tuple(judgments)
    return bundle


def test_conclusion_requires_frozen_gates_and_complete_evidence():
    assert compare(**options(complete_bundle())).record.data["conclusion"] == "inconclusive"
    gates = {"min_candidate_end_to_end_pass": 1, "max_quality_drop": 0}
    bundle = complete_bundle(gates)
    assert compare(**options(bundle)).record.data["conclusion"] == "pass"
    ref = bundle["assessment_refs"][1]
    assessment = load_document(bundle["resources"][ref["resource"]]).data
    assessment.update(
        decision="fail",
        checks=[
            {
                "id": "trace",
                "status": "fail",
                "reason": "false positive",
                "metrics": [],
                "failures": [],
                "evidence_refs": [],
            }
        ],
    )
    record = freeze_record(assessment)
    bundle["resources"][ref["resource"]] = record.raw
    bundle["assessment_refs"] = tuple(
        {"resource": r["resource"], "sha256": record.sha256} if r == ref else r
        for r in bundle["assessment_refs"]
    )
    assert compare(**options(bundle)).record.data["conclusion"] == "regressions"
    cost = complete_bundle({**gates, "max_total_tokens_ratio": 1})
    assert compare(**options(cost)).record.data["conclusion"] == "inconclusive"


def test_scope_mismatch_and_representationally_equal_timestamps():
    bundle = build()

    def interval(result, start):
        result["usage"]["total_tokens"]["scope"]["interval"] = {
            "start": start,
            "end": result["execution"]["finished_at"],
        }

    stamp = json.loads(bundle["resources"]["result-0.json"])["execution"]["started_at"]
    good = build(
        {
            "result-0": lambda r: interval(r, stamp.replace("Z", "+00:00")),
            "result-1": lambda r: interval(r, stamp),
        }
    )
    assert pair(compare(**options(good)).record.data, "total_tokens")["paired"] == 2
    bad = build(
        {
            "result-0": lambda r: interval(r, "2026-09-07T09:59:59Z"),
            "result-1": lambda r: interval(r, stamp),
        }
    )
    summary = pair(compare(**options(bad)).record.data, "total_tokens")
    assert summary["paired"] == 1
    assert any(row["reason"] == "usage_scope_mismatch" for row in summary["excluded"])


def test_mixed_scorer_pins_are_rejected_before_pairing():
    bundle = build(
        {
            "assessment-1": lambda a: a["scorer_pins"][0].update(
                implementation_sha256=digest(b"different scorer")
            )
        }
    )
    with pytest.raises(FormatError, match="pin_mismatch"):
        compare(**options(bundle))


def test_declared_quality_metrics_include_na_and_missing_pairs():
    from dataclasses import replace

    def na(assessment):
        assessment["checks"][0]["metrics"] = [
            {
                "name": "recall",
                "value": None,
                "unit": "ratio",
                "numerator": 0,
                "denominator": 0,
                "completeness": "unavailable",
            }
        ]

    bundle = build({"assessment-0": na})
    registration = replace(REGISTRATIONS.scorers["trace@1"], metric_units={"recall": "ratio"})
    opts = {
        **options(bundle),
        "registrations": replace(REGISTRATIONS, scorers={"trace@1": registration}),
    }
    report = compare(**opts).record.data
    metric_summary = report["extensions"]["playground:quality-metrics"]["summaries"][0]
    assert metric_summary["paired"] == 0 and len(metric_summary["excluded"]) == 4


def test_offline_cli_compares_only_explicit_selection_and_writes_private_artifacts(
    tmp_path, monkeypatch, capsys
):
    import playground_evals.experiment_cli as cli_module
    from playground_evals.cli import main

    bundle = build()
    for name, raw in bundle["resources"].items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
    selection = {
        key: list(bundle[key]) for key in ("result_refs", "assessment_refs", "submission_refs")
    }
    selection["plan_sha256"] = bundle["plan_ref"]["sha256"]
    selected_path = tmp_path / "selection.json"
    selected_path.write_bytes(json_bytes(selection))

    def environment(path, stack, *, resolve_connections):
        assert resolve_connections is False
        return REGISTRATIONS, {}, None

    monkeypatch.setattr(cli_module, "environment", environment)
    args = [
        "experiment",
        "compare",
        "--plan",
        str(tmp_path / "plan.json"),
        "--selection",
        str(selected_path),
        "--environment",
        str(tmp_path / "local.json"),
    ]
    assert main(args) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["conclusion"] == "inconclusive"
    assert (tmp_path / result["comparison"]["resource"]).is_file()
    assert (tmp_path / result["markdown"]).is_file()
    assert main(args) == 1
    assert json.loads(capsys.readouterr().out) == result
    selection["plan_sha256"] = digest(b"another plan")
    selected_path.write_bytes(json_bytes(selection))
    assert main(args) == 2
    assert "pin_mismatch" in capsys.readouterr().err


def test_readonly_environment_does_not_require_execution_tokens(tmp_path, monkeypatch):
    from contextlib import ExitStack

    from playground_evals.experiment_cli import environment

    monkeypatch.delenv("MISSING_EVAL_CONNECTION_TOKEN", raising=False)
    config = {
        "schema_version": "playground.execution-environment/v1",
        "connections": {
            "local": {
                "provider": "contractor@1",
                "api_url": "http://contractor.invalid",
                "token_env": "MISSING_EVAL_CONNECTION_TOKEN",
            }
        },
        "scorers": {},
    }
    path = tmp_path / "local.json"
    path.write_bytes(json_bytes(config))
    with ExitStack() as stack:
        _, adapters, _ = environment(path, stack, resolve_connections=False)
        assert adapters == {}


@pytest.mark.parametrize("status", ["unsupported", "blocked"])
def test_ineligible_members_remain_in_suite_and_experiment_denominators(status):
    bundle = build(
        {
            "plan": lambda p: p["members"][3].update(
                eligibility=status, reason="capability_unavailable"
            )
        }
    )
    report = compare(**options(bundle)).record.data
    assert report["counts"]["b"]["expected"] == 4
    assert report["counts"]["b"][status] == 1
    assert report["counts"]["b"]["eligible"] == 3
    assert report["suite_counts"]["trace-small"]["b"] == report["counts"]["b"]
    assert report["conclusion"] == "inconclusive"


def test_complete_comparable_cost_gate_and_failed_threshold_are_explicit():
    gates = {"min_candidate_end_to_end_pass": 1, "max_quality_drop": 0, "max_total_tokens_ratio": 1}
    for amount, expected in [(20, "pass"), (300, "regressions")]:
        bundle = complete_bundle(gates)
        resources = bundle["resources"]
        source = json.loads(resources["result-0.json"])["usage"]["total_tokens"]["source_refs"]
        refs = []
        for ref in bundle["result_refs"]:
            data = load_document(resources[ref["resource"]]).data
            usage = data["usage"]["total_tokens"]
            if usage["value"] is None:
                usage.update(value=amount, completeness="complete", source_refs=source)
                usage["scope"]["missing"] = []
            record = freeze_record(data)
            resources[ref["resource"]] = record.raw
            refs.append({"resource": ref["resource"], "sha256": record.sha256})
        bundle["result_refs"] = tuple(refs)
        by_resource = {ref["resource"]: ref for ref in refs}
        judgments = []
        for ref in bundle["assessment_refs"]:
            data = load_document(resources[ref["resource"]]).data
            data["result_ref"] = by_resource[data["result_ref"]["resource"]]
            record = freeze_record(data)
            resources[ref["resource"]] = record.raw
            judgments.append({"resource": ref["resource"], "sha256": record.sha256})
        bundle["assessment_refs"] = tuple(judgments)
        report = compare(**options(bundle)).record.data
        assert pair(report, "total_tokens")["paired"] == 4
        assert report["conclusion"] == expected


def test_stored_comparison_cannot_forge_pass_without_predeclared_gates():
    from playground_evals.formats import validate_bundle

    bundle = complete_bundle()
    value = compare(**options(bundle))
    data = value.record.data
    data["conclusion"] = "pass"
    forged = freeze_record(data)
    resources = {**value.resources, "forged.json": forged.raw}
    with pytest.raises(FormatError, match="frozen gates"):
        validate_bundle(
            bundle["plan_ref"],
            resources,
            REGISTRATIONS,
            result_refs=tuple(data["result_refs"]),
            assessment_refs=tuple(data["assessment_refs"]),
            submission_refs=tuple(
                data["extensions"]["playground:comparison-evidence"]["submission_refs"]
            ),
            comparison_refs=({"resource": "forged.json", "sha256": forged.sha256},),
        )
