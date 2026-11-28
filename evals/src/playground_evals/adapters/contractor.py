"""Contractor public API adapter; owns all provider names, refs and normalization."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any
from urllib.parse import quote

from ..audit_profile import selected_program
from ..contractor_v2 import ContractorRequestError, ContractorV2Client
from ..errors import ContractorError, ValidationError
from ..formats import (
    ExecutionCase,
    FrozenRecord,
    digest,
    json_bytes,
    resolve_bytes,
    validate_binding,
)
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
    visible_case,
)
from .bindings import CAPABILITIES, CONTRACTOR_REGISTRATIONS
from .contractor_usage import execution_time, normalize_usage

TERMINAL = {"succeeded", "failed", "cancelled"}


def segment(value: str) -> str:
    return quote(value, safe="")


def field(value: dict, name: str) -> str:
    item = value.get(name)
    require(
        isinstance(item, str) and bool(item),
        "provider response misses an identity",
        "output_invalid",
    )
    return item


def exact_artifact(value: Any) -> dict[str, str]:
    require(isinstance(value, dict), "artifact ref missing", "output_missing")
    return {name: field(value, name) for name in ("namespace", "name", "revision")}


class ContractorAdapter:
    def __init__(self, client: ContractorV2Client, connection_id: str):
        self.client = client
        self.connection_id = connection_id

    def _binding(self, binding: FrozenRecord) -> dict[str, Any]:
        data = binding.data
        validate_binding(data, CONTRACTOR_REGISTRATIONS)
        require(data["connection"] == self.connection_id, "binding uses another connection")
        require(not data["normalizers"], "normalizer not registered", "capability_unsupported")
        slots = [mapping["slot"] for mapping in data["input_mapping"].values()]
        require(len(slots) == len(set(slots)), "several input roles overwrite one provider slot")
        return data

    def preflight(self, case: ExecutionCase, binding: FrozenRecord) -> Preflight:
        visible_case(case)
        data = self._binding(binding)
        missing = set(case["requires"]) - CAPABILITIES
        if missing:
            return Preflight("unsupported", "capability_unsupported")
        if set(case["inputs"]) - set(data["input_mapping"]):
            return Preflight("unsupported", "input_mapping_missing")
        if any(
            role not in data["output_mapping"]
            for role, output in case["outputs"].items()
            if output["required"]
        ):
            return Preflight("unsupported", "output_mapping_missing")
        settings = data["settings"]
        if "audit.coverage@1" in case["requires"] and settings["mode"] != "audit":
            return Preflight("unsupported", "capability_unsupported")
        if "source.archive@1" in case["requires"] and not any(
            ref["media_type"] == "application/zip" for ref in case["inputs"].values()
        ):
            return Preflight("unsupported", "capability_unsupported")
        try:
            if settings["mode"] == "workflow":
                name, version = settings["workflow"].split("@")
                config = self.client.get_workflow(name, version)
                ref = config.get("ref", {})
                require(
                    ref.get("name") == name and ref.get("version") == version,
                    "workflow identity changed",
                    "pin_mismatch",
                )
                available_inputs = config.get("inputs", {})
                available_outputs = config.get("outputs", {})
                if any(
                    mapping["slot"] not in available_inputs
                    for role, mapping in data["input_mapping"].items()
                    if role in case["inputs"]
                ):
                    return Preflight("unsupported", "provider_input_missing")
                if any(
                    mapping.get("kind") == "run_output" and mapping["name"] not in available_outputs
                    for mapping in data["output_mapping"].values()
                ):
                    return Preflight("unsupported", "provider_output_missing")
                slots = {
                    mapping["slot"]
                    for role, mapping in data["input_mapping"].items()
                    if role in case["inputs"]
                }
                if any(
                    slot.get("required") and name not in slots
                    for name, slot in available_inputs.items()
                ):
                    return Preflight("unsupported", "required_provider_input_missing")
                for role, ref in case["inputs"].items():
                    mapping = data["input_mapping"][role]
                    media = available_inputs[mapping["slot"]].get("mediaTypes", [])
                    if ref["media_type"] != mapping["media_type"] or (
                        ref["media_type"] not in media and "*/*" not in media
                    ):
                        return Preflight("unsupported", "provider_input_media_unsupported")
                for role, output in case["outputs"].items():
                    mapping = data["output_mapping"].get(role, {})
                    if mapping.get("kind") == "run_output":
                        media = available_outputs[mapping["name"]].get("mediaTypes", [])
                        if not set(media) & set(output["media_types"]) and "*/*" not in media:
                            return Preflight("unsupported", "provider_output_media_unsupported")
                config_pin = "workflow"
            else:
                profile = settings["audit_profile"]
                config = self.client.get_audit_profile(profile["name"], profile["version"])
                ref = config.get("ref", {})
                require(
                    ref.get("name") == profile["name"] and ref.get("version") == profile["version"],
                    "Audit profile identity changed",
                    "pin_mismatch",
                )
                try:
                    program = selected_program(
                        config,
                        profile["name"],
                        profile["version"],
                        {
                            data["input_mapping"][role]["slot"]: ref["media_type"]
                            for role, ref in case["inputs"].items()
                        },
                    )
                except ValidationError:
                    return Preflight("unsupported", "audit_profile_incompatible")
                config_pin = "audit_profile"
        except ContractorError:
            return Preflight("blocked", "provider_preflight_unavailable")
        raw = json_bytes(config)
        resource = f"private/preflight/{digest(raw)[7:]}.json"
        # Public config projection is observed; it is not proof of the chosen
        # runtime, model revision, tool declarations or secret-resolved policy.
        pins = {
            name: {"value": None, "origin": "unavailable"}
            for name in (
                "model",
                "model_revision",
                "sampling",
                "tools",
                "skills",
                "instructions",
                "effective_budgets",
                "runtime_build",
            )
        }
        pins[config_pin] = {"value": digest(raw), "origin": "observed"}
        pins["adapter_build"] = {"value": self.build_digest(), "origin": "observed"}
        resources = {resource: raw}
        workflows = {"workflow": config} if settings["mode"] == "workflow" else {}
        if settings["mode"] == "audit":
            for role, item in program["workflows"].items():
                name, version = item["ref"].split("@")
                try:
                    workflows[role] = self.client.get_workflow(name, version)
                except (ContractorError, KeyError):
                    # The profile is observed; incomplete child config does not
                    # masquerade as a complete instruction pin.
                    workflows = {}
                    break
        instruction_pins, skill_refs = {}, {}
        complete_instructions = bool(workflows)
        for role, workflow in workflows.items():
            stages = workflow.get("stages")
            if not isinstance(stages, dict) or not stages:
                complete_instructions = False
                continue
            raw_workflow = json_bytes(workflow)
            resources[f"private/preflight/{digest(raw_workflow)[7:]}.json"] = raw_workflow
            for stage_name, stage in stages.items():
                planner_instruction = stage.get("instructions", {}).get("digest")
                if not isinstance(planner_instruction, str):
                    complete_instructions = False
                else:
                    instruction_pins[f"{role}/{stage_name}/planner"] = planner_instruction
                for agent_name, agent in stage.get("agents", {}).items():
                    key = f"{role}/{stage_name}/{agent_name}"
                    skill_refs[key] = agent.get("skills")
                    template = agent.get("template", {})
                    try:
                        response = self.client.get_agent_instructions(
                            template["templateId"], template["version"]
                        )
                        require(
                            response.get("template") == template,
                            "template identity changed",
                            "pin_mismatch",
                        )
                        instruction = response["instructions"]
                        require(
                            digest(instruction["text"].encode("utf-8")) == instruction["digest"],
                            "instruction digest mismatch",
                            "pin_mismatch",
                        )
                        instruction_pins[key] = instruction["digest"]
                        instruction_raw = json_bytes(response)
                        resources[f"private/preflight/{digest(instruction_raw)[7:]}.json"] = (
                            instruction_raw
                        )
                    except (ContractorError, KeyError, TypeError):
                        complete_instructions = False
        if complete_instructions:
            pins["instructions"] = {
                "value": digest(json_bytes(instruction_pins)),
                "origin": "observed",
            }
        if skill_refs and all(value is not None for value in skill_refs.values()):
            # Exact published refs are observable; these do not claim verified
            # package bytes or complete tool/docstring declarations.
            pins["skill_refs"] = {"value": digest(json_bytes(skill_refs)), "origin": "observed"}
        return Preflight("supported", pins=pins, resources=resources)

    @staticmethod
    def build_digest() -> str:
        from pathlib import Path

        files = [
            Path(__file__),
            Path(__file__).parents[1] / "audit_profile.py",
            Path(__file__).with_name("contractor_usage.py"),
            Path(__file__).with_name("audit_normalization.py"),
            Path(__file__).parents[1] / "scorers" / "audit.py",
            Path(__file__).with_name("bindings.py"),
            Path(__file__).with_name("base.py"),
            Path(__file__).parents[1] / "contractor_v2.py",
        ]
        return digest(json_bytes({path.name: digest(path.read_bytes()) for path in files}))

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
        visible_case(case)
        data = self._binding(binding)
        require(
            len(member_id) == 64 and all(c in "0123456789abcdef" for c in member_id),
            "invalid member identity",
        )
        settings = data["settings"]
        mode = settings["mode"]

        def pending(operation, request):
            intent = intent_for("contractor@1", self.connection_id, member_id, operation, request)
            check_replay(intent, receipts.get(operation))
            return intent if operation not in receipts else None

        body = {
            "kind": "evaluation" if mode == "workflow" else "project",
            "name": f"eval-{member_id}",
        }
        intent = pending("project-create", {"body": body})
        if intent:
            return intent
        project_id = field(receipts["project-create"].private, "projectId")
        if target_handle is not None:
            target_url = field(dict(target_handle), "url")
            intent = pending(
                "project-target",
                {
                    "project_id": project_id,
                    "etag": field(receipts["project-create"].private, "etag"),
                    "body": {"httpTarget": {"url": target_url}},
                },
            )
            if intent:
                return intent
        artifacts = {}
        for index, (role, ref) in enumerate(sorted(case["inputs"].items())):
            raw = resolve_bytes(ref, resources)
            require(len(raw) <= 16 * 1024 * 1024, "input exceeds Contractor artifact bound")
            mapping = data["input_mapping"].get(role)
            require(mapping is not None, "input mapping missing", "capability_unsupported")
            require(mapping["media_type"] == ref["media_type"], "input media type mismatch")
            operation = f"input-{index}"
            intent = pending(
                operation,
                {
                    "project_id": project_id,
                    "namespace": mapping["namespace"],
                    "name": f"eval-{ref['sha256'][7:]}",
                    "blob": ref,
                },
            )
            if intent:
                return intent
            artifacts[mapping["slot"]] = exact_artifact(receipts[operation].private.get("artifact"))
        if mode == "workflow":
            mapping = settings.get(
                "parameter_mapping",
                {
                    "objective": "objective",
                    **{name: f"parameters.{name}" for name in case["task"]["parameters"]},
                },
            )
            parameters = {}
            for destination, source in mapping.items():
                parameters[destination] = (
                    case["task"]["objective"]
                    if source == "objective"
                    else case["task"]["parameters"].get(source.removeprefix("parameters."))
                )
                require(isinstance(parameters[destination], str), "task parameter is missing")
            body = {
                "workflow": settings["workflow"],
                "parameters": parameters,
                "artifacts": artifacts,
                "runtimeLabels": sorted(set(settings.get("runtime_labels", []))),
                "labels": dict(labels),
            }
            return pending("run-create", {"project_id": project_id, "body": body})
        body = {
            "profile": settings["audit_profile"],
            "inputs": artifacts,
            "scope": settings.get("scope", {}),
            "runtimeLabels": sorted(set(settings.get("runtime_labels", []))),
        }
        intent = pending("audit-create", {"project_id": project_id, "body": body})
        if intent:
            return intent
        receipt = receipts["audit-create"]
        return pending(
            "audit-start",
            {"audit_id": field(receipt.private, "auditId"), "etag": field(receipt.private, "etag")},
        )

    def submit(self, intent: Intent, resources: Mapping[str, bytes]) -> Receipt:
        require(
            intent.provider == "contractor@1" and intent.connection_id == self.connection_id,
            "intent belongs to another provider/connection",
        )
        request = intent.request
        operation = intent.operation
        refs: tuple[dict[str, str], ...] = ()
        try:
            if operation.startswith("input-"):
                artifact = self.client.put_exact_project_artifact(
                    request["project_id"],
                    namespace=request["namespace"],
                    name=request["name"],
                    media_type=request["blob"]["media_type"],
                    data=resolve_bytes(request["blob"], resources),
                )
                return Receipt(intent, "accepted", private={"artifact": exact_artifact(artifact)})
            headers = {"Idempotency-Key": intent.idempotency_key}
            method = "POST"
            if operation == "project-target":
                method, path, expected = (
                    "PATCH",
                    f"/v1/projects/{segment(request['project_id'])}",
                    {200, 409, 412},
                )
                headers["If-Match"] = request["etag"]
            elif operation == "project-create":
                path, expected = "/v1/projects", {200, 201}
            elif operation in {"run-create", "audit-create"}:
                suffix = "runs" if operation == "run-create" else "audits"
                path = f"/v1/projects/{segment(request['project_id'])}/{suffix}"
                expected = {202} if operation == "run-create" else {200, 201}
            elif operation in {"audit-start", "audit-cancel"}:
                path = f"/v1/audits/{segment(request['audit_id'])}/" + (
                    "start" if operation == "audit-start" else "cancel"
                )
                headers["If-Match"] = request["etag"]
                expected = {200} if operation == "audit-start" else {200, 202}
            elif operation == "run-cancel":
                path, expected = f"/v1/runs/{segment(request['run_id'])}/cancel", {200, 202}
            else:
                require(False, "unknown Contractor operation")
            kwargs = {}
            if "body" in request:
                kwargs["content"] = json_bytes(request["body"])
                headers["Content-Type"] = "application/json"
            response = self.client._request(
                method, path, headers=headers, expected=expected, **kwargs
            )
            if operation == "project-target" and response.status_code in {409, 412}:
                project, etag = self.client.get_project(request["project_id"])
                if project.get("httpTarget") != request["body"]["httpTarget"]:
                    return Receipt(intent, "rejected", diagnostics=("submission_conflict",))
                return Receipt(intent, "accepted", private={**project, "etag": etag})
            payload = self.client._json_object(response)
            private = dict(payload)
            if response.headers.get("ETag"):
                private["etag"] = response.headers["ETag"]
            if operation == "audit-start":
                private = dict(payload.get("audit", {}))
            if operation in {"audit-create", "audit-start"}:
                identifier = field(private, "auditId")
                private["etag"] = response.headers.get("ETag", "")
                refs = (self._ref("audit", identifier),)
            elif operation == "run-create":
                refs = (self._ref("run", field(private, "runId")),)
            elif operation == "project-create":
                field(private, "projectId")
            return Receipt(intent, "accepted", refs, private)
        except ContractorRequestError as error:
            if error.status_code is not None and 400 <= error.status_code < 500:
                code = (
                    "submission_conflict"
                    if error.status_code in {409, 412}
                    else "submission_rejected"
                )
                return Receipt(intent, "rejected", diagnostics=(code,))
            return Receipt(intent, "uncertain", diagnostics=("submission_unknown",))
        except ContractorError:
            return Receipt(intent, "uncertain", diagnostics=("submission_unknown",))

    def reconcile(self, intent: Intent, resources: Mapping[str, bytes]) -> Receipt:
        # Exact replay, never a fresh key or statistical sample.
        return self.submit(intent, resources)

    def _ref(self, kind: str, identifier: str) -> dict[str, str]:
        return {
            "provider": "contractor@1",
            "connection_id": self.connection_id,
            "kind": kind,
            "id": identifier,
        }

    def observe(self, receipt: Receipt, *, member_id: str) -> Observation:
        require(len(receipt.execution_refs) == 1, "execution receipt missing", "submission_unknown")
        ref = receipt.execution_refs[0]
        require(
            ref["provider"] == "contractor@1" and ref["connection_id"] == self.connection_id,
            "foreign execution reference",
        )
        resources, sources, runs, private = {}, [], {}, {}
        missing, diagnostics = [], []
        refs = [ref]

        def snapshot(role, payload):
            raw = json_bytes(payload)
            resource = f"private/observations/{role}-{digest(raw)[7:]}.json"
            resources[resource] = raw
            sources.append(retain(resource, raw, "application/json"))

        remote = {}
        try:
            if ref["kind"] == "run":
                remote = self.client.get_run(ref["id"])
                require(
                    field(remote, "runId") == ref["id"], "different Run observation", "pin_mismatch"
                )
                runs[ref["id"]] = remote
                snapshot("run", remote)
            else:
                remote, etag = self.client.get_audit(ref["id"])
                require(
                    field(remote, "auditId") == ref["id"],
                    "different Audit observation",
                    "pin_mismatch",
                )
                private["etag"] = etag
                snapshot("audit", remote)
                items = self.client.list_audit_items(ref["id"])
                private["items"] = items
                snapshot("items", {"items": items})
                child_ids = set()
                for item in items:
                    for row in [item, *item.get("attempts", []), *item.get("executions", [])]:
                        identifier = row.get("runId", row.get("run_id"))
                        if isinstance(identifier, str) and identifier:
                            child_ids.add(identifier)
                for identifier in sorted(child_ids):
                    refs.append(self._ref("run", identifier))
                    try:
                        run = self.client.get_run(identifier)
                        require(
                            field(run, "runId") == identifier,
                            "different child observation",
                            "pin_mismatch",
                        )
                        runs[identifier] = run
                        snapshot("child", run)
                    except ContractorError:
                        missing.append(f"child Run {identifier}: unavailable")
                if not child_ids:
                    missing.append("Audit child execution scope unavailable")
        except ContractorError:
            missing.append("execution observation unavailable")
            diagnostics.append("observation_unavailable")
        state = remote.get("state", "unknown")
        if ref["kind"] == "audit" and state == "completed":
            state = "succeeded"
        if state in {"pending", "queued"}:
            state = "accepted"
        elif state in {"cancelling", "held", "paused", "dispatching"}:
            state = "running"
        elif state not in TERMINAL | {"running", "accepted"}:
            state = "unknown"
        start = execution_time(remote.get("createdAt"))
        end = execution_time(remote.get("finishedAt")) if state in TERMINAL else None
        if state in TERMINAL and (
            end is None
            or (start is not None and datetime.fromisoformat(start) > datetime.fromisoformat(end))
        ):
            state, end = "unknown", None
            diagnostics.append("terminal_timestamp_unavailable")
        execution = {
            "refs": refs,
            "state": state,
            "started_at": start,
            "finished_at": end,
            "reason": "provider_observation_incomplete" if state == "unknown" else None,
        }
        usage = normalize_usage(
            runs,
            member_id=member_id,
            execution_refs=refs,
            source_refs=[
                {"resource": source["resource"], "sha256": source["sha256"]} for source in sources
            ],
            start=start,
            end=end,
            missing_runs=missing,
        )
        if any(measure["completeness"] != "complete" for measure in usage.values()):
            diagnostics.append("usage_incomplete")
        private.update(remote=remote, runs=runs)
        return Observation(execution, usage, resources, tuple(sources), tuple(diagnostics), private)

    def cancel(self, receipt: Receipt) -> Intent:
        require(len(receipt.execution_refs) == 1, "cancellation needs an execution receipt")
        ref = receipt.execution_refs[0]
        require(
            ref["provider"] == "contractor@1" and ref["connection_id"] == self.connection_id,
            "foreign cancellation reference",
        )
        if ref["kind"] == "run":
            request = {
                "run_id": ref["id"],
                "body": {"reason": "evaluator observation budget reached"},
            }
            operation = "run-cancel"
        else:
            _, etag = self.client.get_audit(ref["id"])
            require(bool(etag), "Audit cancellation needs authoritative ETag")
            request, operation = {"audit_id": ref["id"], "etag": etag}, "audit-cancel"
        return Intent(
            "contractor@1",
            self.connection_id,
            operation,
            receipt.intent.idempotency_key[:110] + "-cancel",
            json_bytes(request),
        )

    def collect(
        self, case: ExecutionCase, binding: FrozenRecord, observation: Observation
    ) -> Collection:
        visible_case(case)
        data = self._binding(binding)
        outputs, resources, evidence, gaps = {}, {}, [], []
        diagnostics = []
        refs = observation.execution["refs"]
        primary = refs[0]
        remote = observation.private.get("remote", {})

        def add(role, raw, media_type, provider_ref):
            resource = f"outputs/{digest(raw)[7:]}/{role}"
            ref = retain(resource, raw, media_type)
            resources[resource] = raw
            outputs[role] = ref
            raw_ref = json_bytes(provider_ref)
            locator = f"private/output-refs/{digest(raw_ref)[7:]}.json"
            resources[locator] = raw_ref
            evidence.append(
                {
                    "id": f"ref-{len(evidence)}",
                    "kind": "provider-ref",
                    "blob": retain(locator, raw_ref, "application/json"),
                    "location": None,
                }
            )

        for role, output in case["outputs"].items():
            mapping = data["output_mapping"].get(role)
            if mapping is None:
                if output["required"]:
                    gaps.append(role)
                    diagnostics.append("output_mapping_missing")
                continue
            try:
                kind = mapping["kind"]
                if kind in {"run_output", "run_artifact"}:
                    require(
                        primary["kind"] == "run", "Run output mapped to Audit", "output_invalid"
                    )
                    artifact = (
                        remote.get("outputs", {}).get(mapping["name"])
                        if kind == "run_output"
                        else self.client.get_run_artifact_metadata(
                            primary["id"], mapping["namespace"], mapping["name"]
                        ).get("artifact")
                    )
                    raw, media_type, provider_ref = self._read_artifact(primary, artifact)
                else:
                    require(
                        primary["kind"] == "audit", "Audit output mapped to Run", "output_invalid"
                    )
                    if kind == "audit":
                        require(
                            remote.get("auditId") == primary["id"],
                            "Audit observation unavailable",
                            "output_missing",
                        )
                        payload = remote
                    elif kind == "audit_items":
                        require(
                            "items" in observation.private,
                            "Audit items unavailable",
                            "output_missing",
                        )
                        payload = {"items": observation.private["items"]}
                    elif kind in {"audit_coverage", "audit_coverage_normalized"}:
                        payload = self.client.get_audit_coverage(primary["id"])
                        if kind == "audit_coverage_normalized":
                            from .audit_normalization import normalize_coverage

                            require(
                                "items" in observation.private,
                                "Audit items unavailable",
                                "output_missing",
                            )
                            source = json_bytes(payload)
                            locator = f"private/coverage/{digest(source)[7:]}.json"
                            resources[locator] = source
                            evidence.append(
                                {
                                    "id": f"ref-{len(evidence)}",
                                    "kind": "provider-projection",
                                    "blob": retain(locator, source, "application/json"),
                                    "location": None,
                                }
                            )
                            payload = normalize_coverage(payload, observation.private["items"])
                    else:
                        payload = self.client.get_audit_report(primary["id"])
                    raw, media_type = json_bytes(payload), "application/json"
                    provider_ref = {"execution": primary, "projection": kind, "sha256": digest(raw)}
                require(
                    media_type in output["media_types"],
                    "output media type mismatch",
                    "output_invalid",
                )
                add(role, raw, media_type, provider_ref)
            except (ContractorError, ValueError) as error:
                if output["required"]:
                    gaps.append(role)
                    diagnostics.append(getattr(error, "code", "output_missing"))
        # Optional supporting evidence has separate availability diagnostics;
        # required evidence belongs in explicit case output roles.
        candidates = []
        if primary["kind"] == "run":
            for item in data["settings"].get("evidence_mapping", {}).values():
                try:
                    candidates.append(
                        self.client.get_run_artifact_metadata(
                            primary["id"], item["namespace"], item["name"]
                        ).get("artifact")
                    )
                except ContractorError:
                    diagnostics.append("evidence_unavailable")
            selection = data["settings"].get("evidence_selection", {})
            scan = selection.get("scan", {})
            for slot in scan.get("outputs", []):
                artifact = remote.get("outputs", {}).get(slot)
                if artifact is None:
                    diagnostics.append("evidence_unavailable")
                else:
                    candidates.append(artifact)
            allowed = set(scan.get("artifact_namespaces", []))
            excluded = set(selection.get("exclude_namespaces", ["inputs", "skills"]))
            if allowed:
                try:
                    for item in self.client.list_run_artifacts(primary["id"]):
                        artifact = item.get("artifact", {})
                        namespace = artifact.get("namespace")
                        if namespace in allowed and namespace not in excluded:
                            candidates.append(artifact)
                except ContractorError:
                    diagnostics.append("evidence_unavailable")
        seen = set()
        for artifact in candidates:
            if len(evidence) + 2 > 1024:
                diagnostics.append("evidence_limit_exceeded")
                break
            try:
                exact = exact_artifact(artifact)
                identity = tuple(exact.values())
                if identity in seen:
                    continue
                seen.add(identity)
                raw, media_type, provider_ref = self._read_artifact(primary, exact)
                resource = f"evidence/{digest(raw)[7:]}"
                resources[resource] = raw
                evidence.append(
                    {
                        "id": f"evidence-{len(evidence)}",
                        "kind": "artifact",
                        "blob": retain(resource, raw, media_type),
                        "location": None,
                    }
                )
                locator = json_bytes(provider_ref)
                resource = f"private/evidence-refs/{digest(locator)[7:]}.json"
                resources[resource] = locator
                evidence.append(
                    {
                        "id": f"ref-{len(evidence)}",
                        "kind": "provider-ref",
                        "blob": retain(resource, locator, "application/json"),
                        "location": None,
                    }
                )
            except (ContractorError, ValueError):
                diagnostics.append("evidence_unavailable")
        return Collection(
            outputs, tuple(evidence), resources, tuple(gaps), tuple(sorted(set(diagnostics)))
        )

    def _read_artifact(self, execution_ref, artifact):
        exact = exact_artifact(artifact)
        metadata = self.client.get_run_artifact_metadata(
            execution_ref["id"], exact["namespace"], exact["name"], revision=exact["revision"]
        )
        require(
            exact_artifact(metadata.get("artifact")) == exact,
            "artifact revision changed",
            "pin_mismatch",
        )
        raw = self.client.download_run_artifact(
            execution_ref["id"], exact["namespace"], exact["name"], revision=exact["revision"]
        )
        media_type = field(metadata, "mediaType")
        require(metadata.get("size") == len(raw), "artifact size mismatch", "output_invalid")
        return raw, media_type, {"execution": execution_ref, "artifact": exact}
