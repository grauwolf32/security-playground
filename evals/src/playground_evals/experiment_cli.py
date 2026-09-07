"""Explicit portable experiment commands; local connections never enter a bundle."""

from __future__ import annotations

import argparse
import json
import os
import sys
from contextlib import ExitStack
from datetime import UTC, datetime
from pathlib import Path

from jsonschema import Draft202012Validator

from .adapters.base import require
from .adapters.bindings import (
    CONTRACTOR_REGISTRATION,
    RECORDED_REGISTRATION,
    TEXT,
    mapping,
    obj,
)
from .adapters.contractor import ContractorAdapter
from .adapters.recorded import RecordedAdapter, RecordedFixture
from .contractor_v2 import ContractorV2Client
from .errors import ContractorError
from .experiment_targets import RecordedTargetService
from .experiments import ExperimentRunner, freeze_plan, write_bundle
from .formats import (
    MAX_DOCUMENT_BYTES,
    FormatError,
    Registrations,
    ScorerRegistration,
    digest,
    load_document,
    parse_bytes,
    resolve_bytes,
)
from .journal import Journal

MAX_BLOB_BYTES = 128 * 1024 * 1024
MAX_BUNDLE_BYTES = 512 * 1024 * 1024
REF = obj({"resource": TEXT, "sha256": TEXT}, ("resource", "sha256"))
CONNECTION = {
    "oneOf": [
        obj(
            {"provider": {"const": "recorded@1"}, "fixtures": mapping(REF)},
            ("provider", "fixtures"),
        ),
        obj(
            {"provider": {"const": "contractor@1"}, "api_url": TEXT, "token_env": TEXT},
            ("provider", "api_url", "token_env"),
        ),
    ]
}
SCORER = obj(
    {
        "implementation": REF,
        "parameters_schema": {"type": "object"},
        "output_media_types": mapping({"type": "array", "items": TEXT, "minItems": 1}),
        "expected_schema": {"type": ["object", "null"]},
        "accepts_partial": {"type": "boolean"},
        "metric_units": mapping(TEXT),
    },
    ("implementation", "parameters_schema", "output_media_types"),
)
ENVIRONMENT = obj(
    {
        "schema_version": {"const": "playground.execution-environment/v1"},
        "connections": mapping(CONNECTION),
        "scorers": {"type": "object", "additionalProperties": SCORER, "maxProperties": 128},
        "publisher_connections": mapping(
            {
                "oneOf": [
                    obj(
                        {"provider": {"const": "contractor@1"}, "api_url": TEXT, "token_env": TEXT},
                        ("provider", "api_url", "token_env"),
                    ),
                    obj(
                        {"provider": {"const": "local@1"}, "root": TEXT, "owner_id": TEXT},
                        ("provider", "root", "owner_id"),
                    ),
                ]
            }
        ),
        "recorded_targets": {"type": "boolean"},
        "builtin_scorers": {"type": "array", "items": TEXT, "uniqueItems": True, "maxItems": 128},
    },
    ("schema_version", "connections", "scorers"),
)


def add_commands(commands) -> None:
    experiment = commands.add_parser("experiment", help="freeze and recover portable experiments")
    actions = experiment.add_subparsers(dest="experiment_command", required=True)
    plan = actions.add_parser("plan", help="freeze a matrix using read-only metadata preflight")
    plan.add_argument("--spec", type=Path, required=True)
    plan.add_argument(
        "--resources", type=Path, help="logical resource root; defaults to spec parent"
    )
    plan.add_argument("--out", type=Path, required=True)
    for name in ("run", "resume"):
        action = actions.add_parser(name, help="execute/reconcile exactly the selected frozen plan")
        action.add_argument("--plan", type=Path, required=True)
        action.add_argument("--environment", type=Path, required=True)
    plan.add_argument("--environment", type=Path, required=True)
    comparison = actions.add_parser(
        "compare", help="compare explicit retained observations without provider traffic"
    )
    comparison.add_argument("--plan", type=Path, required=True)
    comparison.add_argument("--selection", type=Path, required=True)
    comparison.add_argument("--environment", type=Path, required=True)

    publication = actions.add_parser("publish", help="publish or resume safe projections only")
    publication.add_argument("--plan", type=Path, required=True)
    publication.add_argument("--selection", type=Path, required=True)
    publication.add_argument("--environment", type=Path, required=True)
    publication.add_argument("--project", required=True)
    publication.add_argument("--initialize-local", action="store_true")


def read_file(root: Path, resource: str, *, limit=MAX_BLOB_BYTES) -> bytes:
    path = Journal(root).path(resource)
    require(path.is_file(), "required local resource is missing", "output_missing")
    require(path.stat().st_size <= limit, "local resource exceeds size limit", "resource_limit")
    with path.open("rb") as stream:
        raw = stream.read(limit + 1)
    require(len(raw) <= limit, "local resource exceeds size limit", "resource_limit")
    return raw


def reachable_resources(root: Path, first: dict) -> dict[str, bytes]:
    """Retain only exact referenced resources; blobs remain opaque even when JSON."""
    resources = {}
    expanded = set()
    total = 0

    def visit(value):
        nonlocal total
        if isinstance(value, dict) and "resource" in value and "sha256" in value:
            resource = value["resource"]
            if resource not in resources:
                raw = read_file(
                    root,
                    resource,
                    limit=MAX_BLOB_BYTES if "media_type" in value else MAX_DOCUMENT_BYTES,
                )
                total += len(raw)
                require(
                    total <= MAX_BUNDLE_BYTES, "bundle exceeds local size limit", "resource_limit"
                )
                resources[resource] = raw
            resolve_bytes(value, resources)
            if "media_type" not in value and resource not in expanded:
                expanded.add(resource)
                visit(parse_bytes(resources[resource]))
        elif isinstance(value, dict):
            for child in value.values():
                visit(child)
        elif isinstance(value, list):
            for child in value:
                visit(child)

    visit(first)
    return resources


def environment(path: Path, stack: ExitStack, *, resolve_connections: bool = True):
    """Local allowlist of connection constructors and scorer metadata; no imports.

    Scorer implementations are only hashed here. Assessment execution belongs to
    the scorer registry, never to configuration-provided code or module names.
    """
    root = path.absolute().parent
    config = parse_bytes(read_file(root, path.name, limit=MAX_DOCUMENT_BYTES))
    errors = list(Draft202012Validator(ENVIRONMENT).iter_errors(config))
    require(not errors, "invalid local execution environment", "invalid_environment")

    def retained(ref):
        raw = read_file(root, ref["resource"])
        return resolve_bytes(ref, {ref["resource"]: raw})

    scorers, adapters = {}, {}
    if config.get("builtin_scorers"):
        from .scorers.portable import builtins
        from .scorers.services import validator_scorer

        available = builtins()
        for name in config["builtin_scorers"]:
            if name in {"openapi-validation@1", "likec4-validation@1"}:
                available[name] = validator_scorer(name.split("-", 1)[0])
            require(name in available, "builtin scorer unavailable", "scorer_error")
            scorers[name] = available[name].registration
    for name, entry in config["scorers"].items():
        require(name not in scorers, "scorer registration is ambiguous", "scorer_error")
        implementation = retained(entry["implementation"])
        scorers[name] = ScorerRegistration(
            digest(implementation),
            entry["parameters_schema"],
            {role: frozenset(media) for role, media in entry["output_media_types"].items()},
            entry.get("expected_schema"),
            entry.get("accepts_partial", False),
            entry.get("metric_units", {}),
        )
    for connection, entry in (config["connections"] if resolve_connections else {}).items():
        provider = entry["provider"]
        if provider == "contractor@1":
            require(
                entry["token_env"] in os.environ,
                "Contractor token environment variable is missing",
                "connection_unavailable",
            )
            client = stack.enter_context(
                ContractorV2Client(entry["api_url"], os.environ[entry["token_env"]])
            )
            adapters[provider, connection] = ContractorAdapter(client, connection)
        else:
            fixtures = {}
            for name, ref in entry["fixtures"].items():
                data = parse_bytes(retained(ref))
                require(
                    isinstance(data, dict)
                    and set(data)
                    == {
                        "case_projection_sha256",
                        "state",
                        "started_at",
                        "finished_at",
                        "outputs",
                        "pins",
                        "usage",
                    },
                    "invalid recorded fixture",
                    "invalid_environment",
                )
                outputs = {
                    role: (retained(blob), blob["media_type"])
                    for role, blob in data["outputs"].items()
                }
                fixtures[name] = RecordedFixture(
                    data["case_projection_sha256"],
                    data["state"],
                    data["started_at"],
                    data["finished_at"],
                    outputs,
                    data["pins"],
                    data["usage"],
                )
            adapters[provider, connection] = RecordedAdapter(fixtures, connection)
    registrations = Registrations(
        providers={"recorded@1": RECORDED_REGISTRATION, "contractor@1": CONTRACTOR_REGISTRATION},
        scorers=scorers,
    )
    targets = RecordedTargetService() if config.get("recorded_targets") else None
    require(
        targets is None or all(key[0] == "recorded@1" for key in adapters),
        "recorded targets require recorded execution connections",
        "invalid_environment",
    )
    return registrations, adapters, targets


def command(arguments: argparse.Namespace) -> int:
    try:
        with ExitStack() as stack:
            registrations, adapters, targets = environment(
                arguments.environment,
                stack,
                resolve_connections=arguments.experiment_command not in {"compare", "publish"},
            )
            if arguments.experiment_command == "publish":
                return publish_command(arguments, registrations, stack)
            if arguments.experiment_command == "compare":
                return compare_command(arguments, registrations)
            if arguments.experiment_command == "plan":
                spec = arguments.spec.absolute()
                root = (arguments.resources or spec.parent).absolute()
                require(spec.is_relative_to(root), "spec must be inside its resource root")
                logical = spec.relative_to(root).as_posix()
                raw = read_file(root, logical, limit=MAX_DOCUMENT_BYTES)
                ref = {"resource": logical, "sha256": digest(raw)}
                resources = reachable_resources(root, ref)
                frozen = freeze_plan(
                    ref,
                    resources,
                    registrations=registrations,
                    adapters=adapters,
                    created_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                    target_service=targets,
                )
                write_bundle(frozen, arguments.out)
                print(
                    json.dumps(
                        {
                            "plan": str(arguments.out.absolute() / "plan.json"),
                            "sha256": frozen.plan.sha256,
                            "members": len(frozen.plan.data["members"]),
                        }
                    )
                )
                return 0
            plan = arguments.plan.absolute()
            raw = read_file(plan.parent, plan.name, limit=MAX_DOCUMENT_BYTES)
            require(
                load_document(raw).data["schema_version"] == "playground.plan/v1",
                "expected frozen plan",
            )
            expected = {"resource": plan.name, "sha256": digest(raw)}
            result = ExperimentRunner(
                plan.parent,
                registrations=registrations,
                adapters=adapters,
                target_service=targets,
                expected_plan_ref=expected,
            ).run()
            print(json.dumps(result, sort_keys=True))
            return 0 if result["status"] == "complete" else 1
    except ContractorError:
        print(
            "error: publication_unavailable: provider operation failed; "
            "retained intent can be resumed",
            file=sys.stderr,
        )
    except FormatError as error:
        print(f"error: {error}", file=sys.stderr)
    except (OSError, ValueError, TypeError, KeyError):
        # Do not echo local credentials, provider URLs or malformed private documents.
        print(
            "error: invalid_environment: cannot load the required local execution configuration",
            file=sys.stderr,
        )
    return 2


def compare_command(arguments, registrations):
    from .comparison import compare, markdown
    from .experiments import load_bundle_resources
    from .formats import _owned_schema

    plan = arguments.plan.absolute()
    selection = arguments.selection.absolute()
    chosen = parse_bytes(read_file(selection.parent, selection.name, limit=MAX_DOCUMENT_BYTES))
    refs = {"type": "array", "items": REF, "maxItems": 10000}
    _owned_schema(
        chosen,
        obj(
            {
                "plan_sha256": TEXT,
                "result_refs": refs,
                "assessment_refs": refs,
                "submission_refs": refs,
            },
            ("plan_sha256", "result_refs", "assessment_refs", "submission_refs"),
        ),
    )
    with Journal(plan.parent) as journal:
        raw = read_file(plan.parent, plan.name, limit=MAX_DOCUMENT_BYTES)
        plan_ref = {"resource": plan.name, "sha256": digest(raw)}
        require(
            chosen["plan_sha256"] == plan_ref["sha256"],
            "comparison selection uses another plan",
            "pin_mismatch",
        )
        if journal.path("index.json").exists():
            require(
                journal.index["plan_ref"] == plan_ref,
                "selected plan differs from journal authority",
                "pin_mismatch",
            )
        resources = load_bundle_resources(journal)
        value = compare(
            plan_ref=plan_ref,
            resources=resources,
            registrations=registrations,
            result_refs=chosen["result_refs"],
            assessment_refs=chosen["assessment_refs"],
            submission_refs=chosen["submission_refs"],
        )
        journal.put(value.ref["resource"], value.record.raw)
        rendered = value.ref["resource"].removesuffix(".json") + ".md"
        journal.put(rendered, markdown(value).encode())
    print(
        json.dumps(
            {
                "comparison": value.ref,
                "markdown": rendered,
                "conclusion": value.record.data["conclusion"],
            },
            sort_keys=True,
        )
    )
    return 0 if value.record.data["conclusion"] == "pass" else 1


def publish_command(arguments, registrations, stack):
    from .experiments import load_bundle_resources
    from .formats import _owned_schema
    from .publishers import ContractorPublisher, LocalPublisher, Publication

    plan = arguments.plan.absolute()
    selection = arguments.selection.absolute()
    chosen = parse_bytes(read_file(selection.parent, selection.name, limit=MAX_DOCUMENT_BYTES))
    _owned_schema(
        chosen,
        obj(
            {
                "plan_sha256": TEXT,
                "record_refs": {"type": "array", "items": REF, "maxItems": 10000},
            },
            ("plan_sha256", "record_refs"),
        ),
    )
    env_path = arguments.environment.absolute()
    config = parse_bytes(read_file(env_path.parent, env_path.name, limit=MAX_DOCUMENT_BYTES))
    with Journal(plan.parent) as journal:
        raw = read_file(plan.parent, plan.name, limit=MAX_DOCUMENT_BYTES)
        record = load_document(raw)
        require(record.data["schema_version"] == "playground.plan/v1", "expected frozen plan")
        require(
            chosen["plan_sha256"] == record.sha256,
            "publication selected another plan",
            "pin_mismatch",
        )
        policy = record.data["publication"]
        entry = config.get("publisher_connections", {}).get(policy["connection"])
        require(
            entry is not None and entry["provider"] == policy["provider"],
            "explicit publisher connection is missing",
            "connection_unavailable",
        )
        if entry["provider"] == "local@1":
            root = (env_path.parent / entry["root"]).absolute()
            require(root.resolve() != journal.root, "publication destination is the private bundle")
            publisher = LocalPublisher(
                root, policy["connection"], arguments.project, entry["owner_id"]
            )
            if arguments.initialize_local:
                publisher.initialize()
        else:
            require(not arguments.initialize_local, "local initialization needs a local publisher")
            require(
                entry["token_env"] in os.environ,
                "publisher token is unavailable",
                "connection_unavailable",
            )
            client = stack.enter_context(
                ContractorV2Client(entry["api_url"], os.environ[entry["token_env"]])
            )
            publisher = ContractorPublisher(client, policy["connection"], arguments.project)
        result = Publication(journal, publisher).run(
            plan_ref={"resource": plan.name, "sha256": record.sha256},
            record_refs=chosen["record_refs"],
            resources=load_bundle_resources(journal),
            registrations=registrations,
            observed_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        )
    print(json.dumps(result, sort_keys=True))
    return 0
