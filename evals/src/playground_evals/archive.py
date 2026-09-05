from __future__ import annotations

import fnmatch
import hashlib
import io
import stat
import zipfile
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from .errors import ValidationError

DEFAULT_EXCLUDES = (
    ".git",
    ".git/**",
    ".hg",
    ".hg/**",
    ".svn",
    ".svn/**",
    ".DS_Store",
    "**/.DS_Store",
    "__pycache__",
    "**/__pycache__/**",
    ".pytest_cache",
    "**/.pytest_cache/**",
    ".ruff_cache",
    "**/.ruff_cache/**",
    ".mypy_cache",
    "**/.mypy_cache/**",
    ".venv",
    ".venv/**",
    "node_modules",
    "node_modules/**",
    "target",
    "target/**",
    "dist",
    "dist/**",
    "build",
    "build/**",
    ".playground-source",
    "**/.playground-source",
)
MAX_SOURCE_ARCHIVE_BYTES = 16 * 1024 * 1024
MAX_SOURCE_FILE_BYTES = 16 * 1024 * 1024


@dataclass(frozen=True)
class SourceArchive:
    data: bytes
    sha256: str
    files: int


def _matches(relative: PurePosixPath, patterns: Iterable[str]) -> bool:
    text = relative.as_posix()
    return any(
        relative.match(pattern)
        or fnmatch.fnmatchcase(text, pattern)
        or (pattern.endswith("/**") and text == pattern[:-3])
        for pattern in patterns
    )


def iter_source_files(root: Path, excludes: Iterable[str] = ()) -> list[tuple[Path, str]]:
    resolved = root.resolve()
    if not resolved.is_dir():
        raise ValidationError(f"source root is not a directory: {root}")
    patterns = (*DEFAULT_EXCLUDES, *tuple(excludes))
    result: list[tuple[Path, str]] = []
    for path in sorted(resolved.rglob("*"), key=lambda item: item.as_posix()):
        relative = path.relative_to(resolved)
        posix = PurePosixPath(relative.as_posix())
        if _matches(posix, patterns):
            continue
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode):
            raise ValidationError(f"source contains a symbolic link: {relative}")
        if path.is_dir():
            continue
        if not stat.S_ISREG(info.st_mode):
            raise ValidationError(f"source contains a non-regular file: {relative}")
        if info.st_size > MAX_SOURCE_FILE_BYTES:
            raise ValidationError(f"source file exceeds 16 MiB: {relative}")
        result.append((path, posix.as_posix()))
    if not result:
        raise ValidationError(f"source root contains no packageable files: {root}")
    return result


def build_source_archive(root: Path, excludes: Iterable[str] = ()) -> SourceArchive:
    files = iter_source_files(root, excludes)
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as writer:
        for path, relative in files:
            header = zipfile.ZipInfo(relative, date_time=(2026, 1, 1, 0, 0, 0))
            header.compress_type = zipfile.ZIP_DEFLATED
            header.create_system = 3
            executable = bool(path.stat().st_mode & stat.S_IXUSR)
            header.external_attr = ((0o755 if executable else 0o644) & 0xFFFF) << 16
            with path.open("rb") as source, writer.open(header, "w") as target:
                while chunk := source.read(1024 * 1024):
                    target.write(chunk)
            if output.tell() > MAX_SOURCE_ARCHIVE_BYTES:
                raise ValidationError("source archive exceeds Contractor's 16 MiB artifact limit")
    data = output.getvalue()
    if len(data) > MAX_SOURCE_ARCHIVE_BYTES:
        raise ValidationError("source archive exceeds Contractor's 16 MiB artifact limit")
    return SourceArchive(data=data, sha256=hashlib.sha256(data).hexdigest(), files=len(files))


def archive_file_names(data: bytes) -> list[str]:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return sorted(archive.namelist())


def safe_output_path(root: Path, relative: PurePosixPath) -> Path:
    if (
        relative.is_absolute()
        or not relative.parts
        or any(part in {"", ".", ".."} for part in relative.parts)
    ):
        raise ValidationError(f"unsafe archive member: {relative}")
    target = (root / Path(*relative.parts)).resolve()
    try:
        target.relative_to(root.resolve())
    except ValueError as error:
        raise ValidationError(f"archive member escapes extraction root: {relative}") from error
    return target


def strip_archive_path(name: str, components: int) -> PurePosixPath | None:
    path = PurePosixPath(name)
    if path.is_absolute() or any(part == ".." for part in path.parts):
        raise ValidationError(f"unsafe archive member: {name}")
    parts = [part for part in path.parts if part not in {"", "."}]
    if len(parts) <= components:
        return None
    return PurePosixPath(*parts[components:])
