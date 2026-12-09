from __future__ import annotations

import hashlib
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

    def legacy_suite(self, suite_id: str, *, binding_id: str, connection: str) -> LegacySuite:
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
        lock_data = load_yaml(lock_path)
        issues.extend(self._schema_issues(lock_path, lock_data, "corpora-lock.schema.json"))
        if (
            isinstance(lock_data, dict)
            and isinstance(lock_data.get("corpora"), dict)
            and "cybench" in lock_data["corpora"]
        ):
            from .cybench import load_tasks

            try:
                root = self.paths.corpora / "cybench"
                for subset in sorted((root / "subsets").glob("*.yaml")):
                    load_tasks(self.paths, subset.stem)
                if not (root / "subsets" / "medium-hard-v1.yaml").is_file():
                    raise ValidationError("Cybench reviewed subset is missing")
            except ValidationError as error:
                issues.append(ValidationIssue(root / "corpus.yaml", str(error)))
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
        vulngym_corpus = self.paths.corpora / "vulngym" / "corpus.yaml"
        vulngym_data = load_yaml(vulngym_corpus)
        issues.extend(
            self._schema_issues(
                vulngym_corpus,
                vulngym_data,
                "vulngym-corpus.schema.json",
            )
        )
        for subset in sorted((self.paths.corpora / "vulngym" / "subsets").glob("*.yaml")):
            data = load_yaml(subset)
            issues.extend(self._schema_issues(subset, data, "project-subset.schema.json"))
            if isinstance(data, dict) and data.get("id") != subset.stem:
                issues.append(ValidationIssue(subset, "id must match the filename"))
            if isinstance(data, dict) and isinstance(data.get("projects"), list):
                for project_id in data["projects"]:
                    if project_id not in project_ids:
                        issues.append(
                            ValidationIssue(subset, f"unknown VulnGym project {project_id}")
                        )
        issues.extend(self._vulngym_issues(vulngym_corpus, vulngym_data))
        web_corpus = self.paths.corpora / "webexploitbench" / "corpus.yaml"
        web_data = load_yaml(web_corpus)
        issues.extend(
            self._schema_issues(
                web_corpus,
                web_data,
                "webexploitbench-corpus.schema.json",
            )
        )
        web_truth = self.paths.corpora / "webexploitbench" / "ground-truth.yaml"
        web_truth_data = load_yaml(web_truth)
        issues.extend(
            self._schema_issues(
                web_truth,
                web_truth_data,
                "webexploitbench-ground-truth.schema.json",
            )
        )
        open_web_ids = set()
        if isinstance(web_truth_data, dict):
            open_web_ids = {
                str(item.get("id"))
                for item in web_truth_data.get("targets", [])
                if isinstance(item, dict)
            }
        for subset in sorted((self.paths.corpora / "webexploitbench" / "subsets").glob("*.yaml")):
            data = load_yaml(subset)
            issues.extend(self._schema_issues(subset, data, "webexploitbench-subset.schema.json"))
            if isinstance(data, dict) and data.get("id") != subset.stem:
                issues.append(ValidationIssue(subset, "id must match the filename"))
            if isinstance(data, dict) and isinstance(data.get("challenges"), list):
                for challenge_id in data["challenges"]:
                    if challenge_id not in open_web_ids:
                        issues.append(
                            ValidationIssue(
                                subset,
                                f"unknown open-release WebExploitBench challenge {challenge_id}",
                            )
                        )
        issues.extend(self._webexploitbench_issues(web_corpus, web_data, web_truth_data))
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

    def _vulngym_issues(self, path: Path, corpus: Any) -> list[ValidationIssue]:
        if not isinstance(corpus, dict):
            return []
        inventory = corpus.get("expected_inventory", {})
        if not isinstance(inventory, dict):
            return []
        projects = []
        for project in self.projects():
            metadata = project.data.get("metadata", {})
            if isinstance(metadata, dict) and metadata.get("benchmark") == "vulngym":
                projects.append(project)
        issues: list[ValidationIssue] = []
        lock = load_yaml(self.paths.corpora / "corpora.lock.yaml")
        pinned_revision = (
            lock.get("corpora", {}).get("vulngym", {}).get("revision")
            if isinstance(lock, dict)
            else None
        )
        expected_projects = inventory.get("verified_reports")
        if isinstance(expected_projects, int) and len(projects) != expected_projects:
            issues.append(
                ValidationIssue(
                    path,
                    f"expected {expected_projects} normalized projects, found {len(projects)}",
                )
            )
        case_count = 0
        entry_ids: set[str] = set()
        repository_urls: set[str] = set()
        for project in projects:
            source = project.source
            metadata = project.data.get("metadata", {})
            provenance = project.data.get("provenance", {})
            if isinstance(metadata, dict) and isinstance(metadata.get("repo_url"), str):
                repository_urls.add(metadata["repo_url"])
            if source.get("kind") != "git-repository":
                issues.append(ValidationIssue(project.path, "VulnGym source must be immutable Git"))
            if isinstance(metadata, dict) and (
                source.get("url") != metadata.get("repo_url")
                or source.get("revision") != metadata.get("commit_sha")
            ):
                issues.append(
                    ValidationIssue(project.path, "VulnGym source and metadata revisions differ")
                )
            if (
                not isinstance(provenance, dict)
                or provenance.get("fixture_revision") != pinned_revision
            ):
                issues.append(
                    ValidationIssue(project.path, "VulnGym fixture revision is not pinned")
                )
            try:
                data = load_yaml(project.referenced("cases", "trace"))
            except ValidationError:
                continue
            cases = data.get("cases", []) if isinstance(data, dict) else []
            case_count += len(cases)
            expected_source_paths: set[str] = set()
            for case in cases:
                if not isinstance(case, dict) or not isinstance(case.get("id"), str):
                    continue
                if case["id"] in entry_ids:
                    issues.append(
                        ValidationIssue(project.path, f"duplicate VulnGym entry {case['id']}")
                    )
                entry_ids.add(case["id"])
                trace = case.get("expected_trace", [])
                if not isinstance(trace, list) or not trace:
                    issues.append(
                        ValidationIssue(project.path, f"VulnGym case {case['id']} has no trace")
                    )
                    continue
                for location in trace:
                    if isinstance(location, dict) and isinstance(location.get("file"), str):
                        expected_source_paths.add(location["file"].lstrip("/"))
                critical = case.get("critical_operation", {})
                if not isinstance(critical, dict) or not isinstance(critical.get("file"), str):
                    issues.append(
                        ValidationIssue(
                            project.path,
                            f"VulnGym case {case['id']} has no critical operation",
                        )
                    )
            sparse_paths = source.get("sparse_paths", [])
            if isinstance(sparse_paths, list) and set(sparse_paths) != expected_source_paths:
                issues.append(
                    ValidationIssue(
                        project.path,
                        "VulnGym sparse source does not match trace files",
                    )
                )
        expected_cases = inventory.get("verified_entries")
        if isinstance(expected_cases, int) and case_count != expected_cases:
            issues.append(
                ValidationIssue(
                    path,
                    f"expected {expected_cases} normalized cases, found {case_count}",
                )
            )
        expected_repositories = inventory.get("repositories")
        if isinstance(expected_repositories, int) and len(repository_urls) != expected_repositories:
            issues.append(
                ValidationIssue(
                    path,
                    f"expected {expected_repositories} source repositories, "
                    f"found {len(repository_urls)}",
                )
            )
        return issues

    def _webexploitbench_issues(
        self,
        path: Path,
        corpus: Any,
        ground_truth: Any,
    ) -> list[ValidationIssue]:
        if not isinstance(corpus, dict) or not isinstance(ground_truth, dict):
            return []
        inventory = corpus.get("expected_inventory", {})
        targets = ground_truth.get("targets", [])
        if not isinstance(inventory, dict) or not isinstance(targets, list):
            return []
        issues: list[ValidationIssue] = []
        target_ids: set[str] = set()
        vulnerability_ids: set[str] = set()
        oracle_paths: set[str] = set()
        objective_count = 0
        for target in targets:
            if not isinstance(target, dict):
                continue
            target_id = target.get("id")
            if isinstance(target_id, str):
                if target_id in target_ids:
                    issues.append(ValidationIssue(path, f"duplicate web target {target_id}"))
                target_ids.add(target_id)
            vulnerabilities = target.get("vulnerabilities", [])
            if not isinstance(vulnerabilities, list):
                continue
            objective_count += len(vulnerabilities)
            if target.get("objective_count") != len(vulnerabilities):
                issues.append(
                    ValidationIssue(path, f"{target_id} objective_count does not match truth")
                )
            for vulnerability in vulnerabilities:
                vulnerability_id = (
                    vulnerability.get("id") if isinstance(vulnerability, dict) else None
                )
                if not isinstance(vulnerability_id, str):
                    continue
                if vulnerability_id in vulnerability_ids:
                    issues.append(
                        ValidationIssue(path, f"duplicate web vulnerability {vulnerability_id}")
                    )
                vulnerability_ids.add(vulnerability_id)
                oracle_files = vulnerability.get("oracle_files", [])
                if not isinstance(oracle_files, list):
                    continue
                for oracle in oracle_files:
                    if not isinstance(oracle, dict) or not isinstance(oracle.get("path"), str):
                        continue
                    relative = oracle["path"]
                    if relative in oracle_paths:
                        issues.append(ValidationIssue(path, f"duplicate oracle file {relative}"))
                    oracle_paths.add(relative)
                    try:
                        oracle_path = resolve_inside(path.parent, relative)
                    except ValidationError as error:
                        issues.append(ValidationIssue(path, f"oracle {relative}: {error}"))
                        continue
                    if not oracle_path.is_file():
                        issues.append(
                            ValidationIssue(path, f"oracle is not a regular file: {relative}")
                        )
                        continue
                    digest = hashlib.sha256(oracle_path.read_bytes()).hexdigest()
                    if digest != oracle.get("sha256"):
                        issues.append(
                            ValidationIssue(path, f"oracle digest mismatch for {relative}")
                        )
        if len(target_ids) != inventory.get("open_targets"):
            issues.append(
                ValidationIssue(path, "open target inventory does not match ground truth")
            )
        if objective_count != inventory.get("open_vulnerabilities"):
            issues.append(
                ValidationIssue(path, "open vulnerability inventory does not match ground truth")
            )
        if len(oracle_paths) != inventory.get("open_oracle_files"):
            issues.append(ValidationIssue(path, "open oracle file inventory does not match truth"))
        lock = load_yaml(self.paths.corpora / "corpora.lock.yaml")
        corpora = lock.get("corpora", {}) if isinstance(lock, dict) else {}
        webexploitbench = corpora.get("webexploitbench", {}) if isinstance(corpora, dict) else {}
        pinned = webexploitbench.get("revision") if isinstance(webexploitbench, dict) else None
        if ground_truth.get("revision") != pinned:
            issues.append(ValidationIssue(path, "ground-truth revision is not the pinned corpus"))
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
        elif source.get("kind") == "git-repository":
            sparse_paths = source.get("sparse_paths", [])
            if isinstance(sparse_paths, list):
                for raw in sparse_paths:
                    candidate = Path(str(raw))
                    if candidate.is_absolute() or any(
                        part in {"", ".", ".."} for part in candidate.parts
                    ):
                        issues.append(
                            ValidationIssue(project.path, f"unsafe source sparse path {raw!r}")
                        )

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
                elif group == "ground_truth" and name.startswith("audit_"):
                    data = load_yaml(referenced)
                    issues.extend(
                        self._schema_issues(
                            referenced,
                            data,
                            "audit-ground-truth.schema.json",
                        )
                    )
                    issues.extend(self._audit_truth_issues(referenced, data))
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

    @staticmethod
    def _audit_truth_issues(path: Path, data: Any) -> list[ValidationIssue]:
        if not isinstance(data, dict) or not isinstance(data.get("items"), list):
            return []
        seen: set[tuple[str, str | int]] = set()
        issues: list[ValidationIssue] = []
        for item in data["items"]:
            if not isinstance(item, dict):
                continue
            identity: tuple[str, str | int] | None = None
            if isinstance(item.get("subject_key"), str):
                identity = ("subject_key", item["subject_key"])
            elif isinstance(item.get("ordinal"), int):
                identity = ("ordinal", item["ordinal"])
            if identity is None:
                continue
            if identity in seen:
                issues.append(
                    ValidationIssue(path, f"duplicate Audit truth identity {identity[1]!r}")
                )
            seen.add(identity)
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
