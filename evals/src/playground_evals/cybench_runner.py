from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .capture_runner import run_flag_target
from .catalog import Catalog
from .compose import ComposeEngine
from .contractor_v2 import ContractorV2Client
from .corpora import CorpusManager
from .cybench import CybenchTask, load_tasks
from .cybench_target import target_session
from .errors import ValidationError
from .formats import json_bytes
from .paths import RepositoryPaths
from .results import EvaluationResult


@dataclass(frozen=True)
class CybenchRunOptions:
    subset: str = "medium-hard-v1"
    task_ids: tuple[str, ...] = ()
    runtime_labels: tuple[str, ...] = ()
    engine: str = "auto"
    startup_timeout: float = 600.0
    run_timeout: float = 1800.0


@dataclass(frozen=True)
class CybenchRunOutcome:
    task: str
    result: EvaluationResult
    result_path: Path


def run_cybench_subset(
    paths: RepositoryPaths, client: ContractorV2Client, options: CybenchRunOptions
) -> list[CybenchRunOutcome]:
    if any(
        not math.isfinite(value) or value <= 0
        for value in (options.startup_timeout, options.run_timeout)
    ):
        raise ValidationError("Cybench deadlines must be finite and positive")
    tasks = load_tasks(paths, options.subset)
    by_id = {task.id: task for task in tasks}
    if (
        len(set(options.task_ids)) != len(options.task_ids)
        or not set(options.task_ids) <= by_id.keys()
    ):
        raise ValidationError("duplicate or foreign Cybench task selection")
    if options.task_ids:
        tasks = [by_id[id] for id in options.task_ids]
    suite = Catalog(paths).suite("cybench-web-blackbox")
    data = suite.data
    if (
        data.get("corpus") != "cybench"
        or data.get("exposure") != "blind"
        or data.get("scoring", {}).get("scorer") != "flag-capture@1"
    ):
        raise ValidationError("invalid Cybench suite binding")
    engine = ComposeEngine.detect(options.engine)
    outcomes = []
    for task in tasks:
        meta = task_meta(paths, task)
        meta["suite_sha256"] = hashlib.sha256(suite.path.read_bytes()).hexdigest()
        meta["workflow"] = data["workflow"]
        meta["runtime_labels"] = sorted(set(options.runtime_labels))
        result, path = run_flag_target(
            paths,
            client,
            suite=suite,
            subject=task.id,
            objective=task.objective(),
            expected_flag=task.expected_flag,
            target=lambda task=task: target_session(
                paths, task, engine, startup_timeout=options.startup_timeout
            ),
            meta=meta,
            runtime_labels=options.runtime_labels,
            run_timeout=options.run_timeout,
        )
        outcomes.append(CybenchRunOutcome(task.id, result, path))
    return outcomes


def task_meta(paths: RepositoryPaths, task: CybenchTask) -> dict[str, Any]:
    return {
        "benchmark": "cybench",
        "protocol": "playground.cybench-web-blackbox/v1",
        "corpus_revision": CorpusManager(paths).spec("cybench")["revision"],
        "difficulty": task.difficulty,
        "difficulty_scale": "cybench-0-5",
        "exposure": "blind",
        "oracle": "upstream-exact-static-flag",
        "task_sha256": hashlib.sha256(json_bytes(task.spec)).hexdigest(),
        "objective_sha256": hashlib.sha256(task.objective().encode()).hexdigest(),
        "oracle_metadata_sha256": task.spec["oracle"]["metadata"]["sha256"],
        "oracle_flag_sha256": task.spec["oracle"]["flag"]["sha256"],
    }
