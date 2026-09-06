from __future__ import annotations

from pathlib import Path

import pytest

from playground_evals.adapters.base import Receipt
from playground_evals.adapters.bindings import RECORDED_REGISTRATION
from playground_evals.adapters.recorded import RecordedAdapter, RecordedFixture
from playground_evals.experiments import freeze_plan
from playground_evals.formats import (
    FormatError,
    Registrations,
    ScorerRegistration,
    digest,
    execution_projection,
    freeze_record,
    json_bytes,
    load_document,
)
from playground_evals.journal import Journal

STAMP = "2026-01-01T00:00:00Z"
END = "2026-01-01T00:00:01Z"
SCORER_PIN = digest(b"recorded scorer")
REGISTRATIONS = Registrations(
    providers={"recorded@1": RECORDED_REGISTRATION},
    scorers={
        "trace@1": ScorerRegistration(
            SCORER_PIN,
            {"type": "object", "properties": {}, "additionalProperties": False},
            {"trace": frozenset({"application/json"})},
        )
    },
)


def authored(*, order="alternating", max_members=8, required_equal=None):
    resources = {}

    def document(resource, data):
        record = freeze_record(data)
        resources[resource] = record.raw
        return {"resource": resource, "sha256": record.sha256}

    cases, fixtures = [], {}
    for identifier in ("unsafe", "safe"):
        case = {
            "schema_version": "playground.case/v2",
            "id": identifier,
            "task": {"kind": "trace", "objective": "Inspect source", "parameters": {}},
            "inputs": {},
            "requires": ["output.trace@1"],
            "outputs": {"trace": {"media_types": ["application/json"], "required": True}},
            "evaluation": {"ground_truth": {}, "assertions": {}},
            "provenance": {"sources": []},
        }
        cases.append(document(f"cases/{identifier}.json", case))
        for arm in ("a", "b"):
            fixtures[f"{arm}-{identifier}"] = RecordedFixture(
                digest(json_bytes(execution_projection(case))),
                "succeeded",
                STAMP,
                END,
                {"trace": (b'{"evidence":[]}', "application/json")},
                pins={
                    "model": {"value": "recorded-model", "origin": "observed"},
                    "instructions": {"value": arm, "origin": "observed"},
                },
            )
    suite_ref = document(
        "suite.json",
        {
            "schema_version": "playground.suite/v2",
            "id": "trace",
            "cases": cases,
            "scoring": {
                "decision": "all_required_pass",
                "checks": [
                    {
                        "id": "trace",
                        "scorer": "trace@1",
                        "implementation_sha256": SCORER_PIN,
                        "parameters": {},
                        "ground_truth_role": None,
                        "required": True,
                    }
                ],
            },
            "provenance": {"sources": []},
        },
    )
    variants = []
    for arm in ("a", "b"):
        ref = document(
            f"binding-{arm}.json",
            {
                "schema_version": "playground.binding/v1",
                "id": arm,
                "provider": "recorded@1",
                "connection": "recorded",
                "capabilities": ["output.trace@1"],
                "settings": {"fixtures": {name: f"{arm}-{name}" for name in ("unsafe", "safe")}},
                "input_mapping": {},
                "output_mapping": {"trace": "trace"},
                "normalizers": [],
            },
        )
        variants.append({"id": arm, "binding": ref})
    experiment_ref = document(
        "experiment.json",
        {
            "schema_version": "playground.experiment/v1",
            "id": "experiment",
            "suites": [suite_ref],
            "variants": variants,
            "repetitions": 2,
            "order": {"kind": order, "seed": 17 if order == "seeded_shuffle" else None},
            "budgets": {
                "max_members": max_members,
                "max_in_flight": 2,
                "wall_ms": 10000,
                "max_observed_total_tokens": 100,
            },
            "comparison": {
                "baseline": "a",
                "candidate": "b",
                "required_equal": required_equal or ["source", "model"],
                "allowed_differences": ["instructions"],
            },
            "publication": {"provider": "recorded@1", "connection": "recorded", "enabled": False},
        },
    )
    return experiment_ref, resources, RecordedAdapter(fixtures)


def planned(**kwargs):
    experiment_ref, resources, adapter = authored(**kwargs)
    frozen = freeze_plan(
        experiment_ref,
        resources,
        registrations=REGISTRATIONS,
        adapters={("recorded@1", "recorded"): adapter},
        created_at=STAMP,
    )
    return frozen, adapter


def test_freeze_full_matrix_and_seeded_order_is_deterministic():
    frozen, adapter = planned()
    assert len(frozen.plan.data["members"]) == 8
    assert [m["variant_id"] for m in frozen.plan.data["members"]] == ["a", "b"] * 4
    assert [m["sample"] for m in frozen.plan.data["members"]] == [1, 1, 2, 2] * 2
    assert adapter._requests == {}
    shuffled, _ = planned(order="seeded_shuffle")
    repeated, _ = planned(order="seeded_shuffle")
    assert shuffled.plan.raw == repeated.plan.raw
    assert set(shuffled.plan.data["execution_order"]) == set(frozen.plan.data["execution_order"])
    assert shuffled.plan.data["execution_order"] != frozen.plan.data["execution_order"]


def test_invalid_budget_and_missing_required_pin_fail_without_execution():
    for options, code in [
        ({"max_members": 4}, "invalid_document"),
        ({"required_equal": ["tools"]}, "pin_mismatch"),
    ]:
        ref, resources, adapter = authored(**options)
        with pytest.raises(FormatError, match=code):
            freeze_plan(
                ref,
                resources,
                registrations=REGISTRATIONS,
                adapters={("recorded@1", "recorded"): adapter},
                created_at=STAMP,
            )
        assert not adapter._requests


def initialize(path, frozen):
    journal = Journal(path)
    with journal:
        for resource, raw in frozen.resources.items():
            journal.put(resource, raw)
        journal.initialize(frozen.plan_ref)
    return journal


def one_intent(frozen, adapter):
    from playground_evals.formats import load_document

    plan = frozen.plan.data
    member = plan["members"][0]
    case = load_document(frozen.resources["cases/unsafe.json"])
    binding = load_document(frozen.resources["binding-a.json"])
    intent = adapter.prepare(
        execution_projection(case),
        binding,
        member_id=member["member_id"],
        resources=frozen.resources,
        receipts={},
        labels={},
    )
    return member["member_id"], intent


def test_journal_retains_intent_and_receipt_after_reopen_without_overwriting(tmp_path: Path):
    frozen, adapter = planned()
    journal = initialize(tmp_path / "bundle", frozen)
    member, intent = one_intent(frozen, adapter)
    with journal:
        prepared = journal.prepare(member, intent, STAMP)
    # Crash after intent persistence or after the provider mutation: either can
    # replay the identical request; no new statistical member is introduced.
    receipt = adapter.submit(intent, frozen.resources)
    with Journal(journal.root) as reopened:
        assert reopened.receipts(member)[intent.operation].status == "prepared"
        recovered = adapter.reconcile(intent, frozen.resources)
        assert recovered == receipt
        accepted = reopened.accept(member, recovered, END)
        assert prepared.sha256 != accepted.sha256
        assert (
            reopened.path(f"records/submissions/{prepared.sha256[7:]}.json").read_bytes()
            == prepared.raw
        )
        assert reopened.receipts(member)[intent.operation] == receipt
        with pytest.raises(FormatError, match="pin_mismatch"):
            reopened.put(intent.ref["resource"], b"changed")


def test_exclusive_writer_and_receipt_conflicts_cannot_turn_into_success(tmp_path: Path):
    frozen, adapter = planned()
    journal = initialize(tmp_path / "bundle", frozen)
    member, intent = one_intent(frozen, adapter)
    with journal:
        with pytest.raises(FormatError, match="journal_locked"), Journal(journal.root):
            pass
        journal.prepare(member, intent, STAMP)
        receipt = adapter.submit(intent, frozen.resources)
        journal.accept(member, receipt, END)
        different = ({**receipt.execution_refs[0], "id": "another-execution"},)
        with pytest.raises(FormatError, match="member_conflict"):
            journal.accept(member, Receipt(intent, "accepted", different), END)
        with pytest.raises(FormatError, match="member_conflict"):
            journal.receipts(member)


class Clock:
    def __init__(self):
        from datetime import UTC, datetime

        self.value = datetime(2026, 1, 1, 0, 0, 2, tzinfo=UTC)

    def now(self):
        return self.value

    def sleep(self, seconds):
        from datetime import timedelta

        self.value += timedelta(seconds=seconds)


@pytest.mark.parametrize(
    "point", ["intent_persisted", "submission_returned", "receipt_persisted", "result_persisted"]
)
def test_eight_member_runner_resumes_at_crash_boundaries_without_new_samples(tmp_path, point):
    from playground_evals.experiments import ExperimentRunner, write_bundle

    frozen, adapter = planned()
    root = tmp_path / "bundle"
    write_bundle(frozen, root)
    clock = Clock()
    crashed = False

    def progress(event, mid, value):
        nonlocal crashed
        if event == point and not crashed:
            crashed = True
            raise RuntimeError("simulated process interruption")

    options = dict(
        registrations=REGISTRATIONS,
        adapters={("recorded@1", "recorded"): adapter},
        now=clock.now,
        sleep=clock.sleep,
    )
    with pytest.raises(RuntimeError, match="simulated process interruption"):
        ExperimentRunner(root, progress=progress, **options).run()
    with Journal(root) as journal:
        started, deadline = journal.index["started_at"], journal.index["deadline_at"]
    outcome = ExperimentRunner(root, **options).run()
    assert outcome["status"] == "complete" and len(outcome["results"]) == 8
    assert set(outcome["results"]) == {
        member["member_id"] for member in frozen.plan.data["members"]
    }
    assert len(adapter._requests) == 8
    assert outcome["started_at"] == started and outcome["deadline_at"] == deadline
    assert outcome["observed_total_tokens"] is None
    assert outcome["usage_covered_members"] == 0
    # Another resume must not execute statistical repeats implicitly.
    assert ExperimentRunner(root, **options).run()["results"] == outcome["results"]
    assert len(adapter._requests) == 8


def test_expired_deadline_is_not_reset_after_restart(tmp_path):
    from playground_evals.experiments import ExperimentRunner, write_bundle

    frozen, adapter = planned()
    root = tmp_path / "bundle"
    write_bundle(frozen, root)
    clock = Clock()

    def crash(event, *args):
        if event == "intent_persisted":
            raise RuntimeError("crash")

    options = dict(
        registrations=REGISTRATIONS,
        adapters={("recorded@1", "recorded"): adapter},
        now=clock.now,
        sleep=clock.sleep,
    )
    with pytest.raises(RuntimeError, match="crash"):
        ExperimentRunner(root, progress=crash, **options).run()
    clock.sleep(20)
    outcome = ExperimentRunner(root, **options).run()
    assert outcome["status"] == "budget_exhausted"
    assert not adapter._requests
    with Journal(root) as journal:
        states = [
            load_document(journal.read(ref)).data["execution"]["state"]
            for ref in outcome["results"].values()
        ]
    assert states.count("unknown") == 1
    assert states.count("not_submitted") == 7


def rewrite_document(resources, name, edit):
    data = load_document(resources[name]).data
    edit(data)
    record = freeze_record(data)
    resources[name] = record.raw
    return {"resource": name, "sha256": record.sha256}


def target_plan(service):
    ref, resources, adapter = authored()
    target = json_bytes(
        {
            "schema_version": "playground.target/v1",
            "id": "service",
            "driver": "compose",
            "compose": "compose.yaml",
            "public_service": "app",
            "container_port": 8080,
            "readiness": {"path": "/", "accepted_statuses": [200]},
        }
    )
    resources["target.json"] = target
    target_ref = {"resource": "target.json", "sha256": digest(target)}
    case_refs = []
    for identifier in ("safe", "unsafe"):
        case_refs.append(
            rewrite_document(
                resources,
                f"cases/{identifier}.json",
                lambda data: data["provenance"].update(refs={"target": target_ref}),
            )
        )
    suite_ref = rewrite_document(resources, "suite.json", lambda data: data.update(cases=case_refs))
    ref = rewrite_document(
        resources, "experiment.json", lambda data: data.update(suites=[suite_ref])
    )
    frozen = freeze_plan(
        ref,
        resources,
        registrations=REGISTRATIONS,
        adapters={("recorded@1", "recorded"): adapter},
        created_at=STAMP,
        target_service=service,
    )
    return frozen, adapter


def runner_options(adapter, **extra):
    clock = Clock()
    return dict(
        registrations=REGISTRATIONS,
        adapters={("recorded@1", "recorded"): adapter},
        now=clock.now,
        sleep=clock.sleep,
        **extra,
    )


def test_eight_targets_are_isolated_and_cleanup_reconciles_lost_response(tmp_path):
    from playground_evals.experiment_targets import RecordedTargetService
    from playground_evals.experiments import ExperimentRunner, write_bundle

    class LostCleanup(RecordedTargetService):
        lost = False

        def submit(self, intent):
            response = super().submit(intent)
            if intent.operation == "target-cleanup" and not self.lost:
                self.lost = True
                raise RuntimeError("lost cleanup response")
            return response

    service = LostCleanup()
    frozen, adapter = target_plan(service)
    assert not service.requests and not adapter._requests
    write_bundle(frozen, tmp_path)
    options = runner_options(adapter, target_service=service)
    with pytest.raises(RuntimeError, match="lost cleanup"):
        ExperimentRunner(tmp_path, **options).run()
    result = ExperimentRunner(tmp_path, **options).run()
    assert result["status"] == "complete"
    assert len(service.requests) == 16
    handles = [intent.request["target_handle"]["id"] for intent in adapter._requests.values()]
    assert len(set(handles)) == 8
    assert all(
        receipt.state == "stopped"
        for receipt in service.requests.values()
        if receipt.intent.operation == "target-cleanup"
    )


@pytest.mark.parametrize("mutated", [False, True])
def test_target_create_crash_and_expired_resume_never_creates_replacement(tmp_path, mutated):
    from playground_evals.experiment_targets import RecordedTargetService
    from playground_evals.experiments import ExperimentRunner, write_bundle

    class LostCreate(RecordedTargetService):
        lost = False

        def submit(self, intent):
            if intent.operation == "target-create" and not self.lost:
                self.lost = True
                if mutated:
                    super().submit(intent)
                raise RuntimeError("lost target response")
            return super().submit(intent)

    service = LostCreate()
    frozen, adapter = target_plan(service)
    write_bundle(frozen, tmp_path)
    options = runner_options(adapter, target_service=service)
    with pytest.raises(RuntimeError, match="lost target"):
        ExperimentRunner(tmp_path, **options).run()
    options["sleep"](20)
    result = ExperimentRunner(tmp_path, **options).run()
    assert result["status"] == "budget_exhausted"
    assert not adapter._requests
    assert len(service.requests) == (2 if mutated else 0)
    with Journal(tmp_path) as journal:
        assert all(
            load_document(journal.read(ref)).data["execution"]["state"] == "not_submitted"
            for ref in result["results"].values()
        )


def test_cleanup_requested_does_not_mean_stopped(tmp_path):
    from dataclasses import replace

    from playground_evals.experiment_targets import RecordedTargetService
    from playground_evals.experiments import ExperimentRunner, write_bundle

    class SlowCleanup(RecordedTargetService):
        ready = False

        def submit(self, intent):
            receipt = super().submit(intent)
            if intent.operation == "target-cleanup" and not self.ready:
                return replace(receipt, state="cleanup_requested")
            return receipt

    service = SlowCleanup()
    frozen, adapter = target_plan(service)
    write_bundle(frozen, tmp_path)
    options = runner_options(adapter, target_service=service)
    assert ExperimentRunner(tmp_path, **options).run()["status"] == "target_cleanup_pending"
    service.ready = True
    assert ExperimentRunner(tmp_path, **options).run()["status"] == "complete"
    assert len(adapter._requests) == 8


def test_token_budget_cancels_every_active_member_and_does_not_double_count_polls(tmp_path):
    from dataclasses import replace

    from playground_evals.adapters.base import unknown_usage
    from playground_evals.experiments import ExperimentRunner, write_bundle

    ref, resources, adapter = authored()
    usage = unknown_usage("0" * 64, [], "recorded")
    usage["total_tokens"].update(value=60, completeness="partial")
    adapter.fixtures = {
        key: replace(value, state="running", finished_at=None, usage=usage)
        for key, value in adapter.fixtures.items()
    }
    frozen = freeze_plan(
        ref,
        resources,
        registrations=REGISTRATIONS,
        adapters={("recorded@1", "recorded"): adapter},
        created_at=STAMP,
    )
    write_bundle(frozen, tmp_path)
    options = runner_options(adapter)
    result = ExperimentRunner(tmp_path, **options).run()
    assert result["status"] == "budget_exhausted"
    assert result["observed_total_tokens"] == 120  # Honest in-flight overshoot of threshold 100.
    assert result["usage_covered_members"] == 2
    assert len(adapter._requests) == 4  # Two Runs and two independent cancellation intents.
    with Journal(tmp_path) as journal:
        states = [
            load_document(journal.read(ref)).data["execution"]["state"]
            for ref in result["results"].values()
        ]
        assert states.count("running") == 2 and states.count("not_submitted") == 6
    resumed = ExperimentRunner(tmp_path, **options).run()
    assert resumed["observed_total_tokens"] == 120
    assert len(adapter._requests) == 4


def test_unknown_usage_is_never_zero_and_wall_budget_still_stops_dispatch(tmp_path):
    from dataclasses import replace

    from playground_evals.experiments import ExperimentRunner, write_bundle

    ref, resources, adapter = authored()
    adapter.fixtures = {
        key: replace(value, state="running", finished_at=None)
        for key, value in adapter.fixtures.items()
    }
    frozen = freeze_plan(
        ref,
        resources,
        registrations=REGISTRATIONS,
        adapters={("recorded@1", "recorded"): adapter},
        created_at=STAMP,
    )
    write_bundle(frozen, tmp_path)
    options = runner_options(adapter)
    clock_sleep = options["sleep"]
    options["sleep"] = lambda seconds: clock_sleep(20)
    result = ExperimentRunner(tmp_path, **options).run()
    assert result["status"] == "budget_exhausted" and result["observed_total_tokens"] is None
    assert len(adapter._requests) == 4


def test_labels_only_discoveries_are_quarantined_and_uncertainty_cannot_erase_receipt(tmp_path):
    from playground_evals.experiments import quarantine_unassociated

    frozen, adapter = planned()
    mid, intent = one_intent(frozen, adapter)
    journal = initialize(tmp_path, frozen)
    receipt = adapter.submit(intent, frozen.resources)
    foreign = {**receipt.execution_refs[0], "id": "same-labels-foreign-run"}
    assert quarantine_unassociated([receipt], [*receipt.execution_refs, foreign]) == [foreign]
    with journal:
        journal.accept(mid, receipt, STAMP)
        journal.accept(mid, Receipt(intent, "uncertain"), END)
        assert journal.receipts(mid)[intent.operation].execution_refs == receipt.execution_refs
        with pytest.raises(FormatError, match="member_conflict"):
            journal.accept(mid, Receipt(intent, "accepted", (foreign,)), END)


def test_private_expected_resources_do_not_reach_execution_adapter(tmp_path):
    from playground_evals.adapters.base import retain
    from playground_evals.experiments import ExperimentRunner, write_bundle

    ref, resources, original = authored()
    secret = b"private expected sentinel"
    resources["private/expected.txt"] = secret
    expected = retain("private/expected.txt", secret, "text/plain")
    case_ref = rewrite_document(
        resources,
        "cases/safe.json",
        lambda data: data["evaluation"]["ground_truth"].update(secret=expected),
    )
    suite_ref = rewrite_document(
        resources, "suite.json", lambda data: data.update(cases=[data["cases"][0], case_ref])
    )
    ref = rewrite_document(
        resources, "experiment.json", lambda data: data.update(suites=[suite_ref])
    )

    class Guard(RecordedAdapter):
        def prepare(self, case, binding, **kwargs):
            assert "evaluation" not in case
            assert "private/expected.txt" not in kwargs["resources"]
            assert secret not in kwargs["resources"].values()
            assert kwargs["labels"]["eval.sample"] in {"1", "2"}
            return super().prepare(case, binding, **kwargs)

        def submit(self, intent, resources):
            assert "private/expected.txt" not in resources
            return super().submit(intent, resources)

    adapter = Guard(original.fixtures)
    frozen = freeze_plan(
        ref,
        resources,
        registrations=REGISTRATIONS,
        adapters={("recorded@1", "recorded"): adapter},
        created_at=STAMP,
    )
    write_bundle(frozen, tmp_path)
    assert ExperimentRunner(tmp_path, **runner_options(adapter)).run()["status"] == "complete"


def cli_environment(root, adapter):
    from playground_evals.adapters.base import retain

    def resource(name, raw):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
        return {"resource": name, "sha256": digest(raw)}

    fixtures = {}
    for name, fixture in adapter.fixtures.items():
        outputs = {}
        for role, (raw, media) in fixture.outputs.items():
            ref = resource(f"recordings/{name}-{role}.json", raw)
            outputs[role] = retain(ref["resource"], raw, media)
        fixtures[name] = resource(
            f"recordings/{name}.json",
            json_bytes(
                {
                    "case_projection_sha256": fixture.case_projection_sha256,
                    "state": fixture.state,
                    "started_at": fixture.started_at,
                    "finished_at": fixture.finished_at,
                    "outputs": outputs,
                    "pins": fixture.pins,
                    "usage": fixture.usage,
                }
            ),
        )
    implementation = resource("scorer.py", b"recorded scorer")
    config = {
        "schema_version": "playground.execution-environment/v1",
        "connections": {"recorded": {"provider": "recorded@1", "fixtures": fixtures}},
        "scorers": {
            "trace@1": {
                "implementation": implementation,
                "parameters_schema": {
                    "type": "object",
                    "properties": {},
                    "additionalProperties": False,
                },
                "output_media_types": {"trace": ["application/json"]},
            }
        },
    }
    resource("environment.json", json_bytes(config))
    return root / "environment.json"


def test_cli_plan_run_resume_standalone_and_no_execution_during_plan(tmp_path, monkeypatch, capsys):
    import json

    from playground_evals.cli import main

    ref, resources, adapter = authored()
    source = tmp_path / "authoring"
    source.mkdir()
    for name, raw in resources.items():
        (source / name).parent.mkdir(parents=True, exist_ok=True)
        (source / name).write_bytes(raw)
    # A stray file is never copied into the private evaluation bundle.
    (source / "credentials.txt").write_text("PRIVATE-TOKEN")
    env = cli_environment(tmp_path / "local", adapter)
    output = tmp_path / "frozen"
    real_submit = RecordedAdapter.submit
    monkeypatch.setattr(RecordedAdapter, "submit", lambda *args: pytest.fail("plan submitted"))
    assert (
        main(
            [
                "experiment",
                "plan",
                "--spec",
                str(source / ref["resource"]),
                "--out",
                str(output),
                "--environment",
                str(env),
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["members"] == 8
    assert not (output / "credentials.txt").exists()
    assert not (output / "environment.json").exists()
    with Journal(output) as journal:
        assert journal.index["started_at"] is None and journal.index["submissions"] == {}
    monkeypatch.setattr(RecordedAdapter, "submit", real_submit)
    arguments = ["--plan", str(output / "plan.json"), "--environment", str(env)]
    assert main(["experiment", "run", *arguments]) == 0
    result = json.loads(capsys.readouterr().out)
    assert len(result["results"]) == 8
    monkeypatch.setattr(
        RecordedAdapter, "submit", lambda *args: pytest.fail("resubmit on complete")
    )
    assert main(["experiment", "resume", *arguments]) == 0
    assert json.loads(capsys.readouterr().out)["results"] == result["results"]
    wrong = output / "other-plan.json"
    wrong.write_bytes((output / "plan.json").read_bytes())
    assert main(["experiment", "resume", "--plan", str(wrong), "--environment", str(env)]) == 2
    assert "pin_mismatch" in capsys.readouterr().err


def test_cli_missing_settings_and_changed_request_fail_explicitly(tmp_path, capsys):
    from playground_evals.cli import main

    assert (
        main(
            [
                "experiment",
                "run",
                "--plan",
                str(tmp_path / "plan.json"),
                "--environment",
                str(tmp_path / "missing.json"),
            ]
        )
        == 2
    )
    assert "output_missing" in capsys.readouterr().err
    frozen, adapter = planned()
    journal = initialize(tmp_path / "bundle", frozen)
    mid, intent = one_intent(frozen, adapter)
    from dataclasses import replace

    with journal:
        journal.prepare(mid, intent, STAMP)
        with pytest.raises(FormatError, match="submission_conflict"):
            journal.prepare(mid, replace(intent, raw=b'{"changed":true}'), STAMP)
        index = journal.index
        foreign = next(m["member_id"] for m in frozen.plan.data["members"] if m["member_id"] != mid)
        index["submissions"][foreign] = index["submissions"].pop(mid)
        index["submission_order"][foreign] = index["submission_order"].pop(mid)
        journal.save_index(index)
        with pytest.raises(FormatError, match="member_conflict"):
            journal.receipts(foreign)


def test_exclusive_lock_is_enforced_across_processes(tmp_path):
    import subprocess
    import sys

    with Journal(tmp_path):
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                """
from pathlib import Path
import sys
from playground_evals.journal import Journal
from playground_evals.formats import FormatError
try:
    with Journal(Path(sys.argv[1])):
        sys.exit(9)
except FormatError as error:
    sys.exit(0 if error.code == 'journal_locked' else 8)
""",
                str(tmp_path),
            ],
            capture_output=True,
            timeout=10,
        )
        assert result.returncode == 0, result.stderr.decode()


def test_time_spent_persisting_intent_does_not_allow_dispatch_past_deadline(tmp_path):
    from playground_evals.experiments import ExperimentRunner, write_bundle

    frozen, adapter = planned()
    write_bundle(frozen, tmp_path)
    options = runner_options(adapter)

    def delay(event, *args):
        if event == "intent_persisted":
            options["sleep"](20)

    result = ExperimentRunner(tmp_path, progress=delay, **options).run()
    assert result["status"] == "budget_exhausted" and len(result["results"]) == 8
    assert not adapter._requests


def test_target_service_cannot_share_one_instance_between_members(tmp_path):
    from dataclasses import replace

    from playground_evals.experiment_targets import RecordedTargetService
    from playground_evals.experiments import ExperimentRunner, write_bundle

    class SharedTarget(RecordedTargetService):
        def submit(self, intent):
            return replace(
                super().submit(intent), handle={"id": "shared", "url": "http://shared.invalid"}
            )

    service = SharedTarget()
    frozen, adapter = target_plan(service)
    write_bundle(frozen, tmp_path)
    with pytest.raises(FormatError, match="member_conflict"):
        ExperimentRunner(tmp_path, **runner_options(adapter, target_service=service)).run()
    assert len(adapter._requests) == 1
    with pytest.raises(FormatError, match="member_conflict"):
        ExperimentRunner(tmp_path, **runner_options(adapter, target_service=service)).run()
    assert len(adapter._requests) == 1


def test_unsupported_members_remain_in_the_frozen_matrix_and_results(tmp_path):
    from dataclasses import replace

    from playground_evals.experiments import ExperimentRunner, write_bundle

    ref, resources, original = authored(required_equal=["source"])

    class Selective(RecordedAdapter):
        def preflight(self, case, binding):
            preflight = super().preflight(case, binding)
            return (
                replace(preflight, status="unsupported", reason="capability_unsupported")
                if case["id"] == "safe"
                else preflight
            )

    adapter = Selective(original.fixtures)
    frozen = freeze_plan(
        ref,
        resources,
        registrations=REGISTRATIONS,
        adapters={("recorded@1", "recorded"): adapter},
        created_at=STAMP,
    )
    assert sum(m["eligibility"] == "unsupported" for m in frozen.plan.data["members"]) == 4
    write_bundle(frozen, tmp_path)
    result = ExperimentRunner(tmp_path, **runner_options(adapter)).run()
    assert result["status"] == "complete" and len(result["results"]) == 8
    assert len(adapter._requests) == 4
