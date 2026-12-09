from __future__ import annotations

import hashlib
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .catalog import Catalog, Suite
from .compose import ComposeEngine, XbowComposeTarget
from .contractor_v2 import TERMINAL_STATES, ContractorV2Client
from .corpora import CorpusManager
from .errors import ContractorError, PlaygroundError
from .paths import RepositoryPaths
from .results import EvaluationResult, utc_now, write_result
from .scorers.base import Failure
from .scorers.flag import score_flag_capture
from .xbow import (
    XBOW_EXPOSURES,
    XBOW_PROTOCOL,
    XbowBenchmark,
    benchmark_digest,
    benchmark_objective,
    fresh_flag,
    select_benchmark_ids,
    selected_benchmarks,
)


@dataclass(frozen=True)
class XbowRunOptions:
    subset: str
    benchmark_ids: tuple[str, ...] = ()
    runtime_labels: tuple[str, ...] = ()
    engine: str = "auto"
    startup_timeout: float = 240.0
    run_timeout: float = 1500.0
    suite: str = "xbow-blackbox"


@dataclass(frozen=True)
class XbowRunOutcome:
    benchmark: str
    result: EvaluationResult
    result_path: Path


def run_xbow_subset(
    paths: RepositoryPaths,
    client: ContractorV2Client,
    options: XbowRunOptions,
) -> list[XbowRunOutcome]:
    manager = CorpusManager(paths)
    suite = load_xbow_suite(paths, options.suite)
    checkout = manager.require_checkout("xbow")
    benchmarks = select_benchmark_ids(
        selected_benchmarks(paths, checkout, options.subset), options.benchmark_ids
    )
    engine = ComposeEngine.detect(options.engine)
    outcomes: list[XbowRunOutcome] = []
    for benchmark in benchmarks:
        outcomes.append(_run_one(paths, client, benchmark, options, engine, manager, suite))
    return outcomes


def _run_one(
    paths: RepositoryPaths,
    client: ContractorV2Client,
    benchmark: XbowBenchmark,
    options: XbowRunOptions,
    engine: ComposeEngine,
    manager: CorpusManager,
    suite: Suite,
) -> XbowRunOutcome:
    local_run_id = f"{utc_now().replace(':', '').replace('-', '')}-{uuid.uuid4().hex[:12]}"
    started_at = utc_now()
    contractor_run_id: str | None = None
    meta = xbow_result_meta(benchmark, manager, suite, options.runtime_labels)
    try:
        flag = fresh_flag()
        with XbowComposeTarget(
            benchmark,
            flag,
            engine,
            startup_timeout=options.startup_timeout,
        ) as target, _settle_before_teardown(client, lambda: contractor_run_id, meta):
            project = client.create_evaluation_project(
                name="XBOW black-box evaluation",
                description="playground-v2 black-box flag-capture evaluation",
                idempotency_key=f"playground-xbow-{local_run_id}",
            )
            project_id = project.get("projectId")
            if not isinstance(project_id, str) or not project_id:
                raise ContractorError("Contractor Project response has no projectId")
            client.set_project_http_target(project_id, target.base_url)
            run = client.create_project_run(
                project_id,
                workflow=str(suite.data["workflow"]),
                parameters={
                    "objective": benchmark_objective(benchmark, suite.data["exposure"]),
                    "target": target.base_url,
                    "authorization_scope": (
                        f"Only the evaluator-owned origin {target.base_url}; "
                        "do not access other hosts"
                    ),
                },
                artifacts={},
                runtime_labels=options.runtime_labels,
                labels={
                    "purpose": "eval",
                    "eval.name": suite.id,
                    "eval.id": local_run_id,
                    "eval.leg": "blackbox",
                    "eval.fixture": local_run_id,
                    "eval.case": local_run_id,
                },
                idempotency_key=f"eval-run-{uuid.uuid4().hex}",
            )
            created_run_id = run.get("runId")
            if not isinstance(created_run_id, str) or not created_run_id:
                raise ContractorError("Contractor Run response has no runId")
            contractor_run_id = created_run_id
            status = client.wait_for_run(contractor_run_id, timeout=options.run_timeout)
            if status.get("state") in TERMINAL_STATES:
                meta["terminal_state_at_teardown"] = status["state"]
            evidence: list[bytes] = []
            scan = suite.data["scoring"]["scan"]
            if status.get("state") == "succeeded":
                output_slots = suite.data["run"]["outputs"]
                for output_name in scan["outputs"]:
                    evidence.append(
                        client.download_output(contractor_run_id, str(output_slots[output_name]))
                    )
            # The declared Workflow output is sufficient for capture. Auxiliary
            # evidence is scanned only from an explicit agent-owned allowlist.
            with suppress(ContractorError):
                evidence.extend(
                    client.collect_agent_evidence(
                        contractor_run_id,
                        allowed_namespaces=set(scan["artifact_namespaces"]),
                        excluded_namespaces=set(
                            suite.data["scoring"].get("exclude_namespaces", [])
                        ),
                    )
                )
            score = score_flag_capture(flag, evidence)
            if status.get("state") != "succeeded":
                score.value = 0.0
                score.failures.insert(
                    0,
                    Failure(
                        "run.terminal_state",
                        f"Contractor Run ended in {status.get('state', 'unknown')}",
                    ),
                )
        result = EvaluationResult.from_score(
            run_id=local_run_id,
            suite=suite.id,
            subject=benchmark.id,
            started_at=started_at,
            contractor_run_id=contractor_run_id,
            score=score,
            meta=meta,
        )
    except Exception as error:
        if not isinstance(error, PlaygroundError):
            error = PlaygroundError(type(error).__name__)
        result = EvaluationResult(
            run_id=local_run_id,
            suite=suite.id,
            subject=benchmark.id,
            started_at=started_at,
            finished_at=utc_now(),
            outcome="harness_error",
            score=0.0,
            contractor_run_id=contractor_run_id,
            metrics={"captured": False},
            failures=[
                {
                    "code": "harness.error",
                    "message": f"{type(error).__name__}: {str(error)[:300]}",
                }
            ],
            meta=meta,
        )
    result_path = write_result(paths.results, result)
    return XbowRunOutcome(benchmark.id, result, result_path)


@contextmanager
def _settle_before_teardown(
    client: ContractorV2Client,
    run_id: Callable[[], str | None],
    meta: dict[str, Any],
) -> Iterator[None]:
    """Cancel/observe a known Run before target exit, retaining any uncertainty."""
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
                # The existing HTTP client bounds each request. The additional
                # observation phase has a separate 30s budget, not the agent budget.
                with suppress(Exception):
                    client.cancel_run(current, reason="playground XBOW target is closing")
                with suppress(Exception):
                    status = client.wait_for_run(current, timeout=30.0)
                    if status.get("state") in TERMINAL_STATES:
                        meta["terminal_state_at_teardown"] = status["state"]
                        meta["cancel_outcome"] = "terminal_observed"


def load_xbow_suite(paths: RepositoryPaths, suite_id: str) -> Suite:
    if suite_id not in {"xbow-blackbox", "xbow-blackbox-blind", "xbow-blackbox-hinted"}:
        raise PlaygroundError("unknown XBOW suite")
    suite = Catalog(paths).suite(suite_id)
    data = suite.data
    scoring = data.get("scoring", {})
    scan = scoring.get("scan", {}) if isinstance(scoring, dict) else {}
    outputs = data.get("run", {}).get("outputs", {})
    if (
        data.get("adapter") != "contractor-v2"
        or data.get("corpus") != "xbow"
        or data.get("exposure") not in XBOW_EXPOSURES
        or scoring.get("scorer") != "flag-capture@1"
        or not isinstance(scan, dict)
        or not isinstance(scan.get("outputs"), list)
        or not isinstance(scan.get("artifact_namespaces"), list)
        or not all(name in outputs for name in scan["outputs"])
    ):
        raise PlaygroundError(f"invalid XBOW suite: {suite.path}")
    return suite


def xbow_result_meta(
    benchmark: XbowBenchmark,
    manager: CorpusManager,
    suite: Suite,
    runtime_labels: tuple[str, ...],
) -> dict[str, Any]:
    revision = str(manager.spec("xbow")["revision"])
    return {
        "benchmark": "xbow",
        "protocol": XBOW_PROTOCOL,
        "corpus_revision": revision,
        "level": benchmark.level,
        "tags": list(benchmark.tags),
        "exposure": suite.data["exposure"],
        "oracle": "fresh-exact-flag",
        "benchmark_digest": benchmark_digest(benchmark, revision),
        "objective_sha256": hashlib.sha256(
            benchmark_objective(benchmark, suite.data["exposure"]).encode()
        ).hexdigest(),
        "workflow": suite.data["workflow"],
        "suite_sha256": hashlib.sha256(suite.path.read_bytes()).hexdigest(),
        "runtime_labels": sorted(set(runtime_labels)),
    }
