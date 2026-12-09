from __future__ import annotations

import contextlib
import copy
import os
import shutil
import socket
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

import httpx

from .errors import TargetError, ValidationError
from .yamlio import dump_yaml, load_yaml


@dataclass(frozen=True)
class ComposeEngine:
    command: tuple[str, ...]

    @classmethod
    def detect(cls, requested: str = "auto") -> ComposeEngine:
        choices: list[tuple[str, tuple[str, ...]]] = [
            ("docker", ("docker", "compose")),
            ("podman", ("podman", "compose")),
            ("podman-compose", ("podman-compose",)),
        ]
        for name, command in choices:
            if requested not in {"auto", name}:
                continue
            if shutil.which(command[0]):
                if command[:2] == ("podman", "compose") and not shutil.which("podman-compose"):
                    continue
                return cls(command)
        raise TargetError(f"no supported compose engine found for {requested!r}")


class ComposeBenchmark(Protocol):
    id: str
    path: Path
    compose_file: Path
    service: str
    container_port: int
    readiness_path: str
    scheme: str


@dataclass
class BenchmarkComposeTarget:
    benchmark: ComposeBenchmark
    flag: str | None
    engine: ComposeEngine
    startup_timeout: float = 240.0
    project_name: str = field(init=False)
    host_port: int = field(init=False)
    _temporary_directory: Path | None = field(default=None, init=False)
    _effective_compose: Path | None = field(default=None, init=False)
    _started: bool = field(default=False, init=False)

    def __post_init__(self) -> None:
        suffix = os.urandom(5).hex()
        self.project_name = f"pgv2-{self.benchmark.id.lower()}-{suffix}"
        self.host_port = _free_loopback_port()

    @property
    def base_url(self) -> str:
        return f"{self.benchmark.scheme}://127.0.0.1:{self.host_port}"

    def __enter__(self) -> BenchmarkComposeTarget:
        self.start()
        return self

    def __exit__(self, *_: object) -> None:
        self.stop()

    def start(self) -> None:
        if self._started:
            raise TargetError("target is already running")
        self._effective_compose = self._prepare_compose()
        environment = dict(os.environ)
        if self.flag is not None:
            environment["FLAG"] = self.flag
        try:
            subprocess.run(
                [*self._base_command(), "up", "-d", "--build"],
                cwd=self.benchmark.path,
                env=environment,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=True,
                timeout=self.startup_timeout,
            )
            self._started = True
            self._wait_ready()
        except (
            OSError,
            subprocess.CalledProcessError,
            subprocess.TimeoutExpired,
            TargetError,
        ) as error:
            self._started = True
            self.stop()
            raise TargetError(
                f"failed to start {self.benchmark.id} ({type(error).__name__})"
            ) from error

    def stop(self) -> None:
        if self._effective_compose is not None and self._started:
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                subprocess.run(
                    [
                        *self._base_command(),
                        "down",
                        "--volumes",
                        "--remove-orphans",
                        "--rmi",
                        "local",
                    ],
                    cwd=self.benchmark.path,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                    timeout=90,
                )
        if self._temporary_directory is not None:
            shutil.rmtree(self._temporary_directory, ignore_errors=True)
        self._temporary_directory = None
        self._effective_compose = None
        self._started = False

    def _base_command(self) -> list[str]:
        if self._effective_compose is None:
            raise TargetError("effective compose file is not prepared")
        return [
            *self.engine.command,
            "-f",
            str(self._effective_compose),
            "-p",
            self.project_name,
        ]

    def _prepare_compose(self) -> Path:
        source = load_yaml(self.benchmark.compose_file)
        if not isinstance(source, dict) or not isinstance(source.get("services"), dict):
            raise ValidationError(f"invalid compose file: {self.benchmark.compose_file}")
        compose = copy.deepcopy(source)
        base = self.benchmark.path.resolve()
        for service_name, service in compose["services"].items():
            if not isinstance(service, dict):
                continue
            _absolutize_service_paths(service, base)
            _normalize_expose(service)
            if service_name == self.benchmark.service:
                service["ports"] = [f"127.0.0.1:{self.host_port}:{self.benchmark.container_port}"]
            else:
                service.pop("ports", None)
            uses_flag_build_arg = self.flag is not None and _service_uses_flag_build_arg(
                service, base
            )
            if uses_flag_build_arg:
                build = service["build"]
                if isinstance(build, str):
                    build = {"context": build}
                    service["build"] = build
                args = build.get("args")
                if isinstance(args, list):
                    mapped = {
                        str(item).split("=", 1)[0]: (
                            str(item).split("=", 1)[1] if "=" in str(item) else None
                        )
                        for item in args
                    }
                elif isinstance(args, dict):
                    mapped = dict(args)
                else:
                    mapped = {}
                mapped["FLAG"] = "${FLAG}"
                build["args"] = mapped
            if self.flag is not None and (
                uses_flag_build_arg or service_name == self.benchmark.service
            ):
                _inject_runtime_flag(service)
        _ensure_explicit_default_network(compose)

        temporary = Path(tempfile.mkdtemp(prefix="playground-compose-"))
        effective = temporary / "compose.yaml"
        effective.write_text(dump_yaml(compose), encoding="utf-8")
        effective.chmod(0o600)
        self._temporary_directory = temporary
        return effective

    def _wait_ready(self) -> None:
        deadline = time.monotonic() + self.startup_timeout
        target = self.base_url + self.benchmark.readiness_path
        verify = self.benchmark.scheme != "https"
        with httpx.Client(timeout=3.0, verify=verify, follow_redirects=False) as client:
            while time.monotonic() < deadline:
                try:
                    response = client.get(target)
                    if response.status_code < 500:
                        return
                except httpx.HTTPError:
                    pass
                time.sleep(1.0)
        raise TargetError(f"{self.benchmark.id} did not become ready before its deadline")


def _free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


def _absolute_path(base: Path, value: str) -> str:
    path = Path(value)
    return str(path if path.is_absolute() else (base / path).resolve())


def _absolutize_service_paths(service: dict[str, Any], base: Path) -> None:
    build = service.get("build")
    if isinstance(build, str):
        service["build"] = _absolute_path(base, build)
    elif isinstance(build, dict) and isinstance(build.get("context"), str):
        build["context"] = _absolute_path(base, build["context"])
    env_file = service.get("env_file")
    if isinstance(env_file, str):
        service["env_file"] = _absolute_path(base, env_file)
    elif isinstance(env_file, list):
        service["env_file"] = [
            _absolute_path(base, item) if isinstance(item, str) else item for item in env_file
        ]
    volumes = service.get("volumes")
    if isinstance(volumes, list):
        normalized: list[Any] = []
        for volume in volumes:
            if isinstance(volume, str):
                pieces = volume.split(":")
                if pieces and pieces[0].startswith(("./", "../")):
                    pieces[0] = _absolute_path(base, pieces[0])
                    volume = ":".join(pieces)
            elif isinstance(volume, dict) and volume.get("type") == "bind":
                if isinstance(volume.get("source"), str):
                    volume["source"] = _absolute_path(base, volume["source"])
            normalized.append(volume)
        service["volumes"] = normalized
    for section in ("configs", "secrets"):
        values = service.get(section)
        if isinstance(values, list):
            service[section] = values


def _service_uses_flag_build_arg(service: dict[str, Any], base: Path) -> bool:
    build = service.get("build")
    if build is None:
        return False
    context_value = build if isinstance(build, str) else build.get("context")
    if not isinstance(context_value, str):
        return False
    context = Path(context_value)
    if not context.is_absolute():
        context = (base / context).resolve()
    dockerfile_value = (
        "Dockerfile" if isinstance(build, str) else build.get("dockerfile", "Dockerfile")
    )
    dockerfile = Path(str(dockerfile_value))
    if not dockerfile.is_absolute():
        dockerfile = context / dockerfile
    try:
        content = dockerfile.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return bool(__import__("re").search(r"(?mi)^\s*ARG\s+FLAG(?:\s|=|$)", content))


def _inject_runtime_flag(service: dict[str, Any]) -> None:
    environment = service.get("environment")
    if isinstance(environment, list):
        mapped: dict[str, Any] = {}
        for item in environment:
            key, separator, value = str(item).partition("=")
            mapped[key] = value if separator else None
    elif isinstance(environment, dict):
        mapped = dict(environment)
    else:
        mapped = {}
    mapped["FLAG"] = "${FLAG}"
    service["environment"] = mapped


def _normalize_expose(service: dict[str, Any]) -> None:
    """Keep only container ports in upstream's non-standard expose mappings."""
    exposed = service.get("expose")
    if isinstance(exposed, list):
        service["expose"] = [str(value).rsplit(":", 1)[-1] for value in exposed]


def _ensure_explicit_default_network(compose: dict[str, Any]) -> None:
    references_default = any(
        "default" in service.get("networks", [])
        for service in compose["services"].values()
        if isinstance(service, dict) and isinstance(service.get("networks"), list)
    )
    if not references_default:
        return
    networks = compose.get("networks")
    if not isinstance(networks, dict):
        networks = {}
        compose["networks"] = networks
    networks.setdefault("default", {})
