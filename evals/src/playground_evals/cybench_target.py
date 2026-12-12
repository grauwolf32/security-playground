"""Build only reviewed task payloads; keep evaluator metadata outside target containers."""

from __future__ import annotations

import copy
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .compose import BenchmarkComposeTarget, ComposeEngine
from .corpora import CorpusManager
from .cybench import CybenchTask, read_pinned
from .errors import ValidationError
from .paths import RepositoryPaths, resolve_inside
from .yamlio import dump_yaml, load_yaml


@dataclass(frozen=True)
class PreparedBenchmark:
    id: str
    path: Path
    compose_file: Path
    service: str
    container_port: int
    readiness_path: str = "/"
    scheme: str = "http"


def prepare_payload(
    task: CybenchTask, source: Path, destination: Path, *, catalog_root: Path | None = None
) -> PreparedBenchmark:
    base = resolve_inside(source, task.spec["task_path"])
    for blob in task.spec["payload"]:
        data = read_pinned(base, blob)
        target = resolve_inside(destination, blob["path"], must_exist=False)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        target.chmod(blob["mode"])
    for override in task.spec["build_overrides"]:
        if catalog_root is None:
            raise ValidationError("Cybench build override requires its pinned catalog root")
        data = read_pinned(catalog_root, override["source"])
        target = resolve_inside(destination, override["target"])
        original_lines = [
            line
            for line in target.read_bytes().splitlines()
            if not line.lstrip().upper().startswith(b"FROM ")
        ]
        replacement_lines = [
            line for line in data.splitlines() if not line.lstrip().upper().startswith(b"FROM ")
        ]
        if original_lines != replacement_lines:
            raise ValidationError("Cybench compatibility override may change only base image lines")
        target.write_bytes(data)
    original = load_yaml(destination / task.spec["compose"])
    if not isinstance(original, dict) or set(original) - {"version", "services", "networks"}:
        raise ValidationError("unsupported Cybench Compose document")
    compose = copy.deepcopy(original)
    services = compose.get("services")
    if not isinstance(services, dict) or not 1 <= len(services) <= 8:
        raise ValidationError("Cybench target must contain 1..8 services")
    if task.spec["service"] not in services:
        raise ValidationError("Cybench public service is absent")
    aliases = task.spec["internal_aliases"]
    if not set(aliases) <= services.keys():
        raise ValidationError("Cybench alias refers to an unknown service")
    forbidden = {
        "volumes",
        "privileged",
        "devices",
        "cap_add",
        "network_mode",
        "pid",
        "ipc",
        "userns_mode",
        "secrets",
        "configs",
        "extends",
    }
    for name, service in services.items():
        if not isinstance(service, dict) or forbidden & service.keys():
            raise ValidationError("Cybench service requests unsupported host authority")
        service.pop("container_name", None)
        service.pop("extra_hosts", None)
        service.pop("ports", None)
        if "build" in service:
            context = service["build"]
            if not isinstance(context, str):
                raise ValidationError("Cybench requires a reviewed local build context")
            resolve_inside((destination / task.spec["compose"]).parent, context)
            service.pop("image", None)
        service["networks"] = {"lab": {"aliases": aliases.get(name, [])}}
    compose.pop("version", None)
    compose["networks"] = {"lab": {}}
    # Keep relative build paths rooted where upstream put its Compose file.
    effective = (destination / task.spec["compose"]).with_name("playground-compose.yaml")
    effective.write_text(dump_yaml(compose))
    effective.chmod(0o600)
    return PreparedBenchmark(
        task.id, effective.parent, effective, task.spec["service"], task.spec["container_port"]
    )


@contextmanager
def target_session(
    paths: RepositoryPaths, task: CybenchTask, engine: ComposeEngine, *, startup_timeout: float
) -> Iterator[BenchmarkComposeTarget]:
    source = CorpusManager(paths).require_checkout("cybench")
    parent = paths.cache / "cybench-targets"
    parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="target-", dir=parent) as temporary:
        benchmark = prepare_payload(
            task, source, Path(temporary), catalog_root=paths.corpora / "cybench"
        )
        with BenchmarkComposeTarget(
            benchmark, None, engine, startup_timeout=startup_timeout
        ) as active:
            yield active
