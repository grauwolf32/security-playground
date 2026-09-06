from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

from .compat import LegacyDocument, LegacySuite, convert_suite
from .errors import ValidationError
from .paths import RepositoryPaths, resolve_inside
from .yamlio import load_yaml


@dataclass(frozen=True)
class Project:
    path: Path
    data: dict[str, Any]

    @property
    def id(self) -> str:
        return str(self.data["id"])

    @property
    def directory(self) -> Path:
        return self.path.parent

    @property
    def source(self) -> dict[str, Any]:
        return dict(self.data["source"])

    def referenced(self, group: str, name: str) -> Path:
        try:
            relative = self.data[group][name]
        except KeyError as error:
            raise ValidationError(f"project {self.id} has no {group}.{name}") from error
        return resolve_inside(self.directory, relative)


@dataclass(frozen=True)
class Suite:
    path: Path
    data: dict[str, Any]

    @property
    def id(self) -> str:
        return str(self.data["id"])


@dataclass(frozen=True)
class ValidationIssue:
    path: Path
    message: str

    def __str__(self) -> str:
        return f"{self.path}: {self.message}"


class Catalog:
    def __init__(self, paths: RepositoryPaths):
        self.paths = paths

    def projects(self) -> list[Project]:
        result: list[Project] = []
        if not self.paths.projects.exists():
            return result
        for path in sorted(self.paths.projects.glob("*/project.yaml")):
            data = load_yaml(path)
            if not isinstance(data, dict):
                raise ValidationError(f"project manifest is not an object: {path}")
            result.append(Project(path, data))
        return result

    def project(self, project_id: str) -> Project:
        path = self.paths.projects / project_id / "project.yaml"
        if not path.is_file():
            raise ValidationError(f"unknown project: {project_id}")
        data = load_yaml(path)
        if not isinstance(data, dict):
            raise ValidationError(f"project manifest is not an object: {path}")
        return Project(path, data)

    def suites(self) -> list[Suite]:
        result: list[Suite] = []
        for path in sorted(self.paths.suites.glob("*.yaml")):
            data = load_yaml(path)
            if not isinstance(data, dict):
                raise ValidationError(f"suite manifest is not an object: {path}")
            result.append(Suite(path, data))
        return result

    def suite(self, suite_id: str) -> Suite:
        path = self.paths.suites / f"{suite_id}.yaml"
        if not path.is_file():
            raise ValidationError(f"unknown suite: {suite_id}")
        data = load_yaml(path)
        if not isinstance(data, dict):
            raise ValidationError(f"suite manifest is not an object: {path}")
        return Suite(path, data)

    def legacy_project(self, project_id: str) -> LegacyDocument:
        """Retain a v1 project without changing its loaders or source packaging rules."""
        path = resolve_inside(self.paths.projects, f"{project_id}/project.yaml")
        record = LegacyDocument(path.read_bytes())
        if record.data["schema_version"] != "playground.project/v1":
            raise ValidationError("expected a legacy project")
        return record

    def legacy_suite(
        self, suite_id: str, *, binding_id: str, connection: str
    ) -> LegacySuite:
        """Read exact v1 bytes and split provider binding from private eval selection."""
        path = resolve_inside(self.paths.suites, f"{suite_id}.yaml")
        return convert_suite(path.read_bytes(), binding_id=binding_id, connection=connection)

    def validate(self) -> list[ValidationIssue]:
        issues: list[ValidationIssue] = []
        project_ids: set[str] = set()
        for project in self.projects():
            issues.extend(self._schema_issues(project.path, project.data, "project.schema.json"))
            if project.id in project_ids:
                issues.append(ValidationIssue(project.path, f"duplicate project id {project.id}"))
            project_ids.add(project.id)
            if project.path.parent.name != project.id:
                issues.append(
                    ValidationIssue(project.path, "id must match the containing directory")
                )
            issues.extend(self._project_issues(project))

        suite_ids: set[str] = set()
        for suite in self.suites():
            issues.extend(self._schema_issues(suite.path, suite.data, "suite.schema.json"))
            if suite.id in suite_ids:
                issues.append(ValidationIssue(suite.path, f"duplicate suite id {suite.id}"))
            suite_ids.add(suite.id)
            if suite.path.stem != suite.id:
                issues.append(ValidationIssue(suite.path, "id must match the filename"))
        lock_path = self.paths.corpora / "corpora.lock.yaml"
        issues.extend(
            self._schema_issues(lock_path, load_yaml(lock_path), "corpora-lock.schema.json")
        )
        for subset in sorted((self.paths.corpora / "xbow" / "subsets").glob("*.yaml")):
            data = load_yaml(subset)
            issues.extend(self._schema_issues(subset, data, "corpus-subset.schema.json"))
            if isinstance(data, dict) and data.get("id") != subset.stem:
                issues.append(ValidationIssue(subset, "id must match the filename"))
        xbow_corpus = self.paths.corpora / "xbow" / "corpus.yaml"
        issues.extend(
            self._schema_issues(xbow_corpus, load_yaml(xbow_corpus), "xbow-corpus.schema.json")
        )
        xbow_overrides = self.paths.corpora / "xbow" / "overrides.yaml"
        issues.extend(
            self._schema_issues(
                xbow_overrides,
                load_yaml(xbow_overrides),
                "xbow-overrides.schema.json",
            )
        )
        target_paths = {
            str(project.data["target"])
            for project in self.projects()
            if isinstance(project.data.get("target"), str)
        }
        for relative in sorted(target_paths):
            try:
                target_path = resolve_inside(self.paths.root, relative)
            except ValidationError:
                continue
            target_data = load_yaml(target_path)
            issues.extend(self._schema_issues(target_path, target_data, "target.schema.json"))
            if isinstance(target_data, dict) and isinstance(target_data.get("compose"), str):
                try:
                    resolve_inside(target_path.parent, target_data["compose"])
                except ValidationError as error:
                    issues.append(ValidationIssue(target_path, f"compose: {error}"))
        return issues

    def require_valid(self) -> None:
        issues = self.validate()
        if issues:
            rendered = "\n".join(f"- {issue}" for issue in issues)
            raise ValidationError(f"repository validation failed:\n{rendered}")

    def _project_issues(self, project: Project) -> list[ValidationIssue]:
        issues: list[ValidationIssue] = []
        source = project.source
        source_path: Path | None = None
        if source.get("kind") == "directory" and isinstance(source.get("path"), str):
            try:
                source_path = resolve_inside(project.directory, source["path"])
                if not source_path.is_dir():
                    issues.append(
                        ValidationIssue(project.path, "directory source is not a directory")
                    )
            except ValidationError as error:
                issues.append(ValidationIssue(project.path, str(error)))
        elif source.get("kind") == "corpus-archive":
            lock = load_yaml(self.paths.corpora / "corpora.lock.yaml")
            corpus = source.get("corpus")
            if not isinstance(lock, dict) or corpus not in lock.get("corpora", {}):
                issues.append(ValidationIssue(project.path, f"unknown source corpus {corpus!r}"))

        for group in ("ground_truth", "cases", "inputs", "assertions"):
            entries = project.data.get(group, {})
            if not isinstance(entries, dict):
                continue
            for name, relative in entries.items():
                if not isinstance(relative, str):
                    continue
                try:
                    referenced = resolve_inside(project.directory, relative)
                except ValidationError as error:
                    issues.append(ValidationIssue(project.path, f"{group}.{name}: {error}"))
                    continue
                if source_path is not None and referenced.is_relative_to(source_path):
                    issues.append(
                        ValidationIssue(project.path, f"{group}.{name} leaks into the source tree")
                    )
                if group == "cases":
                    issues.extend(self._case_issues(referenced))
                    if source_path is not None and name == "trace":
                        trace_data = load_yaml(referenced)
                        issues.extend(
                            self._trace_source_issues(referenced, trace_data, source_path)
                        )
                elif group == "ground_truth" and name == "findings":
                    data = load_yaml(referenced)
                    issues.extend(self._schema_issues(referenced, data, "findings.schema.json"))
                    issues.extend(self._unique_ids(referenced, data, "findings"))
                    if source_path is not None:
                        issues.extend(self._finding_source_issues(referenced, data, source_path))
                elif group == "assertions" and name == "likec4":
                    data = load_yaml(referenced)
                    issues.extend(
                        self._schema_issues(referenced, data, "likec4-assertions.schema.json")
                    )
                elif group == "assertions" and name == "discovery":
                    data = load_yaml(referenced)
                    issues.extend(
                        self._schema_issues(referenced, data, "discovery-assertions.schema.json")
                    )
                elif group == "inputs" and name == "vulnerability_seeds":
                    data = load_yaml(referenced)
                    issues.extend(
                        self._schema_issues(referenced, data, "vulnerability-seeds.schema.json")
                    )
                    issues.extend(self._seed_issues(referenced, data))
        target = project.data.get("target")
        if isinstance(target, str):
            try:
                resolve_inside(self.paths.root, target)
            except ValidationError as error:
                issues.append(ValidationIssue(project.path, f"target: {error}"))
        return issues

    def _case_issues(self, path: Path) -> list[ValidationIssue]:
        data = load_yaml(path)
        issues = self._schema_issues(path, data, "cases.schema.json")
        issues.extend(self._unique_ids(path, data, "cases"))
        return issues

    @classmethod
    def _finding_source_issues(cls, path: Path, data: Any, source: Path) -> list[ValidationIssue]:
        if not isinstance(data, dict) or not isinstance(data.get("findings"), list):
            return []
        issues: list[ValidationIssue] = []
        for finding in data["findings"]:
            if not isinstance(finding, dict):
                continue
            locations = [
                *finding.get("locations", []),
                *finding.get("acceptable_locations", []),
            ]
            for location in locations:
                if not isinstance(location, dict):
                    continue
                issues.extend(
                    cls._location_issues(
                        path,
                        source,
                        location,
                        label=f"finding {finding.get('id', '<unknown>')}",
                    )
                )
        return issues

    @classmethod
    def _trace_source_issues(cls, path: Path, data: Any, source: Path) -> list[ValidationIssue]:
        if not isinstance(data, dict) or not isinstance(data.get("cases"), list):
            return []
        issues: list[ValidationIssue] = []
        for case in data["cases"]:
            if not isinstance(case, dict):
                continue
            locations = [case.get("entrypoint"), *case.get("expected_annotated", [])]
            for location in locations:
                if isinstance(location, dict):
                    issues.extend(
                        cls._location_issues(
                            path,
                            source,
                            location,
                            label=f"trace case {case.get('id', '<unknown>')}",
                        )
                    )
        return issues

    @staticmethod
    def _location_issues(
        manifest: Path,
        source: Path,
        location: dict[str, Any],
        *,
        label: str,
    ) -> list[ValidationIssue]:
        raw_path = location.get("path", location.get("file"))
        if not isinstance(raw_path, str) or not raw_path:
            return []
        relative = raw_path.lstrip("/")
        try:
            referenced = resolve_inside(source, relative)
        except ValidationError as error:
            return [ValidationIssue(manifest, f"{label}: {error}")]
        if not referenced.is_file():
            return [ValidationIssue(manifest, f"{label}: source path is not a file: {raw_path}")]
        lines = location.get("lines")
        if not isinstance(lines, dict):
            return []
        start, end = lines.get("start"), lines.get("end")
        if not isinstance(start, int) or not isinstance(end, int):
            return []
        line_count = len(referenced.read_text(encoding="utf-8", errors="replace").splitlines())
        if start > end or end > line_count:
            return [
                ValidationIssue(
                    manifest,
                    f"{label}: invalid lines {start}-{end} for {raw_path} ({line_count} lines)",
                )
            ]
        return []

    @staticmethod
    def _unique_ids(path: Path, data: Any, key: str) -> list[ValidationIssue]:
        if not isinstance(data, dict) or not isinstance(data.get(key), list):
            return []
        seen: set[str] = set()
        issues: list[ValidationIssue] = []
        for item in data[key]:
            if not isinstance(item, dict) or not isinstance(item.get("id"), str):
                continue
            if item["id"] in seen:
                issues.append(ValidationIssue(path, f"duplicate {key} id {item['id']}"))
            seen.add(item["id"])
        return issues

    @staticmethod
    def _seed_issues(path: Path, data: Any) -> list[ValidationIssue]:
        if not isinstance(data, dict) or not isinstance(data.get("findings"), dict):
            return []
        issues: list[ValidationIssue] = []
        ordinals: set[int] = set()
        for key, finding in data["findings"].items():
            if not isinstance(finding, dict):
                continue
            if finding.get("name") != key:
                issues.append(ValidationIssue(path, f"seed {key!r} name must match its key"))
            ordinal = finding.get("ordinal")
            if isinstance(ordinal, int):
                if ordinal in ordinals:
                    issues.append(ValidationIssue(path, f"duplicate seed ordinal {ordinal}"))
                ordinals.add(ordinal)
        return issues

    def _schema_issues(self, path: Path, data: Any, schema_name: str) -> list[ValidationIssue]:
        schema = json.loads((self.paths.schemas / schema_name).read_text(encoding="utf-8"))
        validator = Draft202012Validator(schema)
        result: list[ValidationIssue] = []
        for error in sorted(validator.iter_errors(data), key=lambda item: list(item.path)):
            location = ".".join(str(part) for part in error.path) or "$"
            result.append(ValidationIssue(path, f"{location}: {error.message}"))
        return result


def values_at_path(value: dict[str, Any], dotted: str) -> Iterable[Any]:
    current: Any = value
    for part in dotted.split("."):
        if not isinstance(current, dict) or part not in current:
            return ()
        current = current[part]
    return (current,)
