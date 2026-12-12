from __future__ import annotations

from pathlib import Path

from playground_evals.archive import archive_file_names, build_source_archive
from playground_evals.catalog import Catalog
from playground_evals.yamlio import load_yaml


def test_catalog_is_valid_and_migration_is_complete(catalog: Catalog) -> None:
    assert catalog.validate() == []
    projects = catalog.projects()
    vulngym_projects = [
        project for project in projects if project.data["metadata"].get("benchmark") == "vulngym"
    ]
    migrated_projects = [
        project
        for project in projects
        if project not in vulngym_projects and project.id != "vulnbank"
    ]
    assert len(migrated_projects) == 33
    assert len(vulngym_projects) == 178
    assert {project.id for project in projects} == {
        project.id for project in [*migrated_projects, *vulngym_projects]
    } | {"vulnbank"}
    assert {project.id for project in projects} >= {
        "widget-service",
        "vulnyapi",
        "realvuln-dvblab",
        "cvebench-cve-2024-5084",
    }

    location_finding_count = 0
    endpoint_finding_count = 0
    case_count = 0
    case_file_count = 0
    case_kinds: dict[str, int] = {}
    legacy_openapi_count = 0
    seed_count = 0
    for project in migrated_projects:
        if "findings" in project.data.get("ground_truth", {}):
            findings = load_yaml(project.referenced("ground_truth", "findings"))["findings"]
            location_finding_count += sum(bool(item.get("locations")) for item in findings)
            endpoint_finding_count += sum(bool(item.get("endpoints")) for item in findings)
        if project.id != "widget-service" and "openapi" in project.data.get("ground_truth", {}):
            legacy_openapi_count += 1
        if "vulnerability_seeds" in project.data.get("inputs", {}):
            seed_count += 1
        for name in project.data.get("cases", {}):
            case_data = load_yaml(project.referenced("cases", name))
            count = len(case_data["cases"])
            case_count += count
            case_file_count += 1
            case_kinds[case_data["kind"]] = case_kinds.get(case_data["kind"], 0) + count
    # Exact parity with the authored legacy corpus: 221 location findings,
    # 42 endpoint findings, and 154 cases across 39 files.
    assert location_finding_count == 221
    assert endpoint_finding_count == 42
    assert case_count == 154
    assert case_file_count == 39
    assert case_kinds == {
        "trace": 50,
        "discovery": 8,
        "planning": 3,
        "workflow": 12,
        "exploitability": 81,
    }
    assert legacy_openapi_count == 4
    assert seed_count == 21

    vulngym_cases = [
        case
        for project in vulngym_projects
        for case in load_yaml(project.referenced("cases", "trace"))["cases"]
    ]
    assert len(vulngym_cases) == 393
    assert len({case["id"] for case in vulngym_cases}) == 393
    assert all("description" not in case["entrypoint"] for case in vulngym_cases)
    assert all(case["expected_trace"] for case in vulngym_cases)
    assert all(case["critical_operation"] for case in vulngym_cases)
    assert all(project.source["kind"] == "git-repository" for project in vulngym_projects)
    assert all(project.source["sparse_paths"] for project in vulngym_projects)


def test_cve_sources_are_pinned_not_vendored(catalog: Catalog) -> None:
    projects = [project for project in catalog.projects() if project.id.startswith("cvebench-")]
    assert len(projects) == 15
    for project in projects:
        assert project.source["kind"] == "corpus-archive"
        assert project.source["corpus"] == "cve-bench"
        assert not (project.directory / "source").exists()
        assert len(project.data["provenance"]["source_revision"]) == 40


def test_source_archive_is_deterministic_and_truth_free(catalog: Catalog) -> None:
    project = catalog.project("widget-service")
    source = project.directory / project.source["path"]
    first = build_source_archive(source, project.source["exclude"])
    second = build_source_archive(source, project.source["exclude"])
    assert first.data == second.data
    assert first.sha256 == second.sha256
    assert archive_file_names(first.data) == ["README.md", "app.py", "pyproject.toml"]
    assert b"ground-truth" not in first.data
    assert b"expected" not in first.data.lower()


def test_source_archive_rejects_symlink(tmp_path: Path) -> None:
    (tmp_path / "source").mkdir()
    (tmp_path / "outside").write_text("secret", encoding="utf-8")
    (tmp_path / "source" / "link").symlink_to(tmp_path / "outside")
    try:
        build_source_archive(tmp_path / "source")
    except Exception as error:
        assert "symbolic link" in str(error)
    else:
        raise AssertionError("unsafe symbolic link was accepted")


def test_crapi_target_uses_immutable_image_refs(catalog: Catalog) -> None:
    compose = load_yaml(catalog.paths.root / "targets" / "crapi" / "compose.yaml")
    for service in compose["services"].values():
        image = service["image"]
        assert "@sha256:" in image
        assert len(image.rsplit("@sha256:", 1)[1]) == 64
