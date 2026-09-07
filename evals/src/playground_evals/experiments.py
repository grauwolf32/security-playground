"""Frozen experiment matrices and bounded orchestration over execution adapters."""

from __future__ import annotations

import random
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .adapters.base import ExecutionAdapter, Preflight, require
from .formats import (
    DocumentRef,
    FrozenRecord,
    Registrations,
    digest,
    execution_projection,
    freeze_record,
    json_bytes,
    load_document,
    member_id,
    resolve_bytes,
    validate_binding,
    validate_bundle,
)


@dataclass(frozen=True)
class FrozenExperiment:
    plan: FrozenRecord
    resources: dict[str, bytes]

    @property
    def plan_ref(self) -> DocumentRef:
        return {"resource": "plan.json", "sha256": self.plan.sha256}


def resolve_document(ref, resources, kind):
    record = load_document(resolve_bytes(ref, resources))
    require(record.data["schema_version"] == kind, "wrong referenced document kind")
    return record


def freeze_plan(
    experiment_ref: DocumentRef,
    resources: Mapping[str, bytes],
    *,
    registrations: Registrations,
    adapters: Mapping[tuple[str, str], ExecutionAdapter],
    created_at: str,
    target_service=None,
) -> FrozenExperiment:
    """Validate and preflight a complete matrix before any execution/target mutation.

    Inputs are already materialized exact resources. Existing project/corpus
    loaders and packagers own source preparation; no mutable path is resolved here.
    Caller-supplied registrations are an explicit local allowlist, never imports
    from authoring documents.
    """
    retained = dict(resources)
    experiment = resolve_document(experiment_ref, retained, "playground.experiment/v1").data
    from .comparison import GATES_KEY, GATES_SCHEMA
    from .formats import _owned_schema

    gates = experiment.get("extensions", {}).get(GATES_KEY)
    if gates is not None:
        _owned_schema(gates, GATES_SCHEMA)
    suites = []
    cases = []
    for ref in experiment["suites"]:
        suite = resolve_document(ref, retained, "playground.suite/v2").data
        suites.append({"id": suite["id"], "ref": ref})
        for case_ref in suite["cases"]:
            case = resolve_document(case_ref, retained, "playground.case/v2")
            cases.append((suite["id"], case_ref, case))
    total = len(cases) * len(experiment["variants"]) * experiment["repetitions"]
    require(
        0 < total <= min(10_000, experiment["budgets"]["max_members"]),
        "expanded matrix exceeds declared budget",
    )
    target_refs = {}
    for suite_id, _, case in cases:
        target = case.data["provenance"].get("refs", {}).get("target")
        if target is not None:
            require(
                target_service is not None, "target service unavailable", "capability_unsupported"
            )
            target_service.preflight(resolve_bytes(target, retained))
            target_refs[f"{suite_id}/{case.data['id']}"] = target
    preflights: dict[tuple[str, str, str], Preflight] = {}
    pins = {}
    common_pins = {
        "source": digest(
            json_bytes(
                [[suite_id, case.data["id"], case.data["inputs"]] for suite_id, _, case in cases]
            )
        ),
        "tasks": digest(
            json_bytes(
                [[suite_id, case.data["id"], case.data["task"]] for suite_id, _, case in cases]
            )
        ),
        "expected": digest(
            json_bytes(
                [
                    [suite_id, case.data["id"], case.data["evaluation"]]
                    for suite_id, _, case in cases
                ]
            )
        ),
        "scorers": digest(
            json_bytes(
                [
                    resolve_document(s["ref"], retained, "playground.suite/v2").data["scoring"]
                    for s in suites
                ]
            )
        ),
    }
    if target_refs:
        common_pins["target_reset"] = digest(json_bytes(target_refs))
    for variant in experiment["variants"]:
        binding = resolve_document(variant["binding"], retained, "playground.binding/v1")
        data = binding.data
        validate_binding(data, registrations)
        adapter = adapters.get((data["provider"], data["connection"]))
        require(
            adapter is not None,
            "registered execution adapter unavailable",
            "capability_unsupported",
        )
        variant_pins: dict[str, dict[str, Any]] = {}
        case_pins = {}
        for suite_id, _, case in cases:
            key = (variant["id"], suite_id, case.data["id"])
            preflight = adapter.preflight(execution_projection(case), binding)
            require(
                preflight.status in {"supported", "unsupported", "blocked"},
                "invalid preflight status",
            )
            require(
                preflight.reason != "provider_preflight_unavailable",
                "transient preflight failure; no executable plan",
                "provider_preflight_unavailable",
            )
            if not set(case.data["requires"]) <= set(data["capabilities"]):
                preflight = Preflight(
                    "unsupported", "binding_capability_missing", preflight.pins, preflight.resources
                )
            preflights[key] = preflight
            case_pins[f"{suite_id}/{case.data['id']}"] = preflight.pins
            for resource, raw in preflight.resources.items():
                require(
                    resource not in retained or retained[resource] == raw,
                    "preflight resource changed",
                    "pin_mismatch",
                )
                retained[resource] = raw
        dimensions = set().union(*(value.keys() for value in case_pins.values()))
        for dimension in dimensions:
            values = [
                value.get(dimension, {"value": None, "origin": "unavailable"})
                for value in case_pins.values()
            ]
            if all(value == values[0] for value in values):
                variant_pins[dimension] = values[0]
            elif all(value["origin"] == "observed" for value in values):
                variant_pins[dimension] = {
                    "value": digest(
                        json_bytes({key: value[dimension] for key, value in case_pins.items()})
                    ),
                    "origin": "observed",
                }
            else:
                variant_pins[dimension] = {"value": None, "origin": "unavailable"}
        for dimension, value in common_pins.items():
            variant_pins[dimension] = {"value": value, "origin": "observed"}
        pins[variant["id"]] = variant_pins
    members = []
    for suite_id, case_ref, case in cases:
        for sample in range(1, experiment["repetitions"] + 1):
            for variant in experiment["variants"]:
                preflight = preflights[variant["id"], suite_id, case.data["id"]]
                members.append(
                    {
                        "member_id": member_id(
                            experiment["id"], suite_id, case.data["id"], sample, variant["id"]
                        ),
                        "suite_id": suite_id,
                        "case_id": case.data["id"],
                        "case_sha256": case_ref["sha256"],
                        "variant_id": variant["id"],
                        "sample": sample,
                        "binding_sha256": variant["binding"]["sha256"],
                        "eligibility": "eligible"
                        if preflight.status == "supported"
                        else preflight.status,
                        "reason": preflight.reason,
                    }
                )
    order = [member["member_id"] for member in members]
    if experiment["order"]["kind"] == "seeded_shuffle":
        random.Random(experiment["order"]["seed"]).shuffle(order)
    plan = freeze_record(
        {
            "schema_version": "playground.plan/v1",
            "experiment_id": experiment["id"],
            "created_at": created_at,
            "experiment_ref": experiment_ref,
            "suites": suites,
            "variants": experiment["variants"],
            "pins": pins,
            "members": members,
            "execution_order": order,
            "budgets": experiment["budgets"],
            "comparison": experiment["comparison"],
            "publication": experiment["publication"],
        }
    )
    require(
        "plan.json" not in retained or retained["plan.json"] == plan.raw,
        "plan already frozen differently",
        "pin_mismatch",
    )
    retained["plan.json"] = plan.raw
    ref = {"resource": "plan.json", "sha256": plan.sha256}
    validate_bundle(ref, retained, registrations)
    return FrozenExperiment(plan, retained)


def write_bundle(frozen: FrozenExperiment, root) -> None:
    from .journal import Journal

    with Journal(root) as journal:
        for resource, raw in frozen.resources.items():
            journal.put(resource, raw)
        journal.initialize(frozen.plan_ref)


class ExperimentRunner:
    """Bound client submissions; remote providers retain scheduling/retry authority."""

    def __init__(
        self,
        root,
        *,
        registrations: Registrations,
        adapters,
        now=None,
        sleep=None,
        progress=None,
        target_service=None,
        expected_plan_ref=None,
    ):
        import time
        from datetime import UTC, datetime

        self.root = root
        self.expected_plan_ref = expected_plan_ref
        self.target_service = target_service
        self.registrations = registrations
        self.adapters = adapters
        self.now = now or (lambda: datetime.now(UTC))
        self.sleep = sleep or time.sleep
        self.progress = progress or (lambda *args: None)

    def _stamp(self):
        return self.now().isoformat().replace("+00:00", "Z")

    def run(self) -> dict[str, Any]:
        from datetime import datetime, timedelta

        from .journal import Journal

        with Journal(self.root) as journal:
            index = journal.index
            require(
                self.expected_plan_ref is None or index["plan_ref"] == self.expected_plan_ref,
                "selected plan differs from journal authority",
                "pin_mismatch",
            )
            resources = load_bundle_resources(journal)
            validated = validate_bundle(
                index["plan_ref"],
                resources,
                self.registrations,
                result_refs=tuple(index["results"].values()),
                submission_refs=tuple(
                    ref
                    for operations in index["submissions"].values()
                    for ref in operations.values()
                ),
            )
            plan = validated.plan.data
            if index["started_at"] is None:
                started = self.now()
                index["started_at"] = started.isoformat().replace("+00:00", "Z")
                index["deadline_at"] = (
                    (started + timedelta(milliseconds=plan["budgets"]["wall_ms"]))
                    .isoformat()
                    .replace("+00:00", "Z")
                )
                journal.save_index(index)
            members = {member["member_id"]: member for member in plan["members"]}
            require(
                all(set(index[table]) <= set(members) for table in Journal.MEMBER_TABLES),
                "journal index contains foreign members",
                "member_conflict",
            )
            for mid, ref in index["results"].items():
                require(
                    load_document(journal.read(ref)).data["member_id"] == mid,
                    "journal index changed result membership",
                    "member_conflict",
                )
            execution_owners = {}
            for mid in index["submissions"]:
                for receipt in journal.receipts(mid).values():
                    for ref in receipt.execution_refs:
                        identity = json_bytes(ref)
                        require(
                            identity not in execution_owners or execution_owners[identity] == mid,
                            "one execution claims multiple members",
                            "member_conflict",
                        )
                        execution_owners[identity] = mid
            cases = {}
            for resolved in plan["suites"]:
                suite = resolve_document(resolved["ref"], resources, "playground.suite/v2").data
                for case_ref in suite["cases"]:
                    case = resolve_document(case_ref, resources, "playground.case/v2")
                    cases[resolved["id"], case.data["id"]] = case
            bindings = {
                variant["id"]: resolve_document(
                    variant["binding"], resources, "playground.binding/v1"
                )
                for variant in plan["variants"]
            }
            # Read-only pre-submit verification never changes a frozen pin.
            verified = freeze_plan(
                plan["experiment_ref"],
                resources,
                registrations=self.registrations,
                adapters=self.adapters,
                created_at=plan["created_at"],
                target_service=self.target_service,
            )
            require(
                verified.plan.sha256 == index["plan_ref"]["sha256"],
                "pre-submit pins changed",
                "pin_mismatch",
            )
            while True:
                index = journal.index
                done = {
                    mid
                    for mid, ref in index["results"].items()
                    if load_document(journal.read(ref)).data["execution"]["state"]
                    in {"succeeded", "failed", "cancelled", "not_submitted"}
                }
                if done == set(members):
                    cleaned = self._cleanup_targets(journal)
                    return self._summary(
                        journal, "complete" if cleaned else "target_cleanup_pending"
                    )
                budget_exhausted = self.now() >= datetime.fromisoformat(index["deadline_at"])
                threshold = plan["budgets"]["max_observed_total_tokens"]
                if threshold is not None and sum(index["observed_tokens"].values()) >= threshold:
                    budget_exhausted = True
                active = (set(index["submissions"]) | set(index["targets"])) - done
                changed = False
                for mid in plan["execution_order"]:
                    if mid in done:
                        continue
                    budget_exhausted = self._budget_exhausted(journal, plan)
                    member = members[mid]
                    case = cases[member["suite_id"], member["case_id"]]
                    binding = bindings[member["variant_id"]]
                    key = (binding.data["provider"], binding.data["connection"])
                    require(
                        key in self.adapters,
                        "execution adapter unavailable",
                        "capability_unsupported",
                    )
                    adapter = self.adapters[key]
                    receipts = journal.receipts(mid)
                    if member["eligibility"] != "eligible":
                        self._unsubmitted(journal, plan, mid, case, member["reason"])
                        changed = True
                        continue
                    if budget_exhausted and not any(r.execution_refs for r in receipts.values()):
                        if any(receipt.status != "accepted" for receipt in receipts.values()):
                            self._unknown(journal, plan, mid, case, "submission_unknown")
                        else:
                            self._unsubmitted(
                                journal, plan, mid, case, "execution_budget_exhausted"
                            )
                        changed = True
                        continue
                    if mid not in active and len(active) >= plan["budgets"]["max_in_flight"]:
                        continue
                    visible = execution_projection(case)
                    adapter_resources = {
                        ref["resource"]: resolve_bytes(ref, resources)
                        for ref in visible["inputs"].values()
                    }
                    target_handle = None
                    if not budget_exhausted:
                        active.add(mid)
                        target_ref = case.data["provenance"].get("refs", {}).get("target")
                        if target_ref is not None:
                            from .experiment_targets import TargetJournal

                            target_handle = TargetJournal(journal, self.target_service).prepare(
                                mid, target_ref, resources
                            )
                        error = self._submit_member(
                            journal,
                            adapter,
                            member,
                            plan,
                            visible,
                            binding,
                            adapter_resources,
                            target_handle,
                        )
                        if error == "budget_exhausted":
                            budget_exhausted = True
                        elif error:
                            return self._summary(journal, error)
                    receipts = journal.receipts(mid)
                    executions = [
                        receipt
                        for operation, receipt in receipts.items()
                        if receipt.execution_refs
                        and operation != journal.index["cancellations"].get(mid)
                    ]
                    if not executions:
                        if budget_exhausted:
                            if any(r.status != "accepted" for r in receipts.values()):
                                self._unknown(journal, plan, mid, case, "submission_unknown")
                            else:
                                self._unsubmitted(
                                    journal, plan, mid, case, "execution_budget_exhausted"
                                )
                        continue
                    receipt = executions[-1]
                    if budget_exhausted:
                        self._cancel(journal, mid, adapter, receipt, adapter_resources)
                    observation = adapter.observe(receipt, member_id=mid)
                    collection = adapter.collect(visible, binding, observation)
                    self._result(journal, plan, mid, observation, collection)
                    resources.update(observation.resources)
                    resources.update(collection.resources)
                    changed = True
                    if budget_exhausted:
                        # A cancellation request cannot manufacture remote terminal
                        # state. Resume observes owned executions under the same deadline.
                        continue
                if budget_exhausted:
                    # A later member may cross the observed budget after an
                    # earlier active member was polled. Cancel every owned active
                    # execution before returning, using durable cancellation intents.
                    for mid in journal.index["submissions"]:
                        latest = journal.index["results"].get(mid)
                        if latest and load_document(journal.read(latest)).data["execution"][
                            "state"
                        ] in {"succeeded", "failed", "cancelled", "not_submitted"}:
                            continue
                        member = members[mid]
                        binding = bindings[member["variant_id"]]
                        adapter = self.adapters[
                            binding.data["provider"], binding.data["connection"]
                        ]
                        receipts = journal.receipts(mid)
                        cancellation = journal.index["cancellations"].get(mid)
                        executions = [
                            receipt
                            for operation, receipt in receipts.items()
                            if receipt.execution_refs and operation != cancellation
                        ]
                        if executions:
                            case = execution_projection(
                                cases[member["suite_id"], member["case_id"]]
                            )
                            visible_resources = {
                                ref["resource"]: resolve_bytes(ref, resources)
                                for ref in case["inputs"].values()
                            }
                            self._cancel(journal, mid, adapter, executions[-1], visible_resources)
                    self._cleanup_targets(journal)
                    return self._summary(journal, "budget_exhausted")
                if not changed:
                    require(False, "no member can make progress", "submission_unknown")
                self.sleep(0.1)

    def _submit_member(
        self, journal, adapter, member, plan, case, binding, resources, target_handle=None
    ):
        mid = member["member_id"]
        labels = {
            "purpose": "eval",
            "eval.name": member["suite_id"],
            "eval.id": plan["experiment_id"],
            "eval.leg": member["variant_id"],
            "eval.fixture": member["case_id"],
            "eval.case": member["case_id"],
            "eval.sample": str(member["sample"]),
        }
        receipts = journal.receipts(mid)
        for receipt in receipts.values():
            if self._budget_exhausted(journal, plan):
                return "budget_exhausted"
            if receipt.status in {"prepared", "uncertain", "unknown"}:
                self.progress("intent_persisted", mid, receipt.intent)
                recovered = adapter.reconcile(receipt.intent, resources)
                self.progress("submission_returned", mid, recovered)
                journal.accept(mid, recovered, self._stamp())
                if recovered.status != "accepted":
                    return (
                        "submission_unknown"
                        if recovered.status != "rejected"
                        else "submission_rejected"
                    )
            elif receipt.status == "rejected":
                return "submission_rejected"
        while True:
            if self._budget_exhausted(journal, plan):
                return "budget_exhausted"
            receipts = journal.receipts(mid)
            intent = adapter.prepare(
                case,
                binding,
                member_id=mid,
                resources=resources,
                receipts=receipts,
                labels=labels,
                **({"target_handle": target_handle} if target_handle is not None else {}),
            )
            if intent is None:
                return None
            journal.prepare(mid, intent, self._stamp())
            self.progress("intent_persisted", mid, intent)
            if self._budget_exhausted(journal, plan):
                return "budget_exhausted"
            receipt = adapter.submit(intent, resources)
            self.progress("submission_returned", mid, receipt)
            journal.accept(mid, receipt, self._stamp())
            self.progress("receipt_persisted", mid, receipt)
            if receipt.status != "accepted":
                return (
                    "submission_unknown" if receipt.status != "rejected" else "submission_rejected"
                )

    def _cleanup_targets(self, journal):
        if not journal.index["targets"]:
            return True
        from .experiment_targets import TargetJournal

        require(self.target_service is not None, "target service unavailable", "target_unknown")
        target_journal = TargetJournal(journal, self.target_service)
        completed = True
        for mid in journal.index["targets"]:
            latest = journal.index["results"].get(mid)
            if latest is None or load_document(journal.read(latest)).data["execution"][
                "state"
            ] not in {"succeeded", "failed", "cancelled", "not_submitted"}:
                completed = False
                continue
            completed = target_journal.cleanup(mid) and completed
        return completed

    def _budget_exhausted(self, journal, plan):
        from datetime import datetime

        index = journal.index
        threshold = plan["budgets"]["max_observed_total_tokens"]
        return self.now() >= datetime.fromisoformat(index["deadline_at"]) or (
            threshold is not None and sum(index["observed_tokens"].values()) >= threshold
        )

    def _cancel(self, journal, mid, adapter, receipt, resources):
        index = journal.index
        operation = index["cancellations"].get(mid)
        previous = journal.receipts(mid).get(operation)
        if previous is not None:
            if previous.status == "accepted":
                return
            intent = previous.intent
        else:
            intent = adapter.cancel(receipt)
            journal.prepare(mid, intent, self._stamp(), cancellation=True)
        outcome = (
            adapter.reconcile(intent, resources) if previous else adapter.submit(intent, resources)
        )
        journal.accept(mid, outcome, self._stamp())

    def _unknown(self, journal, plan, mid, case, reason):
        from .adapters.base import Collection, Observation, unknown_usage

        observation = Observation(
            {
                "refs": [],
                "state": "unknown",
                "started_at": None,
                "finished_at": None,
                "reason": reason,
            },
            unknown_usage(mid, [], reason),
            {},
            (),
            (reason,),
        )
        collection = Collection(
            gaps=tuple(role for role, output in case.data["outputs"].items() if output["required"])
        )
        self._result(journal, plan, mid, observation, collection)

    def _result(self, journal, plan, mid, observation, collection):
        from .adapters.base import result_record

        previous = journal.index["results"].get(mid)
        record = result_record(
            experiment_id=plan["experiment_id"],
            member_id=mid,
            plan_sha256=journal.index["plan_ref"]["sha256"],
            observed_at=self._stamp(),
            observation=observation,
            collection=collection,
            previous_result=previous,
        )
        for resource, raw in {**observation.resources, **collection.resources}.items():
            journal.put(resource, raw)
        ref = journal.record(record, "results")
        index = journal.index
        index["results"][mid] = ref
        value = observation.usage["total_tokens"]["value"]
        if value is not None:
            index["observed_tokens"][mid] = max(index["observed_tokens"].get(mid, 0), value)
        journal.save_index(index)
        self.progress("result_persisted", mid, record)

    def _unsubmitted(self, journal, plan, mid, case, reason):
        from .adapters.base import Collection, Observation, unknown_usage

        observation = Observation(
            {
                "refs": [],
                "state": "not_submitted",
                "started_at": None,
                "finished_at": None,
                "reason": reason,
            },
            unknown_usage(mid, [], "not submitted"),
            {},
            (),
        )
        collection = Collection(
            gaps=tuple(role for role, output in case.data["outputs"].items() if output["required"])
        )
        self._result(journal, plan, mid, observation, collection)

    def _summary(self, journal, status):
        index = journal.index
        plan = load_document(journal.read(index["plan_ref"])).data
        return {
            "status": status,
            "expected": len(plan["members"]),
            "results": dict(index["results"]),
            "observed_total_tokens": sum(index["observed_tokens"].values())
            if index["observed_tokens"]
            else None,
            "usage_covered_members": len(index["observed_tokens"]),
            "started_at": index["started_at"],
            "deadline_at": index["deadline_at"],
        }


def load_bundle_resources(journal) -> dict[str, bytes]:
    """Read a local bundle only; exact reference validation remains mandatory."""
    resources = {}
    for path in journal.root.rglob("*"):
        require(not path.is_symlink(), "bundle resources cannot be symlinks")
        relative = path.relative_to(journal.root).as_posix()
        if not path.is_file() or path.name.startswith(".") or relative == "index.json":
            continue
        resources[relative] = path.read_bytes()
    return resources


def quarantine_unassociated(receipts, discovered_refs):
    """Labels never establish membership; retain foreign discoveries separately."""
    trusted = {
        json_bytes(ref)
        for receipt in receipts
        if receipt.status == "accepted"
        for ref in receipt.execution_refs
    }
    return [ref for ref in discovered_refs if json_bytes(ref) not in trusted]
