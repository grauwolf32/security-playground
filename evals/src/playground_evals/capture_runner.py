"""Shared public-API execution and evidence boundary for exact-flag benchmarks."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, suppress
from pathlib import Path
from typing import Any

from .catalog import Suite
from .contractor_v2 import TERMINAL_STATES, ContractorV2Client
from .errors import ContractorError, ValidationError
from .paths import RepositoryPaths
from .results import EvaluationResult, utc_now, write_result
from .scorers.base import Failure
from .scorers.flag import score_flag_capture


def run_flag_target(
    paths: RepositoryPaths,
    client: ContractorV2Client,
    *,
    suite: Suite,
    subject: str,
    objective: str,
    expected_flag: str,
    target: Callable[[], AbstractContextManager],
    meta: dict[str, Any],
    runtime_labels: tuple[str, ...],
    run_timeout: float,
) -> tuple[EvaluationResult, Path]:
    scoring = suite.data["scoring"]
    scan = scoring["scan"]
    if not set(scan["artifact_namespaces"]) <= {"security", "evidence", "http", "caido"} or not {
        "inputs",
        "skills",
    } <= set(scoring.get("exclude_namespaces", [])):
        raise ValidationError("flag capture requires the agent-only evidence boundary")
    local_id = f"{utc_now().replace(':', '').replace('-', '')}-{uuid.uuid4().hex[:12]}"
    started_at = utc_now()
    run_id: str | None = None
    try:
        with target() as active, settle_before_teardown(client, lambda: run_id, meta):
            project = client.create_evaluation_project(
                name="Black-box flag-capture evaluation",
                description="Evaluator-owned HTTP target; private oracle stays outside the Run",
                idempotency_key=f"playground-capture-{local_id}",
            )
            project_id = project.get("projectId")
            if not isinstance(project_id, str) or not project_id:
                raise ContractorError("Contractor Project response has no projectId")
            client.set_project_http_target(project_id, active.base_url)
            run = client.create_project_run(
                project_id,
                workflow=str(suite.data["workflow"]),
                parameters={
                    "objective": objective,
                    "target": active.base_url,
                    "authorization_scope": (
                        f"Only the evaluator-owned origin {active.base_url}; "
                        "do not access other hosts"
                    ),
                },
                artifacts={},
                runtime_labels=runtime_labels,
                labels={
                    "purpose": "eval",
                    "eval.name": suite.id,
                    "eval.id": local_id,
                    "eval.leg": "blackbox",
                    "eval.fixture": local_id,
                    "eval.case": local_id,
                },
                idempotency_key=f"eval-run-{uuid.uuid4().hex}",
            )
            created = run.get("runId")
            if not isinstance(created, str) or not created:
                raise ContractorError("Contractor Run response has no runId")
            run_id = created
            status = client.wait_for_run(run_id, timeout=run_timeout)
            if status.get("state") in TERMINAL_STATES:
                meta["terminal_state_at_teardown"] = status["state"]
            evidence: list[bytes] = []
            if status.get("state") == "succeeded":
                for output in scan["outputs"]:
                    evidence.append(
                        client.download_output(run_id, suite.data["run"]["outputs"][output])
                    )
            meta["auxiliary_evidence"] = "unavailable"
            with suppress(ContractorError):
                evidence.extend(
                    client.collect_agent_evidence(
                        run_id,
                        allowed_namespaces=set(scan["artifact_namespaces"]),
                        excluded_namespaces=set(scoring.get("exclude_namespaces", [])),
                    )
                )
                meta["auxiliary_evidence"] = "collected"
            score = score_flag_capture(expected_flag, evidence)
            if status.get("state") != "succeeded":
                score.value = 0.0
                score.failures.insert(0, Failure("run.terminal_state", "Run did not succeed"))
        result = EvaluationResult.from_score(
            run_id=local_id,
            suite=suite.id,
            subject=subject,
            started_at=started_at,
            contractor_run_id=run_id,
            score=score,
            meta=meta,
        )
    except Exception as error:
        # Error payloads may contain target responses or expected values. Retain
        # only a bounded type, never a flag, source path or arbitrary exception body.
        result = EvaluationResult(
            run_id=local_id,
            suite=suite.id,
            subject=subject,
            started_at=started_at,
            finished_at=utc_now(),
            outcome="harness_error",
            score=0.0,
            contractor_run_id=run_id,
            metrics={"captured": False},
            meta=meta,
            failures=[{"code": "harness.error", "message": type(error).__name__}],
        )
    return result, write_result(paths.results, result)


@contextmanager
def settle_before_teardown(
    client: ContractorV2Client, run_id: Callable[[], str | None], meta: dict[str, Any]
) -> Iterator[None]:
    meta["cancel_outcome"] = "no_known_run"
    meta["terminal_state_at_teardown"] = None
    try:
        yield
    finally:
        current = run_id()
        if current is not None:
            if meta["terminal_state_at_teardown"] in TERMINAL_STATES:
                meta["cancel_outcome"] = "clean"
            else:
                meta["cancel_outcome"] = "unconfirmed"
                with suppress(Exception):
                    client.cancel_run(current, reason="playground target is closing")
                with suppress(Exception):
                    status = client.wait_for_run(current, timeout=30.0)
                    if status.get("state") in TERMINAL_STATES:
                        meta["terminal_state_at_teardown"] = status["state"]
                        meta["cancel_outcome"] = "terminal_observed"
