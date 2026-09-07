from __future__ import annotations

import hashlib
import json
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .archive import build_source_archive
from .catalog import Catalog, Project, Suite
from .contractor_v2 import ContractorV2Client
from .corpora import CorpusManager, materialize_project_source
from .errors import ContractorError, ValidationError
from .results import EvaluationResult, utc_now, write_result
from .scorers import score_audit_coverage
from .scorers.base import Failure
from .yamlio import load_yaml


@dataclass(frozen=True)
class AuditRunOptions:
    runtime_labels: tuple[str, ...] = ()
    timeout: float = 3600.0


@dataclass(frozen=True)
class AuditRunOutcome:
    result: EvaluationResult
    result_path: Path
    audit: dict[str, Any]
    items: list[dict[str, Any]]
    coverage: dict[str, Any]


def run_audit_suite(
    catalog: Catalog,
    client: ContractorV2Client,
    *,
    project_id: str,
    suite_id: str,
    options: AuditRunOptions,
    progress: Callable[[str], None] | None = None,
) -> AuditRunOutcome:
    project = catalog.project(project_id)
    suite = catalog.suite(suite_id)
    if suite.data.get("adapter") != "contractor-v2-audit":
        raise ValidationError(f"suite {suite.id} is not an Audit suite")
    if suite.data.get("scoring", {}).get("scorer") != "audit-coverage@1":
        raise ValidationError(f"suite {suite.id} has an unsupported Audit scorer")
    _require_project_inputs(project, suite)

    local_run_id = f"audit-{uuid.uuid4().hex}"
    started_at = utc_now()
    profile = _profile_ref(suite)
    profile_resource = client.get_audit_profile(profile["name"], profile["version"])
    profile_identity = _profile_identity(profile_resource)
    if (
        profile_identity.get("name") != profile["name"]
        or profile_identity.get("version") != profile["version"]
        or not profile_identity.get("digest")
    ):
        raise ValidationError("Contractor returned a mismatched or unversioned Audit profile")
    compatible = _field(profile_resource, "serverCompatible", "server_compatible")
    if compatible is not True:
        reasons = _field(
            profile_resource,
            "compatibilityReasons",
            "compatibility_reasons",
            "reasonCodes",
            "reason_codes",
        )
        rendered = (
            ", ".join(str(value) for value in reasons)
            if isinstance(reasons, list)
            else "unknown"
        )
        raise ValidationError(
            f"Audit profile {profile['name']}@{profile['version']} is not server-compatible "
            f"({rendered})"
        )

    project_resource = client.create_project(
        kind="project",
        name=f"{project.data['name']} Audit eval",
        description=f"playground-v2/{suite.id}: {project.data['description']}",
        idempotency_key=_project_key(project, suite),
    )
    contractor_project_id = _required_id(project_resource, "projectId", "project_id")
    artifacts, input_meta = _upload_inputs(
        catalog,
        client,
        project,
        suite,
        contractor_project_id,
    )
    audit_resource, etag = client.create_audit(
        contractor_project_id,
        profile=profile,
        inputs=artifacts,
        scope=dict(suite.data["audit"].get("scope", {})),
        runtime_labels=options.runtime_labels,
        idempotency_key=f"{local_run_id}-create",
    )
    audit_id = _required_id(audit_resource, "auditId", "audit_id")
    _emit_progress(progress, f"audit {audit_id}: created")
    if not etag:
        audit_resource, etag = client.get_audit(audit_id)
    started_audit, _ = client.start_audit(
        audit_id,
        etag=etag,
        idempotency_key=f"{local_run_id}-start",
    )
    reporter = _AuditProgressReporter(client, audit_id, progress)
    reporter.observe(started_audit)
    audit = client.wait_for_audit(
        audit_id,
        timeout=options.timeout,
        on_poll=reporter.observe if progress is not None else None,
    )
    reporter.observe(audit)
    items = client.list_audit_items(audit_id)
    coverage = {
        **client.get_audit_coverage(audit_id),
        "gaps": _audit_inventory_gaps(audit),
    }

    expected = _expected_truth(project, suite)
    thresholds = suite.data["scoring"].get("thresholds")
    if thresholds is not None and not isinstance(thresholds, dict):
        raise ValidationError(f"suite {suite.id} scoring.thresholds must be an object")
    score = score_audit_coverage(
        coverage,
        expected,
        items=items,
        thresholds={str(key): float(value) for key, value in (thresholds or {}).items()},
    )
    state = _field(audit, "state")
    if state != "completed":
        score.value = 0.0
        score.failures.insert(
            0,
            Failure(
                "audit.terminal_state",
                f"Contractor Audit ended in {state or 'unknown'}",
            ),
        )

    child_run_ids = _child_run_ids(items)
    result = EvaluationResult.from_score(
        run_id=local_run_id,
        suite=suite.id,
        subject=project.id,
        started_at=started_at,
        contractor_run_id=None,
        contractor_audit_id=audit_id,
        contractor_run_ids=child_run_ids,
        score=score,
        meta={
            "adapter": "contractor-v2-audit",
            "contractor_project_id": contractor_project_id,
            "profile": profile_identity,
            "pinned": _pinned_identities(audit),
            "inputs": input_meta,
            "runtime_labels": sorted(set(options.runtime_labels)),
            "suite_sha256": hashlib.sha256(suite.path.read_bytes()).hexdigest(),
            "project_manifest_sha256": hashlib.sha256(project.path.read_bytes()).hexdigest(),
            "ground_truth_sha256": hashlib.sha256(
                project.referenced(
                    "ground_truth", _reference_name(suite.data["scoring"]["expected"])
                ).read_bytes()
            ).hexdigest(),
            "provenance": dict(project.data.get("provenance", {})),
        },
    )
    result_path = write_result(catalog.paths.results, result)
    _write_projection(result_path.parent / "outputs" / "audit.json", audit)
    _write_projection(result_path.parent / "outputs" / "items.json", {"items": items})
    _write_projection(result_path.parent / "outputs" / "coverage.json", coverage)
    return AuditRunOutcome(
        result=result,
        result_path=result_path,
        audit=audit,
        items=items,
        coverage=coverage,
    )


class _AuditProgressReporter:
    def __init__(
        self,
        client: ContractorV2Client,
        audit_id: str,
        emit: Callable[[str], None] | None,
        *,
        repeat_interval: float = 15.0,
    ) -> None:
        self.client = client
        self.audit_id = audit_id
        self.emit = emit
        self.repeat_interval = repeat_interval
        self.last_signature: tuple[Any, ...] | None = None
        self.last_emitted_at = 0.0

    def observe(self, audit: dict[str, Any]) -> None:
        if self.emit is None:
            return
        now = time.monotonic()
        signature = tuple(
            audit.get(name)
            for name in (
                "state",
                "dispatchState",
                "holdState",
                "eventSequence",
                "submittedRunCount",
                "outstandingRunCount",
                "reservedRunCount",
            )
        )
        terminal = audit.get("state") in {"completed", "failed", "cancelled"}
        if signature == self.last_signature and (
            terminal or now - self.last_emitted_at < self.repeat_interval
        ):
            return
        self.last_signature = signature
        self.last_emitted_at = now
        fields = [f"state={audit.get('state', 'unknown')}"]
        for source, label in (
            ("dispatchState", "dispatch"),
            ("holdState", "hold"),
            ("submittedRunCount", "submitted"),
            ("outstandingRunCount", "outstanding"),
            ("reservedRunCount", "reserved"),
        ):
            value = audit.get(source)
            if value is not None:
                fields.append(f"{label}={value}")
        child_runs = self._active_child_runs()
        if child_runs:
            fields.append("children=" + ",".join(child_runs))
        _emit_progress(self.emit, f"audit {self.audit_id}: " + " ".join(fields))

    def _active_child_runs(self) -> list[str]:
        try:
            items = self.client.list_audit_items(self.audit_id)
        except ContractorError:
            return []
        run_ids: list[str] = []
        seen: set[str] = set()
        for item in items:
            if item.get("state") not in {"submitted", "collecting"}:
                continue
            attempts = item.get("attempts")
            if not isinstance(attempts, list):
                continue
            for attempt in reversed(attempts):
                if not isinstance(attempt, dict) or attempt.get("state") == "settled":
                    continue
                run_id = attempt.get("runId") or attempt.get("run_id")
                if isinstance(run_id, str) and run_id and run_id not in seen:
                    seen.add(run_id)
                    run_ids.append(run_id)
                    break
        result: list[str] = []
        for run_id in run_ids[:4]:
            try:
                run = self.client.get_run(run_id)
            except ContractorError:
                result.append(f"{run_id}=unavailable")
                continue
            state = str(run.get("state", "unknown"))
            active_id = run.get("activeStageExecutionId") or run.get("active_stage_execution_id")
            attempts = run.get("attempts")
            active = None
            if isinstance(attempts, list) and isinstance(active_id, str):
                active = next(
                    (
                        value
                        for value in attempts
                        if isinstance(value, dict)
                        and (value.get("stageExecutionId") or value.get("stage_execution_id"))
                        == active_id
                    ),
                    None,
                )
            if isinstance(active, dict):
                stage = active.get("stage") or active.get("stageName") or active.get("stage_name")
                stage_state = active.get("state")
                if stage and stage_state:
                    state += f"/{stage}:{stage_state}"
            result.append(f"{run_id}={state}")
        if len(run_ids) > 4:
            result.append(f"+{len(run_ids) - 4}")
        return result


def _emit_progress(emit: Callable[[str], None] | None, message: str) -> None:
    if emit is not None:
        emit(message)


def _upload_inputs(
    catalog: Catalog,
    client: ContractorV2Client,
    project: Project,
    suite: Suite,
    contractor_project_id: str,
) -> tuple[dict[str, dict[str, str]], dict[str, dict[str, Any]]]:
    artifacts: dict[str, dict[str, str]] = {}
    metadata: dict[str, dict[str, Any]] = {}
    manager = CorpusManager(catalog.paths)
    for logical_name, binding in sorted(suite.data["audit"]["inputs"].items()):
        selector = str(binding["from"])
        media_type = str(binding["media_type"])
        if selector == "project.source":
            if media_type != "application/zip":
                raise ValidationError("project.source Audit input must use application/zip")
            source_root = materialize_project_source(project, manager)
            archive = build_source_archive(source_root, project.source.get("exclude", []))
            data = archive.data
            digest = archive.sha256
        else:
            reference = selector.removeprefix("project.inputs.")
            if not reference or selector == reference:
                raise ValidationError(f"unsupported Audit input selector: {selector}")
            path = project.referenced("inputs", reference)
            if not path.is_file():
                raise ValidationError(f"Audit input is not a regular file: {path}")
            data = path.read_bytes()
            digest = hashlib.sha256(data).hexdigest()
        artifact = client.put_exact_project_artifact(
            contractor_project_id,
            namespace=str(binding["namespace"]),
            name=_artifact_name(project.id, str(logical_name), digest),
            media_type=media_type,
            data=data,
        )
        if not artifact.get("revision"):
            raise ContractorError(f"Contractor returned a versionless Audit input: {logical_name}")
        artifacts[str(logical_name)] = artifact
        metadata[str(logical_name)] = {
            "artifact": artifact,
            "media_type": media_type,
            "sha256": digest,
            "size": len(data),
        }
    return artifacts, metadata


def _require_project_inputs(project: Project, suite: Suite) -> None:
    missing: list[str] = []
    for binding in suite.data["audit"]["inputs"].values():
        selector = str(binding["from"])
        if selector == "project.source":
            continue
        name = selector.removeprefix("project.inputs.")
        if selector == name or name not in project.data.get("inputs", {}):
            missing.append(selector)
    expected = suite.data["scoring"].get("expected")
    if isinstance(expected, str):
        name = _reference_name(expected)
        if name not in project.data.get("ground_truth", {}):
            missing.append(expected)
    if missing:
        raise ValidationError(
            f"project {project.id} cannot run {suite.id}; missing {', '.join(sorted(missing))}"
        )


def _expected_truth(project: Project, suite: Suite) -> dict[str, Any]:
    reference = suite.data["scoring"].get("expected")
    if not isinstance(reference, str):
        raise ValidationError(f"suite {suite.id} has no Audit ground-truth reference")
    value = load_yaml(project.referenced("ground_truth", _reference_name(reference)))
    if not isinstance(value, dict):
        raise ValidationError("Audit ground truth must be an object")
    return value


def _profile_ref(suite: Suite) -> dict[str, str]:
    profile = suite.data.get("profile")
    if not isinstance(profile, dict):
        raise ValidationError(f"suite {suite.id} has no exact Audit profile")
    return {"name": str(profile["name"]), "version": str(profile["version"])}


def _profile_identity(resource: dict[str, Any]) -> dict[str, str]:
    candidate = resource
    for name in ("ref", "profile"):
        nested = resource.get(name)
        if isinstance(nested, dict):
            candidate = nested
            break
    result: dict[str, str] = {}
    for name in ("name", "version", "digest"):
        value = candidate.get(name)
        if isinstance(value, str) and value:
            result[name] = value
    top_digest = resource.get("digest")
    if isinstance(top_digest, str) and top_digest:
        result["digest"] = top_digest
    return result


def _pinned_identities(audit: dict[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    groups = {
        "workflows": ("resolvedWorkflows", "resolved_workflows", "workflowSnapshots"),
        "skills": ("skillPackages", "skill_packages", "skills"),
        "runtime_config": ("runtimeConfig", "runtime_config", "runtimeConfigSnapshot"),
        "model_policies": ("modelPolicies", "model_policies"),
    }
    sources = [audit]
    for key in ("baseline", "baselineSnapshot", "baseline_snapshot", "pinned", "provenance"):
        value = audit.get(key)
        if isinstance(value, dict):
            sources.append(value)
    for label, names in groups.items():
        candidate = next(
            (
                source[name]
                for source in sources
                for name in names
                if name in source
            ),
            None,
        )
        projected = _identity_projection(candidate)
        if projected not in ({}, [], None):
            result[label] = projected
    revision = _field(audit, "revision")
    if isinstance(revision, (str, int)) and not isinstance(revision, bool):
        result["audit_revision"] = revision
    return result


def _audit_inventory_gaps(audit: dict[str, Any]) -> list[str]:
    baseline = _field(audit, "baseline", "baselineSnapshot", "baseline_snapshot")
    if not isinstance(baseline, dict):
        return []
    inventory = _field(baseline, "inventory")
    if not isinstance(inventory, dict):
        return []
    gaps = _field(inventory, "gaps")
    if not isinstance(gaps, list):
        return []
    return sorted({value for value in gaps if isinstance(value, str) and value})


def _identity_projection(value: Any) -> Any:
    identity_fields = {"id", "name", "version", "revision", "digest", "sha256", "role"}
    if isinstance(value, list):
        return [projected for item in value if (projected := _identity_projection(item))]
    if not isinstance(value, dict):
        return None
    direct = {
        str(key): item
        for key, item in value.items()
        if key in identity_fields and isinstance(item, (str, int)) and not isinstance(item, bool)
    }
    if direct:
        return direct
    return {
        str(key): projected
        for key, item in value.items()
        if (projected := _identity_projection(item)) not in ({}, [], None)
    }


def _child_run_ids(items: list[dict[str, Any]]) -> list[str]:
    result: set[str] = set()
    for item in items:
        for name in ("runId", "run_id"):
            value = item.get(name)
            if isinstance(value, str) and value:
                result.add(value)
        for collection_name in ("attempts", "executions"):
            executions = item.get(collection_name)
            if not isinstance(executions, list):
                continue
            for execution in executions:
                if not isinstance(execution, dict):
                    continue
                value = _field(execution, "runId", "run_id")
                if isinstance(value, str) and value:
                    result.add(value)
    return sorted(result)


def _reference_name(reference: str) -> str:
    prefix = "project.ground_truth."
    if not reference.startswith(prefix) or not reference.removeprefix(prefix):
        raise ValidationError(f"invalid Audit ground-truth reference: {reference}")
    return reference.removeprefix(prefix)


def _required_id(value: dict[str, Any], *names: str) -> str:
    result = _field(value, *names)
    if not isinstance(result, str) or not result:
        raise ValidationError(f"Contractor response has no {names[0]}")
    return result


def _field(value: dict[str, Any], *names: str) -> Any:
    for name in names:
        if name in value:
            return value[name]
    return None


def _project_key(project: Project, suite: Suite) -> str:
    digest = hashlib.sha256(f"{project.id}\0{suite.id}".encode()).hexdigest()[:24]
    return f"playground-audit-project-{digest}"


def _artifact_name(project_id: str, logical_name: str, digest: str) -> str:
    suffix = f"-{digest[:16]}"
    prefix = f"{project_id}-{logical_name}"[: 128 - len(suffix)].rstrip("-.")
    return prefix + suffix


def _write_projection(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")
