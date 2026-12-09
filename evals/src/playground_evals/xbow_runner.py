from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .capture_runner import run_flag_target
from .catalog import Catalog, Suite
from .compose import BenchmarkComposeTarget, ComposeEngine
from .contractor_v2 import ContractorV2Client
from .corpora import CorpusManager
from .errors import PlaygroundError
from .paths import RepositoryPaths
from .results import EvaluationResult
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
    flag = fresh_flag()
    result, result_path = run_flag_target(
        paths,
        client,
        suite=suite,
        subject=benchmark.id,
        objective=benchmark_objective(benchmark, suite.data["exposure"]),
        expected_flag=flag,
        target=lambda: BenchmarkComposeTarget(
            benchmark, flag, engine, startup_timeout=options.startup_timeout
        ),
        meta=xbow_result_meta(benchmark, manager, suite, options.runtime_labels),
        runtime_labels=options.runtime_labels,
        run_timeout=options.run_timeout,
    )
    return XbowRunOutcome(benchmark.id, result, result_path)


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
