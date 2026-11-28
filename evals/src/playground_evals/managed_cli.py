"""Explicit native Eval operations; one requested mutation per invocation."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

from .catalog import Catalog
from .errors import ValidationError
from .formats import MAX_DOCUMENT_BYTES, FormatError, parse_bytes
from .managed import ManagedClient, import_projects
from .paths import discover_repository


def add_commands(commands):
    managed = commands.add_parser(
        "managed", help="import datasets and control native Contractor Evals"
    )
    actions = managed.add_subparsers(dest="managed_command", required=True)
    for name in (
        "capabilities",
        "import-projects",
        "import",
        "create",
        "command",
        "show",
        "command-status",
        "members",
        "report",
    ):
        action = actions.add_parser(name)
        action.add_argument("--api-url", default=os.environ.get("CONTRACTOR_API_URL"))
        action.add_argument("--api-token", default=os.environ.get("CONTRACTOR_API_TOKEN", ""))
        if name in {"import-projects", "import", "create"}:
            action.add_argument(
                "--project-id", required=True, help="existing evaluation Project ID"
            )
        if name in {"import-projects", "import", "create", "command"}:
            action.add_argument(
                "--key", required=True, help="stable key; reuse on ambiguous failures"
            )
        if name in {"import", "create", "command"}:
            action.add_argument(
                "--request", required=True, type=Path, help="exact JSON/YAML DTO file"
            )
        if name == "import-projects":
            action.add_argument("--dataset-id", required=True)
            action.add_argument("--suite", required=True)
            action.add_argument("--project", action="append", required=True)
        if name in {"command", "show", "command-status", "members", "report"}:
            action.add_argument("--experiment-id", required=True)
        if name == "command":
            action.add_argument("--etag", required=True, help="ETag observed before this command")
        if name == "command-status":
            action.add_argument("--command-id", required=True)


def command(arguments: argparse.Namespace) -> int:
    from .cli import _require_api_url

    _require_api_url(arguments.api_url)
    request = None
    if getattr(arguments, "request", None):
        try:
            with arguments.request.open("rb") as reader:
                request = parse_bytes(reader.read(MAX_DOCUMENT_BYTES + 1))
        except (OSError, FormatError) as error:
            raise ValidationError("invalid or unreadable managed request file") from error
    with ManagedClient(arguments.api_url, arguments.api_token) as client:
        name = arguments.managed_command
        if name == "capabilities":
            result = client.capabilities()
        elif name == "import-projects":
            result = import_projects(
                client,
                Catalog(discover_repository(arguments.repo)),
                project_id=arguments.project_id,
                dataset_id=arguments.dataset_id,
                suite_id=arguments.suite,
                projects=arguments.project,
                key=arguments.key,
            )
        elif name == "import":
            result = client.import_dataset(arguments.project_id, request, key=arguments.key)
        elif name == "create":
            receipt, etag = client.create_native(arguments.project_id, request, key=arguments.key)
            result = {"receipt": receipt, "etag": etag}
        elif name == "command":
            receipt, etag = client.command(
                arguments.experiment_id,
                request,
                key=arguments.key,
                etag=arguments.etag,
            )
            result = {"receipt": receipt, "etag": etag}
        elif name == "show":
            experiment, etag = client.experiment(arguments.experiment_id)
            result = {"experiment": experiment, "etag": etag}
        elif name == "command-status":
            result = client.command_status(arguments.experiment_id, arguments.command_id)
        elif name == "members":
            result = client.members(arguments.experiment_id)
        else:
            result = client.report(arguments.experiment_id)
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0
