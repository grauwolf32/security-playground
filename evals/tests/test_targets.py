from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from playground_evals.compose import ComposeEngine
from playground_evals.targets import ComposeTarget


@pytest.mark.parametrize("output", ["33319\n", "127.0.0.1:33319\n", "[::1]:33319\n"])
def test_compose_target_accepts_published_port_formats(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, output: str
) -> None:
    manifest = tmp_path / "target.yaml"
    manifest.write_text("")
    compose = tmp_path / "compose.yaml"
    compose.write_text("")
    target = ComposeTarget(
        manifest,
        {
            "id": "fixture",
            "compose": "compose.yaml",
            "public_service": "web",
            "container_port": 5000,
        },
        ComposeEngine(("podman-compose",)),
    )

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        assert command == [
            "podman-compose",
            "-f",
            str(compose),
            "-p",
            target.project_name,
            "port",
            "web",
            "5000",
        ]
        return subprocess.CompletedProcess(command, 0, stdout=output)

    monkeypatch.setattr(subprocess, "run", run)
    assert target._published_port() == 33319
