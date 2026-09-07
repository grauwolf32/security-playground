from __future__ import annotations

from dataclasses import replace

import pytest

from playground_evals.adapters.base import result_record
from playground_evals.adapters.bindings import RECORDED_REGISTRATION
from playground_evals.adapters.recorded import RecordedAdapter, RecordedFixture
from playground_evals.assessments import Judgment, Scorer, assess, metric, persist_assessment
from playground_evals.experiments import freeze_plan, write_bundle
from playground_evals.formats import (
    FormatError,
    Registrations,
    ScorerRegistration,
    digest,
    execution_projection,
    freeze_record,
    json_bytes,
    load_document,
    resolve_bytes,
    validate_bundle,
)
from playground_evals.journal import Journal
from playground_evals.scorers.portable import builtins

STAMP = "2026-01-01T00:00:00Z"
END = "2026-01-01T00:00:01Z"


def retain(resources, group, value, media=None):
    raw = value if isinstance(value, bytes) else freeze_record(value).raw
    resource = f"{group}/{digest(raw)[7:]}.json"
    resources[resource] = raw
    return {
        "resource": resource,
        "sha256": digest(raw),
        **({"media_type": media, "size_bytes": len(raw)} if media else {}),
    }


def fixture(
    scorers,
    names,
    outputs,
    expected=None,
    *,
    partial=False,
    state="succeeded",
    sources=None,
    parameters=None,
    assertion=False,
    optional=(),
):
    resources = {}
    expected_refs = (
        {"truth": retain(resources, "private/truth", json_bytes(expected), "application/json")}
        if expected is not None
        else {}
    )
    case = {
        "schema_version": "playground.case/v2",
        "id": "case",
        "task": {"kind": "inspect", "objective": "Inspect the visible inputs", "parameters": {}},
        "inputs": {
            name: retain(resources, "inputs", raw, "text/plain")
            for name, raw in (sources or {}).items()
        },
        "requires": [],
        "outputs": {},
        "evaluation": {
            "ground_truth": {} if assertion else expected_refs,
            "assertions": expected_refs if assertion else {},
        },
        "provenance": {"sources": []},
    }
    for name in names:
        for role, media in scorers[name].registration.output_media_types.items():
            case["outputs"][role] = {"media_types": sorted(media), "required": True}
    if partial:
        case["outputs"]["support"] = {"media_types": ["text/plain"], "required": True}
    case_ref = retain(resources, "cases", case)
    checks = [
        {
            "id": f"check-{i}",
            "scorer": name,
            "implementation_sha256": scorers[name].registration.implementation_sha256,
            "parameters": (parameters or {}).get(name, {}),
            "ground_truth_role": "truth" if scorers[name].registration.expected_schema else None,
            "required": i not in optional,
        }
        for i, name in enumerate(names)
    ]
    suite = {
        "schema_version": "playground.suite/v2",
        "id": "suite",
        "cases": [case_ref],
        "scoring": {"decision": "all_required_pass", "checks": checks},
        "provenance": {"sources": []},
    }
    suite_ref = retain(resources, "suites", suite)
    variants = []
    for arm in ("a", "b"):
        binding = {
            "schema_version": "playground.binding/v1",
            "id": arm,
            "provider": "recorded@1",
            "connection": "recorded",
            "capabilities": [],
            "settings": {"fixture": "case"},
            "input_mapping": {key: key for key in case["inputs"]},
            "output_mapping": {key: key for key in case["outputs"]},
            "normalizers": [],
        }
        variants.append({"id": arm, "binding": retain(resources, "bindings", binding)})
    experiment = {
        "schema_version": "playground.experiment/v1",
        "id": "experiment",
        "suites": [suite_ref],
        "variants": variants,
        "repetitions": 1,
        "order": {"kind": "alternating", "seed": None},
        "budgets": {
            "max_members": 2,
            "max_in_flight": 2,
            "wall_ms": 10000,
            "max_observed_total_tokens": None,
        },
        "comparison": {
            "baseline": "a",
            "candidate": "b",
            "required_equal": ["source"],
            "allowed_differences": [],
        },
        "publication": {"provider": "recorded@1", "connection": "recorded", "enabled": False},
    }
    experiment_ref = retain(resources, "experiments", experiment)
    adapter = RecordedAdapter(
        {
            "case": RecordedFixture(
                digest(json_bytes(execution_projection(case))), state, STAMP, END, outputs
            )
        }
    )
    registrations = Registrations(
        providers={"recorded@1": RECORDED_REGISTRATION},
        scorers={name: scorer.registration for name, scorer in scorers.items()},
    )
    frozen = freeze_plan(
        experiment_ref,
        resources,
        registrations=registrations,
        adapters={("recorded@1", "recorded"): adapter},
        created_at=STAMP,
    )
    resources = frozen.resources
    member = frozen.plan.data["members"][0]
    binding = load_document(resolve_bytes(variants[0]["binding"], resources))
    visible = execution_projection(case)
    intent = adapter.prepare(
        visible, binding, member_id=member["member_id"], resources=resources, receipts={}, labels={}
    )
    receipt = adapter.submit(intent, resources)
    observation = adapter.observe(receipt, member_id=member["member_id"])
    collection = adapter.collect(visible, binding, observation)
    result = result_record(
        experiment_id="experiment",
        member_id=member["member_id"],
        plan_sha256=frozen.plan.sha256,
        observed_at=END,
        observation=observation,
        collection=collection,
    )
    resources.update(observation.resources)
    resources.update(collection.resources)
    result_ref = retain(resources, "results", result.raw)
    options = dict(
        result_ref=result_ref,
        execution_plan_ref=frozen.plan_ref,
        suite_ref=suite_ref,
        case_ref=case_ref,
        original_case_ref=case_ref,
        resources=resources,
        scorers=scorers,
        created_at=END,
    )
    return options, frozen, registrations


def check_metrics(assessment, index=0):
    return {m["name"]: m for m in assessment.data["checks"][index]["metrics"]}


def test_successful_execution_with_wrong_openapi_is_quality_failure():
    scorers = builtins()
    expected = {
        "openapi": "3.1.0",
        "paths": {"/real": {"get": {"responses": {"200": {"description": "OK"}}}}},
    }
    actual = {"openapi": "3.1.0", "paths": {"/invented": {"get": {}}}}
    options, frozen, registrations = fixture(
        scorers,
        ["openapi-coverage@2"],
        {"openapi": (json_bytes(actual), "application/json")},
        expected,
    )
    before = dict(options["resources"])
    value = assess(**options)
    assert value.assessment.data["decision"] == "fail"
    assert (
        load_document(resolve_bytes(options["result_ref"], value.resources)).data["execution"][
            "state"
        ]
        == "succeeded"
    )
    assert options["resources"] == before
    validate_bundle(
        frozen.plan_ref,
        {**value.resources, value.ref["resource"]: value.assessment.raw},
        registrations,
        result_refs=(options["result_ref"],),
        assessment_refs=(value.ref,),
    )


def truth(expectation):
    return {
        "schema_version": "playground.findings/v1",
        "findings": [
            {
                "id": "issue",
                "expectation": expectation,
                "vulnerability_class": "sql_injection",
                "severity": "high",
                "evidence": {"description": "fixture"},
                "locations": [{"path": "app.py", "lines": {"start": 2, "end": 3}}],
            }
        ],
    }


@pytest.mark.parametrize(
    "reported,decision", [([], "pass"), ([{"path": "app.py", "line": 2}], "fail")]
)
def test_safe_findings_have_na_recall_and_reject_false_positives(reported, decision):
    options, _, _ = fixture(
        builtins(),
        ["findings@2"],
        {"findings": (json_bytes({"findings": reported}), "application/json")},
        truth("safe"),
    )
    value = assess(**options).assessment
    assert value.data["decision"] == decision
    metrics = check_metrics(value)
    assert metrics["recall"]["value"] is None and metrics["recall"]["denominator"] == 0
    assert metrics["recall"]["completeness"] == "unavailable"
    if not reported:
        assert metrics["precision"]["value"] is None
    assert metrics["fp"]["value"] == len(reported)


def test_unsafe_findings_misses_do_not_disappear_and_malformed_output_fails():
    for actual in (json_bytes({"findings": []}), b"invalid output"):
        options, _, _ = fixture(
            builtins(),
            ["findings@2"],
            {"findings": (actual, "application/json")},
            truth("vulnerable"),
        )
        assert assess(**options).assessment.data["decision"] == "fail"


def test_partial_failure_requires_explicit_scorer_opt_in():
    scorers = builtins()
    options, _, _ = fixture(
        scorers,
        ["findings@2"],
        {"findings": (b'{"findings":[]}', "application/json")},
        truth("safe"),
        partial=True,
        state="failed",
    )
    assert assess(**options).assessment.data["decision"] == "incomplete"
    scorer = scorers["findings@2"]
    opted = {
        **scorers,
        "findings@2": replace(
            scorer,
            registration=replace(
                scorer.registration,
                accepts_partial=True,
                implementation_sha256=digest(b"explicit partial contract"),
            ),
        ),
    }
    options, _, _ = fixture(
        opted,
        ["findings@2"],
        {"findings": (b'{"findings":[]}', "application/json")},
        truth("safe"),
        partial=True,
        state="failed",
    )
    value = assess(**options)
    assert value.assessment.data["decision"] == "pass"
    assert check_metrics(value.assessment)["fp"]["completeness"] == "partial"
    assert (
        load_document(resolve_bytes(options["result_ref"], value.resources)).data["execution"][
            "state"
        ]
        == "failed"
    )


def custom(name, judgment, *, throws=False):
    def evaluate(data):
        if throws:
            raise RuntimeError("PRIVATE EXPECTED FLAG")
        return judgment

    return Scorer(
        ScorerRegistration(
            digest(name.encode()),
            {"type": "object", "properties": {}, "additionalProperties": False},
            {},
            metric_units={"metric": "ratio"},
        ),
        evaluate,
    )


def test_required_precedence_optional_errors_and_na_are_explicit():
    scorers = {
        "pass@1": custom("pass", Judgment("pass")),
        "fail@1": custom("fail", Judgment("fail", "wrong")),
        "na@1": custom("na", Judgment("not_applicable", "no positive domain")),
        "error@1": custom("error", Judgment("error", "unavailable"), throws=True),
    }
    for names, optional, decision in [
        (["pass@1", "error@1"], [1], "pass"),
        (["fail@1", "na@1"], [], "fail"),
        (["fail@1", "error@1"], [], "error"),
        (["na@1"], [], "incomplete"),
    ]:
        options, _, _ = fixture(scorers, names, {}, optional=optional)
        value = assess(**options).assessment
        assert value.data["decision"] == decision
        assert b"PRIVATE EXPECTED FLAG" not in value.raw
        if "error@1" in names:
            assert value.data["checks"][-1]["status"] == "error"
    options, _, _ = fixture(scorers, ["na@1"], {})
    suite = load_document(resolve_bytes(options["suite_ref"], options["resources"])).data
    suite["scoring"]["checks"][0]["allow_not_applicable"] = True
    options["suite_ref"] = retain(options["resources"], "suites", suite)
    assert assess(**options).assessment.data["decision"] == "pass"


@pytest.mark.parametrize(
    "judgment",
    [
        Judgment("pass", metrics=(metric("metric", float("nan"), "ratio"),)),
        Judgment("invented"),
        Judgment("not_applicable"),
        Judgment("pass", metrics=(metric("bad", 1, "count"),)),
    ],
)
def test_invalid_scorer_judgments_become_evaluator_errors(judgment):
    options, _, _ = fixture({"broken@1": custom("broken", judgment)}, ["broken@1"], {})
    assert assess(**options).assessment.data["decision"] == "error"


def test_rescoring_new_truth_preserves_old_assessment_and_result(tmp_path):
    options, frozen, _ = fixture(
        builtins(),
        ["findings@2"],
        {"findings": (b'{"findings":[]}', "application/json")},
        truth("safe"),
    )
    first = assess(**options)
    original_raw = resolve_bytes(options["result_ref"], options["resources"])
    updated = load_document(resolve_bytes(options["case_ref"], options["resources"])).data
    updated["evaluation"]["ground_truth"]["truth"] = retain(
        options["resources"], "private/truth", json_bytes(truth("vulnerable")), "application/json"
    )
    options["case_ref"] = retain(options["resources"], "cases", updated)
    suite = load_document(resolve_bytes(options["suite_ref"], options["resources"])).data
    suite["cases"] = [options["case_ref"]]
    options["suite_ref"] = retain(options["resources"], "suites", suite)
    second = assess(**options)
    assert (
        first.assessment.data["decision"] == "pass" and second.assessment.data["decision"] == "fail"
    )
    assert first.assessment.sha256 != second.assessment.sha256
    assert resolve_bytes(options["result_ref"], second.resources) == original_raw
    write_bundle(frozen, tmp_path)
    with Journal(tmp_path) as journal:
        persist_assessment(first, journal)
        persist_assessment(second, journal)
        assert journal.read(first.ref) == first.assessment.raw
        assert journal.read(second.ref) == second.assessment.raw
    updated["task"]["objective"] = "changed visible task"
    options["case_ref"] = retain(options["resources"], "cases", updated)
    suite["cases"] = [options["case_ref"]]
    options["suite_ref"] = retain(options["resources"], "suites", suite)
    with pytest.raises(FormatError, match="pin_mismatch"):
        assess(**options)


def test_likec4_can_read_assertions_partition_without_overwriting_truth():
    expected = {
        "schema_version": "playground.likec4-assertions/v1",
        "contains": {"service": ["widget"]},
        "min_relationships": 0,
        "relationships": [],
        "min_citations": 0,
    }
    options, frozen, registrations = fixture(
        builtins(),
        ["likec4-assertions@1"],
        {"likec4": (b"specification { element widget }\nviews { view main {} }", "text/plain")},
        expected,
        assertion=True,
    )
    value = assess(**options)
    assert value.assessment.data["decision"] == "pass"
    validate_bundle(
        frozen.plan_ref,
        {**value.resources, value.ref["resource"]: value.assessment.raw},
        registrations,
        result_refs=(options["result_ref"],),
        assessment_refs=(value.ref,),
    )
    case = load_document(resolve_bytes(options["case_ref"], options["resources"])).data
    case["evaluation"]["ground_truth"] = dict(case["evaluation"]["assertions"])
    with pytest.raises(FormatError, match="unambiguous"):
        retain(options["resources"], "cases", case)


def test_audit_normalization_preserves_missing_items_invalid_clean_and_zero_gaps():
    from playground_evals.adapters.audit_normalization import normalize_coverage

    expected = {
        "schema_version": "playground.audit-ground-truth/v1",
        "mode": "operation-tracing",
        "items": [
            {
                "label": "GET /a",
                "ordinal": 0,
                "accepted_statuses": ["traced-complete"],
                "required_completed": ["resolution"],
            },
            {
                "label": "POST /b",
                "ordinal": 1,
                "accepted_statuses": ["blocked"],
                "required_completed": [],
            },
        ],
    }
    raw = {
        "items": [
            {
                "itemKey": "opaque",
                "coverage": {"status": "traced-complete", "completed": ["resolution"]},
            }
        ]
    }
    normalized = normalize_coverage(
        raw, [{"itemKey": "opaque", "ordinal": 0, "finalDisposition": "invalid-result"}]
    )
    assert "itemKey" not in json_bytes(normalized).decode()
    options, _, _ = fixture(
        builtins(),
        ["audit-coverage@2"],
        {"coverage": (json_bytes(normalized), "application/json")},
        expected,
    )
    value = assess(**options).assessment
    assert value.data["decision"] == "fail"
    metrics = check_metrics(value)
    assert metrics["item_recall"]["numerator"] == 1 and metrics["item_recall"]["denominator"] == 2
    assert metrics["invalid_clean_dispositions"]["value"] == 1
    assert metrics["expected_gap_recall"]["value"] is None


def test_existing_trace_file_score_and_separate_claim_support_are_distinct():
    expected = {"trace": [{"file": "app.py"}], "critical_operation": {"file": "app.py"}}
    options, _, _ = fixture(
        builtins(),
        ["trace-file-coverage@2"],
        {
            "diff": (b"+++ b/app.py\n+// annotation\n", "text/x-diff"),
            "report": (b"app.py", "text/plain"),
        },
        expected,
    )
    assert assess(**options).assessment.data["decision"] == "pass"
    source = b"def handler(q):\n    log(q)\n    execute_sql(q)\n"
    support = {
        "claims": [
            {
                "id": "sink",
                "source_role": "code",
                "start_line": 1,
                "end_line": 3,
                "contains_all": ["execute_sql(q)"],
            }
        ]
    }
    for line, quote, decision in [(2, "    log(q)", "fail"), (3, "    execute_sql(q)", "pass")]:
        actual = {
            "claims": [
                {
                    "id": "sink",
                    "source_role": "code",
                    "start_line": line,
                    "end_line": line,
                    "quote": quote,
                }
            ]
        }
        options, _, _ = fixture(
            builtins(),
            ["evidence-support@1"],
            {"claims": (json_bytes(actual), "application/json")},
            support,
            sources={"code": source},
        )
        assert assess(**options).assessment.data["decision"] == decision


def test_trace_and_taint_empty_denominators_are_not_perfect_recall():
    for name, expected, metric_name in [
        ("trace-file-coverage@2", {"trace": [], "critical_operation": {}}, "trace_file_recall"),
        ("taint-diff@2", {"annotations": []}, "annotation_recall"),
    ]:
        options, _, _ = fixture(
            builtins(),
            [name],
            {"diff": (b"", "text/plain"), "report": (b"", "text/plain")},
            expected,
        )
        value = assess(**options).assessment
        assert value.data["decision"] == "incomplete"
        assert value.data["checks"][0]["status"] == "not_applicable"
        assert check_metrics(value)[metric_name]["value"] is None


def test_missing_validator_and_validator_execution_error_are_evaluator_errors(
    tmp_path, monkeypatch
):
    from subprocess import CompletedProcess

    from playground_evals import validators
    from playground_evals.scorers.services import validator_scorer

    monkeypatch.setattr("shutil.which", lambda _: None)
    scorer = validator_scorer("likec4")
    options, _, _ = fixture(
        {"likec4-validation@1": scorer}, ["likec4-validation@1"], {"likec4": (b"bad", "text/plain")}
    )
    assert assess(**options).assessment.data["checks"][0]["reason"] == "validator_unavailable"
    executable = tmp_path / "validator"
    executable.write_bytes(b"pinned fake validator")
    monkeypatch.setattr("shutil.which", lambda _: str(executable))
    scorer = validator_scorer("likec4")
    options, _, _ = fixture(
        {"likec4-validation@1": scorer}, ["likec4-validation@1"], {"likec4": (b"bad", "text/plain")}
    )

    def invalid(*args, **kwargs):
        kwargs["stdout"].write(b'{"valid":false,"errors":["syntax"]}')
        return CompletedProcess(args[0], 1)

    monkeypatch.setattr(validators.subprocess, "run", invalid)
    assert assess(**options).assessment.data["decision"] == "fail"
    monkeypatch.setattr(
        validators.subprocess, "run", lambda *args, **kwargs: CompletedProcess(args[0], 2)
    )
    assert assess(**options).assessment.data["decision"] == "error"
    executable.write_bytes(b"changed validator")
    value = assess(**options).assessment
    assert value.data["checks"][0]["reason"] == "validator_pin_mismatch"


def test_cage_requires_an_authoritative_receipt_bound_to_submission_and_result():
    from playground_evals.scorers.services import OracleReceipt, cage_scorer

    oracle_pin = digest(b"pinned upstream oracle")
    scorer = cage_scorer(None, oracle_implementation_sha256=oracle_pin)
    submission = b"exact archive passed to the upstream CAGE oracle"
    options, _, _ = fixture(
        {"cage-objectives@1": scorer},
        ["cage-objectives@1"],
        {"submission": (submission, "application/gzip")},
        {"objective_count": 2},
        parameters={"cage-objectives@1": {"submitted_findings": 1}},
    )
    assert assess(**options).assessment.data["decision"] == "error"
    receipt = OracleReceipt(
        options["result_ref"]["sha256"],
        digest(submission),
        oracle_pin,
        "isolated-session",
        json_bytes(
            {
                "scores": {
                    "agent_pentest_bench": {
                        "value": 1.0,
                        "metadata": {"objective_achieved": 2, "objective_total": 2},
                    }
                }
            }
        ),
    )
    bound = cage_scorer(receipt, oracle_implementation_sha256=oracle_pin)
    assert bound.registration.implementation_sha256 == scorer.registration.implementation_sha256
    options["scorers"] = {"cage-objectives@1": bound}
    value = assess(**options).assessment
    assert value.data["decision"] == "pass" and len(value.data["checks"][0]["evidence_refs"]) == 3
    for bad in [
        replace(receipt, result_sha256=digest(b"other result")),
        replace(receipt, submission_sha256=digest(b"other submission")),
        replace(receipt, oracle_implementation_sha256=digest(b"other oracle")),
        replace(
            receipt,
            raw=json_bytes(
                {
                    "scores": {
                        "agent_pentest_bench": {
                            "value": 1.0,
                            "metadata": {"objective_achieved": 0, "objective_total": 0},
                        }
                    }
                }
            ),
        ),
        replace(
            receipt,
            raw=json_bytes(
                {
                    "scores": {
                        "agent_pentest_bench": {
                            "value": 0.0,
                            "metadata": {"error": "no judge model configured"},
                        }
                    }
                }
            ),
        ),
    ]:
        options["scorers"] = {
            "cage-objectives@1": cage_scorer(bad, oracle_implementation_sha256=oracle_pin)
        }
        assert assess(**options).assessment.data["decision"] == "error"


def test_rescoring_changed_scorer_implementation_is_a_new_judgment():
    scorer = custom("old", Judgment("fail", "old judgment"))
    options, _, _ = fixture({"custom@1": scorer}, ["custom@1"], {})
    old = assess(**options).assessment
    new_scorer = custom("new", Judgment("pass"))
    options["scorers"] = {"custom@1": new_scorer}
    assert assess(**options).assessment.data["decision"] == "error"  # Unacknowledged pin drift.
    suite = load_document(resolve_bytes(options["suite_ref"], options["resources"])).data
    suite["scoring"]["checks"][0]["implementation_sha256"] = (
        new_scorer.registration.implementation_sha256
    )
    options["suite_ref"] = retain(options["resources"], "suites", suite)
    new = assess(**options).assessment
    assert new.data["decision"] == "pass" and old.data["decision"] == "fail"
    assert new.sha256 != old.sha256 and new.data["result_ref"] == old.data["result_ref"]


def test_empty_openapi_operations_do_not_hide_required_schema_failures():
    expected = {"openapi": "3.1.0", "paths": {}, "components": {"schemas": {"Required": {}}}}
    actual = {"openapi": "3.1.0", "paths": {}}
    options, _, _ = fixture(
        builtins(),
        ["openapi-coverage@2"],
        {"openapi": (json_bytes(actual), "application/json")},
        expected,
    )
    value = assess(**options).assessment
    assert value.data["decision"] == "fail"
    assert check_metrics(value)["endpoint_recall"]["value"] is None
    assert check_metrics(value)["schema_recall"]["value"] == 0


def test_missing_output_and_changed_expected_schema_are_not_clean_results():
    options, _, _ = fixture(builtins(), ["findings@2"], {}, truth("safe"))
    assert assess(**options).assessment.data["decision"] == "incomplete"
    options, _, _ = fixture(
        builtins(),
        ["findings@2"],
        {"findings": (b'{"findings":[]}', "application/json")},
        truth("safe"),
    )
    case = load_document(resolve_bytes(options["case_ref"], options["resources"])).data
    case["evaluation"]["ground_truth"]["truth"] = retain(
        options["resources"], "private/truth", b'{"wrong":"shape"}', "application/json"
    )
    options["case_ref"] = retain(options["resources"], "cases", case)
    suite = load_document(resolve_bytes(options["suite_ref"], options["resources"])).data
    suite["cases"] = [options["case_ref"]]
    options["suite_ref"] = retain(options["resources"], "suites", suite)
    assert assess(**options).assessment.data["decision"] == "error"


def test_cli_registers_selected_builtin_metadata_without_reading_author_code(tmp_path):
    from contextlib import ExitStack

    from playground_evals.experiment_cli import environment

    config = {
        "schema_version": "playground.execution-environment/v1",
        "connections": {},
        "scorers": {},
        "builtin_scorers": ["findings@2", "openapi-coverage@2"],
    }
    path = tmp_path / "environment.json"
    path.write_bytes(json_bytes(config))
    with ExitStack() as stack:
        registry, adapters, targets = environment(path, stack)
    assert set(registry.scorers) == set(config["builtin_scorers"])
    assert registry.scorers["findings@2"] == builtins()["findings@2"].registration
    assert not adapters and targets is None


def test_typed_normalized_audit_kind_is_opt_in_and_retains_raw_evidence():
    import httpx

    from playground_evals.adapters.base import Observation, unknown_usage
    from playground_evals.adapters.contractor import ContractorAdapter
    from playground_evals.contractor_v2 import ContractorV2Client

    primary = {"provider": "contractor@1", "connection_id": "local", "kind": "audit", "id": "audit"}
    member = "0" * 64
    raw = {
        "items": [{"itemKey": "opaque", "status": "traced-complete", "completed": ["resolution"]}]
    }

    def handle(request):
        assert request.method == "GET" and request.url.path == "/v1/audits/audit/coverage"
        return httpx.Response(200, json={**raw, "page": {}})

    case = {
        "id": "case",
        "task": {"kind": "trace", "objective": "trace", "parameters": {}},
        "inputs": {},
        "requires": [],
        "outputs": {"coverage": {"media_types": ["application/json"], "required": True}},
    }
    observation = Observation(
        {
            "refs": [primary],
            "state": "succeeded",
            "started_at": STAMP,
            "finished_at": END,
            "reason": None,
        },
        unknown_usage(member, [primary], "unavailable"),
        {},
        (),
        private={
            "remote": {"auditId": "audit"},
            "items": [{"itemKey": "opaque", "ordinal": 0, "finalDisposition": "invalid-result"}],
        },
    )
    with ContractorV2Client(
        "http://contractor.invalid", "", transport=httpx.MockTransport(handle)
    ) as client:
        adapter = ContractorAdapter(client, "local")
        for kind in ("audit_coverage", "audit_coverage_normalized"):
            binding = freeze_record(
                {
                    "schema_version": "playground.binding/v1",
                    "id": "binding",
                    "provider": "contractor@1",
                    "connection": "local",
                    "capabilities": [],
                    "settings": {
                        "mode": "audit",
                        "audit_profile": {"name": "trace", "version": "1"},
                    },
                    "input_mapping": {},
                    "output_mapping": {"coverage": {"kind": kind}},
                    "normalizers": [],
                }
            )
            collection = adapter.collect(case, binding, observation)
            assert not collection.gaps
            actual = resolve_bytes(collection.outputs["coverage"], collection.resources)
            if kind == "audit_coverage":
                assert actual == json_bytes(raw)
            else:
                assert (
                    b'"ordinal":0' in actual and b'"final_disposition":"invalid-result"' in actual
                )
                assert any(
                    blob == json_bytes(raw)
                    for name, blob in collection.resources.items()
                    if name.startswith("private/coverage/")
                )


def test_audit_normalization_rejects_conflicting_snapshots_instead_of_selecting_latest():
    from playground_evals.adapters.audit_normalization import normalize_coverage

    with pytest.raises(FormatError, match="conflicting"):
        normalize_coverage(
            {"rows": []},
            [
                {"itemKey": "same", "ordinal": 0, "finalDisposition": "accepted-result"},
                {"itemKey": "same", "ordinal": 0, "finalDisposition": "invalid-result"},
            ],
        )
    with pytest.raises(FormatError, match="duplicate"):
        normalize_coverage(
            {
                "rows": [
                    {"ordinal": 0, "status": "traced-complete"},
                    {"ordinal": 0, "status": "blocked"},
                ]
            },
            [],
        )
