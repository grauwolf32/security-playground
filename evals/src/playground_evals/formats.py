"""Offline portable records. No execution, credential resolution or filesystem writes.

See docs/portable-eval-format-handoff.md for the pinned Contractor contract.
Loading checks shape and local invariants; validate_bundle also verifies exact bytes,
registrations and cross-document authority. Neither function executes a provider.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, TypedDict, cast

import yaml
from jsonschema import Draft202012Validator, FormatChecker
from referencing import Registry, Resource

MAX_DOCUMENT_BYTES = 1024 * 1024
MAX_DEPTH = 32
MAX_MEMBERS = 10_000
SCHEMA_PREFIX = "playground."
CORE_UNITS = {
    "input_tokens": "tokens",
    "output_tokens": "tokens",
    "total_tokens": "tokens",
    "cached_input_tokens": "tokens",
    "model_calls": "calls",
    "tool_calls": "calls",
    "tool_failures": "calls",
    "wall_ms": "milliseconds",
}


class DocumentRef(TypedDict):
    resource: str
    sha256: str


class BlobRef(DocumentRef):
    media_type: str
    size_bytes: int


class Task(TypedDict):
    kind: str
    objective: str
    parameters: dict[str, str]


class OutputRole(TypedDict):
    media_types: list[str]
    required: bool


class ExecutionCase(TypedDict):
    id: str
    task: Task
    inputs: dict[str, BlobRef]
    requires: list[str]
    outputs: dict[str, OutputRole]


class Evaluation(TypedDict):
    ground_truth: dict[str, BlobRef]
    assertions: dict[str, BlobRef]


class Case(ExecutionCase):
    schema_version: Literal["playground.case/v2"]
    evaluation: Evaluation
    provenance: dict[str, Any]


class Suite(TypedDict):
    schema_version: Literal["playground.suite/v2"]
    id: str
    cases: list[DocumentRef]
    scoring: dict[str, Any]
    provenance: dict[str, Any]


class Binding(TypedDict):
    schema_version: Literal["playground.binding/v1"]
    id: str
    provider: str
    capabilities: list[str]
    connection: str
    settings: dict[str, Any]
    input_mapping: dict[str, Any]
    output_mapping: dict[str, Any]
    normalizers: list[dict[str, str]]


class Experiment(TypedDict):
    schema_version: Literal["playground.experiment/v1"]
    id: str
    suites: list[DocumentRef]
    variants: list[dict[str, Any]]
    repetitions: int
    order: dict[str, Any]
    budgets: dict[str, Any]
    comparison: dict[str, Any]
    publication: dict[str, Any]


class Member(TypedDict):
    member_id: str
    suite_id: str
    case_id: str
    case_sha256: str
    variant_id: str
    sample: int
    binding_sha256: str
    eligibility: Literal["eligible", "unsupported", "blocked"]
    reason: str | None


class Plan(TypedDict):
    schema_version: Literal["playground.plan/v1"]
    experiment_id: str
    created_at: str
    experiment_ref: DocumentRef
    suites: list[dict[str, Any]]
    variants: list[dict[str, Any]]
    pins: dict[str, dict[str, Any]]
    members: list[Member]
    execution_order: list[str]
    budgets: dict[str, Any]
    comparison: dict[str, Any]
    publication: dict[str, Any]


class Submission(TypedDict):
    schema_version: Literal["playground.submission/v1"]
    member_id: str
    plan_sha256: str
    operation: str
    idempotency_key: str
    request_sha256: str
    request: DocumentRef
    provider: str
    connection_id: str
    created_at: str
    status: str
    receipts: list[dict[str, Any]]
    diagnostics: list[dict[str, str]]


class Result(TypedDict):
    schema_version: Literal["playground.result/v2"]
    experiment_id: str
    member_id: str
    plan_sha256: str
    observed_at: str
    previous_result: DocumentRef | None
    execution: dict[str, Any]
    collection: dict[str, Any]
    outputs: dict[str, BlobRef]
    evidence: list[dict[str, Any]]
    usage: dict[str, Any]
    provenance: dict[str, Any]
    diagnostics: list[dict[str, str]]


class Assessment(TypedDict):
    schema_version: Literal["playground.assessment/v1"]
    id: str
    member_id: str
    result_ref: DocumentRef
    suite_ref: DocumentRef
    scorer_pins: list[dict[str, str]]
    expected_refs: dict[str, BlobRef]
    created_at: str
    checks: list[dict[str, Any]]
    decision: Literal["error", "fail", "incomplete", "pass"]


class Comparison(TypedDict):
    schema_version: Literal["playground.comparison/v1"]
    experiment_ref: DocumentRef
    plan_ref: DocumentRef
    result_refs: list[DocumentRef]
    assessment_refs: list[DocumentRef]
    baseline: str
    candidate: str
    counts: dict[str, Any]
    suite_counts: dict[str, Any]
    membership_conflicts: list[str]
    quality: dict[str, Any]
    paired_differences: list[dict[str, Any]]
    usage: dict[str, Any]
    diagnostics: list[dict[str, str]]
    conclusion: Literal["pass", "regressions", "inconclusive"]


type PortableDocument = (
    Case | Suite | Binding | Experiment | Plan | Submission | Result | Assessment | Comparison
)


class FormatError(ValueError):
    """Stable code and bounded, non-payload-bearing explanation."""

    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(f"{code}: {message[:512]}")


def _require(condition: bool, message: str, code: str = "invalid_document") -> None:
    if not condition:
        raise FormatError(code, message)


def digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _tree(value: Any, depth: int = 0) -> None:
    _require(depth <= MAX_DEPTH, "nesting limit exceeded")
    if isinstance(value, dict):
        _require(all(isinstance(k, str) for k in value), "object keys must be strings")
        for key in value:
            _text(key)
        for child in value.values():
            _tree(child, depth + 1)
    elif isinstance(value, list):
        for child in value:
            _tree(child, depth + 1)
    else:
        _require(type(value) in (str, int, float, bool, type(None)), "non-JSON value")
        if isinstance(value, float):
            _require(math.isfinite(value), "non-finite number")
        elif isinstance(value, str):
            _text(value)


def _text(value: str) -> None:
    _require("\x00" not in value, "NUL is forbidden in document strings")
    _require(not any(0xD800 <= ord(char) <= 0xDFFF for char in value),
             "surrogates are forbidden in document strings")


def json_bytes(value: Any) -> bytes:
    """Deterministic local encoding, not a cross-language canonicalization claim."""
    _tree(value)
    try:
        data = json.dumps(
            value, ensure_ascii=False, allow_nan=False, separators=(",", ":"), sort_keys=True
        ).encode("utf-8")
    except (ValueError, UnicodeError) as error:
        raise FormatError("invalid_document", "invalid JSON encoding") from error
    _require(len(data) <= MAX_DOCUMENT_BYTES, "document byte limit exceeded")
    return data


class _Loader(yaml.SafeLoader):
    def compose_node(self, parent: Any, index: Any) -> Any:
        _require(not self.check_event(yaml.AliasEvent), "YAML aliases are forbidden")
        self._depth = getattr(self, "_depth", 0) + 1
        _require(self._depth <= MAX_DEPTH + 1, "nesting limit exceeded")
        try:
            return super().compose_node(parent, index)
        finally:
            self._depth -= 1


def _mapping(loader: _Loader, node: Any) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=True)
        _require(isinstance(key, str), "object keys must be strings")
        _require(key not in result, "duplicate object key")
        result[key] = loader.construct_object(value_node, deep=True)
    return result


_Loader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _mapping)


def _pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        _require(key not in result, "duplicate object key")
        result[key] = value
    return result


def parse_bytes(data: bytes) -> Any:
    """Parse bounded authoring data without YAML aliases, implicit dates or coercion."""
    _require(isinstance(data, bytes), "input must be bytes")
    _require(len(data) <= MAX_DOCUMENT_BYTES, "document byte limit exceeded")
    try:
        text = data.decode("utf-8")
        if text.lstrip().startswith(("{", "[")):
            try:
                value = json.loads(text, object_pairs_hook=_pairs)
            except json.JSONDecodeError:
                # Flow-style YAML is also valid authoring input. Duplicate JSON keys
                # already raised FormatError and must never fall through this path.
                value = yaml.load(text, Loader=_Loader)
        else:
            value = yaml.load(text, Loader=_Loader)
        _tree(value)
        return value
    except (UnicodeError, ValueError, RecursionError, yaml.YAMLError) as error:
        if isinstance(error, FormatError):
            raise
        raise FormatError("invalid_document", "malformed JSON/YAML") from error


def _schemas() -> tuple[dict[str, Any], Registry]:
    directory = Path(__file__).parent / "schemas" / "portable-v2"
    if not directory.is_dir():
        directory = Path(__file__).resolve().parents[2] / "schemas" / "portable-v2"
    schemas = [json.loads(p.read_bytes()) for p in sorted(directory.glob("*.schema.json"))]
    _require(len(schemas) == 10, "local schema registry is incomplete")
    registry = Registry().with_resources(
        (schema["$id"], Resource.from_contents(schema)) for schema in schemas
    )
    for schema in schemas:
        Draft202012Validator.check_schema(schema)
    return {
        s["properties"]["schema_version"]["const"]: s for s in schemas if "properties" in s
    }, registry


SCHEMAS, SCHEMA_REGISTRY = _schemas()


def _validate_schema(data: Any, schema: dict[str, Any]) -> None:
    validator = Draft202012Validator(
        schema, registry=SCHEMA_REGISTRY, format_checker=FormatChecker()
    )
    if next(validator.iter_errors(data), None) is not None:
        # Never include validator.message: it may echo hidden data or credentials.
        raise FormatError("invalid_document", "document does not match the closed schema")


def _unique(rows: list[Any], key: str, code: str = "invalid_document") -> None:
    _require(len({row[key] for row in rows}) == len(rows), "duplicate identity", code)


def member_id(experiment_id: str, suite_id: str, case_id: str, sample: int, variant_id: str) -> str:
    for identifier in (experiment_id, suite_id, case_id, variant_id):
        _validate_schema(identifier, {"$ref": "urn:playground:portable:common#/$defs/Id"})
    _require(type(sample) is int and 1 <= sample <= 100, "sample must be one-based")
    return hashlib.sha256(
        json_bytes([experiment_id, suite_id, case_id, sample, variant_id])
    ).hexdigest()


def _time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _refs_safe(value: Any) -> None:
    if isinstance(value, dict):
        if "resource" in value and "sha256" in value:
            _require(isinstance(value["resource"], str), "resource must be a logical string key")
            _require(
                all(p not in (".", "..") for p in value["resource"].split("/")),
                "resource must be a bundle-relative key",
            )
        for child in value.values():
            _refs_safe(child)
    elif isinstance(value, list):
        for child in value:
            _refs_safe(child)


def validate_document(data: Any) -> PortableDocument:
    json_bytes(data)
    _require(isinstance(data, dict), "document must be an object")
    version = data.get("schema_version")
    _require(
        isinstance(version, str) and version in SCHEMAS,
        "unknown schema identity",
        "schema_version_unsupported",
    )
    _validate_schema(data, SCHEMAS[version])
    _refs_safe(data)
    kind = version.removeprefix(SCHEMA_PREFIX)
    if kind == "case/v2":
        _require(
            not set(data["evaluation"]["ground_truth"]) & set(data["evaluation"]["assertions"]),
            "expected-data roles must be unambiguous across both maps",
        )
        hidden = list(data["evaluation"]["ground_truth"].values()) + list(
            data["evaluation"]["assertions"].values()
        )
        _require(
            not {ref["sha256"] for ref in data["inputs"].values()}
            & {ref["sha256"] for ref in hidden},
            "expected bytes cannot also be visible inputs",
        )
    if kind == "suite/v2":
        _unique(data["scoring"]["checks"], "id")
        _require(
            any(c["required"] for c in data["scoring"]["checks"]),
            "at least one required check is necessary",
        )
    if kind in ("experiment/v1", "plan/v1"):
        _unique(data["variants"], "id")
        variants = {v["id"] for v in data["variants"]}
        comp = data["comparison"]
        _require(
            comp["baseline"] != comp["candidate"]
            and {comp["baseline"], comp["candidate"]} == variants,
            "first comparison requires exactly two explicit arms",
        )
        _require(
            not set(comp["required_equal"]) & set(comp["allowed_differences"]),
            "pin cannot be both equal and different",
        )
        _require(
            data["budgets"]["max_in_flight"] <= data["budgets"]["max_members"],
            "concurrency exceeds member budget",
        )
    if kind == "experiment/v1":
        _require(
            data["order"]["kind"] != "seeded_shuffle" or type(data["order"]["seed"]) is int,
            "shuffle requires an integer seed",
        )
    if kind == "plan/v1":
        _unique(data["members"], "member_id", "member_conflict")
        _unique(data["suites"], "id")
        _require(
            len(data["members"]) <= data["budgets"]["max_members"], "expanded matrix exceeds budget"
        )
        for m in data["members"]:
            _require(
                m["member_id"]
                == member_id(
                    data["experiment_id"], m["suite_id"], m["case_id"], m["sample"], m["variant_id"]
                ),
                "member identity mismatch",
                "member_conflict",
            )
            _require(
                m["eligibility"] == "eligible" or bool(m["reason"]),
                "ineligible member requires a reason",
            )
        _require(
            set(data["execution_order"]) == {m["member_id"] for m in data["members"]},
            "execution order must contain every expected member",
        )
        _require(set(data["pins"]) == variants, "missing variant pins", "pin_mismatch")
        for pins in data["pins"].values():
            for pin in pins.values():
                _require(
                    (pin["origin"] == "unavailable") == (pin["value"] is None),
                    "pin availability and value disagree",
                    "pin_mismatch",
                )
        for dimension in comp["required_equal"]:
            left = data["pins"][comp["baseline"]].get(dimension)
            right = data["pins"][comp["candidate"]].get(dimension)
            _require(
                left is not None
                and right is not None
                and left["origin"] == right["origin"] == "observed"
                and left["value"] == right["value"],
                "required-equal pin is missing, unobserved or changed",
                "pin_mismatch",
            )
        left_pins = data["pins"][comp["baseline"]]
        right_pins = data["pins"][comp["candidate"]]
        for dimension in set(left_pins) & set(right_pins):
            left, right = left_pins[dimension], right_pins[dimension]
            if left["value"] is not None and right["value"] is not None:
                _require(
                    json_bytes(left["value"]) == json_bytes(right["value"])
                    or dimension in comp["allowed_differences"],
                    "undeclared pin difference",
                    "pin_mismatch",
                )
    if kind == "submission/v1":
        _require(
            data["request_sha256"] == data["request"]["sha256"],
            "request digest differs from intent",
            "submission_conflict",
        )
        if data["receipts"]:
            _require(
                data["status"] == data["receipts"][-1]["status"],
                "submission status must match latest receipt",
            )
    if kind == "result/v2":
        _result_invariants(data)
    if kind == "assessment/v1":
        _unique(data["checks"], "id")
        _unique(data["scorer_pins"], "check_id")
        for check in data["checks"]:
            _require(
                check["status"] == "pass" or bool(check["reason"]), "non-pass check needs a reason"
            )
            _unique(check["metrics"], "name")
            for metric in check["metrics"]:
                _require(
                    (metric["completeness"] == "unavailable") == (metric["value"] is None),
                    "metric availability disagrees with value",
                )
                _require(
                    (metric["numerator"] is None) == (metric["denominator"] is None),
                    "metric numerator and denominator must be paired",
                )
                _require(
                    metric["denominator"] != 0 or metric["value"] is None,
                    "zero denominator cannot produce a score",
                )
    if kind == "comparison/v1":
        _comparison_invariants(data)
    # Return an independent object so callers cannot mutate the validated input through it.
    return cast(PortableDocument, json.loads(json_bytes(data)))


def _result_invariants(data: dict[str, Any]) -> None:
    execution = data["execution"]
    terminal = execution["state"] in ("succeeded", "failed", "cancelled")
    _require(
        terminal == (execution["finished_at"] is not None),
        "finished_at requires confirmed provider termination",
    )
    if execution["state"] == "not_submitted":
        _require(
            not execution["refs"] and execution["started_at"] is None,
            "unsubmitted member cannot have execution receipts",
        )
    if execution["started_at"] and execution["finished_at"]:
        _require(
            _time(execution["started_at"]) <= _time(execution["finished_at"]),
            "execution timestamps are reversed",
        )
    if execution["finished_at"]:
        _require(
            _time(execution["finished_at"]) <= _time(data["observed_at"]),
            "observation predates termination",
        )
    _require(
        data["collection"]["status"] != "complete" or not data["collection"]["gaps"],
        "complete collection cannot have required gaps",
    )
    _unique(data["evidence"], "id")
    sources = {s["sha256"] for s in data["provenance"]["sources"]}
    for evidence in data["evidence"]:
        loc = evidence["location"]
        if loc and loc["kind"] == "source":
            _require(
                all(p not in (".", "..") for p in loc["path"].split("/")),
                "source location must be snapshot-relative",
            )
            _require(loc["start_line"] <= loc["end_line"], "reversed source line range")
            _require(
                loc["source_sha256"] in sources, "source location is not pinned", "pin_mismatch"
            )
    for name, measure in data["usage"].items():
        state, value, scope = measure["completeness"], measure["value"], measure["scope"]
        _require((state == "unavailable") == (value is None), "usage availability mismatch")
        _require(value != 0 or state == "complete", "known zero needs complete observation")
        _require(scope["member_id"] == data["member_id"], "usage refers to another member")
        _require(
            all(r in execution["refs"] for r in scope["execution_refs"]),
            "usage references an unrelated execution",
        )
        if state == "complete":
            _require(
                not scope["missing"] and scope["execution_refs"] == execution["refs"],
                "complete usage must cover the complete execution scope",
            )
        if value is not None:
            _require(bool(measure["source_refs"]), "known usage requires provenance")
        interval = scope["interval"]
        if interval:
            _require(_time(interval["start"]) <= _time(interval["end"]), "reversed interval")
        if name == "wall_ms" and value is not None:
            _require(interval is not None, "known wall time needs provider interval")
            elapsed = (_time(interval["end"]) - _time(interval["start"])).total_seconds() * 1000
            _require(value == elapsed and type(value) is int, "wall time differs from interval")
    usage = data["usage"]

    def complete(name: str) -> bool:
        return usage[name]["completeness"] == "complete"

    if all(complete(name) for name in ("input_tokens", "output_tokens", "total_tokens")):
        _require(
            usage["input_tokens"]["value"] + usage["output_tokens"]["value"]
            == usage["total_tokens"]["value"],
            "token totals disagree",
        )
    if complete("input_tokens") and complete("cached_input_tokens"):
        _require(
            usage["cached_input_tokens"]["value"] <= usage["input_tokens"]["value"],
            "cached tokens are a subset of input tokens",
        )


def _comparison_invariants(data: dict[str, Any]) -> None:
    arms = {data["baseline"], data["candidate"]}
    _require(
        len(arms) == 2 and set(data["counts"]) == set(data["quality"]) == arms,
        "comparison must report both explicit arms",
    )
    for arm, counts in data["counts"].items():
        expected = counts["expected"]
        _require(
            counts["eligible"] + counts["unsupported"] + counts["blocked"] == expected,
            "eligibility denominator mismatch",
        )
        _require(all(v <= expected for v in counts.values()), "count exceeds denominator")
        _require(
            counts["submitted"] + counts["missing"] == expected, "missing members were dropped"
        )
        for ratio in data["quality"][arm].values():
            denominator, numerator = ratio["denominator"], ratio["numerator"]
            _require(
                numerator <= denominator
                and ratio["value"] == (numerator / denominator if denominator else None),
                "invalid ratio",
            )
        quality = data["quality"][arm]
        _require(
            quality["execution_success"]["denominator"] == expected
            and quality["end_to_end_pass"]["denominator"] == expected
            and quality["conditional_quality"]["denominator"] == counts["scored"],
            "quality denominator mismatch",
        )
    incomplete = bool(data["membership_conflicts"]) or any(
        c["scored"] < c["expected"] or c["collection_complete"] < c["expected"]
        for c in data["counts"].values()
    )
    _require(
        not incomplete or data["conclusion"] == "inconclusive",
        "missing evidence cannot support a conclusion",
    )
    _unique(data["paired_differences"], "dimension")
    for summary in data["usage"].values():
        _require(summary["variant_id"] in arms, "usage refers to an unknown variant")
        _require(summary["unit"] == CORE_UNITS[summary["measure"]], "usage unit mismatch")
        _require(
            summary["covered_members"] <= summary["expected_members"],
            "usage coverage exceeds expected members",
        )
        _require(
            (summary["covered_members"] == 0) == (summary["total"] is None),
            "missing usage cannot be zero",
        )
        _require(
            (summary["total"] is None) == (summary["p50"] is None) == (summary["p90"] is None),
            "usage quantile availability mismatch",
        )


@dataclass(frozen=True)
class FrozenRecord:
    """Exact immutable retained bytes; data access always returns a fresh validated copy."""

    raw: bytes

    def __post_init__(self) -> None:
        validate_document(parse_bytes(self.raw))

    @property
    def sha256(self) -> str:
        return digest(self.raw)

    @property
    def data(self) -> PortableDocument:
        return validate_document(parse_bytes(self.raw))


def load_document(data: bytes) -> FrozenRecord:
    return FrozenRecord(data)


def freeze_record(data: PortableDocument | dict[str, Any]) -> FrozenRecord:
    return FrozenRecord(json_bytes(validate_document(data)))


def execution_projection(case: Case | FrozenRecord) -> ExecutionCase:
    data = case.data if isinstance(case, FrozenRecord) else validate_document(case)
    _require(data["schema_version"] == "playground.case/v2", "expected a case")
    return cast(
        ExecutionCase, {key: data[key] for key in ("id", "task", "inputs", "requires", "outputs")}
    )


@dataclass(frozen=True)
class ProviderRegistration:
    """Pure adapter contract, not an adapter instance or an import path.

    configuration_schema owns the closed object {settings,input_mapping,output_mapping}.
    Runtime preflight still has to confirm authored capability claims in V41-003/004.
    """

    configuration_schema: dict[str, Any]
    capabilities: frozenset[str]


@dataclass(frozen=True)
class ScorerRegistration:
    implementation_sha256: str
    parameters_schema: dict[str, Any]
    output_media_types: Mapping[str, frozenset[str]]
    expected_schema: dict[str, Any] | None = None
    accepts_partial: bool = False
    metric_units: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Registrations:
    providers: Mapping[str, ProviderRegistration] = field(default_factory=dict)
    scorers: Mapping[str, ScorerRegistration] = field(default_factory=dict)
    normalizers: Mapping[str, str] = field(default_factory=dict)


def _owned_schema(data: Any, schema: dict[str, Any]) -> None:
    """Registrations are trusted local schemas but may not trigger remote resolution."""

    def local(value: Any) -> None:
        if isinstance(value, dict):
            for key, child in value.items():
                if key in ("$ref", "$dynamicRef"):
                    _require(
                        isinstance(child, str) and child.startswith("#"),
                        "registration references must be local",
                    )
                local(child)
        elif isinstance(value, list):
            for child in value:
                local(child)

    local(schema)
    _require(
        schema.get("type") == "object" and schema.get("additionalProperties") is False,
        "registration must own a closed object schema",
    )
    Draft202012Validator.check_schema(schema)
    _validate_schema(data, schema)


def validate_binding(binding: Binding, registrations: Registrations) -> None:
    validate_document(binding)
    provider = registrations.providers.get(binding["provider"])
    _require(provider is not None, "provider is not locally registered", "capability_unsupported")
    assert provider is not None
    _owned_schema(
        {key: binding[key] for key in ("settings", "input_mapping", "output_mapping")},
        provider.configuration_schema,
    )
    _require(
        set(binding["capabilities"]) <= provider.capabilities,
        "binding invents provider capabilities",
        "capability_unsupported",
    )
    _unique(binding["normalizers"], "id")
    for normalizer in binding["normalizers"]:
        _require(
            registrations.normalizers.get(normalizer["id"]) == normalizer["implementation_sha256"],
            "normalizer is unregistered or changed",
            "pin_mismatch",
        )


def resolve_bytes(ref: DocumentRef | BlobRef, resources: Mapping[str, bytes]) -> bytes:
    """Resolve logical keys only. Never open a document-supplied host path or URL."""
    _validate_schema(
        ref,
        {
            "$ref": "urn:playground:portable:common#/$defs/"
            + ("BlobRef" if "size_bytes" in ref else "DocumentRef")
        },
    )
    _refs_safe(ref)
    raw = resources.get(ref["resource"])
    _require(isinstance(raw, bytes), "referenced bytes are missing", "output_missing")
    assert isinstance(raw, bytes)
    _require(digest(raw) == ref["sha256"], "retained bytes differ from pin", "pin_mismatch")
    if "size_bytes" in ref:
        _require(len(raw) == ref["size_bytes"], "blob size mismatch", "output_invalid")
    return raw


def _resolve_document(
    ref: DocumentRef, resources: Mapping[str, bytes], kind: str
) -> dict[str, Any]:
    record = load_document(resolve_bytes(ref, resources)).data
    _require(record["schema_version"] == SCHEMA_PREFIX + kind, "wrong referenced document kind")
    return cast(dict[str, Any], record)


def _verify_refs(value: Any, resources: Mapping[str, bytes]) -> None:
    if isinstance(value, dict):
        if "resource" in value and "sha256" in value:
            resolve_bytes(value, resources)
        else:
            for child in value.values():
                _verify_refs(child, resources)
    elif isinstance(value, list):
        for child in value:
            _verify_refs(child, resources)


def assessment_decision(check_specs: list[dict[str, Any]], checks: list[dict[str, Any]]) -> str:
    """Pure decision precedence, shared by validation and future scorer orchestration."""
    _unique(check_specs, "id")
    _unique(checks, "id")
    by_id = {c["id"]: c for c in checks}
    _require(set(by_id) <= {c["id"] for c in check_specs}, "assessment invents a check")
    required = [c for c in check_specs if c["required"]]
    _require(bool(required), "decision needs a required check")
    statuses = [
        (by_id.get(c["id"], {}).get("status", "not_scored"), c.get("allow_not_applicable", False))
        for c in required
    ]
    if any(status == "error" for status, _ in statuses):
        return "error"
    if any(status == "fail" for status, _ in statuses):
        return "fail"
    if any(
        status == "not_scored" or (status == "not_applicable" and not allowed)
        for status, allowed in statuses
    ):
        return "incomplete"
    return "pass"


@dataclass(frozen=True)
class ValidatedBundle:
    plan: FrozenRecord
    expected_members: frozenset[str]
    result_count: int
    assessment_count: int


def validate_bundle(
    plan_ref: DocumentRef,
    resources: Mapping[str, bytes],
    registrations: Registrations,
    *,
    result_refs: tuple[DocumentRef, ...] = (),
    assessment_refs: tuple[DocumentRef, ...] = (),
    submission_refs: tuple[DocumentRef, ...] = (),
    comparison_refs: tuple[DocumentRef, ...] = (),
) -> ValidatedBundle:
    """Validate an exact frozen matrix and explicitly selected observations, offline.

    No planning, adapter execution, scoring, recovery or report generation happens here.
    Missing observations are allowed; missing authority or bytes claimed complete are not.
    """
    _require(
        all(
            len(refs) <= MAX_MEMBERS
            for refs in (result_refs, assessment_refs, submission_refs, comparison_refs)
        ),
        "bundle record count limit exceeded",
    )
    raw_plan = resolve_bytes(plan_ref, resources)
    _require(raw_plan.lstrip().startswith(b"{"), "frozen plan must be UTF-8 JSON")
    plan = _resolve_document(plan_ref, resources, "plan/v1")
    experiment = _resolve_document(plan["experiment_ref"], resources, "experiment/v1")
    _require(
        plan["experiment_id"] == experiment["id"], "experiment identity changed", "pin_mismatch"
    )
    for key in ("variants", "budgets", "comparison", "publication"):
        _require(plan[key] == experiment[key], "frozen experiment settings changed", "pin_mismatch")
    _require(
        [s["ref"] for s in plan["suites"]] == experiment["suites"],
        "frozen suites changed",
        "pin_mismatch",
    )
    bindings = {}
    for variant in plan["variants"]:
        binding = _resolve_document(variant["binding"], resources, "binding/v1")
        validate_binding(cast(Binding, binding), registrations)
        bindings[variant["id"]] = binding
    suites, cases, expected = {}, {}, {}
    for resolved in plan["suites"]:
        suite = _resolve_document(resolved["ref"], resources, "suite/v2")
        _require(suite["id"] == resolved["id"], "suite identity changed", "pin_mismatch")
        suites[suite["id"]] = suite
        _verify_refs(suite["provenance"], resources)
        seen = set()
        for case_ref in suite["cases"]:
            case = _resolve_document(case_ref, resources, "case/v2")
            _require(case["id"] not in seen, "suite contains duplicate case IDs", "member_conflict")
            seen.add(case["id"])
            cases[suite["id"], case["id"]] = case
            _verify_refs(case, resources)
            _validate_scoring_contract(suite, case, registrations, resources)
            for variant in plan["variants"]:
                for sample in range(1, experiment["repetitions"] + 1):
                    mid = member_id(
                        experiment["id"], suite["id"], case["id"], sample, variant["id"]
                    )
                    expected[mid] = (case_ref["sha256"], variant["binding"]["sha256"])
                    _require(
                        len(expected) <= min(MAX_MEMBERS, plan["budgets"]["max_members"]),
                        "expanded matrix exceeds limit",
                    )
    members = {m["member_id"]: m for m in plan["members"]}
    _require(
        set(members) == set(expected),
        "frozen matrix has missing or foreign members",
        "member_conflict",
    )
    for mid, member in members.items():
        _require(
            (member["case_sha256"], member["binding_sha256"]) == expected[mid],
            "member source/binding pins changed",
            "pin_mismatch",
        )
        case = cases[member["suite_id"], member["case_id"]]
        binding = bindings[member["variant_id"]]
        supported = set(case["requires"]) <= set(binding["capabilities"])
        _require(
            member["eligibility"] != "eligible" or supported,
            "eligible member lacks capabilities",
            "capability_unsupported",
        )
        if member["eligibility"] == "eligible":
            _require(
                set(case["inputs"]) <= set(binding["input_mapping"]), "input mapping misses a role"
            )
            _require(
                {k for k, v in case["outputs"].items() if v["required"]}
                <= set(binding["output_mapping"]),
                "output mapping misses a required role",
            )
    result_map: dict[str, tuple[DocumentRef, dict[str, Any]]] = {}
    for ref in result_refs:
        result = _resolve_document(ref, resources, "result/v2")
        mid = result["member_id"]
        _require(mid in members, "result claims a foreign member", "member_conflict")
        _require(
            mid not in result_map, "multiple selected results claim one member", "member_conflict"
        )
        _validate_result_authority(
            result,
            plan_ref,
            plan,
            members[mid],
            cases[members[mid]["suite_id"], members[mid]["case_id"]],
            bindings[members[mid]["variant_id"]],
            resources,
        )
        result_map[mid] = (ref, result)
    assessments: dict[str, tuple[DocumentRef, dict[str, Any]]] = {}
    for ref in assessment_refs:
        assessment = _resolve_document(ref, resources, "assessment/v1")
        mid = assessment["member_id"]
        _require(mid in result_map, "assessment has no selected result", "pin_mismatch")
        _require(
            mid not in assessments,
            "multiple selected assessments claim one member",
            "member_conflict",
        )
        member = members[mid]
        suite = suites[member["suite_id"]]
        case = cases[member["suite_id"], member["case_id"]]
        _require(
            assessment["result_ref"] == result_map[mid][0],
            "assessment refers to a different result",
            "pin_mismatch",
        )
        suite_ref = next(s["ref"] for s in plan["suites"] if s["id"] == suite["id"])
        _require(assessment["suite_ref"] == suite_ref, "assessment suite changed", "pin_mismatch")
        _validate_assessment(assessment, suite, case, result_map[mid][1], registrations, resources)
        assessments[mid] = (ref, assessment)
    confirmed_submissions: set[str] = set()
    intents: dict[tuple[str, str, str], tuple[str, str]] = {}
    for ref in submission_refs:
        submission = _resolve_document(ref, resources, "submission/v1")
        mid = submission["member_id"]
        _require(
            mid in members and submission["plan_sha256"] == plan_ref["sha256"],
            "submission belongs to a different plan/member",
            "submission_conflict",
        )
        binding = bindings[members[mid]["variant_id"]]
        _require(
            submission["provider"] == binding["provider"]
            and submission["connection_id"] == binding["connection"],
            "submission provider identity differs",
            "submission_conflict",
        )
        resolve_bytes(submission["request"], resources)
        key = (submission["provider"], submission["connection_id"], submission["idempotency_key"])
        identity = (mid, submission["request_sha256"])
        _require(
            key not in intents or intents[key] == identity,
            "idempotency key reused for different request/member",
            "submission_conflict",
        )
        intents[key] = identity
        if any(r["status"] == "accepted" and r["execution_refs"] for r in submission["receipts"]):
            confirmed_submissions.add(mid)
    for ref in comparison_refs:
        comparison = _resolve_document(ref, resources, "comparison/v1")
        _require(
            comparison["plan_ref"] == plan_ref
            and comparison["experiment_ref"] == plan["experiment_ref"],
            "comparison refers to a different plan",
            "pin_mismatch",
        )
        _require(
            comparison["result_refs"] == list(result_refs)
            and comparison["assessment_refs"] == list(assessment_refs),
            "comparison selection changed",
            "pin_mismatch",
        )
        selected_receipts = (
            comparison.get("extensions", {})
            .get("playground:comparison-evidence", {})
            .get("submission_refs")
        )
        if selected_receipts is not None:
            _require(
                selected_receipts == list(submission_refs),
                "comparison receipt selection changed",
                "pin_mismatch",
            )
        _validate_comparison_counts(
            comparison,
            plan,
            result_map,
            assessments,
            confirmed_submissions if submission_refs or selected_receipts is not None else None,
        )
        from .comparison import GATES_KEY, GATES_SCHEMA, conclusion_for

        gates = experiment.get("extensions", {}).get(GATES_KEY)
        if gates is not None:
            _owned_schema(gates, GATES_SCHEMA)
        expected_conclusion, _ = conclusion_for(
            plan,
            comparison["counts"],
            comparison["quality"],
            comparison["usage"],
            comparison["paired_differences"],
            gates,
        )
        _require(
            comparison["conclusion"] == expected_conclusion,
            "comparison conclusion disagrees with the frozen gates",
        )

    return ValidatedBundle(
        FrozenRecord(raw_plan), frozenset(members), len(result_map), len(assessments)
    )


def expected_role(case: dict[str, Any], role: str) -> BlobRef:
    """Resolve either evaluator partition; ambiguous names cannot overwrite truth."""
    ground_truth = case["evaluation"]["ground_truth"]
    assertions = case["evaluation"]["assertions"]
    _require(
        not (set(ground_truth) & set(assertions)), "expected-data role is ambiguous", "pin_mismatch"
    )
    ref = ground_truth.get(role, assertions.get(role))
    _require(ref is not None, "missing expected-data role", "pin_mismatch")
    return ref


def _validate_scoring_contract(
    suite: dict[str, Any],
    case: dict[str, Any],
    registrations: Registrations,
    resources: Mapping[str, bytes],
) -> None:
    for check in suite["scoring"]["checks"]:
        scorer = registrations.scorers.get(check["scorer"])
        _require(scorer is not None, "scorer is not locally registered", "scorer_error")
        assert scorer is not None
        _require(
            scorer.implementation_sha256 == check["implementation_sha256"],
            "scorer implementation changed",
            "pin_mismatch",
        )
        _owned_schema(check["parameters"], scorer.parameters_schema)
        for role, media in scorer.output_media_types.items():
            _require(
                role in case["outputs"] and bool(set(case["outputs"][role]["media_types"]) & media),
                "case lacks scorer output contract",
            )
        role = check["ground_truth_role"]
        _require(
            (role is not None) == (scorer.expected_schema is not None),
            "expected-data role and scorer contract disagree",
        )
        if role is not None:
            expected = expected_role(case, role)
            _require(expected is not None, "missing expected-data role", "pin_mismatch")
            assert scorer.expected_schema is not None and expected is not None
            _owned_schema(parse_bytes(resolve_bytes(expected, resources)), scorer.expected_schema)


def _validate_result_authority(
    result: dict[str, Any],
    plan_ref: DocumentRef,
    plan: dict[str, Any],
    member: dict[str, Any],
    case: dict[str, Any],
    binding: dict[str, Any],
    resources: Mapping[str, bytes],
) -> None:
    _require(
        result["experiment_id"] == plan["experiment_id"]
        and result["plan_sha256"] == plan_ref["sha256"],
        "result plan changed",
        "pin_mismatch",
    )
    _require(
        member["eligibility"] == "eligible" or result["execution"]["state"] == "not_submitted",
        "ineligible member has an execution",
    )
    for execution in result["execution"]["refs"]:
        _require(
            execution["provider"] == binding["provider"]
            and execution["connection_id"] == binding["connection"],
            "result has a foreign execution",
            "member_conflict",
        )
    _require(set(result["outputs"]) <= set(case["outputs"]), "result invents an output role")
    missing = {
        role
        for role, spec in case["outputs"].items()
        if spec["required"] and role not in result["outputs"]
    }
    for role, blob in result["outputs"].items():
        _require(
            blob["media_type"] in case["outputs"][role]["media_types"],
            "output media type does not match contract",
            "output_invalid",
        )
        try:
            resolve_bytes(blob, resources)
        except FormatError as error:
            if error.code != "output_missing":
                raise
            if case["outputs"][role]["required"]:
                missing.add(role)
    _require(
        missing <= set(result["collection"]["gaps"]),
        "missing outputs are not explicit",
        "output_missing",
    )
    _require(
        not missing or result["collection"]["status"] != "complete",
        "collection claims unavailable required bytes",
        "output_missing",
    )
    _verify_refs(result["provenance"], resources)
    _verify_refs(result["evidence"], resources)
    _verify_refs(result["usage"], resources)
    previous = result["previous_result"]
    seen = set()
    current = result
    while previous is not None:
        _require(
            previous["sha256"] not in seen and len(seen) < MAX_MEMBERS,
            "cyclic or over-limit result history",
        )
        seen.add(previous["sha256"])
        prior = _resolve_document(previous, resources, "result/v2")
        _require(
            all(prior[k] == result[k] for k in ("experiment_id", "member_id", "plan_sha256")),
            "result history crosses identity",
            "member_conflict",
        )
        _require(
            _time(prior["observed_at"]) <= _time(current["observed_at"]),
            "result history moves backwards",
        )
        current, previous = prior, prior["previous_result"]


def _validate_assessment(
    assessment: dict[str, Any],
    suite: dict[str, Any],
    case: dict[str, Any],
    result: dict[str, Any],
    registrations: Registrations,
    resources: Mapping[str, bytes],
) -> None:
    specs = suite["scoring"]["checks"]
    pins = [
        {
            "check_id": s["id"],
            "scorer": s["scorer"],
            "implementation_sha256": s["implementation_sha256"],
        }
        for s in specs
    ]
    _require(assessment["scorer_pins"] == pins, "assessment scorer pins changed", "pin_mismatch")
    expected = {
        s["ground_truth_role"]: expected_role(case, s["ground_truth_role"])
        for s in specs
        if s["ground_truth_role"] is not None
    }
    expected.update(case["evaluation"]["assertions"])
    _require(
        assessment["expected_refs"] == expected, "assessment expected data changed", "pin_mismatch"
    )
    _verify_refs(assessment["expected_refs"], resources)
    _verify_refs(assessment["checks"], resources)
    _require(
        assessment["decision"] == assessment_decision(specs, assessment["checks"]),
        "assessment decision violates required-check precedence",
    )
    for check in assessment["checks"]:
        spec = next(s for s in specs if s["id"] == check["id"])
        scorer = registrations.scorers[spec["scorer"]]
        for metric in check["metrics"]:
            _require(
                scorer.metric_units.get(metric["name"]) == metric["unit"],
                "metric is not declared by the pinned scorer",
            )
        _require(
            result["collection"]["status"] == "complete"
            or scorer.accepts_partial
            or check["status"] in ("not_scored", "error"),
            "scorer does not accept incomplete output",
        )


def _validate_comparison_counts(
    comparison: dict[str, Any],
    plan: dict[str, Any],
    results: dict[str, Any],
    assessments: dict[str, Any],
    submitted_members: set[str] | None = None,
) -> None:
    _require(
        all(comparison[k] == plan["comparison"][k] for k in ("baseline", "candidate")),
        "comparison arms changed",
        "pin_mismatch",
    )
    _require(
        not comparison["membership_conflicts"],
        "conflicted observations need receipt adjudication",
        "member_conflict",
    )
    for variant in plan["variants"]:
        arm = variant["id"]
        rows = [m for m in plan["members"] if m["variant_id"] == arm]
        counts, quality = _counts(rows, results, assessments, submitted_members)
        _require(
            comparison["counts"][arm] == counts and comparison["quality"][arm] == quality,
            "comparison counts disagree with selected observations",
        )
        for suite in plan["suites"]:
            suite_counts, _ = _counts(
                [m for m in rows if m["suite_id"] == suite["id"]],
                results,
                assessments,
                submitted_members,
            )
            _require(
                comparison["suite_counts"].get(suite["id"], {}).get(arm) == suite_counts,
                "per-suite denominator is missing or incorrect",
            )
    _require(
        set(comparison["suite_counts"]) == {s["id"] for s in plan["suites"]},
        "comparison invents a suite",
    )
    _validate_usage_summaries(comparison, plan, results)
    _validate_pairs(comparison, plan, results, assessments)


def _validate_usage_summaries(
    comparison: dict[str, Any], plan: dict[str, Any], results: dict[str, Any]
) -> None:
    for summary in comparison["usage"].values():
        rows = [m for m in plan["members"] if m["variant_id"] == summary["variant_id"]]
        values = []
        for member in rows:
            result = results.get(member["member_id"], (None, None))[1]
            if result:
                measure = result["usage"][summary["measure"]]
                if measure["completeness"] == "complete":
                    values.append(measure["value"])
        values.sort()
        _require(
            summary["expected_members"] == len(rows) and summary["covered_members"] == len(values),
            "usage coverage mismatch",
        )
        _require(summary["total"] == (sum(values) if values else None), "usage total mismatch")
        for key, fraction in (("p50", 0.5), ("p90", 0.9)):
            _require(
                summary[key] == (values[math.ceil(fraction * len(values)) - 1] if values else None),
                "usage nearest-rank quantile mismatch",
            )


def matching_usage_scopes(measures: list[dict[str, Any]], results: list[dict[str, Any]]) -> bool:
    """Compare complete member coverage, never partial time windows or opaque IDs."""
    intervals = [measure["scope"]["interval"] for measure in measures]
    if bool(intervals[0]) != bool(intervals[1]):
        return False
    for measure, result in zip(measures, results, strict=True):
        scope = measure["scope"]
        if scope["missing"] or scope["execution_refs"] != result["execution"]["refs"]:
            return False
        interval = scope["interval"]
        if interval:
            start, end = result["execution"]["started_at"], result["execution"]["finished_at"]
            if (
                start is None
                or end is None
                or _time(interval["start"]) != _time(start)
                or _time(interval["end"]) != _time(end)
            ):
                return False
    return True


def _validate_pairs(
    comparison: dict[str, Any],
    plan: dict[str, Any],
    results: dict[str, Any],
    assessments: dict[str, Any],
) -> None:
    arms = (comparison["baseline"], comparison["candidate"])
    pairs: dict[tuple[str, str, int], dict[str, str]] = {}
    for member in plan["members"]:
        key = (member["suite_id"], member["case_id"], member["sample"])
        pairs.setdefault(key, {})[member["variant_id"]] = member["member_id"]
    for summary in comparison["paired_differences"]:
        differences = {}
        dimension = summary["dimension"]
        _require(
            dimension in CORE_UNITS or dimension in ("execution_success", "quality_pass"),
            "comparison dimension needs a registered metric contract",
        )
        for key, members in pairs.items():
            observed = [results.get(members[arm], (None, None))[1] for arm in arms]
            if not all(observed):
                continue
            values = None
            if dimension in CORE_UNITS:
                measures = [r["usage"][dimension] for r in observed]
                if all(m["completeness"] == "complete" for m in measures) and matching_usage_scopes(
                    measures, observed
                ):
                    values = [m["value"] for m in measures]
            elif dimension == "execution_success":
                if all(
                    r["execution"]["state"] in ("succeeded", "failed", "cancelled")
                    for r in observed
                ):
                    values = [int(r["execution"]["state"] == "succeeded") for r in observed]
            else:
                judgments = [assessments.get(members[arm], (None, None))[1] for arm in arms]
                if all(a and a["decision"] in ("pass", "fail") for a in judgments):
                    values = [int(a["decision"] == "pass") for a in judgments]
            if values is not None:
                differences[key] = values[1] - values[0]
        actual = {}
        for item in summary["differences"]:
            key = (item["suite_id"], item["case_id"], item["sample"])
            _require(key not in actual, "duplicate paired observation", "member_conflict")
            _require(item["unit"] == CORE_UNITS.get(dimension, "boolean"), "pair unit mismatch")
            actual[key] = item["value"]
        excluded = [(i["suite_id"], i["case_id"], i["sample"]) for i in summary["excluded"]]
        _require(
            actual == differences and summary["paired"] == len(differences),
            "paired values or denominator disagree with observations",
        )
        _require(
            len(excluded) == len(set(excluded)) and set(excluded) == set(pairs) - set(actual),
            "excluded pair reasons are missing or duplicated",
        )


def _counts(
    rows: list[dict[str, Any]],
    results: dict[str, Any],
    assessments: dict[str, Any],
    submitted_members: set[str] | None = None,
) -> tuple[dict[str, int], dict[str, Any]]:
    counts = dict.fromkeys(
        (
            "expected",
            "eligible",
            "unsupported",
            "blocked",
            "submitted",
            "terminal",
            "missing",
            "conflicting",
            "collection_complete",
            "scored",
            "quality_passed",
        ),
        0,
    )
    succeeded, end_to_end = 0, 0
    for member in rows:
        mid = member["member_id"]
        counts["expected"] += 1
        counts[member["eligibility"]] += 1
        result = results.get(mid, (None, None))[1]
        assessment = assessments.get(mid, (None, None))[1]
        submitted = (
            mid in submitted_members
            if submitted_members is not None
            else bool(result and result["execution"]["refs"])
        )
        counts["submitted"] += submitted
        counts["missing"] += not submitted
        complete = bool(result and result["collection"]["status"] == "complete")
        passed = bool(assessment and assessment["decision"] == "pass")
        success = bool(result and result["execution"]["state"] == "succeeded")
        counts["terminal"] += bool(
            result and result["execution"]["state"] in ("succeeded", "failed", "cancelled")
        )
        counts["collection_complete"] += complete
        counts["scored"] += bool(assessment and assessment["decision"] in ("pass", "fail"))
        counts["quality_passed"] += passed
        succeeded += success
        end_to_end += member["eligibility"] == "eligible" and success and complete and passed

    def ratio(numerator: int, denominator: int) -> dict[str, Any]:
        return {
            "numerator": numerator,
            "denominator": denominator,
            "value": numerator / denominator if denominator else None,
        }

    return counts, {
        "execution_success": ratio(succeeded, len(rows)),
        "end_to_end_pass": ratio(end_to_end, len(rows)),
        "conditional_quality": ratio(counts["quality_passed"], counts["scored"]),
    }


def public_projection(record: FrozenRecord) -> dict[str, Any]:
    """A deliberately narrow publication DTO, never a redacted private record.

    Free text, resource paths, requests, expected refs, config, extensions and raw
    provenance are not published. This projection is not executable/recoverable.
    Its identity is separate from the source schema; do not load it as a full record.
    """
    data = cast(dict[str, Any], record.data)
    result: dict[str, Any] = {
        "schema_version": "playground.public-projection/v1",
        "source_schema_version": data["schema_version"],
        "source_record_sha256": record.sha256,
    }
    for key in ("id", "experiment_id", "member_id", "plan_sha256", "created_at", "observed_at"):
        if key in data:
            result[key] = data[key]
    kind = data["schema_version"].removeprefix(SCHEMA_PREFIX)
    if kind == "binding/v1":
        result["provider"] = data["provider"]
        result["capabilities"] = data["capabilities"]
    if kind == "plan/v1":
        result["members"] = [
            {
                k: member[k]
                for k in (
                    "member_id",
                    "suite_id",
                    "case_id",
                    "case_sha256",
                    "variant_id",
                    "sample",
                    "binding_sha256",
                    "eligibility",
                )
            }
            for member in data["members"]
        ]
    if kind == "result/v2":
        result["execution"] = {
            k: data["execution"][k] for k in ("refs", "state", "started_at", "finished_at")
        }
        result["collection"] = data["collection"]
        result["outputs"] = {
            role: {k: blob[k] for k in ("sha256", "media_type", "size_bytes")}
            for role, blob in data["outputs"].items()
        }
        result["usage"] = {
            name: {k: measure[k] for k in ("value", "unit", "completeness")}
            for name, measure in data["usage"].items()
        }
    if kind == "assessment/v1":
        result["decision"] = data["decision"]
        result["result_sha256"] = data["result_ref"]["sha256"]
        result["checks"] = [
            {"id": check["id"], "status": check["status"], "metrics": check["metrics"]}
            for check in data["checks"]
        ]
    if kind == "submission/v1":
        result["status"] = data["status"]
    if kind == "comparison/v1":
        for key in ("baseline", "candidate", "counts", "suite_counts", "quality", "conclusion"):
            result[key] = data[key]
    # The caller hashes these returned bytes, not the private source bytes.
    return json.loads(json_bytes(result))
