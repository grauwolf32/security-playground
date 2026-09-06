from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from .catalog import Catalog
from .contractor_v2 import ContractorV2Client
from .corpora import CorpusManager, source_sparse_path
from .errors import PlaygroundError, ValidationError
from .paths import discover_repository
from .runner import ProjectRunOptions, run_project_suite
from .targets import project_target
from .xbow import selected_benchmarks, subset_sparse_paths
from .xbow_runner import XbowRunOptions, run_xbow_subset


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="playground-eval")
    root.add_argument("--repo", type=Path, help="playground-v2 repository root")
    commands = root.add_subparsers(dest="command", required=True)

    from .experiment_cli import add_commands

    add_commands(commands)
    commands.add_parser("validate", help="validate manifests and cross-references")

    list_parser = commands.add_parser("list", help="list catalog entries")
    list_parser.add_argument("kind", choices=("projects", "suites"))

    corpus = commands.add_parser("corpus", help="manage pinned external corpora")
    corpus_commands = corpus.add_subparsers(dest="corpus_command", required=True)
    fetch = corpus_commands.add_parser("fetch")
    fetch.add_argument("name", choices=("xbow", "cve-bench"))
    fetch.add_argument("--subset", default="smoke")
    fetch.add_argument("--project", action="append", default=[])

    run = commands.add_parser("run-project", help="run one Contractor v2 project evaluation")
    run.add_argument("--suite", required=True)
    run.add_argument("--project", required=True)
    run.add_argument("--case")
    run.add_argument("--target-url")
    run.add_argument("--launch-target", action="store_true")
    run.add_argument(
        "--engine", choices=("auto", "docker", "podman", "podman-compose"), default="auto"
    )
    run.add_argument("--startup-timeout", type=float, default=240)
    run.add_argument("--runtime-label", action="append", default=[])
    run.add_argument("--timeout", type=float, default=1800)
    _api_arguments(run)

    xbow = commands.add_parser("xbow", help="list or run the XBOW flag-capture track")
    xbow_commands = xbow.add_subparsers(dest="xbow_command", required=True)
    xbow_list = xbow_commands.add_parser("list")
    xbow_list.add_argument("--subset", default="curated-v1")
    xbow_list.add_argument("--fetch", action="store_true")
    xbow_run = xbow_commands.add_parser("run")
    xbow_run.add_argument("--subset", default="smoke")
    xbow_run.add_argument("--id", action="append", default=[])
    xbow_run.add_argument("--runtime-label", action="append", default=[])
    xbow_run.add_argument(
        "--engine", choices=("auto", "docker", "podman", "podman-compose"), default="auto"
    )
    xbow_run.add_argument("--startup-timeout", type=float, default=240)
    xbow_run.add_argument("--run-timeout", type=float, default=1500)
    xbow_run.add_argument("--fetch", action="store_true")
    _api_arguments(xbow_run)
    return root


def _api_arguments(target: argparse.ArgumentParser) -> None:
    target.add_argument("--api-url", default=os.environ.get("CONTRACTOR_API_URL"))
    target.add_argument("--api-token", default=os.environ.get("CONTRACTOR_API_TOKEN", ""))


def main(argv: list[str] | None = None) -> int:
    arguments = parser().parse_args(argv)
    try:
        if arguments.command == "experiment":
            from .experiment_cli import command

            return command(arguments)
        paths = discover_repository(arguments.repo)
        catalog = Catalog(paths)
        if arguments.command == "validate":
            issues = catalog.validate()
            if issues:
                for issue in issues:
                    print(issue, file=sys.stderr)
                return 1
            print(f"valid: {len(catalog.projects())} projects, {len(catalog.suites())} suites")
            return 0
        if arguments.command == "list":
            values = catalog.projects() if arguments.kind == "projects" else catalog.suites()
            for value in values:
                print(value.id)
            return 0
        if arguments.command == "corpus":
            return _corpus_command(catalog, arguments)
        if arguments.command == "run-project":
            _require_api_url(arguments.api_url)
            catalog.require_valid()
            if arguments.launch_target and arguments.target_url:
                raise ValidationError("choose either --launch-target or --target-url")
            with ContractorV2Client(arguments.api_url, arguments.api_token) as client:
                target = None
                target_url = arguments.target_url
                try:
                    if arguments.launch_target:
                        target = project_target(
                            paths,
                            catalog.project(arguments.project),
                            engine=arguments.engine,
                            startup_timeout=arguments.startup_timeout,
                        )
                        target.start()
                        target_url = target.base_url
                    outcome = run_project_suite(
                        catalog,
                        client,
                        project_id=arguments.project,
                        suite_id=arguments.suite,
                        options=ProjectRunOptions(
                            case_id=arguments.case,
                            target_url=target_url,
                            runtime_labels=tuple(arguments.runtime_label),
                            timeout=arguments.timeout,
                        ),
                    )
                finally:
                    if target is not None:
                        target.stop()
            print(json.dumps(outcome.result.as_dict(), indent=2, sort_keys=True))
            print(f"result: {outcome.result_path}", file=sys.stderr)
            return 0 if outcome.result.outcome == "passed" else 1
        if arguments.command == "xbow":
            return _xbow_command(catalog, arguments)
    except PlaygroundError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    return 2


def _corpus_command(catalog: Catalog, arguments: argparse.Namespace) -> int:
    manager = CorpusManager(catalog.paths)
    if arguments.name == "xbow":
        sparse = subset_sparse_paths(catalog.paths, arguments.subset)
    else:
        if not arguments.project:
            raise ValidationError("cve-bench fetch requires at least one --project to stay sparse")
        sparse = []
        for project_id in arguments.project:
            project = catalog.project(project_id)
            source = source_sparse_path(project)
            if source is None or source[0] != "cve-bench":
                raise ValidationError(f"project {project_id} is not sourced from cve-bench")
            sparse.append(source[1])
    checkout = manager.fetch(arguments.name, sparse)
    print(checkout)
    return 0


def _xbow_command(catalog: Catalog, arguments: argparse.Namespace) -> int:
    catalog.require_valid()
    manager = CorpusManager(catalog.paths)
    if arguments.fetch:
        manager.fetch("xbow", subset_sparse_paths(catalog.paths, arguments.subset))
    if arguments.xbow_command == "list":
        checkout = manager.require_checkout("xbow")
        for benchmark in selected_benchmarks(catalog.paths, checkout, arguments.subset):
            print(
                f"{benchmark.id}\tlevel={benchmark.level}\t"
                f"tags={','.join(benchmark.tags)}\t{benchmark.description}"
            )
        return 0
    _require_api_url(arguments.api_url)
    outcomes: list = []
    with ContractorV2Client(arguments.api_url, arguments.api_token) as client:
        outcomes = run_xbow_subset(
            catalog.paths,
            client,
            XbowRunOptions(
                subset=arguments.subset,
                benchmark_ids=tuple(arguments.id),
                runtime_labels=tuple(arguments.runtime_label),
                engine=arguments.engine,
                startup_timeout=arguments.startup_timeout,
                run_timeout=arguments.run_timeout,
            ),
        )
    for outcome in outcomes:
        print(
            f"{outcome.benchmark}\t{outcome.result.outcome}\t"
            f"captured={outcome.result.metrics.get('captured', False)}\t{outcome.result_path}"
        )
    if any(item.result.outcome == "harness_error" for item in outcomes):
        return 2
    return 1 if any(item.result.outcome != "passed" for item in outcomes) else 0


def _require_api_url(value: str | None) -> None:
    if not value:
        raise ValidationError("set CONTRACTOR_API_URL or pass --api-url")


if __name__ == "__main__":
    raise SystemExit(main())
