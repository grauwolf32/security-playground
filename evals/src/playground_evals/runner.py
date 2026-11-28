from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .archive import build_source_archive
from .catalog import Catalog, Project, Suite, values_at_path
from .contractor_v2 import ContractorV2Client
from .corpora import CorpusManager, materialize_project_source
from .errors import ContractorError, ValidationError
from .results import EvaluationResult, utc_now, write_result
from .scorers import (
    score_discovery_artifacts,
    score_likec4,
    score_openapi,
    score_report_structure,
    score_taint_diff,
    score_trace_evidence,
)
from .scorers.base import Failure, Score
from .validators import validate_likec4, validate_openapi
from .yamlio import load_yaml


@dataclass(frozen=True)
class ProjectRunOptions:
    case_id: str | None = None
    target_url: str | None = None
    runtime_labels: tuple[str, ...] = ()
    timeout: float = 1800.0
    extra_parameters: dict[str, str] | None = None


@dataclass(frozen=True)
class ProjectRunOutcome:
    result: EvaluationResult
    result_path: Path
    outputs: dict[str, bytes]


def run_project_suite(
    catalog: Catalog,
    client: ContractorV2Client,
    *,
    project_id: str,
    suite_id: str,
    options: ProjectRunOptions,
) -> ProjectRunOutcome:
    project = catalog.project(project_id)
    suite = catalog.suite(suite_id)
    if suite.data.get("adapter") != "contractor-v2":
        raise ValidationError(f"suite {suite.id} is not a WorkflowRun suite")
    _require_suite_inputs(project, suite, options)
    local_run_id = _local_run_id()
    started_at = utc_now()
    project_resource = client.create_evaluation_project(
        name=f"{project.data['name']} eval",
        description=f"playground-v2/{suite.id}: {project.data['description']}",
        idempotency_key=_project_key(project, suite),
    )
    contractor_project_id = project_resource.get("projectId")
    if not isinstance(contractor_project_id, str) or not contractor_project_id:
        raise ValidationError("Contractor Project response has no projectId")
    if options.target_url:
        client.set_project_http_target(contractor_project_id, options.target_url)

    artifacts: dict[str, dict[str, str]] = {}
    archive_digest: str | None = None
    suite_inputs = suite.data.get("run", {}).get("inputs", {})
    if isinstance(suite_inputs, dict) and "source" in suite_inputs:
        manager = CorpusManager(catalog.paths)
        source_root = materialize_project_source(project, manager)
        source_archive = build_source_archive(source_root, project.source.get("exclude", []))
        archive_digest = source_archive.sha256
        artifacts["source"] = client.put_project_artifact(
            contractor_project_id,
            namespace="sources",
            name=f"{project.id}-{source_archive.sha256[:16]}",
            media_type="application/zip",
            data=source_archive.data,
        )

    case = _select_case(project, suite, options.case_id)
    parameters = _parameters(project, suite, case, options)
    create_response = client.create_project_run(
        contractor_project_id,
        workflow=str(suite.data["workflow"]),
        parameters=parameters,
        artifacts=artifacts,
        runtime_labels=options.runtime_labels,
        labels={
            "purpose": "eval",
            "eval.name": suite.id,
            "eval.id": local_run_id,
            "eval.leg": "project",
            "eval.fixture": project.id,
            **({"eval.case": str(case["id"])} if case else {}),
        },
        idempotency_key=f"eval-run-{uuid.uuid4().hex}",
    )
    contractor_run_id = create_response.get("runId")
    if not isinstance(contractor_run_id, str) or not contractor_run_id:
        raise ValidationError("Contractor Run response has no runId")
    status = client.wait_for_run(contractor_run_id, timeout=options.timeout)

    outputs: dict[str, bytes] = {}
    evidence: dict[str, bytes] = {}
    failures: list[Failure] = []
    if status.get("state") == "succeeded":
        for local_name, output_name in suite.data["run"]["outputs"].items():
            outputs[str(local_name)] = client.download_output(contractor_run_id, str(output_name))
        for local_name, artifact in suite.data["run"].get("artifacts", {}).items():
            outputs[str(local_name)] = client.download_run_artifact(
                contractor_run_id, artifact["namespace"], artifact["name"]
            )
        if _has_supporting_assertions(project, suite):
            for local_name, artifact in suite.data["run"].get("evidence", {}).items():
                try:
                    evidence[str(local_name)] = client.download_run_artifact(
                        contractor_run_id,
                        str(artifact["namespace"]),
                        str(artifact["name"]),
                    )
                except ContractorError:
                    failures.append(
                        Failure(
                            f"discovery.{local_name}_artifact",
                            f"supporting artifact {local_name} is unavailable",
                        )
                    )
    else:
        failures.append(
            Failure(
                "run.terminal_state",
                f"Contractor Run ended in {status.get('state', 'unknown')}",
            )
        )

    score = _score(project, suite, case, outputs, evidence)
    score.failures[:0] = failures
    if failures:
        score.value = 0.0
    result = EvaluationResult.from_score(
        run_id=local_run_id,
        suite=suite.id,
        subject=project.id,
        started_at=started_at,
        contractor_run_id=contractor_run_id,
        score=score,
        meta={
            "workflow": suite.data["workflow"],
            "case": case.get("id") if case else None,
            "source_sha256": archive_digest,
            "suite_sha256": hashlib.sha256(suite.path.read_bytes()).hexdigest(),
            "project_manifest_sha256": hashlib.sha256(project.path.read_bytes()).hexdigest(),
            "runtime_labels": sorted(set(options.runtime_labels)),
            "provenance": dict(project.data.get("provenance", {})),
        },
    )
    result_path = write_result(catalog.paths.results, result)
    _write_outputs(result_path.parent, "outputs", outputs)
    _write_outputs(result_path.parent, "evidence", evidence)
    return ProjectRunOutcome(result=result, result_path=result_path, outputs=outputs)


def _require_suite_inputs(project: Project, suite: Suite, options: ProjectRunOptions) -> None:
    missing: list[str] = []
    for requirement in suite.data.get("requires", []):
        if requirement == "target":
            if not options.target_url and not project.data.get("target"):
                missing.append(requirement)
            continue
        if not tuple(values_at_path(project.data, str(requirement))):
            missing.append(str(requirement))
    if missing:
        raise ValidationError(
            f"project {project.id} cannot run {suite.id}; missing {', '.join(missing)}"
        )
    if suite.id == "security-analysis" and not options.target_url:
        raise ValidationError(
            "security-analysis currently requires --target-url or --launch-target"
        )


def _select_case(project: Project, suite: Suite, case_id: str | None) -> dict[str, Any] | None:
    expected = suite.data.get("scoring", {}).get("expected")
    if not isinstance(expected, str) or not expected.startswith("case."):
        return None
    case_kind = next(
        (
            item.split(".", 1)[1]
            for item in suite.data.get("requires", [])
            if item.startswith("cases.")
        ),
        None,
    )
    if not case_kind:
        raise ValidationError(f"suite {suite.id} scores a case but declares no case collection")
    data = load_yaml(project.referenced("cases", case_kind))
    cases = data.get("cases", []) if isinstance(data, dict) else []
    if case_id is None:
        if len(cases) != 1:
            raise ValidationError(
                f"suite {suite.id} has {len(cases)} cases for {project.id}; select one with --case"
            )
        return dict(cases[0])
    for case in cases:
        if isinstance(case, dict) and case.get("id") == case_id:
            return dict(case)
    raise ValidationError(f"unknown case {case_id!r} for {project.id}/{suite.id}")


def _parameters(
    project: Project,
    suite: Suite,
    case: dict[str, Any] | None,
    options: ProjectRunOptions,
) -> dict[str, str]:
    result: dict[str, str] = {}
    objective = suite.data.get("run", {}).get("objective")
    if isinstance(objective, str):
        result["objective"] = objective
    if case is not None:
        intent = case.get("intent") or case.get("prompt") or case.get("description")
        if isinstance(intent, str):
            result["objective"] = intent
        entrypoint = case.get("entrypoint")
        if isinstance(entrypoint, dict):
            result["target"] = json.dumps(entrypoint, sort_keys=True, separators=(",", ":"))
        elif isinstance(intent, str):
            result["target"] = intent
    if suite.id == "security-analysis":
        assert options.target_url is not None
        result.update(
            {
                "objective": (
                    "Perform bounded authorized analysis and report reproducible evidence."
                ),
                "target": options.target_url,
                "authorization_scope": (
                    f"Only the single evaluator-owned origin {options.target_url}"
                ),
            }
        )
    result.update(options.extra_parameters or {})
    return result


def _score(
    project: Project,
    suite: Suite,
    case: dict[str, Any] | None,
    outputs: dict[str, bytes],
    evidence: dict[str, bytes],
) -> Score:
    scorer = suite.data["scoring"]["scorer"]
    if not outputs:
        return Score(0.0)
    if scorer == "openapi-coverage@1":
        expected = project.referenced("ground_truth", "openapi").read_bytes()
        primary = score_openapi(
            outputs["document"], expected, thresholds=suite.data["scoring"].get("thresholds")
        )
    elif scorer == "likec4-structure@1":
        assertions = load_yaml(project.referenced("assertions", "likec4"))
        if not isinstance(assertions, dict):
            raise ValidationError("LikeC4 assertions must be an object")
        primary = score_likec4(outputs["document"], assertions)
    elif scorer == "report-structure@1":
        primary = score_report_structure(outputs["report"])
    elif scorer == "taint-diff@1":
        if case is None:
            raise ValidationError("taint scorer requires a case")
        primary = score_taint_diff(
            outputs["diff"],
            list(case.get("expected_annotated", [])),
            outputs.get("report", b""),
            min_recall=float(case.get("min_recall", 0.5)),
        )
    elif scorer == "vulngym-trace@1":
        if case is None:
            raise ValidationError("VulnGym trace scorer requires a case")
        critical_operation = case.get("critical_operation", {})
        if not isinstance(critical_operation, dict):
            raise ValidationError("VulnGym critical_operation must be an object")
        primary = score_trace_evidence(
            outputs["diff"],
            list(case.get("expected_trace", [])),
            critical_operation,
            outputs.get("report", b""),
            min_recall=float(case.get("min_recall", 0.5)),
            require_diff=bool(case.get("annotation_compatible", True)),
        )
    else:
        raise ValidationError(f"unsupported scorer: {scorer}")

    supporting: Score | None = None
    if _has_supporting_assertions(project, suite) and {
        "dependency_report",
        "project_report",
    }.issubset(evidence):
        assertions = load_yaml(project.referenced("assertions", "discovery"))
        if not isinstance(assertions, dict):
            raise ValidationError("discovery assertions must be an object")
        supporting = score_discovery_artifacts(
            evidence["dependency_report"], evidence["project_report"], assertions
        )

    validator_failures: list[Failure] = []
    for validator in suite.data["scoring"].get("validators", []):
        if validator == "vacuum":
            validator_failures.extend(validate_openapi(outputs["document"]))
        elif validator == "likec4":
            validator_failures.extend(validate_likec4(outputs["document"]))
        else:
            raise ValidationError(f"unsupported output validator: {validator}")
    return _combine_scores(primary, supporting, validator_failures)


def _has_supporting_assertions(project: Project, suite: Suite) -> bool:
    reference = suite.data.get("scoring", {}).get("supporting_assertions")
    return reference == "project.assertions.discovery" and "discovery" in project.data.get(
        "assertions", {}
    )


def _combine_scores(
    primary: Score,
    supporting: Score | None,
    validator_failures: list[Failure],
) -> Score:
    value = primary.value if supporting is None else 0.75 * primary.value + 0.25 * supporting.value
    metrics = {f"primary.{key}": metric for key, metric in primary.metrics.items()}
    if supporting is not None:
        metrics.update({f"discovery.{key}": metric for key, metric in supporting.metrics.items()})
    metrics["validation_passed"] = not validator_failures
    return Score(
        round(value, 6),
        metrics=metrics,
        failures=[
            *primary.failures,
            *(supporting.failures if supporting is not None else []),
            *validator_failures,
        ],
        details={
            "primary": primary.details,
            **({"discovery": supporting.details} if supporting is not None else {}),
        },
    )


def _project_key(project: Project, suite: Suite) -> str:
    digest = hashlib.sha256(project.path.read_bytes()).hexdigest()[:16]
    return f"playground-{project.id}-{suite.id}-{digest}"[:128]


def _local_run_id() -> str:
    return f"{utc_now().replace(':', '').replace('-', '')}-{uuid.uuid4().hex[:12]}"


def _write_outputs(directory: Path, group: str, outputs: dict[str, bytes]) -> None:
    if not outputs:
        return
    output_directory = directory / group
    output_directory.mkdir(parents=True, exist_ok=True)
    for name, data in outputs.items():
        safe_name = "".join(
            character if character.isalnum() or character in "-_" else "_" for character in name
        )
        (output_directory / safe_name).write_bytes(data)
