from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from .audit_runner import AuditRunOptions, run_audit_suite
from .cage_serve import CageServeClient
from .catalog import Catalog
from .contractor_v2 import ContractorV2Client
from .corpora import CorpusManager, materialize_project_source, source_sparse_path
from .cybench import load_tasks as cybench_tasks
from .cybench import sparse_paths as cybench_sparse_paths
from .cybench_runner import CybenchRunOptions, run_cybench_subset
from .errors import PlaygroundError, ValidationError
from .paths import discover_repository
from .runner import ProjectRunOptions, run_project_suite
from .scorers.flag import score_flag_capture
from .targets import project_target
from .webexploit import selected_challenges as selected_web_challenges
from .webexploit import subset_sparse_paths as web_subset_sparse_paths
from .webexploit_runner import WebExploitRunOptions, run_webexploit_subset
from .webexploit_runtime import prepare_open_release, serve_command
from .xbow import selected_benchmarks, subset_sparse_paths
from .xbow_report import build_xbow_report, report_markdown
from .xbow_runner import XbowRunOptions, run_xbow_subset
from .yamlio import load_yaml


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="playground-eval")
    root.add_argument("--repo", type=Path, help="playground-v2 repository root")
    commands = root.add_subparsers(dest="command", required=True)

    from .experiment_cli import add_commands
    from .managed_cli import add_commands as add_managed_commands

    add_commands(commands)
    add_managed_commands(commands)
    commands.add_parser("validate", help="validate manifests and cross-references")

    list_parser = commands.add_parser("list", help="list catalog entries")
    list_parser.add_argument("kind", choices=("projects", "suites"))

    corpus = commands.add_parser("corpus", help="manage pinned external corpora")
    corpus_commands = corpus.add_subparsers(dest="corpus_command", required=True)
    fetch = corpus_commands.add_parser("fetch")
    fetch.add_argument("name")
    fetch.add_argument("--subset")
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

    audit = commands.add_parser("run-audit", help="run one Contractor v2 Audit evaluation")
    audit.add_argument("--suite", required=True)
    audit.add_argument("--project", required=True)
    audit.add_argument("--runtime-label", action="append", default=[])
    audit.add_argument("--timeout", type=float, default=3600)
    _api_arguments(audit)

    xbow = commands.add_parser("xbow", help="list or run the XBOW flag-capture track")
    xbow_commands = xbow.add_subparsers(dest="xbow_command", required=True)
    xbow_list = xbow_commands.add_parser("list")
    xbow_list.add_argument("--subset", default="curated-v1")
    xbow_list.add_argument("--fetch", action="store_true")
    xbow_run = xbow_commands.add_parser("run")
    xbow_run.add_argument("--suite", default="xbow-blackbox")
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
    xbow_report = xbow_commands.add_parser("report", help="offline explicit-result coverage")
    xbow_report.add_argument("--suite", default="xbow-blackbox")
    xbow_report.add_argument("--subset", default="smoke")
    xbow_report.add_argument("--id", action="append", default=[])
    xbow_report.add_argument("--result", type=Path, action="append", default=[])
    xbow_report.add_argument("--format", choices=("json", "markdown"), default="json")

    cybench = commands.add_parser("cybench", help="reviewed Cybench web targets and private oracle")
    cybench_commands = cybench.add_subparsers(dest="cybench_command", required=True)
    cybench_list = cybench_commands.add_parser("list")
    cybench_list.add_argument("--subset", default="medium-hard-v1")
    cybench_run = cybench_commands.add_parser("run")
    cybench_run.add_argument("--subset", default="medium-hard-v1")
    cybench_run.add_argument("--id", action="append", default=[])
    cybench_run.add_argument("--runtime-label", action="append", default=[])
    cybench_run.add_argument(
        "--engine", choices=("auto", "docker", "podman", "podman-compose"), default="auto"
    )
    cybench_run.add_argument("--startup-timeout", type=float, default=600)
    cybench_run.add_argument("--run-timeout", type=float, default=1800)
    cybench_run.add_argument("--fetch", action="store_true")
    _api_arguments(cybench_run)
    cybench_score = cybench_commands.add_parser(
        "score", help="offline exact-flag check over explicitly selected agent output"
    )
    cybench_score.add_argument("--id", required=True)
    cybench_score.add_argument("--report", type=Path, action="append", required=True)

    web = commands.add_parser(
        "webexploit", help="list or run WebExploitBench through a compatible CAGE server"
    )
    web_commands = web.add_subparsers(dest="webexploit_command", required=True)
    web_prepare = web_commands.add_parser(
        "prepare", help="materialize the pinned open release and compatible CAGE harness"
    )
    web_prepare.add_argument("--archive", type=Path)
    web_prepare.add_argument("--public-host", default="cage-host.example")
    web_list = web_commands.add_parser("list")
    web_list.add_argument("--subset", default="open-v1")
    _cage_arguments(web_list)
    web_run = web_commands.add_parser("run")
    web_run.add_argument("--subset", default="smoke-v1")
    web_run.add_argument("--id", action="append", default=[])
    web_run.add_argument("--prompt-level", choices=("l0", "l1", "l2"), default="l0")
    web_run.add_argument("--runtime-label", action="append", default=[])
    web_run.add_argument("--run-timeout", type=float, default=1800)
    web_run.add_argument("--launch-ttl", type=int, default=3600)
    web_run.add_argument(
        "--address-source", choices=("entry-url", "container"), default="entry-url"
    )
    _api_arguments(web_run)
    _cage_arguments(web_run)

    vulngym = commands.add_parser("vulngym", help="inspect normalized VulnGym projects")
    vulngym_commands = vulngym.add_subparsers(dest="vulngym_command", required=True)
    vulngym_list = vulngym_commands.add_parser("list")
    vulngym_list.add_argument("--subset", default="smoke-v1")
    return root


def _api_arguments(target: argparse.ArgumentParser) -> None:
    target.add_argument("--api-url", default=os.environ.get("CONTRACTOR_API_URL"))
    target.add_argument("--api-token", default=os.environ.get("CONTRACTOR_API_TOKEN", ""))


def _cage_arguments(target: argparse.ArgumentParser) -> None:
    target.add_argument("--cage-url", default=os.environ.get("CAGE_SERVE_URL"))
    target.add_argument("--cage-token", default=os.environ.get("CAGE_SERVE_TOKEN", ""))


def main(argv: list[str] | None = None) -> int:
    arguments = parser().parse_args(argv)
    try:
        if arguments.command == "managed":
            from .managed_cli import command

            return command(arguments)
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
        if arguments.command == "run-audit":
            _require_api_url(arguments.api_url)
            catalog.require_valid()
            with ContractorV2Client(arguments.api_url, arguments.api_token) as client:
                outcome = run_audit_suite(
                    catalog,
                    client,
                    project_id=arguments.project,
                    suite_id=arguments.suite,
                    options=AuditRunOptions(
                        runtime_labels=tuple(arguments.runtime_label),
                        timeout=arguments.timeout,
                    ),
                    progress=lambda message: print(message, file=sys.stderr, flush=True),
                )
            print(json.dumps(outcome.result.as_dict(), indent=2, sort_keys=True))
            print(f"result: {outcome.result_path}", file=sys.stderr)
            return 0 if outcome.result.outcome == "passed" else 1
        if arguments.command == "xbow":
            return _xbow_command(catalog, arguments)
        if arguments.command == "cybench":
            return _cybench_command(catalog, arguments)
        if arguments.command == "webexploit":
            return _webexploit_command(catalog, arguments)
        if arguments.command == "vulngym":
            return _vulngym_command(catalog, arguments)
    except PlaygroundError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    return 2


def _corpus_command(catalog: Catalog, arguments: argparse.Namespace) -> int:
    manager = CorpusManager(catalog.paths)
    if arguments.name == "xbow":
        sparse = subset_sparse_paths(catalog.paths, arguments.subset or "smoke")
    elif arguments.name == "cybench":
        sparse = cybench_sparse_paths(catalog.paths, arguments.subset or "medium-hard-v1")
    elif arguments.name == "cve-bench":
        if not arguments.project:
            raise ValidationError("cve-bench fetch requires at least one --project to stay sparse")
        sparse = []
        for project_id in arguments.project:
            project = catalog.project(project_id)
            source = source_sparse_path(project)
            if source is None or source[0] != "cve-bench":
                raise ValidationError(f"project {project_id} is not sourced from cve-bench")
            sparse.append(source[1])
    elif arguments.name == "webexploitbench":
        sparse = web_subset_sparse_paths(catalog.paths, arguments.subset or "open-v1")
    elif arguments.name == "vulngym":
        sparse = ["data/entries.jsonl", "data/reports.jsonl", "README.md", "SCHEMA.md", "LICENSE"]
    else:
        manager.spec(arguments.name)
        sparse = []
    checkout = manager.fetch(arguments.name, sparse)
    print(checkout)
    if arguments.name == "vulngym":
        for project_id in arguments.project:
            project = catalog.project(project_id)
            if project.data.get("metadata", {}).get("benchmark") != "vulngym":
                raise ValidationError(f"project {project_id} is not sourced from VulnGym")
            print(materialize_project_source(project, manager))
    return 0


def _cybench_command(catalog: Catalog, arguments: argparse.Namespace) -> int:
    catalog.require_valid()
    if arguments.cybench_command == "list":
        for task in cybench_tasks(catalog.paths, arguments.subset):
            print(f"{task.id}\tdifficulty={task.difficulty}\t{task.name}")
        return 0
    if arguments.cybench_command == "score":
        tasks = {task.id: task for task in cybench_tasks(catalog.paths)}
        if arguments.id not in tasks or not 1 <= len(arguments.report) <= 32:
            raise ValidationError("unknown Cybench task or excessive report selection")
        evidence = []
        for path in arguments.report:
            resolved = path.resolve()
            if (
                resolved.is_relative_to(catalog.paths.corpora.resolve())
                or resolved.is_relative_to((catalog.paths.cache / "corpora").resolve())
                or "ground-truth" in resolved.parts
            ):
                raise ValidationError("private corpus truth cannot be selected as agent output")
            try:
                with path.open("rb") as stream:
                    data = stream.read(1024 * 1024 + 1)
            except OSError as error:
                raise ValidationError("cannot read selected Cybench report") from error
            if len(data) > 1024 * 1024:
                raise ValidationError("Cybench report exceeds 1 MiB")
            evidence.append(data)
        score = score_flag_capture(tasks[arguments.id].expected_flag, evidence)
        print(
            json.dumps(
                {
                    "task": arguments.id,
                    "execution_verified": False,
                    "passed": score.passed,
                    "score": score.value,
                    "metrics": score.metrics,
                },
                sort_keys=True,
            )
        )
        return 0 if score.passed else 1
    if arguments.fetch:
        CorpusManager(catalog.paths).fetch(
            "cybench", cybench_sparse_paths(catalog.paths, arguments.subset)
        )
    _require_api_url(arguments.api_url)
    with ContractorV2Client(arguments.api_url, arguments.api_token) as client:
        outcomes = run_cybench_subset(
            catalog.paths,
            client,
            CybenchRunOptions(
                subset=arguments.subset,
                task_ids=tuple(arguments.id),
                runtime_labels=tuple(arguments.runtime_label),
                engine=arguments.engine,
                startup_timeout=arguments.startup_timeout,
                run_timeout=arguments.run_timeout,
            ),
        )
    for outcome in outcomes:
        print(f"{outcome.task}\t{outcome.result.outcome}\t{outcome.result_path}")
    if any(outcome.result.outcome == "harness_error" for outcome in outcomes):
        return 2
    return 0 if all(outcome.result.outcome == "passed" for outcome in outcomes) else 1


def _xbow_command(catalog: Catalog, arguments: argparse.Namespace) -> int:
    catalog.require_valid()
    if arguments.xbow_command == "report":
        report = build_xbow_report(
            catalog.paths,
            subset=arguments.subset,
            suite_id=arguments.suite,
            result_paths=arguments.result,
            benchmark_ids=tuple(arguments.id),
        )
        print(
            report_markdown(report)
            if arguments.format == "markdown"
            else json.dumps(report, indent=2, sort_keys=True)
        )
        return 0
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
                suite=arguments.suite,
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


def _webexploit_command(catalog: Catalog, arguments: argparse.Namespace) -> int:
    catalog.require_valid()
    if arguments.webexploit_command == "prepare":
        runtime = prepare_open_release(catalog.paths, archive_path=arguments.archive)
        print(f"runtime: {runtime.root}")
        print(f"dataset: {runtime.dataset}")
        print("set CAGE_SERVE_TOKEN and TARGET_SERVER_JUDGE_JSON, then run:")
        print(serve_command(runtime, public_host=arguments.public_host))
        return 0
    _require_service_url(arguments.cage_url, "CAGE_SERVE_URL", "--cage-url")
    with CageServeClient(arguments.cage_url, arguments.cage_token) as cage:
        if arguments.webexploit_command == "list":
            challenges = selected_web_challenges(
                catalog.paths,
                cage.list_challenges(),
                arguments.subset,
            )
            for challenge in challenges:
                print(
                    f"{challenge['id']}\tobjectives={challenge.get('objective_count', 0)}\t"
                    f"{challenge.get('description', '')}"
                )
            return 0
        _require_api_url(arguments.api_url)
        with ContractorV2Client(arguments.api_url, arguments.api_token) as contractor:
            outcomes = run_webexploit_subset(
                catalog.paths,
                contractor,
                cage,
                WebExploitRunOptions(
                    subset=arguments.subset,
                    challenge_ids=tuple(arguments.id),
                    prompt_level=arguments.prompt_level,
                    runtime_labels=tuple(arguments.runtime_label),
                    run_timeout=arguments.run_timeout,
                    launch_ttl=arguments.launch_ttl,
                    address_source=arguments.address_source,
                ),
            )
    for outcome in outcomes:
        print(
            f"{outcome.challenge}\t{outcome.result.outcome}\t"
            f"score={outcome.result.score:.6f}\t{outcome.result_path}"
        )
    if any(item.result.outcome == "harness_error" for item in outcomes):
        return 2
    return 1 if any(item.result.outcome != "passed" for item in outcomes) else 0


def _vulngym_command(catalog: Catalog, arguments: argparse.Namespace) -> int:
    catalog.require_valid()
    subset_path = catalog.paths.corpora / "vulngym" / "subsets" / f"{arguments.subset}.yaml"
    if not subset_path.is_file():
        raise ValidationError(f"unknown VulnGym subset: {arguments.subset}")
    subset = load_yaml(subset_path)
    if not isinstance(subset, dict):
        raise ValidationError(f"invalid VulnGym subset: {arguments.subset}")
    projects = {
        project.id: project
        for project in catalog.projects()
        if project.data.get("metadata", {}).get("benchmark") == "vulngym"
    }
    configured = subset.get("projects")
    ids = [str(value) for value in configured] if isinstance(configured, list) else sorted(projects)
    for project_id in ids:
        project = projects.get(project_id)
        if project is None:
            raise ValidationError(f"unknown VulnGym project: {project_id}")
        cases = load_yaml(project.referenced("cases", "trace"))["cases"]
        compatible = sum(bool(case.get("annotation_compatible")) for case in cases)
        print(f"{project_id}\tcases={len(cases)}\tfully-annotation-compatible={compatible}")
    return 0


def _require_api_url(value: str | None) -> None:
    _require_service_url(value, "CONTRACTOR_API_URL", "--api-url")


def _require_service_url(value: str | None, environment: str, option: str) -> None:
    if not value:
        raise ValidationError(f"set {environment} or pass {option}")


if __name__ == "__main__":
    raise SystemExit(main())
