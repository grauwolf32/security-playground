"""Deterministic, evaluator-private v1 views and explicit portable suite conversion.

Legacy results have no proven member identity, so they are deliberately *not*
result/v2 or assessment/v1 documents. Retain the source when displaying them.
Conversion never resolves credentials, packages/fetches a corpus, runs a scorer,
starts a target, calls a provider or rewrites a source file.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .formats import (
    CORE_UNITS,
    BlobRef,
    FormatError,
    FrozenRecord,
    digest,
    freeze_record,
    parse_bytes,
)

LEGACY_VERSIONS = frozenset(
    f"playground.{kind}/v1"
    for kind in (
        "suite",
        "result",
        "project",
        "target",
        "cases",
        "corpora-lock",
        "corpus-subset",
        "project-subset",
        "xbow-corpus",
        "xbow-overrides",
        "vulngym-corpus",
        "webexploitbench-corpus",
        "webexploitbench-subset",
        "webexploitbench-ground-truth",
        "audit-ground-truth",
        "findings",
        "vulnerability-seeds",
        "discovery-assertions",
        "likec4-assertions",
    )
)
_SUITE_FIELDS = {
    "schema_version",
    "id",
    "adapter",
    "workflow",
    "profile",
    "requires",
    "run",
    "audit",
    "scoring",
    "corpus",
    "exposure",
}
_RESULT_FIELDS = {
    "schema_version",
    "run_id",
    "suite",
    "subject",
    "started_at",
    "finished_at",
    "outcome",
    "score",
    "contractor_run_id",
    "contractor_audit_id",
    "contractor_run_ids",
    "metrics",
    "failures",
    "details",
    "meta",
}
_SCORING_FIELDS = {
    "scorer",
    "expected",
    "thresholds",
    "supporting_assertions",
    "validators",
    "scan",
    "exclude_namespaces",
    "protocol",
    "upstream_scorer",
}


def _require(condition: bool, message: str, code: str = "invalid_document") -> None:
    if not condition:
        raise FormatError(code, message)


def _object(value: Any) -> dict[str, Any]:
    _require(isinstance(value, dict), "legacy field must be an object")
    return value


def _text(value: Any) -> str:
    _require(isinstance(value, str) and bool(value), "legacy field must be a nonempty string")
    return value


@dataclass(frozen=True)
class LegacyDocument:
    """Retained original bytes; parsed views are copies, never migration authority.

    Project/corpus/target domain validation stays with their existing loaders.
    This reader validates encoding, bounds and the explicit known schema identity.
    """

    raw: bytes

    def __post_init__(self) -> None:
        data = _object(parse_bytes(self.raw))
        _require(
            isinstance(data.get("schema_version"), str)
            and data["schema_version"] in LEGACY_VERSIONS,
            "unknown legacy schema identity",
            "schema_version_unsupported",
        )

    @property
    def data(self) -> dict[str, Any]:
        return _object(parse_bytes(self.raw))

    @property
    def sha256(self) -> str:
        return digest(self.raw)

    @property
    def ref(self) -> BlobRef:
        # Flow YAML may start with "{" too; retain its actual media type.
        try:
            json.loads(self.raw)
            media_type = "application/json"
        except (ValueError, UnicodeError):
            media_type = "application/yaml"
        # Content identity avoids source paths, collisions and extension payloads.
        return {
            "resource": f"private/legacy/{self.sha256[7:]}.document",
            "sha256": self.sha256,
            "size_bytes": len(self.raw),
            "media_type": media_type,
        }


def _source(raw: bytes, version: str) -> LegacyDocument:
    source = LegacyDocument(raw)
    _require(
        source.data["schema_version"] == version,
        "unexpected legacy schema identity",
        "schema_version_unsupported",
    )
    return source


def _unknown(data: dict[str, Any], known: set[str], prefix: str = "") -> list[str]:
    return [prefix + key for key in sorted(set(data) - known)]


@dataclass(frozen=True)
class LegacySuite:
    """Private selection/scoring plus an explicit provider binding.

    Selection still uses project/corpus/case selectors. Supply materialized cases
    from the existing loaders/packager and an explicit scorer implementation pin
    to freeze_suite; absent data is never replaced by invented refs or hashes.
    """

    source: LegacyDocument
    binding: FrozenRecord
    unsupported_fields: tuple[str, ...]

    @property
    def selection(self) -> dict[str, Any]:
        data = self.source.data
        execution = data.get("run", data.get("audit", {}))
        return {
            key: value
            for key, value in {
                "requires": data.get("requires", []),
                "corpus": data.get("corpus"),
                "exposure": data.get("exposure"),
                "inputs": execution.get("inputs", {}),
                "objective": execution.get(
                    "objective", execution.get("scope", {}).get("objective")
                ),
                "expected": data["scoring"].get("expected"),
                "supporting_assertions": data["scoring"].get("supporting_assertions"),
            }.items()
            if value is not None
        }

    @property
    def scoring(self) -> dict[str, Any]:
        return self.source.data["scoring"]

    @property
    def diagnostics(self) -> tuple[str, ...]:
        return ("legacy_extension_unsupported",) if self.unsupported_fields else ()

    def freeze_suite(
        self, cases: Mapping[str, FrozenRecord], *, scorer_implementation_sha256: str
    ) -> FrozenRecord:
        """Freeze ordered, already materialized cases without executing legacy code.

        Keep selectors and every legacy scoring option private in the retained
        source. The selected scorer registration must accept the preserved
        parameters; validate_bundle/preflight still gate execution readiness.
        """
        _require(
            not self.unsupported_fields,
            "legacy extensions need an explicit converter",
            "legacy_extension_unsupported",
        )
        data = self.source.data
        scoring = self.scoring
        # These are provider collection rules, not portable scorer parameters.
        # Retain them in the binding's evidence selection.
        parameters = {
            key: value
            for key, value in scoring.items()
            if key
            not in {"scorer", "expected", "scan", "exclude_namespaces", "supporting_assertions"}
        }
        if "supporting_assertions" in scoring:
            parameters["supporting_assertions_role"] = "supporting"
        refs = []
        case_ids = set()
        for resource, record in cases.items():
            case = record.data
            _require(case["schema_version"] == "playground.case/v2", "expected a materialized case")
            _require(case["id"] not in case_ids, "duplicate legacy case identity")
            case_ids.add(case["id"])
            expected = {**case["evaluation"]["ground_truth"], **case["evaluation"]["assertions"]}
            _require(
                "expected" not in scoring or "expected" in expected,
                "legacy expected data must be materialized",
                "output_missing",
            )
            _require(
                "supporting_assertions" not in scoring or "supporting" in expected,
                "legacy supporting assertions must be materialized",
                "output_missing",
            )
            refs.append({"resource": resource, "sha256": record.sha256})
        return freeze_record(
            {
                "schema_version": "playground.suite/v2",
                "id": data["id"],
                "cases": refs,
                "scoring": {
                    "decision": "all_required_pass",
                    "checks": [
                        {
                            "id": "legacy",
                            "scorer": scoring["scorer"],
                            "implementation_sha256": scorer_implementation_sha256,
                            "parameters": parameters,
                            "ground_truth_role": "expected" if "expected" in scoring else None,
                            "required": True,
                            "allow_not_applicable": False,
                        }
                    ],
                },
                "provenance": {"sources": [self.source.ref]},
            }
        )


def convert_suite(raw: bytes, *, binding_id: str, connection: str) -> LegacySuite:
    """Split an existing Workflow/Audit suite using an explicit local connection.

    This creates authoring data, not a provider receipt or a runnable frozen plan.
    No capability or model/config pin is inferred from a Workflow name.
    """
    source = _source(raw, "playground.suite/v1")
    data = source.data
    _text(data.get("id"))
    scoring = _object(data.get("scoring"))
    _text(scoring.get("scorer"))
    for selector in ("expected", "supporting_assertions"):
        if selector in scoring:
            _text(scoring[selector])
    requirements = data.get("requires", [])
    _require(isinstance(requirements, list), "legacy requirements must be an array")
    for requirement in requirements:
        _text(requirement)
    unsupported = _unknown(data, _SUITE_FIELDS) + _unknown(scoring, _SCORING_FIELDS, "scoring.")
    input_mapping: dict[str, Any] = {}
    output_mapping: dict[str, Any] = {}
    settings: dict[str, Any]
    if data.get("adapter") == "contractor-v2":
        _require("audit" not in data and "profile" not in data, "mixed Workflow/Audit suite")
        run = _object(data.get("run"))
        settings = {"mode": "workflow", "workflow": _text(data.get("workflow"))}
        unsupported += _unknown(
            run, {"objective", "inputs", "outputs", "artifacts", "evidence"}, "run."
        )
        if "objective" in run:
            _text(run["objective"])
        for role, selector in _object(run.get("inputs", {})).items():
            _text(selector)
            if role != "source" or selector != "project.source":
                unsupported.append(f"run.inputs.{role}")
                continue
            input_mapping[role] = {
                "slot": role,
                "namespace": "sources",
                "media_type": "application/zip",
            }
        for role, name in _object(run.get("outputs")).items():
            output_mapping[role] = {"kind": "run_output", "name": _text(name)}
        for role, value in _object(run.get("artifacts", {})).items():
            _require(role not in output_mapping, "duplicate provider output role")
            item = _object(value)
            output_mapping[role] = {
                "kind": "run_artifact",
                "namespace": _text(item.get("namespace")),
                "name": _text(item.get("name")),
            }
            unsupported += _unknown(item, {"namespace", "name"}, f"run.artifacts.{role}.")
        evidence = _object(run.get("evidence", {}))
        if evidence:
            settings["evidence_mapping"] = {}
            for role, value in evidence.items():
                item = _object(value)
                _text(item.get("namespace"))
                _text(item.get("name"))
                settings["evidence_mapping"][role] = {
                    key: item[key] for key in ("namespace", "name")
                }
                unsupported += _unknown(item, {"namespace", "name"}, f"run.evidence.{role}.")
    elif data.get("adapter") == "contractor-v2-audit":
        _require("workflow" not in data and "run" not in data, "mixed Workflow/Audit suite")
        profile = _object(data.get("profile"))
        _text(profile.get("name"))
        _text(profile.get("version"))
        unsupported += _unknown(profile, {"name", "version"}, "profile.")
        audit = _object(data.get("audit"))
        unsupported += _unknown(audit, {"inputs", "scope"}, "audit.")
        settings = {
            "mode": "audit",
            "audit_profile": {"name": profile["name"], "version": profile["version"]},
        }
        # Scope is an explicit authored Audit API input; preserve it verbatim.
        if "scope" in audit:
            scope = _object(audit["scope"])
            scope_fields = {"objective", "target", "authorizationScope"}
            settings["scope"] = {key: value for key, value in scope.items() if key in scope_fields}
            unsupported += _unknown(scope, scope_fields, "audit.scope.")
        for role, value in _object(audit.get("inputs")).items():
            item = _object(value)
            _text(item.get("from"))
            input_mapping[role] = {
                "slot": role,
                "namespace": _text(item.get("namespace")),
                "media_type": _text(item.get("media_type")),
            }
            unsupported += _unknown(
                item, {"from", "namespace", "media_type"}, f"audit.inputs.{role}."
            )
        output_mapping = {
            role: {"kind": kind}
            for role, kind in {
                "audit": "audit",
                "items": "audit_items",
                "coverage": "audit_coverage",
            }.items()
        }
    else:
        raise FormatError("capability_unsupported", "legacy adapter has no converter")
    selection = {key: scoring[key] for key in ("scan", "exclude_namespaces") if key in scoring}
    if selection:
        settings["evidence_selection"] = selection
    binding = freeze_record(
        {
            "schema_version": "playground.binding/v1",
            "id": binding_id,
            "provider": "contractor@1",
            "connection": connection,
            "capabilities": [],
            "settings": settings,
            "input_mapping": input_mapping,
            "output_mapping": output_mapping,
            "normalizers": [],
        }
    )
    return LegacySuite(source, binding, tuple(sorted(unsupported)))


@dataclass(frozen=True)
class LegacyResult:
    """Private unpaired observation; only receipts can later establish membership."""

    source: LegacyDocument
    connection_id: str | None
    unsupported_fields: tuple[str, ...]

    @property
    def execution(self) -> dict[str, Any]:
        data = self.source.data
        refs = []
        for field, kind in (("contractor_run_id", "run"), ("contractor_audit_id", "audit")):
            if data.get(field) is not None:
                refs.append(
                    {
                        "provider": "contractor@1",
                        "connection_id": self.connection_id,
                        "kind": kind,
                        "id": data[field],
                    }
                )
        refs.extend(
            {
                "provider": "contractor@1",
                "connection_id": self.connection_id,
                "kind": "run",
                "id": identifier,
            }
            for identifier in data.get("contractor_run_ids", [])
        )
        # Preserve original order, spelling and all child refs. No ID/key parsing.
        return {
            "refs": refs,
            "state": "unknown",
            "started_at": None,
            "finished_at": None,
            "reason": "legacy result has no authoritative execution observation",
        }

    @property
    def assessment(self) -> dict[str, Any]:
        data = self.source.data
        return {
            "provenance": "legacy",
            "outcome": data["outcome"],
            "score": data["score"],
            "metrics": data.get("metrics", {}),
            "failures": data.get("failures", []),
            "details": data.get("details", {}),
            "source_ref": self.source.ref,
        }

    @property
    def usage(self) -> dict[str, Any]:
        # Legacy scorer metrics and evaluator timestamps have no proven usage scope.
        return {
            name: {
                "value": None,
                "unit": unit,
                "completeness": "unavailable",
                "source_refs": [],
                "scope": None,
            }
            for name, unit in CORE_UNITS.items()
        }

    @property
    def identity(self) -> dict[str, Any]:
        return {
            "pairing": "legacy-unpaired",
            "experiment_id": None,
            "member_id": None,
            "sample": None,
            "variant_id": None,
            "plan_sha256": None,
            "pins": None,
        }

    @property
    def diagnostics(self) -> tuple[str, ...]:
        return (
            "legacy_unpaired",
            "usage_incomplete",
            *(
                ("legacy_evaluator_error",)
                if self.source.data["outcome"] == "harness_error"
                else ()
            ),
            *(("legacy_extension_unsupported",) if self.unsupported_fields else ()),
            *(
                ("legacy_connection_unknown",)
                if self.execution["refs"] and self.connection_id is None
                else ()
            ),
        )

    def require_paired(self) -> None:
        raise FormatError(
            "legacy_unpaired", "explicit attributed membership and pin evidence required"
        )


def convert_result(raw: bytes, *, connection_id: str | None = None) -> LegacyResult:
    """Read v1 scores and opaque refs without inventing execution, usage or samples.

    A supplied connection is operator context, not evidence of member association.
    Without it, refs are retained privately with a null connection; they are not
    valid portable ExecutionRefs until a real connection is supplied.
    """
    source = _source(raw, "playground.result/v1")
    data = source.data
    for field in ("run_id", "suite", "subject", "started_at", "finished_at"):
        _text(data.get(field))
    _require(
        isinstance(data.get("outcome"), str)
        and data["outcome"] in {"passed", "failed", "harness_error"},
        "unknown legacy outcome",
    )
    score = data.get("score")
    _require(type(score) in (int, float) and 0 <= score <= 1, "invalid legacy scalar score")
    for field in ("contractor_run_id", "contractor_audit_id"):
        if data.get(field) is not None:
            _text(data[field])
    children = data.get("contractor_run_ids", [])
    _require(isinstance(children, list), "legacy child refs must be an array")
    for identifier in children:
        _text(identifier)
    for field in ("metrics", "details", "meta"):
        _object(data.get(field, {}))
    _require(isinstance(data.get("failures", []), list), "legacy failures must be an array")
    if connection_id is not None:
        _text(connection_id)
        # Reuse the common schema's Id validation without inventing a result identity.
        _require(
            bool(re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,127}", connection_id)),
            "connection must be a local identity",
        )
    return LegacyResult(source, connection_id, tuple(_unknown(data, _RESULT_FIELDS)))
