from __future__ import annotations

import subprocess
import zipfile
from pathlib import Path

import pytest

from playground_evals.corpora import CorpusManager, _extract_archive
from playground_evals.errors import ValidationError
from playground_evals.paths import RepositoryPaths


def test_safe_archive_extraction_strips_one_root(tmp_path: Path) -> None:
    archive = tmp_path / "source.zip"
    with zipfile.ZipFile(archive, "w") as writer:
        writer.writestr("project/app.py", "print('ok')\n")
        writer.writestr("project/lib/module.py", "value = 1\n")
    destination = tmp_path / "output"
    destination.mkdir()
    _extract_archive(archive, destination, archive_format="zip", strip_components=1)
    assert (destination / "app.py").read_text(encoding="utf-8") == "print('ok')\n"
    assert (destination / "lib" / "module.py").is_file()


def test_safe_archive_extraction_rejects_traversal(tmp_path: Path) -> None:
    archive = tmp_path / "source.zip"
    with zipfile.ZipFile(archive, "w") as writer:
        writer.writestr("project/../../outside", "bad")
    destination = tmp_path / "output"
    destination.mkdir()
    with pytest.raises(ValidationError, match="unsafe archive member"):
        _extract_archive(archive, destination, archive_format="zip", strip_components=1)
    assert not (tmp_path / "outside").exists()


def test_corpus_fetch_checks_out_only_requested_pinned_path(tmp_path: Path) -> None:
    origin = tmp_path / "origin"
    subprocess.run(["git", "init", "-q", "-b", "main", str(origin)], check=True)
    (origin / "benchmarks" / "wanted").mkdir(parents=True)
    (origin / "benchmarks" / "other").mkdir(parents=True)
    (origin / "benchmarks" / "wanted" / "file.txt").write_text("wanted", encoding="utf-8")
    (origin / "benchmarks" / "other" / "file.txt").write_text("other", encoding="utf-8")
    subprocess.run(["git", "-C", str(origin), "add", "."], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(origin),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-qm",
            "fixture",
        ],
        check=True,
    )
    revision = subprocess.run(
        ["git", "-C", str(origin), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    repository = tmp_path / "playground"
    lock = repository / "evals" / "corpora" / "corpora.lock.yaml"
    lock.parent.mkdir(parents=True)
    lock.write_text(
        "schema_version: playground.corpora-lock/v1\n"
        "corpora:\n"
        "  fixture:\n"
        f"    url: {origin.as_uri()}\n"
        f"    revision: {revision}\n"
        "    sparse_root: benchmarks\n",
        encoding="utf-8",
    )
    manager = CorpusManager(RepositoryPaths(repository))
    checkout = manager.fetch("fixture", ["benchmarks/wanted/file.txt"])
    assert (checkout / "benchmarks" / "wanted" / "file.txt").is_file()
    assert not (checkout / "benchmarks" / "other" / "file.txt").exists()
