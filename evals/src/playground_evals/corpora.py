from __future__ import annotations

import hashlib
import os
import shutil
import stat
import subprocess
import tarfile
import tempfile
import zipfile
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from .archive import safe_output_path, strip_archive_path
from .catalog import Project
from .errors import ValidationError
from .paths import RepositoryPaths
from .yamlio import load_yaml

MAX_EXTRACTED_BYTES = 512 * 1024 * 1024
MAX_EXTRACTED_FILES = 50_000


class CorpusManager:
    def __init__(self, paths: RepositoryPaths):
        self.paths = paths
        lock = load_yaml(paths.corpora / "corpora.lock.yaml")
        if not isinstance(lock, dict) or not isinstance(lock.get("corpora"), dict):
            raise ValidationError("invalid corpora lock")
        self.lock: dict[str, dict[str, Any]] = lock["corpora"]

    def spec(self, name: str) -> dict[str, Any]:
        try:
            return dict(self.lock[name])
        except KeyError as error:
            raise ValidationError(f"unknown corpus: {name}") from error

    def checkout(self, name: str) -> Path:
        return self.paths.cache / "corpora" / name

    def fetch(self, name: str, sparse_paths: Iterable[str]) -> Path:
        spec = self.spec(name)
        checkout = self.checkout(name)
        checkout.parent.mkdir(parents=True, exist_ok=True)
        requested = sorted({str(Path(path).as_posix()).lstrip("/") for path in sparse_paths})
        if not requested:
            requested = [str(spec["sparse_root"])]
        if not (checkout / ".git").is_dir():
            self._run(
                [
                    "git",
                    "clone",
                    "--filter=blob:none",
                    "--no-checkout",
                    str(spec["url"]),
                    str(checkout),
                ]
            )
        self._run(["git", "remote", "set-url", "origin", str(spec["url"])], cwd=checkout)
        self._run(["git", "sparse-checkout", "init", "--no-cone"], cwd=checkout)
        self._run(["git", "fetch", "--depth=1", "origin", str(spec["revision"])], cwd=checkout)
        patterns = [self._sparse_pattern(checkout, path) for path in requested]
        self._run(["git", "sparse-checkout", "set", "--no-cone", *patterns], cwd=checkout)
        self._run(["git", "checkout", "--detach", "FETCH_HEAD"], cwd=checkout)
        actual = self._run(["git", "rev-parse", "HEAD"], cwd=checkout, capture=True).strip()
        if actual != spec["revision"]:
            raise ValidationError(
                f"corpus {name} resolved to {actual}, expected {spec['revision']}"
            )
        self._require_clean_checkout(name, checkout)
        for relative in requested:
            if not (checkout / relative).exists():
                raise ValidationError(f"corpus {name} has no pinned path {relative}")
        return checkout

    def _sparse_pattern(self, checkout: Path, relative: str) -> str:
        if relative == ".":
            return "/*"
        object_type = self._run(
            ["git", "cat-file", "-t", f"FETCH_HEAD:{relative}"],
            cwd=checkout,
            capture=True,
        ).strip()
        literal = "".join("\\" + char if char in "\\*?[]" else char for char in relative)
        if object_type == "blob":
            return f"/{literal}"
        if object_type == "tree":
            return f"/{literal.rstrip('/')}/"
        raise ValidationError(f"pinned corpus path has unsupported Git type: {relative}")

    def require_checkout(self, name: str, required_path: str | None = None) -> Path:
        checkout = self.checkout(name)
        spec = self.spec(name)
        if not (checkout / ".git").is_dir():
            raise ValidationError(
                f"corpus {name} is not materialized; run 'playground-eval corpus fetch {name}'"
            )
        actual = self._run(["git", "rev-parse", "HEAD"], cwd=checkout, capture=True).strip()
        if actual != spec["revision"]:
            raise ValidationError(
                f"corpus {name} checkout is {actual}, expected pinned {spec['revision']}"
            )
        self._require_clean_checkout(name, checkout)
        if required_path and not (checkout / required_path).is_file():
            raise ValidationError(
                f"corpus path {required_path} is missing; fetch the project or subset first"
            )
        return checkout

    def _require_clean_checkout(self, name: str, checkout: Path) -> None:
        status = self._run(
            ["git", "status", "--porcelain", "--untracked-files=no"],
            cwd=checkout,
            capture=True,
        ).strip()
        if status:
            raise ValidationError(f"corpus {name} checkout has modified tracked files")

    @staticmethod
    def _run(command: list[str], *, cwd: Path | None = None, capture: bool = False) -> str:
        try:
            completed = subprocess.run(
                command,
                cwd=cwd,
                check=True,
                text=True,
                stdout=subprocess.PIPE if capture else None,
                stderr=subprocess.PIPE if capture else None,
            )
        except (OSError, subprocess.CalledProcessError) as error:
            detail = ""
            if isinstance(error, subprocess.CalledProcessError) and error.stderr:
                detail = f": {error.stderr.strip()}"
            raise ValidationError(f"command failed: {' '.join(command)}{detail}") from error
        return completed.stdout or ""


def source_sparse_path(project: Project) -> tuple[str, str] | None:
    source = project.source
    if source.get("kind") != "corpus-archive":
        return None
    return str(source["corpus"]), str(source["path"])


def materialize_project_source(project: Project, manager: CorpusManager) -> Path:
    source = project.source
    if source.get("kind") == "directory":
        path = (project.directory / str(source["path"])).resolve()
        if not path.is_dir():
            raise ValidationError(f"source directory is missing for {project.id}: {path}")
        return path
    if source.get("kind") == "git-repository":
        return _materialize_git_repository(project, manager)
    if source.get("kind") != "corpus-archive":
        raise ValidationError(f"unsupported source kind for {project.id}: {source.get('kind')}")

    corpus_name = str(source["corpus"])
    relative = str(source["path"])
    checkout = manager.require_checkout(corpus_name, relative)
    archive = checkout / relative
    spec = manager.spec(corpus_name)
    cache_key = hashlib.sha256(
        f"{spec['revision']}\0{relative}\0{source['archive']}".encode()
    ).hexdigest()[:20]
    destination = manager.paths.cache / "sources" / project.id / cache_key
    marker = destination / ".playground-source"
    if marker.is_file():
        return destination

    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix=f".{cache_key}-", dir=destination.parent))
    try:
        archive_spec = source["archive"]
        _extract_archive(
            archive,
            temporary,
            archive_format=str(archive_spec["format"]),
            strip_components=int(archive_spec["strip_components"]),
        )
        marker_path = temporary / ".playground-source"
        marker_path.write_text(f"{corpus_name} {spec['revision']} {relative}\n", encoding="utf-8")
        if destination.exists():
            shutil.rmtree(destination)
        os.replace(temporary, destination)
    except Exception:
        shutil.rmtree(temporary, ignore_errors=True)
        raise
    return destination


_ROOT_SUPPORT_FILES = (
    "/README",
    "/README.md",
    "/README.rst",
    "/Cargo.toml",
    "/go.mod",
    "/package.json",
    "/pom.xml",
    "/pyproject.toml",
    "/requirements.txt",
)


def _materialize_git_repository(project: Project, manager: CorpusManager) -> Path:
    """Materialize one immutable Git source projection without retaining .git.

    VulnGym pins the vulnerable revision per advisory.  ``sparse_paths`` is an
    evaluator-owned projection used to keep Contractor's source artifact below
    its 16 MiB limit; it is never copied into the uploaded workspace as data.
    """

    source = project.source
    url = str(source["url"])
    revision = str(source["revision"])
    sparse_paths = _normalized_sparse_paths(source.get("sparse_paths", []))
    cache_material = "\0".join(
        ("git-source-projection/v1", url, revision, *sparse_paths)
    ).encode()
    cache_key = hashlib.sha256(cache_material).hexdigest()[:20]
    destination = manager.paths.cache / "sources" / "git" / cache_key
    marker = destination / ".playground-source"
    if marker.is_file():
        return destination

    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix=f".{cache_key}-", dir=destination.parent))
    checkout = temporary / "source"
    try:
        manager._run(["git", "init", "-q", str(checkout)])
        manager._run(["git", "remote", "add", "origin", url], cwd=checkout)
        if sparse_paths:
            manager._run(["git", "sparse-checkout", "init", "--no-cone"], cwd=checkout)
            manager._run(
                [
                    "git",
                    "sparse-checkout",
                    "set",
                    "--no-cone",
                    *sorted({*sparse_paths, *_ROOT_SUPPORT_FILES}),
                ],
                cwd=checkout,
            )
        manager._run(
            ["git", "fetch", "--depth=1", "--filter=blob:none", "origin", revision],
            cwd=checkout,
        )
        manager._run(["git", "checkout", "--detach", "FETCH_HEAD"], cwd=checkout)
        actual = manager._run(["git", "rev-parse", "HEAD"], cwd=checkout, capture=True).strip()
        if actual != revision:
            raise ValidationError(
                f"project {project.id} resolved source to {actual}, expected {revision}"
            )
        missing = [path for path in sparse_paths if not (checkout / path).is_file()]
        if missing:
            preview = ", ".join(missing[:5])
            raise ValidationError(
                f"project {project.id} has missing pinned source paths: {preview}"
            )
        shutil.rmtree(checkout / ".git")
        (checkout / ".playground-source").write_text(
            f"{url} {revision}\n", encoding="utf-8"
        )
        if destination.exists():
            shutil.rmtree(destination)
        os.replace(checkout, destination)
    except Exception:
        shutil.rmtree(temporary, ignore_errors=True)
        raise
    shutil.rmtree(temporary, ignore_errors=True)
    return destination


def _normalized_sparse_paths(value: Any) -> list[str]:
    if not isinstance(value, list):
        raise ValidationError("git-repository sparse_paths must be a list")
    result: list[str] = []
    for raw in value:
        path = Path(str(raw))
        if (
            path.is_absolute()
            or not path.parts
            or any(part in {"", ".", ".."} for part in path.parts)
        ):
            raise ValidationError(f"unsafe git sparse path: {raw}")
        result.append(path.as_posix())
    return sorted(set(result))


def _extract_archive(
    archive: Path,
    destination: Path,
    *,
    archive_format: str,
    strip_components: int,
) -> None:
    if archive_format == "zip":
        _extract_zip(archive, destination, strip_components)
    elif archive_format == "tar.gz":
        _extract_tar(archive, destination, strip_components)
    else:
        raise ValidationError(f"unsupported archive format: {archive_format}")


def _extract_zip(archive_path: Path, destination: Path, strip_components: int) -> None:
    total = 0
    files = 0
    with zipfile.ZipFile(archive_path) as archive:
        for member in archive.infolist():
            relative = strip_archive_path(member.filename, strip_components)
            if relative is None:
                continue
            unix_mode = member.external_attr >> 16
            if stat.S_ISLNK(unix_mode):
                raise ValidationError(f"archive contains a symbolic link: {member.filename}")
            target = safe_output_path(destination, relative)
            if member.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            total += member.file_size
            files += 1
            _check_extract_bounds(files, total)
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(member) as source, target.open("wb") as output:
                shutil.copyfileobj(source, output, length=1024 * 1024)
            target.chmod(0o755 if unix_mode & 0o111 else 0o644)


def _extract_tar(archive_path: Path, destination: Path, strip_components: int) -> None:
    total = 0
    files = 0
    with tarfile.open(archive_path, "r:gz") as archive:
        for member in archive:
            relative = strip_archive_path(member.name, strip_components)
            if relative is None:
                continue
            if member.isdir():
                safe_output_path(destination, relative).mkdir(parents=True, exist_ok=True)
                continue
            if not member.isfile():
                raise ValidationError(f"archive contains a non-regular entry: {member.name}")
            total += member.size
            files += 1
            _check_extract_bounds(files, total)
            source = archive.extractfile(member)
            if source is None:
                raise ValidationError(f"cannot read archive member: {member.name}")
            target = safe_output_path(destination, relative)
            target.parent.mkdir(parents=True, exist_ok=True)
            with source, target.open("wb") as output:
                shutil.copyfileobj(source, output, length=1024 * 1024)
            target.chmod(0o755 if member.mode & 0o111 else 0o644)


def _check_extract_bounds(files: int, size: int) -> None:
    if files > MAX_EXTRACTED_FILES or size > MAX_EXTRACTED_BYTES:
        raise ValidationError("source archive exceeds safe extraction bounds")
