from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .errors import ValidationError


@dataclass(frozen=True)
class RepositoryPaths:
    root: Path

    @property
    def projects(self) -> Path:
        return self.root / "projects"

    @property
    def evals(self) -> Path:
        return self.root / "evals"

    @property
    def schemas(self) -> Path:
        return self.evals / "schemas"

    @property
    def suites(self) -> Path:
        return self.evals / "suites" / "contractor-v2"

    @property
    def corpora(self) -> Path:
        return self.evals / "corpora"

    @property
    def cache(self) -> Path:
        return self.root / ".cache"

    @property
    def results(self) -> Path:
        return self.root / "results"


def discover_repository(start: Path | None = None) -> RepositoryPaths:
    candidate = (start or Path.cwd()).resolve()
    if candidate.is_file():
        candidate = candidate.parent
    for parent in (candidate, *candidate.parents):
        if (parent / "evals" / "pyproject.toml").is_file() and (parent / "README.md").is_file():
            return RepositoryPaths(parent)
    raise ValidationError(f"playground-v2 repository not found from {candidate}")


def resolve_inside(base: Path, relative: str, *, must_exist: bool = True) -> Path:
    value = Path(relative)
    if value.is_absolute():
        raise ValidationError(f"absolute repository path is forbidden: {relative}")
    resolved = (base / value).resolve()
    try:
        resolved.relative_to(base.resolve())
    except ValueError as error:
        raise ValidationError(f"path escapes {base}: {relative}") from error
    if must_exist and not resolved.exists():
        raise ValidationError(f"referenced path does not exist: {resolved}")
    return resolved
