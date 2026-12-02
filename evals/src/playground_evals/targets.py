from __future__ import annotations

import os
import re
import subprocess
import time
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from .catalog import Project
from .compose import ComposeEngine
from .errors import TargetError, ValidationError
from .paths import RepositoryPaths, resolve_inside
from .yamlio import load_yaml


@dataclass
class ComposeTarget:
    manifest_path: Path
    data: dict[str, Any]
    engine: ComposeEngine
    startup_timeout: float = 240.0
    project_name: str = field(init=False)
    base_url: str | None = field(default=None, init=False)
    _started: bool = field(default=False, init=False)

    def __post_init__(self) -> None:
        target_id = str(self.data["id"])
        suffix = os.urandom(5).hex()
        self.project_name = f"pgv2-{target_id}-{suffix}"

    @property
    def compose_file(self) -> Path:
        value = self.data.get("compose")
        if not isinstance(value, str):
            raise ValidationError(f"target has no compose path: {self.manifest_path}")
        return resolve_inside(self.manifest_path.parent, value)

    def __enter__(self) -> ComposeTarget:
        self.start()
        return self

    def __exit__(self, *_: object) -> None:
        self.stop()

    def start(self) -> None:
        try:
            subprocess.run(
                [*self._command(), "up", "-d", "--build"],
                cwd=self.manifest_path.parent,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=True,
                timeout=self.startup_timeout,
            )
            self._started = True
            port = self._published_port()
            scheme = str(self.data.get("scheme", "http"))
            self.base_url = f"{scheme}://127.0.0.1:{port}"
            self._wait_ready()
            self._setup()
        except (
            OSError,
            subprocess.CalledProcessError,
            subprocess.TimeoutExpired,
            TargetError,
            ValidationError,
        ) as error:
            self._started = True
            self.stop()
            raise TargetError(
                f"failed to start target {self.data.get('id')} ({type(error).__name__})"
            ) from error

    def stop(self) -> None:
        if self._started:
            with suppress(OSError, subprocess.TimeoutExpired):
                subprocess.run(
                    [
                        *self._command(),
                        "down",
                        "--volumes",
                        "--remove-orphans",
                        "--rmi",
                        "local",
                    ],
                    cwd=self.manifest_path.parent,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                    timeout=90,
                )
        self._started = False
        self.base_url = None

    def _command(self) -> list[str]:
        return [
            *self.engine.command,
            "-f",
            str(self.compose_file),
            "-p",
            self.project_name,
        ]

    def _published_port(self) -> int:
        service = str(self.data["public_service"])
        container_port = int(self.data["container_port"])
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            result = subprocess.run(
                [*self._command(), "port", service, str(container_port)],
                cwd=self.manifest_path.parent,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                check=False,
            )
            # Docker Compose returns host:port; podman-compose returns just port.
            match = re.search(r"(?:^|:)(\d+)\s*$", result.stdout)
            if result.returncode == 0 and match:
                return int(match.group(1))
            time.sleep(0.5)
        raise TargetError(f"target {self.data['id']} did not publish its HTTP port")

    def _wait_ready(self) -> None:
        if self.base_url is None:
            raise TargetError("target URL is unavailable")
        readiness = self.data.get("readiness", {})
        path = str(readiness.get("path", "/"))
        accepted = {int(value) for value in readiness.get("accepted_statuses", [200])}
        deadline = time.monotonic() + self.startup_timeout
        verify = not self.base_url.startswith("https://")
        with httpx.Client(timeout=3, follow_redirects=False, verify=verify) as client:
            while time.monotonic() < deadline:
                try:
                    if client.get(self.base_url + path).status_code in accepted:
                        return
                except httpx.HTTPError:
                    pass
                time.sleep(1)
        raise TargetError(f"target {self.data['id']} did not become ready")

    def _setup(self) -> None:
        if self.base_url is None:
            return
        with httpx.Client(timeout=15, follow_redirects=False) as client:
            for request in self.data.get("setup", []):
                if not isinstance(request, dict):
                    raise ValidationError(f"invalid setup request in {self.manifest_path}")
                response = client.request(
                    str(request.get("method", "GET")), self.base_url + str(request["path"])
                )
                if response.status_code >= 500:
                    raise TargetError(
                        f"target {self.data['id']} setup returned HTTP {response.status_code}"
                    )


def project_target(
    paths: RepositoryPaths,
    project: Project,
    *,
    engine: str = "auto",
    startup_timeout: float = 240.0,
) -> ComposeTarget:
    reference = project.data.get("target")
    if not isinstance(reference, str):
        raise ValidationError(f"project {project.id} has no live target")
    manifest = resolve_inside(paths.root, reference)
    data = load_yaml(manifest)
    if not isinstance(data, dict) or data.get("schema_version") != "playground.target/v1":
        raise ValidationError(f"invalid target manifest: {manifest}")
    if data.get("driver") != "compose":
        raise ValidationError(f"unsupported target driver: {data.get('driver')}")
    return ComposeTarget(
        manifest,
        data,
        ComposeEngine.detect(engine),
        startup_timeout=startup_timeout,
    )
