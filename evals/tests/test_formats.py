from __future__ import annotations

import copy
import hashlib
import json
from dataclasses import FrozenInstanceError, replace
from pathlib import Path

import pytest
import yaml
from portable_fixtures import EXPECTED_SCHEMA, HIDDEN, IMPL, PRIVATE, PROVIDER_SCHEMA, build, closed

from playground_evals.formats import (
    MAX_DOCUMENT_BYTES,
    SCHEMAS,
    FormatError,
    ProviderRegistration,
    Registrations,
    ScorerRegistration,
    assessment_decision,
    digest,
    execution_projection,
    freeze_record,
    json_bytes,
    load_document,
    member_id,
    parse_bytes,
    public_projection,
    resolve_bytes,
    validate_binding,
    validate_bundle,
    validate_document,
)

FIXTURES = Path(__file__).parent / "fixtures" / "portable-v2"


@pytest.fixture
def registrations() -> Registrations:
    return Registrations(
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


def document(name: str) -> dict:
    return json.loads(build()["resources"][name + ".json"])


def check_error(code: str, call, *args, **kwargs) -> None:
    with pytest.raises(FormatError) as raised:
        call(*args, **kwargs)
    assert raised.value.code == code


def test_worked_eight_member_bundle(registrations):
    bundle = build()
    validated = validate_bundle(**bundle, registrations=registrations)
    assert len(validated.expected_members) == 8
    assert validated.result_count == 8
    assert validated.assessment_count == 7
    report = json.loads(bundle["resources"]["comparison.json"])
    assert report["counts"]["a"]["expected"] == report["counts"]["b"]["expected"] == 4
    assert report["quality"]["a"]["end_to_end_pass"]["value"] == 3 / 4
    assert report["quality"]["b"]["end_to_end_pass"]["value"] == 2 / 4
    assert report["usage"]["b_total_tokens"]["total"] == 130
    assert report["usage"]["b_total_tokens"]["covered_members"] == 2
    assert report["conclusion"] == "inconclusive"


def test_retained_fixtures_match_builder_and_cover_all_schema_identities(registrations):
    built = build()
    resources = {
        p.relative_to(FIXTURES / "worked").as_posix(): p.read_bytes()
        for p in (FIXTURES / "worked").rglob("*")
        if p.is_file()
    }
    assert resources == built["resources"]
    validate_bundle(**{**built, "resources": resources}, registrations=registrations)
    seen = set()
    for raw in resources.values():
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        if "schema_version" in data:
            record = load_document(raw)
            seen.add(record.data["schema_version"])
    assert seen == set(SCHEMAS)


@pytest.mark.parametrize(
    "name",
    [
        "unsafe-query",
        "suite",
        "binding-a",
        "experiment",
        "plan",
        "submission-0",
        "result-0",
        "assessment-0",
        "comparison",
    ],
)
def test_each_document_is_closed_and_authoring_yaml_is_supported(name):
    data = document(name)
    assert load_document(yaml.safe_dump(data).encode()).data == data
    data["unexpected"] = HIDDEN
    check_error("invalid_document", validate_document, data)


@pytest.mark.parametrize(
    "raw",
    [
        b'{"schema_version":"x","schema_version":"y"}',
        b'{"a":{"duplicate":1,"duplicate":2}}',
        b"a: 1\na: 2\n",
        b"a: &anchor 1\nb: *anchor\n",
        b"a: !!python/object:os.system {}",
        b"a: 2026-09-07\n",
        b"1: value\n",
        b"a: .nan\n",
        b'{"a":NaN}',
        b'{"a":1e999}',
        b"\xff",
        b"---\na: 1\n---\nb: 2",
        b"{" + b" " * MAX_DOCUMENT_BYTES + b"}",
        b"[" * 34 + b"0" + b"]" * 34,
    ],
)
def test_strict_authoring_rejects_ambiguous_or_unbounded_data(raw):
    check_error("invalid_document", parse_bytes, raw)


@pytest.mark.parametrize("version", [None, "playground.case/v3", "playground.case/v1", 2, []])
def test_unknown_versions_never_fall_back(version):
    data = document("unsafe-query")
    data["schema_version"] = version
    check_error("schema_version_unsupported", validate_document, data)


def test_json_freezing_is_immutable_and_exact_byte_digest_is_not_yaml_equivalence():
    data = document("unsafe-query")
    raw = yaml.safe_dump(data).encode()
    record = load_document(raw)
    frozen = freeze_record(record.data)
    assert frozen.raw.startswith(b"{")
    assert frozen.data == record.data
    assert record.sha256 == digest(raw) != frozen.sha256
    copy_data = record.data
    copy_data["task"]["objective"] = "changed"
    assert record.data["task"]["objective"] != "changed"
    with pytest.raises(FrozenInstanceError):
        record.raw = b"{}"


def test_member_identity_matches_exact_compact_json_array():
    values = ["trace-pilot", "trace-small", "unsafe-query", 1, "a"]
    expected = hashlib.sha256(b'["trace-pilot","trace-small","unsafe-query",1,"a"]').hexdigest()
    assert member_id(*values) == expected
    assert len(expected) == 64
    for value in (0, 101, True, 1.0):
        check_error("invalid_document", member_id, *values[:3], value, "a")
    for bad in ("Bad", "a@1", "a/b", "é", "a" * 129):
        check_error("invalid_document", member_id, bad, *values[1:])


@pytest.mark.parametrize(
    "resource",
    [
        "/etc/passwd",
        "../truth",
        "a/../truth",
        "./truth",
        "https://host/x",
        "C:\\truth",
        "a//b",
        "a/%2e%2e/b",
    ],
)
def test_references_cannot_escape_bundle(resource):
    data = document("unsafe-query")
    data["inputs"]["source"]["resource"] = resource
    check_error("invalid_document", validate_document, data)


@pytest.mark.parametrize(
    "name,mutation,code",
    [
        ("plan", lambda d: d["pins"]["b"].pop("model"), "pin_mismatch"),
        (
            "plan",
            lambda d: d["pins"]["b"]["source"].update(value=digest(b"changed")),
            "pin_mismatch",
        ),
        (
            "plan",
            lambda d: d["pins"]["b"]["model"].update(origin="operator_supplied"),
            "pin_mismatch",
        ),
        (
            "plan",
            lambda d: d["pins"]["b"]["model"].update(origin="unavailable", value=None),
            "pin_mismatch",
        ),
        ("plan", lambda d: d["members"].append(d["members"][0]), "member_conflict"),
        ("plan", lambda d: d["members"][0].update(member_id="0" * 64), "member_conflict"),
        (
            "plan",
            lambda d: d["members"][0].update(case_sha256=digest(b"other case")),
            "pin_mismatch",
        ),
        (
            "plan",
            lambda d: d["members"][0].update(binding_sha256=digest(b"other binding")),
            "pin_mismatch",
        ),
        (
            "plan",
            lambda d: d["members"][0].update(eligibility="blocked", reason=None),
            "invalid_document",
        ),
        ("plan", lambda d: d["budgets"].update(max_members=7), "invalid_document"),
        ("plan", lambda d: d["execution_order"].pop(), "invalid_document"),
        (
            "experiment",
            lambda d: d["order"].update(kind="seeded_shuffle", seed=None),
            "invalid_document",
        ),
        ("result-0", lambda d: d.update(plan_sha256=digest(b"foreign plan")), "pin_mismatch"),
        ("result-0", lambda d: d["execution"].update(finished_at=None), "invalid_document"),
        ("result-0", lambda d: d["execution"].update(state="running"), "invalid_document"),
        ("result-0", lambda d: d["collection"].update(gaps=["trace"]), "invalid_document"),
        ("result-0", lambda d: d["outputs"].clear(), "output_missing"),
        (
            "result-0",
            lambda d: d["usage"]["total_tokens"].update(unit="seconds"),
            "invalid_document",
        ),
        ("result-0", lambda d: d["usage"]["total_tokens"].update(value=None), "invalid_document"),
        (
            "result-0",
            lambda d: d["usage"]["total_tokens"].update(value=float("inf")),
            "invalid_document",
        ),
        (
            "result-0",
            lambda d: d["usage"]["total_tokens"].update(value=0, completeness="partial"),
            "invalid_document",
        ),
        (
            "result-0",
            lambda d: d["usage"]["total_tokens"]["scope"].update(member_id="0" * 64),
            "invalid_document",
        ),
        ("assessment-0", lambda d: d.update(decision="fail"), "invalid_document"),
        (
            "assessment-0",
            lambda d: d["scorer_pins"][0].update(implementation_sha256=digest(b"changed")),
            "pin_mismatch",
        ),
        (
            "assessment-0",
            lambda d: d["checks"][0].update(status="fail", reason=None),
            "invalid_document",
        ),
        (
            "assessment-6",
            lambda d: d.update(
                decision="pass",
                checks=[
                    {
                        "id": "trace",
                        "status": "pass",
                        "reason": None,
                        "metrics": [],
                        "failures": [],
                        "evidence_refs": [],
                    }
                ],
            ),
            "invalid_document",
        ),
        ("comparison", lambda d: d.update(conclusion="pass"), "invalid_document"),
        ("comparison", lambda d: d["counts"]["a"].update(expected=3), "invalid_document"),
        (
            "submission-0",
            lambda d: d.update(request_sha256=digest(b"changed request")),
            "submission_conflict",
        ),
    ],
)
def test_negative_cross_document_invariants(name, mutation, code, registrations):
    def validate():
        bundle = build({name: mutation})
        validate_bundle(**bundle, registrations=registrations)

    check_error(code, validate)


def test_matrix_cannot_drop_unsubmitted_member(registrations):
    def drop(plan):
        plan["execution_order"].remove(plan["members"][3]["member_id"])
        del plan["members"][3]

    check_error(
        "member_conflict", validate_bundle, **build({"plan": drop}), registrations=registrations
    )


def test_expansion_checked_against_budget_before_observations(registrations):
    check_error(
        "invalid_document",
        validate_bundle,
        **build({"experiment": lambda d: d.update(repetitions=100)}),
        registrations=registrations,
    )


def test_duplicate_case_identity_rejected_even_with_different_bytes(registrations):
    check_error(
        "member_conflict",
        validate_bundle,
        **build({"safe-query": lambda d: d.update(id="unsafe-query")}),
        registrations=registrations,
    )


def test_selected_result_and_assessment_conflicts_are_not_last_write_wins(registrations):
    bundle = build()
    bundle["result_refs"] += (bundle["result_refs"][0],)
    check_error("member_conflict", validate_bundle, **bundle, registrations=registrations)
    bundle = build()
    bundle["assessment_refs"] += (bundle["assessment_refs"][0],)
    check_error("member_conflict", validate_bundle, **bundle, registrations=registrations)


def test_assessment_cannot_claim_another_results_score(registrations):
    other = build()["result_refs"][1]
    check_error(
        "pin_mismatch",
        validate_bundle,
        **build({"assessment-0": lambda d: d.update(result_ref=other)}),
        registrations=registrations,
    )


@pytest.mark.parametrize(
    "statuses,allowed,expected",
    [
        (["pass", "pass"], False, "pass"),
        (["error", "fail"], False, "error"),
        (["fail", "not_scored"], False, "fail"),
        (["pass", "not_scored"], False, "incomplete"),
        (["pass", "not_applicable"], False, "incomplete"),
        (["pass", "not_applicable"], True, "pass"),
        (["pass"], False, "incomplete"),
    ],
)
def test_required_check_precedence(statuses, allowed, expected):
    specs = [{"id": str(i), "required": True, "allow_not_applicable": allowed} for i in range(2)]
    checks = [{"id": str(i), "status": status} for i, status in enumerate(statuses)]
    assert assessment_decision(specs, checks) == expected
    specs.append({"id": "optional", "required": False})
    checks.append({"id": "optional", "status": "error"})
    assert assessment_decision(specs, checks) == expected


def test_resource_resolution_checks_bytes_sizes_and_missing_distinctly():
    bundle = build()
    ref = document("unsafe-query")["inputs"]["source"]
    assert resolve_bytes(ref, bundle["resources"])
    check_error("output_missing", resolve_bytes, ref, {})
    check_error("pin_mismatch", resolve_bytes, ref, {ref["resource"]: b"changed"})
    check_error("output_invalid", resolve_bytes, {**ref, "size_bytes": 0}, bundle["resources"])


def test_missing_output_cannot_be_claimed_complete(registrations):
    bundle = build()
    del bundle["resources"]["outputs/trace-0.json"]
    check_error("output_missing", validate_bundle, **bundle, registrations=registrations)


def test_provider_and_scorer_registrations_are_exact_and_do_not_import(registrations):
    binding = document("binding-a")
    validate_binding(binding, registrations)
    check_error(
        "capability_unsupported",
        validate_binding,
        {**binding, "provider": "recorded@latest"},
        registrations,
    )
    check_error(
        "capability_unsupported",
        validate_binding,
        {**binding, "capabilities": ["unknown@1"]},
        registrations,
    )
    check_error(
        "invalid_document",
        validate_binding,
        {**binding, "settings": {"unexpected": True}},
        registrations,
    )
    check_error(
        "scorer_error", validate_bundle, **build(), registrations=replace(registrations, scorers={})
    )
    check_error(
        "pin_mismatch",
        validate_bundle,
        **build(),
        registrations=replace(
            registrations,
            scorers={
                "trace@1": replace(
                    registrations.scorers["trace@1"], implementation_sha256=digest(b"new")
                )
            },
        ),
    )


def test_provider_registration_schema_cannot_resolve_remote_urls(registrations):
    schema = closed({"settings": {"$ref": "https://invalid.invalid/schema"}})
    changed = replace(
        registrations, providers={"recorded@1": ProviderRegistration(schema, frozenset())}
    )
    check_error("invalid_document", validate_binding, document("binding-a"), changed)


def test_hidden_data_and_private_bindings_never_cross_projections():
    bundle = build()
    assert HIDDEN.encode() in bundle["resources"]["private/hidden-ground-truth.json"]
    assert PRIVATE.encode() in bundle["resources"]["binding-a.json"]
    case = load_document(bundle["resources"]["unsafe-query.json"])
    projection = execution_projection(case)
    assert set(projection) == {"id", "task", "inputs", "requires", "outputs"}
    forbidden = [
        HIDDEN,
        PRIVATE,
        "hidden-ground-truth",
        "evaluation",
        "expected_refs",
        "fixture_namespace",
        "ground_truth",
    ]
    assert all(marker not in json.dumps(projection) for marker in forbidden)
    for raw in bundle["resources"].values():
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        if "schema_version" not in data:
            continue
        record = load_document(raw)
        public = public_projection(record)
        public_raw = json_bytes(public)
        assert all(marker.encode() not in public_raw for marker in forbidden)
        assert public["source_record_sha256"] == digest(raw)
        assert digest(public_raw) != digest(raw)
        assert "extensions" not in public and "provenance" not in public
        check_error("schema_version_unsupported", load_document, public_raw)


def test_private_text_is_not_echoed_in_validation_errors():
    case = document("unsafe-query")
    case["task"]["objective"] = {"secret": HIDDEN}
    with pytest.raises(FormatError) as raised:
        validate_document(case)
    assert HIDDEN not in str(raised.value)


def test_zero_denominator_is_not_perfect_score():
    data = document("assessment-0")
    data["checks"][0]["metrics"] = [
        {
            "name": "recall",
            "value": 1.0,
            "unit": "ratio",
            "numerator": 0,
            "denominator": 0,
            "completeness": "complete",
        }
    ]
    check_error("invalid_document", validate_document, data)


@pytest.mark.parametrize(
    "name,field,count",
    [
        ("unsafe-query", "requires", 129),
        ("suite", "cases", 1001),
        ("experiment", "variants", 17),
        ("plan", "members", 10001),
    ],
)
def test_array_limits(name, field, count):
    data = document(name)
    data[field] = [copy.deepcopy(data[field][0]) for _ in range(count)]
    check_error("invalid_document", validate_document, data)


def test_namespaced_extensions_cannot_override_core_fields():
    case = document("unsafe-query")
    case["extensions"] = {"example:notes": {"hidden": HIDDEN}}
    record = freeze_record(case)
    assert "extensions" not in execution_projection(record)
    assert HIDDEN not in json.dumps(public_projection(record))
    case["extensions"] = {"id": {"override": "other"}}
    check_error("invalid_document", validate_document, case)


def test_retained_negative_documents():
    paths = list((FIXTURES / "negative").glob("*.json"))
    assert len(paths) >= 5
    for path in paths:
        fixture = json.loads(path.read_bytes())
        check_error(fixture["code"], validate_document, fixture["document"])


def test_pinned_contract_handoff_digest():
    handoff = Path(__file__).resolve().parents[2] / "docs" / "contracts"
    assert digest((handoff / "contractor-portable-eval-format-26.md").read_bytes()) == (
        "sha256:df496ffa4ef7d7eea9260c59505c49b4976dbb1e16d9613585fc73d026311f7a"
    )


def test_flow_style_yaml_and_explicit_utc_offset():
    data = document("result-0")
    data["observed_at"] = data["observed_at"].replace("Z", "+00:00")
    encoded = yaml.safe_dump(data, default_flow_style=True).encode()
    assert load_document(encoded).data == data
    data["observed_at"] = data["observed_at"].replace("+00:00", "+03:00")
    check_error("invalid_document", validate_document, data)


def test_expected_data_cannot_be_rebound_as_visible_input():
    case = document("unsafe-query")
    case["inputs"]["source"] = case["evaluation"]["ground_truth"]["truth"]
    check_error("invalid_document", execution_projection, case)


def test_undeclared_pin_difference_is_rejected():
    plan = document("plan")
    plan["pins"]["a"]["policy"] = {"value": "policy-a", "origin": "observed"}
    plan["pins"]["b"]["policy"] = {"value": "policy-b", "origin": "observed"}
    check_error("pin_mismatch", validate_document, plan)


@pytest.mark.parametrize(
    "mutation",
    [
        lambda d: d["usage"]["b_total_tokens"].update(total=0),
        lambda d: d["usage"]["b_total_tokens"].update(covered_members=4),
        lambda d: d["usage"]["b_total_tokens"].update(p90=65),
        lambda d: d["paired_differences"][2]["differences"][0].update(value=-100),
        lambda d: d["paired_differences"][2]["excluded"].clear(),
    ],
)
def test_comparison_cannot_invent_usage_or_pairs(mutation, registrations):
    check_error(
        "invalid_document",
        validate_bundle,
        **build({"comparison": mutation}),
        registrations=registrations,
    )


def test_prior_result_revision_keeps_member_identity(registrations):
    bundle = build()
    previous = bundle["result_refs"][1]
    check_error(
        "member_conflict",
        validate_bundle,
        **build({"result-0": lambda d: d.update(previous_result=previous)}),
        registrations=registrations,
    )


def test_submission_key_cannot_be_reused_for_another_member(registrations):
    original = document("submission-0")["idempotency_key"]
    check_error(
        "submission_conflict",
        validate_bundle,
        **build({"submission-1": lambda d: d.update(idempotency_key=original)}),
        registrations=registrations,
    )


def test_local_timeout_keeps_provider_running_state():
    result = document("result-0")
    result["execution"].update(state="running", finished_at=None)
    result["diagnostics"].append({"code": "submission_unknown", "message": "observation timed out"})
    validated = validate_document(result)
    assert validated["execution"]["state"] == "running"
    assert validated["execution"]["finished_at"] is None


def test_scorer_error_does_not_rewrite_successful_provider_state(registrations):
    def scorer_error(assessment):
        assessment["checks"][0].update(status="error", reason="validator unavailable")
        assessment["decision"] = "error"

    bundle = build({"assessment-0": scorer_error})
    bundle["comparison_refs"] = ()
    validate_bundle(**bundle, registrations=registrations)
    assert json.loads(bundle["resources"]["result-0.json"])["execution"]["state"] == "succeeded"


def test_unsupported_members_stay_in_denominator(registrations):
    def unsupported(plan):
        plan["members"][3].update(eligibility="unsupported", reason="fixture capability absent")

    bundle = build({"plan": unsupported})
    bundle["comparison_refs"] = ()
    checked = validate_bundle(**bundle, registrations=registrations)
    assert len(checked.expected_members) == 8


def test_empty_evaluation_requires_a_scorer_without_expected_data(registrations):
    change = {"unsafe-query": lambda d: d["evaluation"]["ground_truth"].clear()}
    check_error("pin_mismatch", validate_bundle, **build(change), registrations=registrations)
    change["safe-query"] = lambda d: d["evaluation"]["ground_truth"].clear()
    change["suite"] = lambda d: d["scoring"]["checks"][0].update(ground_truth_role=None)
    bundle = build(change)
    bundle["assessment_refs"] = bundle["comparison_refs"] = ()
    standalone = replace(
        registrations,
        scorers={"trace@1": replace(registrations.scorers["trace@1"], expected_schema=None)},
    )
    validate_bundle(**bundle, registrations=standalone)


@pytest.mark.parametrize("field", ["inputs", "outputs"])
def test_role_map_bound(field):
    case = document("unsafe-query")
    item = next(iter(case[field].values()))
    case[field] = {f"role-{i}": item for i in range(129)}
    check_error("invalid_document", validate_document, case)


def test_evidence_count_and_source_locations_are_bounded():
    result = document("result-0")
    blob = result["provenance"]["sources"][0]
    evidence = {
        "id": "evidence",
        "kind": "source",
        "blob": blob,
        "location": {
            "kind": "source",
            "path": "../host.txt",
            "source_sha256": blob["sha256"],
            "start_line": 1,
            "end_line": 2,
        },
    }
    result["evidence"] = [evidence]
    check_error("invalid_document", validate_document, result)
    evidence["location"]["path"] = "source.txt"
    result["evidence"] = [{**evidence, "id": f"evidence-{i}"} for i in range(1025)]
    check_error("invalid_document", validate_document, result)


def test_metric_units_are_owned_by_the_scorer_registration(registrations):
    def metric(assessment):
        assessment["checks"][0]["metrics"] = [
            {
                "name": "precision",
                "value": 1,
                "unit": "ratio",
                "numerator": 1,
                "denominator": 1,
                "completeness": "complete",
            }
        ]

    bundle = build({"assessment-0": metric})
    check_error("invalid_document", validate_bundle, **bundle, registrations=registrations)
    registered = replace(
        registrations,
        scorers={
            "trace@1": replace(
                registrations.scorers["trace@1"], metric_units={"precision": "ratio"}
            )
        },
    )
    validate_bundle(**bundle, registrations=registered)
