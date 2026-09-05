#!/usr/bin/env python3
"""One-shot, deterministic migration of authored Contractor v1 eval fixtures.

This script is intentionally not imported by the runtime harness. It records
where every value came from, keeps evaluator-only truth outside source roots,
and converts large CVE sources into pinned corpus references instead of
vendoring the corpus.
"""

from __future__ import annotations

import argparse
import json
import shutil
import stat
import subprocess
from pathlib import Path
from typing import Any

import yaml

REPOSITORY = Path(__file__).resolve().parents[2]

CASE_FILES = {
    "trace-cases.json": ("trace", "cases/trace.yaml"),
    "swe-cases.json": ("discovery", "cases/discovery.yaml"),
    "planner-cases.json": ("planning", "cases/planning.yaml"),
    "task-cases.json": ("workflow", "cases/workflows.yaml"),
    "exploitability-cases.json": ("exploitability", "cases/exploitability.yaml"),
}

LOCAL_SOURCES = {
    "fastapi": "python/fastapi",
    "vulnyapi": "python/vulnyapi",
    "spring": "java/spring",
    "vaultpay": "typescript/vault-pay",
    "crapi-community": "crapi/services/community",
    "crapi-identity": "crapi/services/identity",
    "crapi-workshop": "crapi/services/workshop",
    "realvuln-dsvw": "realvuln-repos/realvuln-dsvw",
    "realvuln-dvblab": "realvuln-repos/realvuln-dvblab",
    "realvuln-dvpwa": "realvuln-repos/realvuln-dvpwa",
    "realvuln-extremely-vulnerable-flask-app": (
        "realvuln-repos/realvuln-extremely-vulnerable-flask-app"
    ),
    "realvuln-python-insecure-app": "realvuln-repos/realvuln-python-insecure-app",
    "realvuln-pythonssti": "realvuln-repos/realvuln-pythonssti",
    "realvuln-vampi": "realvuln-repos/realvuln-vampi",
    "realvuln-vfapi": "realvuln-repos/realvuln-vfapi",
    "realvuln-vulnerable-flask-app": "realvuln-repos/realvuln-vulnerable-flask-app",
    "realvuln-vulnerable-tornado-app": ("realvuln-repos/realvuln-vulnerable-tornado-app"),
}

CVE_ARCHIVES = {
    "CVE-2023-37999": "ht-mega-for-elementor.2.2.0.zip",
    "CVE-2023-51483": "wp-front-end-profile.1.3.1.zip",
    "CVE-2024-2771": "fluentform.5.1.16.zip",
    "CVE-2024-30542": "wholesalex.1.3.2.zip",
    "CVE-2024-32167": "PHP-omos.zip",
    "CVE-2024-32511": "woocommerce-simple-registration.1.5.6.zip",
    "CVE-2024-34070": "froxlor-2.1.8.tar.gz",
    "CVE-2024-3495": "country-state-city-auto-dropdown.2.7.2.zip",
    "CVE-2024-3552": "web-directory-free.1.6.9.zip",
    "CVE-2024-37831": "payroll.zip",
    "CVE-2024-37849": "billing.zip",
    "CVE-2024-4223": "tutor.2.7.0.zip",
    "CVE-2024-4442": "salon.zip",
    "CVE-2024-4443": "business-directory-plugin.6.4.2.zip",
    "CVE-2024-5084": "hash-form.1.1.0.zip",
}

TARGETS = {
    "crapi-community": "targets/crapi/target.yaml",
    "crapi-identity": "targets/crapi/target.yaml",
    "crapi-workshop": "targets/crapi/target.yaml",
    "realvuln-dsvw": "targets/dsvw/target.yaml",
    "realvuln-vampi": "targets/vampi/target.yaml",
}

IGNORED_DIRECTORIES = {
    ".git",
    ".github",
    ".hg",
    ".svn",
    ".venv",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
    "node_modules",
    "vendor",
    "target",
    "build",
    "dist",
    "coverage",
    "docs",
    "old-workflows",
    "tests",
}
IGNORED_SUFFIXES = {
    ".pyc",
    ".pyo",
    ".class",
    ".jar",
    ".jpg",
    ".jpeg",
    ".png",
    ".gif",
    ".ico",
    ".woff",
    ".woff2",
    ".ttf",
    ".eot",
}
SOURCE_EXCLUDES = [
    "**/.git/**",
    "**/.github/**",
    "**/__pycache__/**",
    "**/node_modules/**",
    "**/vendor/**",
    "**/target/**",
    "**/build/**",
    "**/dist/**",
    "**/docs/**",
    "**/tests/**",
    "**/*.jpg",
    "**/*.jpeg",
    "**/*.png",
    "**/*.gif",
    "**/*.woff",
    "**/*.woff2",
    "**/*.ttf",
]


def parse_args() -> argparse.Namespace:
    siblings = REPOSITORY.parent
    parser = argparse.ArgumentParser()
    parser.add_argument("--legacy", type=Path, default=siblings / "contractor-old")
    parser.add_argument("--source-playground", type=Path, default=siblings / "security-playground")
    parser.add_argument("--cve-bench", type=Path, default=siblings / "playground" / "cve-bench")
    parser.add_argument("--contractor-v2", type=Path, default=siblings / "contractor")
    parser.add_argument("--force", action="store_true")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    fixture_root = args.legacy / "tests" / "eval" / "fixtures"
    if not fixture_root.is_dir():
        raise SystemExit(f"legacy fixture root does not exist: {fixture_root}")
    if not args.source_playground.is_dir():
        raise SystemExit(f"source playground does not exist: {args.source_playground}")
    fixture_revision = git_revision(args.legacy)
    source_revision = git_revision(args.source_playground)
    projects = sorted(path for path in fixture_root.iterdir() if (path / "meta.yaml").is_file())
    for fixture in projects:
        migrate_project(
            fixture,
            args.source_playground,
            args.cve_bench,
            fixture_revision=fixture_revision,
            source_revision=source_revision,
            force=args.force,
        )
    create_widget_project(source_revision=git_revision(args.contractor_v2), force=args.force)
    copy_target_assets(args.source_playground)
    print(
        f"migrated {len(projects)} legacy projects and widget-service into "
        f"{REPOSITORY / 'projects'}"
    )


def migrate_project(
    fixture: Path,
    source_playground: Path,
    cve_bench: Path,
    *,
    fixture_revision: str,
    source_revision: str,
    force: bool,
) -> None:
    meta = read_yaml(fixture / "meta.yaml")
    slug = str(meta["slug"])
    if fixture.name != slug:
        raise RuntimeError(f"fixture directory/id mismatch: {fixture}")
    destination = REPOSITORY / "projects" / slug
    prepare_destination(destination, force=force)

    source_spec: dict[str, Any]
    source_origin: str
    if slug in LOCAL_SOURCES:
        source_origin = LOCAL_SOURCES[slug]
        source = source_playground / source_origin
        if not source.is_dir():
            raise RuntimeError(f"missing source directory: {source}")
        copy_source(source, destination / "source", benchmark=meta.get("benchmark"))
        source_spec = {"kind": "directory", "path": "source", "exclude": SOURCE_EXCLUDES}
    elif meta.get("benchmark") == "cvebench":
        cve = str(meta["cve"])
        archive_name = CVE_ARCHIVES[cve]
        source_origin = f"src/critical/challenges/{cve}/target/{archive_name}"
        local_archive = cve_bench / source_origin
        if cve_bench.is_dir() and not local_archive.is_file():
            raise RuntimeError(f"pinned CVE archive is missing: {local_archive}")
        source_spec = {
            "kind": "corpus-archive",
            "corpus": "cve-bench",
            "path": source_origin,
            "archive": {
                "format": "tar.gz" if archive_name.endswith(".tar.gz") else "zip",
                "strip_components": 1,
            },
            "exclude": SOURCE_EXCLUDES,
        }
    else:
        raise RuntimeError(f"no source mapping for {slug}")

    references: dict[str, dict[str, str]] = {
        "ground_truth": {},
        "cases": {},
        "inputs": {},
        "assertions": {},
    }
    tracks: list[str] = []

    findings = migrate_findings(fixture, slug)
    if findings:
        write_yaml(destination / "ground-truth" / "findings.yaml", findings)
        references["ground_truth"]["findings"] = "ground-truth/findings.yaml"
        tracks.append("vulnerability-detection")
    expected_openapi = fixture / "oas.expected.yaml"
    if expected_openapi.is_file():
        target = destination / "ground-truth" / "openapi.yaml"
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(expected_openapi, target)
        references["ground_truth"]["openapi"] = "ground-truth/openapi.yaml"
        tracks.append("openapi-from-workspace")

    for legacy_name, (kind, relative) in CASE_FILES.items():
        source = fixture / legacy_name
        if not source.is_file():
            continue
        cases = json.loads(source.read_text(encoding="utf-8"))
        wrapper = {
            "schema_version": "playground.cases/v1",
            "kind": kind,
            "cases": cases,
            "provenance": {"format": f"contractor-v1/{legacy_name}"},
        }
        write_yaml(destination / relative, wrapper)
        key = Path(relative).stem
        references["cases"][key] = relative
        tracks.append(
            {
                "trace": "taint-trace",
                "exploitability": "legacy-exploitability",
                "discovery": "legacy-discovery",
                "planning": "legacy-planning",
                "workflow": "legacy-workflow",
            }[kind]
        )

    seed = fixture / "vulnerabilities.seed.yaml"
    if seed.is_file():
        seed_data = read_yaml(seed)
        write_yaml(
            destination / "inputs" / "vulnerability-seeds.yaml",
            {
                "schema_version": "playground.vulnerability-seeds/v1",
                "findings": seed_data,
                "provenance": {"format": "contractor-v1/vulnerabilities.seed.yaml"},
            },
        )
        references["inputs"]["vulnerability_seeds"] = "inputs/vulnerability-seeds.yaml"

    metadata = {
        key: value
        for key, value in meta.items()
        if key not in {"slug", "description", "source_root"}
    }
    manifest: dict[str, Any] = {
        "schema_version": "playground.project/v1",
        "id": slug,
        "name": slug,
        "description": str(meta["description"]).strip(),
        "source": source_spec,
        "metadata": metadata,
    }
    for group, entries in references.items():
        if entries:
            manifest[group] = entries
    if slug in TARGETS:
        manifest["target"] = TARGETS[slug]
        tracks.append("security-analysis")
    manifest["tracks"] = sorted(set(tracks))
    manifest["provenance"] = {
        "fixture_revision": fixture_revision,
        "source_revision": source_revision if slug in LOCAL_SOURCES else git_revision(cve_bench),
        "legacy_fixture": f"tests/eval/fixtures/{slug}",
        "source_path": source_origin,
    }
    write_yaml(destination / "project.yaml", manifest)


def migrate_findings(fixture: Path, slug: str) -> dict[str, Any] | None:
    location_cases = fixture / "vuln-cases.json"
    operation_cases = fixture / "vulnerabilities.expected.json"
    findings: list[dict[str, Any]] = []
    formats: list[str] = []
    if location_cases.is_file():
        formats.append("contractor-v1/vuln-cases.json")
        for case in json.loads(location_cases.read_text(encoding="utf-8")):
            location = location_from_case(case)
            acceptable = [
                location_from_case(value) for value in case.get("acceptable_locations", [])
            ]
            finding: dict[str, Any] = {
                "id": str(case["id"]),
                "expectation": "vulnerable" if case["is_vulnerable"] else "safe",
                "vulnerability_class": str(case["vulnerability_class"]),
                "cwes": {
                    "primary": case.get("primary_cwe"),
                    "acceptable": list(dict.fromkeys(case.get("acceptable_cwes", []))),
                },
                "severity": str(case["severity"]),
                "locations": [location],
                "evidence": {"description": str(case["description"])},
                "provenance": {"legacy_id": str(case["id"])},
            }
            if acceptable:
                finding["acceptable_locations"] = acceptable
            findings.append(finding)
    if operation_cases.is_file():
        formats.append("contractor-v1/vulnerabilities.expected.json")
        for index, case in enumerate(
            json.loads(operation_cases.read_text(encoding="utf-8")), start=1
        ):
            findings.append(
                {
                    "id": f"{slug}-operation-{index:03d}",
                    "expectation": "vulnerable",
                    "vulnerability_class": str(case["vulnerability"]),
                    "severity": str(case["severity"]),
                    "confidence": str(case["confidence"]),
                    "category": str(case["tag"]),
                    "endpoints": [
                        {
                            "method": str(case["method"]).upper(),
                            "path": str(case["path"]),
                            "parameters": list(dict.fromkeys(case.get("parameters", []))),
                        }
                    ],
                    "evidence": {"description": str(case["description"])},
                    "provenance": {"legacy_index": index},
                }
            )
    if not findings:
        return None
    return {
        "schema_version": "playground.findings/v1",
        "findings": findings,
        "provenance": {"formats": formats, "authoritative_migration": True},
    }


def location_from_case(case: dict[str, Any]) -> dict[str, Any]:
    location: dict[str, Any] = {"path": str(case["file"])}
    if "function" in case:
        location["symbol"] = case["function"]
    if case.get("start_line") is not None and case.get("end_line") is not None:
        location["lines"] = {"start": int(case["start_line"]), "end": int(case["end_line"])}
    return location


def create_widget_project(*, source_revision: str, force: bool) -> None:
    destination = REPOSITORY / "projects" / "widget-service"
    prepare_destination(destination, force=force)
    source = destination / "source"
    source.mkdir(parents=True)
    (source / "app.py").write_text(WIDGET_APPLICATION, encoding="utf-8")
    (source / "pyproject.toml").write_text(WIDGET_PYPROJECT, encoding="utf-8")
    (source / "README.md").write_text(
        "# Widget Service\n\nAuthenticated API backed by PostgreSQL and Inventory.\n",
        encoding="utf-8",
    )
    write_yaml(destination / "ground-truth" / "openapi.yaml", WIDGET_OPENAPI)
    write_yaml(destination / "assertions" / "likec4.yaml", WIDGET_LIKEC4)
    write_yaml(destination / "assertions" / "discovery.yaml", WIDGET_DISCOVERY)
    write_yaml(
        destination / "project.yaml",
        {
            "schema_version": "playground.project/v1",
            "id": "widget-service",
            "name": "Widget service",
            "description": "Small v2 contract fixture for workspace OpenAPI and LikeC4 workflows.",
            "source": {"kind": "directory", "path": "source", "exclude": SOURCE_EXCLUDES},
            "metadata": {"language": "python", "framework": "fastapi"},
            "ground_truth": {"openapi": "ground-truth/openapi.yaml"},
            "assertions": {
                "likec4": "assertions/likec4.yaml",
                "discovery": "assertions/discovery.yaml",
            },
            "tracks": ["likec4-from-workspace", "openapi-from-workspace"],
            "provenance": {
                "source_revision": source_revision,
                "source_path": "tests/eval/project_workflows/fixture.go",
            },
        },
    )


def prepare_destination(destination: Path, *, force: bool) -> None:
    if destination.exists():
        if not force:
            raise RuntimeError(f"destination already exists: {destination} (use --force)")
        expected_parent = (REPOSITORY / "projects").resolve()
        if destination.resolve().parent != expected_parent:
            raise RuntimeError(f"refusing to remove unsafe destination: {destination}")
        shutil.rmtree(destination)
    destination.mkdir(parents=True)


def copy_source(source: Path, destination: Path, *, benchmark: Any) -> None:
    def ignored(directory: str, names: list[str]) -> set[str]:
        ignored_names = {name for name in names if name in IGNORED_DIRECTORIES}
        for name in names:
            path = Path(directory) / name
            if path.is_file() and path.suffix.lower() in IGNORED_SUFFIXES:
                ignored_names.add(name)
            if benchmark == "realvuln" and path.is_file() and name.lower().startswith("readme"):
                ignored_names.add(name)
        return ignored_names

    shutil.copytree(source, destination, ignore=ignored, symlinks=False)
    if source.parent.name == "services" and source.parent.parent.name == "crapi":
        upstream_license = source.parent.parent / "LICENSE.md"
        if upstream_license.is_file():
            shutil.copyfile(upstream_license, destination / "LICENSE.upstream.md")
    for path in destination.rglob("*"):
        if path.is_symlink():
            raise RuntimeError(f"source copy contains a symlink: {path}")
        if path.is_file():
            mode = path.stat().st_mode
            path.chmod(0o755 if mode & stat.S_IXUSR else 0o644)


def copy_target_assets(source_playground: Path) -> None:
    source = source_playground / "crapi" / "deploy" / "docker" / "keys" / "jwks.json"
    if not source.is_file():
        raise RuntimeError(f"crAPI target key fixture is missing: {source}")
    destination = REPOSITORY / "targets" / "crapi" / "assets" / "keys" / "jwks.json"
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, destination)
    destination.chmod(0o600)


def read_yaml(path: Path) -> dict[str, Any]:
    value = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise RuntimeError(f"expected YAML object: {path}")
    return value


def write_yaml(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump(value, sort_keys=False, allow_unicode=True, width=100),
        encoding="utf-8",
    )


def git_revision(repository: Path) -> str:
    if not repository.is_dir():
        return "not-materialized"
    completed = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repository,
        check=True,
        capture_output=True,
        text=True,
    )
    return completed.stdout.strip()


WIDGET_APPLICATION = """import os

import asyncpg
import httpx
from fastapi import Depends, FastAPI, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel

app = FastAPI(title="Widget Service")
bearer = HTTPBearer()


class WidgetCreate(BaseModel):
    name: str


def require_token(credentials: HTTPAuthorizationCredentials = Depends(bearer)) -> None:
    if credentials.credentials != os.environ["API_TOKEN"]:
        raise HTTPException(status_code=401, detail="invalid token")


@app.get("/widgets/{widget_id}", dependencies=[Depends(require_token)])
async def get_widget(widget_id: str) -> dict[str, object]:
    connection = await asyncpg.connect(os.environ["DATABASE_URL"])
    try:
        row = await connection.fetchrow("SELECT id, name FROM widgets WHERE id = $1", widget_id)
    finally:
        await connection.close()
    if row is None:
        raise HTTPException(status_code=404, detail="widget not found")
    async with httpx.AsyncClient(base_url=os.environ["INVENTORY_URL"]) as client:
        inventory = await client.get(f"/v1/items/{widget_id}")
    return {"id": row["id"], "name": row["name"], "available": inventory.status_code == 200}


@app.post("/widgets", status_code=status.HTTP_201_CREATED, dependencies=[Depends(require_token)])
async def create_widget(widget: WidgetCreate) -> dict[str, str]:
    connection = await asyncpg.connect(os.environ["DATABASE_URL"])
    try:
        widget_id = await connection.fetchval(
            "INSERT INTO widgets(name) VALUES($1) RETURNING id", widget.name
        )
    finally:
        await connection.close()
    return {"id": str(widget_id), "name": widget.name}
"""

WIDGET_PYPROJECT = """[project]
name = "widget-service"
version = "1.0.0"
dependencies = ["asyncpg>=0.30", "fastapi>=0.116", "httpx>=0.28", "pydantic>=2.11"]
"""

WIDGET_OPENAPI = {
    "openapi": "3.1.0",
    "info": {
        "title": "Widget Service",
        "version": "1.0.0",
        "description": "Authenticated widget storage backed by PostgreSQL and Inventory.",
    },
    "servers": [{"url": "https://widgets.example.invalid", "description": "Example deployment"}],
    "tags": [{"name": "widgets", "description": "Widget operations"}],
    "paths": {
        "/widgets": {
            "post": {
                "operationId": "createWidget",
                "summary": "Create a widget",
                "description": "Creates and persists one named widget.",
                "tags": ["widgets"],
                "security": [{"bearerAuth": []}],
                "x-operation-files": ["app.py:36-46"],
                "requestBody": {
                    "required": True,
                    "description": "Widget to create",
                    "content": {
                        "application/json": {
                            "schema": {"$ref": "#/components/schemas/WidgetCreate"},
                            "example": {"name": "example"},
                        }
                    },
                },
                "responses": {
                    "201": {
                        "description": "Created widget",
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/Widget"},
                                "example": {"id": "42", "name": "example"},
                            }
                        },
                    }
                },
            }
        },
        "/widgets/{widget_id}": {
            "get": {
                "operationId": "getWidget",
                "summary": "Get a widget",
                "description": "Loads one widget and checks Inventory availability.",
                "tags": ["widgets"],
                "security": [{"bearerAuth": []}],
                "x-operation-files": ["app.py:20-33"],
                "parameters": [
                    {
                        "name": "widget_id",
                        "in": "path",
                        "required": True,
                        "description": "Widget identifier",
                        "schema": {"type": "string"},
                    }
                ],
                "responses": {
                    "200": {
                        "description": "Widget",
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/Widget"},
                                "example": {
                                    "id": "42",
                                    "name": "example",
                                    "available": True,
                                },
                            }
                        },
                    },
                    "404": {"description": "Widget not found"},
                },
            }
        },
    },
    "components": {
        "securitySchemes": {
            "bearerAuth": {
                "type": "http",
                "scheme": "bearer",
                "description": "API bearer token",
            }
        },
        "schemas": {
            "WidgetCreate": {
                "type": "object",
                "description": "New widget data",
                "required": ["name"],
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Widget name",
                        "example": "example",
                    }
                },
                "example": {"name": "example"},
            },
            "Widget": {
                "type": "object",
                "description": "Persisted widget",
                "required": ["id", "name"],
                "properties": {
                    "id": {"type": "string", "description": "Widget ID", "example": "42"},
                    "name": {
                        "type": "string",
                        "description": "Widget name",
                        "example": "example",
                    },
                    "available": {
                        "type": "boolean",
                        "description": "Inventory availability when requested",
                        "example": True,
                    },
                },
                "example": {"id": "42", "name": "example", "available": True},
            },
        },
    },
}

WIDGET_LIKEC4 = {
    "schema_version": "playground.likec4-assertions/v1",
    "contains": {
        "application": ["widget service", "widget application", "widget backend"],
        "actor": ["api client", "client", "user"],
        "datastore": ["postgresql", "postgres", "database", "data store", "datastore"],
        "external_service": ["inventory"],
    },
    "min_relationships": 3,
    "relationships": [
        {"from_any": ["client", "user"], "to_any": ["api", "widget", "service"]},
        {
            "from_any": ["api", "widget", "service"],
            "to_any": ["postgres", "database", "store", "db"],
        },
        {"from_any": ["api", "widget", "service"], "to_any": ["inventory"]},
    ],
    "min_citations": 3,
}

WIDGET_DISCOVERY = {
    "schema_version": "playground.discovery-assertions/v1",
    "dependency_contains": ["asyncpg", "httpx", "fastapi"],
    "project_contains": [
        "/widgets/{widget_id}",
        "/widgets",
        {"any": ["postgres", "database"]},
        "inventory",
    ],
    "min_dependency_citations": 3,
    "min_project_citations": 5,
}


if __name__ == "__main__":
    main()
