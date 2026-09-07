#!/usr/bin/env python3
"""Normalize human-verified VulnGym records into playground project bundles."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

import yaml

REPOSITORY = Path(__file__).resolve().parents[2]
LINE_RANGE = re.compile(r"^(?P<start>[1-9][0-9]*)(?:-(?P<end>[1-9][0-9]*))?$")
LANGUAGES = {
    ".go": "go",
    ".ini": "ini",
    ".js": "javascript",
    ".jsx": "javascript",
    ".py": "python",
    ".sh": "shell",
    ".svelte": "svelte",
    ".swift": "swift",
    ".ts": "typescript",
    ".vue": "vue",
    ".yaml": "yaml",
    ".yml": "yaml",
}
ANNOTATABLE = {".go", ".js", ".jsx", ".py", ".sh", ".swift", ".ts"}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--upstream", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--write", action="store_true")
    mode.add_argument("--check", action="store_true")
    parser.add_argument("--force", action="store_true")
    arguments = parser.parse_args()

    upstream = arguments.upstream.resolve()
    revision = _git(upstream, "rev-parse", "HEAD")
    expected_revision = _pinned_revision("vulngym")
    if revision != expected_revision:
        raise SystemExit(f"VulnGym checkout is {revision}, expected {expected_revision}")

    entries = _json_lines(upstream / "data" / "entries.jsonl")
    reports = {
        str(row["report_id"]): row
        for row in _json_lines(upstream / "data" / "reports.jsonl")
    }
    verified = [row for row in entries if row.get("verify") == 1]
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for entry in verified:
        grouped[str(entry["report_id"])].append(entry)

    rendered: dict[Path, str] = {}
    for report_id, report_entries in sorted(grouped.items()):
        report = reports.get(report_id)
        if report is None:
            raise SystemExit(f"missing report row for {report_id}")
        project_id = f"vulngym-{report_id.lower()}"
        directory = REPOSITORY / "projects" / project_id
        project, cases = _project_bundle(
            project_id,
            report,
            sorted(report_entries, key=lambda item: str(item["entry_id"])),
            revision,
        )
        rendered[directory / "project.yaml"] = _dump(project)
        rendered[directory / "cases" / "trace.yaml"] = _dump(cases)

    differences = [path for path, content in rendered.items() if _read(path) != content]
    if arguments.check:
        if differences:
            for path in differences[:20]:
                print(path.relative_to(REPOSITORY))
            raise SystemExit(f"{len(differences)} generated VulnGym files differ")
    else:
        existing = [path for path in differences if path.exists()]
        if existing and not arguments.force:
            raise SystemExit("generated files exist; pass --force to replace managed VulnGym data")
        for path, content in rendered.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")

    print(f"VulnGym: {len(grouped)} projects, {len(verified)} verified trace cases")
    return 0


def _project_bundle(
    project_id: str,
    report: dict[str, Any],
    entries: list[dict[str, Any]],
    dataset_revision: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    first = entries[0]
    _require_same_source(entries)
    source_paths = sorted(
        {
            str(location["file"]).lstrip("/")
            for entry in entries
            for location in _all_locations(entry)
        }
    )
    language = _dominant_language(source_paths)
    vuln_ids = _ordered_unique(
        str(value) for entry in entries for value in entry.get("vuln_ids", [])
    )
    project = {
        "schema_version": "playground.project/v1",
        "id": project_id,
        "name": f"VulnGym {first['report_id']}",
        "description": (
            f"Human-verified VulnGym trace case for {first['project']} at an immutable "
            "vulnerable revision."
        ),
        "source": {
            "kind": "git-repository",
            "url": str(first["repo_url"]),
            "revision": str(first["commit"]),
            "sparse_paths": source_paths,
        },
        "metadata": {
            "language": language,
            "framework": "upstream-project",
            "benchmark": "vulngym",
            "advisory": str(first["report_id"]),
            "vulnerability_ids": vuln_ids,
            "upstream_project": str(first["project"]),
            "repo_url": str(first["repo_url"]),
            "commit_sha": str(first["commit"]),
            "verified_entries": len(entries),
        },
        "cases": {"trace": "cases/trace.yaml"},
        "tracks": ["vulngym", "taint-trace"],
        "provenance": {
            "fixture_revision": dataset_revision,
            "source_revision": str(first["commit"]),
            "source_path": "data/entries.jsonl",
            "report_id": str(first["report_id"]),
            "entry_ids": [str(entry["entry_id"]) for entry in entries],
            "license": "CC-BY-4.0",
        },
    }
    cases = {
        "schema_version": "playground.cases/v1",
        "kind": "trace",
        "cases": [_trace_case(entry) for entry in entries],
        "provenance": {
            "corpus": "vulngym",
            "revision": dataset_revision,
            "report": report,
            "filter": "verify == 1",
        },
    }
    return project, cases


def _trace_case(entry: dict[str, Any]) -> dict[str, Any]:
    entrypoint = _location(entry["entry_point"])
    entrypoint.pop("description", None)
    critical = _location(entry["critical_operation"])
    expected = _merge_trace_locations(entry)
    annotatable = all(Path(item["file"]).suffix.lower() in ANNOTATABLE for item in expected)
    return {
        "id": str(entry["entry_id"]),
        "intent": (
            "Trace externally influenced data beginning at "
            f"{entrypoint['file']}:{entrypoint['lines']['start']} through validation and "
            "security-sensitive operations. Add evidence-backed annotations and cite the full path."
        ),
        "entrypoint": entrypoint,
        "expected_trace": expected,
        "critical_operation": critical,
        "vulnerability": {
            "title": str(entry["vuln_title"]),
            "category_l1": str(entry["vuln_category_l1"]),
            "category_l2": str(entry["vuln_category_l2"]),
            "ids": [str(value) for value in entry.get("vuln_ids", [])],
            "source_link": str(entry["source_link"]),
            "origin": str(entry["origin"]),
        },
        "annotation_compatible": annotatable,
        "min_recall": 0.5,
    }


def _merge_trace_locations(entry: dict[str, Any]) -> list[dict[str, Any]]:
    ordered: list[tuple[str, dict[str, Any]]] = [("entrypoint", entry["entry_point"])]
    ordered.extend(("trace", value) for value in entry.get("trace", []))
    ordered.append(("critical_operation", entry["critical_operation"]))
    result: list[dict[str, Any]] = []
    indices: dict[tuple[str, int, int, str], int] = {}
    for role, raw in ordered:
        location = _location(raw)
        key = (
            location["file"],
            location["lines"]["start"],
            location["lines"]["end"],
            location.get("code", ""),
        )
        if key in indices:
            roles = result[indices[key]]["roles"]
            if role not in roles:
                roles.append(role)
            continue
        location["roles"] = [role]
        indices[key] = len(result)
        result.append(location)
    return result


def _location(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise SystemExit(f"location is not an object: {raw!r}")
    file = str(raw.get("file") or "").strip().lstrip("/")
    if not file or any(part in {"", ".", ".."} for part in Path(file).parts):
        raise SystemExit(f"unsafe VulnGym source path: {file!r}")
    start, end = _line_range(raw.get("line"))
    result: dict[str, Any] = {
        "file": f"/{Path(file).as_posix()}",
        "lines": {"start": start, "end": end},
        "code": str(raw.get("code") or ""),
    }
    description = str(raw.get("desc") or "").strip()
    if description:
        result["description"] = description
    return result


def _line_range(raw: Any) -> tuple[int, int]:
    if isinstance(raw, int) and raw > 0:
        return raw, raw
    match = LINE_RANGE.fullmatch(str(raw).strip())
    if not match:
        raise SystemExit(f"unsupported VulnGym line range: {raw!r}")
    start = int(match.group("start"))
    end = int(match.group("end") or start)
    if end < start:
        raise SystemExit(f"reversed VulnGym line range: {raw!r}")
    return start, end


def _all_locations(entry: dict[str, Any]) -> list[dict[str, Any]]:
    return [entry["entry_point"], *entry.get("trace", []), entry["critical_operation"]]


def _require_same_source(entries: list[dict[str, Any]]) -> None:
    sources = {(str(item["repo_url"]), str(item["commit"])) for item in entries}
    if len(sources) != 1:
        raise SystemExit(f"one advisory resolves to multiple sources: {sorted(sources)}")


def _dominant_language(paths: list[str]) -> str:
    counts = Counter(LANGUAGES.get(Path(path).suffix.lower(), "unknown") for path in paths)
    return sorted(counts, key=lambda item: (-counts[item], item))[0]


def _ordered_unique(values: Any) -> list[str]:
    return list(dict.fromkeys(values))


def _json_lines(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        value = json.loads(line)
        if not isinstance(value, dict):
            raise SystemExit(f"{path}:{number}: JSON value is not an object")
        rows.append(value)
    return rows


def _pinned_revision(name: str) -> str:
    lock = yaml.safe_load(
        (REPOSITORY / "evals" / "corpora" / "corpora.lock.yaml").read_text(encoding="utf-8")
    )
    return str(lock["corpora"][name]["revision"])


def _git(root: Path, *arguments: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *arguments],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _dump(value: Any) -> str:
    return yaml.safe_dump(value, sort_keys=False, allow_unicode=True, width=100)


def _read(path: Path) -> str | None:
    return path.read_text(encoding="utf-8") if path.is_file() else None


if __name__ == "__main__":
    raise SystemExit(main())
