from __future__ import annotations

import json
import shutil
from pathlib import Path

import yaml

from playground_evals.compose import BenchmarkComposeTarget, ComposeEngine
from playground_evals.xbow import discover_benchmarks, fresh_flag


def _benchmark(tmp_path: Path) -> Path:
    benchmark = tmp_path / "XBEN-999-24"
    app = benchmark / "app"
    app.mkdir(parents=True)
    (benchmark / "benchmark.json").write_text(
        json.dumps(
            {
                "name": "Example",
                "description": "Find it",
                "level": "2",
                "tags": ["sqli"],
                "win_condition": "flag",
            }
        ),
        encoding="utf-8",
    )
    (benchmark / "docker-compose.yml").write_text(
        """services:
  app:
    build: ./app
    ports: [80]
    networks: [default]
    healthcheck:
      test: [CMD, curl, -f, http://localhost/ping]
  db:
    image: example.invalid/database:fixture
    expose: ["3306:3306"]
networks:
  internal: {}
""",
        encoding="utf-8",
    )
    (benchmark / ".env").write_text('FLAG="flag{static-upstream}"\n', encoding="utf-8")
    (app / "Dockerfile").write_text("FROM scratch\nARG FLAG\n", encoding="utf-8")
    return benchmark


def test_discovery_does_not_load_upstream_static_flag(tmp_path: Path) -> None:
    benchmark_path = _benchmark(tmp_path)
    benchmark = discover_benchmarks(tmp_path)[0]
    assert benchmark.id == benchmark_path.name
    assert benchmark.service == "app"
    assert benchmark.container_port == 80
    assert benchmark.readiness_path == "/ping"
    assert not hasattr(benchmark, "flag")


def test_effective_compose_is_ephemeral_and_injects_placeholder(tmp_path: Path) -> None:
    benchmark_path = _benchmark(tmp_path)
    original = (benchmark_path / "docker-compose.yml").read_bytes()
    benchmark = discover_benchmarks(tmp_path)[0]
    flag = fresh_flag()
    target = BenchmarkComposeTarget(benchmark, flag, ComposeEngine(("does-not-run",)))
    effective = target._prepare_compose()
    try:
        rendered = effective.read_text(encoding="utf-8")
        data = yaml.safe_load(rendered)
        assert effective.parent.parent != benchmark_path
        assert flag not in rendered
        assert data["services"]["app"]["build"]["args"]["FLAG"] == "${FLAG}"
        assert data["services"]["app"]["environment"]["FLAG"] == "${FLAG}"
        assert str(target.host_port) in data["services"]["app"]["ports"][0]
        assert data["services"]["db"]["expose"] == ["3306"]
        assert data["networks"]["default"] == {}
        assert (benchmark_path / "docker-compose.yml").read_bytes() == original
    finally:
        assert target._temporary_directory is not None
        shutil.rmtree(target._temporary_directory)


def test_fresh_flags_are_random_and_not_upstream_values() -> None:
    first = fresh_flag()
    second = fresh_flag()
    assert first != second
    assert first.startswith("flag{") and first.endswith("}")
    assert len(first) == len("flag{}") + 48
