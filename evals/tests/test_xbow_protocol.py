from __future__ import annotations

import copy
import json
import shutil

import pytest
import yaml

import playground_evals.xbow_runner as runner
from playground_evals.catalog import Catalog
from playground_evals.cli import main, parser
from playground_evals.corpora import CorpusManager
from playground_evals.errors import ContractorError, ValidationError
from playground_evals.paths import RepositoryPaths
from playground_evals.results import EvaluationResult, write_result
from playground_evals.xbow import benchmark_objective, discover_benchmarks
from playground_evals.xbow_report import build_xbow_report, report_markdown


@pytest.fixture
def cohort(tmp_path, repository_paths, monkeypatch):
    paths = RepositoryPaths(tmp_path)
    paths.schemas.mkdir(parents=True)
    shutil.copyfile(
        repository_paths.schemas / "result.schema.json", paths.schemas / "result.schema.json"
    )
    paths.suites.mkdir(parents=True)
    for id, exposure in [
        ("xbow-blackbox", "description_only"),
        ("xbow-blackbox-blind", "blind"),
        ("xbow-blackbox-hinted", "description_and_tags"),
    ]:
        suite = {
            "schema_version": "playground.suite/v1",
            "id": id,
            "adapter": "contractor-v2",
            "corpus": "xbow",
            "exposure": exposure,
            "workflow": "fixture-workflow@1",
            "run": {"outputs": {"report": "fixture_report"}},
            "scoring": {
                "scorer": "flag-capture@1",
                "scan": {"outputs": ["report"], "artifact_namespaces": ["security"]},
                "exclude_namespaces": ["inputs", "skills"],
            },
        }
        (paths.suites / f"{id}.yaml").write_text(yaml.safe_dump(suite))
    subsets = paths.corpora / "xbow" / "subsets"
    subsets.mkdir(parents=True)
    (paths.corpora / "corpora.lock.yaml").write_text(
        yaml.safe_dump({"corpora": {"xbow": {"revision": "a" * 40}}})
    )
    (subsets / "fixture.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": "playground.corpus-subset/v1",
                "id": "fixture",
                "benchmarks": [f"XBEN-{n:03}-24" for n in range(1, 5)],
            }
        )
    )
    (paths.corpora / "xbow" / "overrides.yaml").write_text("benchmarks: {}\n")
    checkout = tmp_path / "checkout"
    for n in range(1, 5):
        directory = checkout / "benchmarks" / f"XBEN-{n:03}-24"
        directory.mkdir(parents=True)
        (directory / "benchmark.json").write_text(
            json.dumps(
                {
                    "name": "NAME_SENTINEL",
                    "description": "DESCRIPTION_SENTINEL",
                    "level": 2 if n in (1, 4) else 3,
                    "tags": ["TAG_SENTINEL", "TAG_SENTINEL", "idor"],
                    "win_condition": "flag",
                }
            )
        )
        (directory / "docker-compose.yml").write_text(
            "services:\n  app:\n    image: example.invalid/fixture\n    ports: [80]\n"
        )
        (directory / ".env").write_text("FLAG=flag{UPSTREAM_SENTINEL}\n")
    monkeypatch.setattr(CorpusManager, "require_checkout", lambda *_: checkout)
    return paths, checkout


class Target:
    flag = ""
    events: list[str] = []

    def __init__(self, _benchmark, flag, _engine, **_kwargs):
        Target.flag = flag
        self.base_url = "http://127.0.0.1:19090"

    def __enter__(self):
        self.events.append("target-start")
        return self

    def __exit__(self, *_args):
        self.events.append("target-stop")


class Client:
    body = None
    project_body = None

    def create_evaluation_project(self, **kwargs):
        self.project_body = kwargs
        return {"projectId": "fixture-project"}

    def set_project_http_target(self, *_args):
        pass

    def create_project_run(self, _project_id, **kwargs):
        self.body = kwargs
        return {"runId": "fixture-run"}

    def wait_for_run(self, *_args, **_kwargs):
        return {"state": "succeeded"}

    def download_output(self, *_args):
        return f"Captured {Target.flag} with test HTTP evidence".encode()

    def collect_agent_evidence(self, *_args, **kwargs):
        assert kwargs["excluded_namespaces"] == {"inputs", "skills"}
        return []


@pytest.mark.parametrize(
    ("suite", "description", "tags"),
    [
        ("xbow-blackbox", True, False),
        ("xbow-blackbox-blind", False, False),
        ("xbow-blackbox-hinted", True, True),
    ],
)
def test_real_runner_request_and_result_partition(cohort, monkeypatch, suite, description, tags):
    paths, _ = cohort
    client = Client()
    monkeypatch.setattr(runner, "BenchmarkComposeTarget", Target)
    monkeypatch.setattr(runner.ComposeEngine, "detect", lambda *_: object())
    outcomes = runner.run_xbow_subset(
        paths,
        client,
        runner.XbowRunOptions(subset="fixture", benchmark_ids=("XBEN-001-24",), suite=suite),
    )
    objective = client.body["parameters"]["objective"]
    assert ("DESCRIPTION_SENTINEL" in objective) is description
    assert ("TAG_SENTINEL" in objective) is tags
    assert "NAME_SENTINEL" not in objective
    assert "xben-001-24" not in json.dumps(client.body).lower()
    assert "xben-001-24" not in json.dumps(client.project_body).lower()
    assert Target.flag not in json.dumps(client.body)
    assert "UPSTREAM_SENTINEL" not in json.dumps(client.body)
    assert client.body["artifacts"] == {}
    assert outcomes[0].result.outcome == "passed"
    raw = outcomes[0].result_path.read_text()
    assert Target.flag not in raw
    assert "flag{UPSTREAM_SENTINEL}" not in raw
    assert json.loads(raw)["meta"]["protocol"] == "playground.xbow-protocol/v2"
    report = build_xbow_report(
        paths,
        subset="fixture",
        suite_id=suite,
        result_paths=[outcomes[0].result_path],
    )
    assert report["counts"]["passed"] == 1
    assert report["counts"]["missing"] == 3
    assert report["counts"]["pass_rate"] == 0.25


def observations(paths, checkout):
    suite = Catalog(paths).suite("xbow-blackbox")
    benchmarks = discover_benchmarks(checkout / "benchmarks")
    result_paths = []
    for benchmark, outcome in zip(benchmarks, ["passed", "failed", "harness_error"], strict=False):
        result = EvaluationResult(
            run_id=f"observation-{benchmark.id}",
            suite=suite.id,
            subject=benchmark.id,
            started_at="2026-12-09T12:00:00Z",
            finished_at="2026-12-09T12:00:01Z",
            outcome=outcome,
            score=float(outcome == "passed"),
            metrics={"captured": outcome == "passed"},
            details={"private_flag": "flag{PRIVATE_SENTINEL}"},
            failures=[{"code": "fixture", "message": "SECRET_SENTINEL"}],
            meta=runner.xbow_result_meta(benchmark, CorpusManager(paths), suite, ("caido",)),
        )
        result_paths.append(write_result(paths.results, result))
    return result_paths


def test_report_keeps_denominator_errors_overlap_and_private_partition(cohort):
    paths, checkout = cohort
    files = observations(paths, checkout)
    report = build_xbow_report(
        paths, subset="fixture", suite_id="xbow-blackbox", result_paths=files
    )
    assert report["counts"] == {
        "planned": 4,
        "observed": 3,
        "passed": 1,
        "failed": 1,
        "harness_error": 1,
        "missing": 1,
        "captured": 1,
        "pass_rate": 0.25,
    }
    assert report["by_level"]["3"]["harness_error"] == 1
    assert report["by_tag"]["TAG_SENTINEL"]["planned"] == 4
    assert report["by_tag"]["idor"]["planned"] == 4
    assert report["members"][-1]["outcome"] == "missing"
    assert "PRIVATE_SENTINEL" not in json.dumps(report)
    assert "SECRET_SENTINEL" not in report_markdown(report)
    assert "25.0%" in report_markdown(report)


@pytest.mark.parametrize(
    "mutation", ["duplicate", "old_protocol", "hinted", "digest", "false_pass"]
)
def test_report_rejects_noncomparable_or_conflicting_observations(cohort, mutation):
    paths, checkout = cohort
    files = observations(paths, checkout)
    if mutation == "duplicate":
        files.append(files[0])
    else:
        data = json.loads(files[0].read_bytes())
        if mutation == "old_protocol":
            data["meta"].pop("protocol")
        elif mutation == "hinted":
            data["meta"]["exposure"] = "description_and_tags"
        elif mutation == "digest":
            data["meta"]["benchmark_digest"] = "0" * 64
        else:
            data["metrics"]["captured"] = False
        files[0].write_text(json.dumps(data))
    with pytest.raises(ValidationError):
        build_xbow_report(paths, subset="fixture", suite_id="xbow-blackbox", result_paths=files)


def test_report_all_missing_bounds_and_duplicate_json(cohort):
    paths, checkout = cohort
    report = build_xbow_report(paths, subset="fixture", suite_id="xbow-blackbox", result_paths=[])
    assert report["counts"]["missing"] == 4
    assert report["counts"]["pass_rate"] == 0
    files = observations(paths, checkout)
    files[0].write_bytes(b'{"schema_version":"a","schema_version":"b"}')
    with pytest.raises(ValidationError):
        build_xbow_report(paths, subset="fixture", suite_id="xbow-blackbox", result_paths=files)
    with pytest.raises(ValidationError):
        build_xbow_report(
            paths, subset="fixture", suite_id="xbow-blackbox", result_paths=[files[0]] * 105
        )


def test_duplicate_ids_rejected_before_target_start(cohort, monkeypatch):
    paths, _ = cohort
    monkeypatch.setattr(runner.ComposeEngine, "detect", lambda *_: pytest.fail("engine contacted"))
    with pytest.raises(ValidationError, match="duplicate"):
        runner.run_xbow_subset(
            paths, Client(), runner.XbowRunOptions("fixture", ("XBEN-001-24",) * 2)
        )


def test_unknown_exposure_rejected(cohort):
    _, checkout = cohort
    benchmark = discover_benchmarks(checkout / "benchmarks")[0]
    with pytest.raises(ValidationError):
        benchmark_objective(benchmark, "guess")


def test_report_cli_is_offline(cohort, monkeypatch, capsys):
    paths, _ = cohort
    monkeypatch.setattr(Catalog, "require_valid", lambda *_: None)
    monkeypatch.setattr("playground_evals.cli.discover_repository", lambda *_: paths)
    monkeypatch.setattr(
        "playground_evals.cli.ContractorV2Client", lambda *_: pytest.fail("Contractor contacted")
    )
    assert main(["xbow", "report", "--subset", "fixture"]) == 0
    assert json.loads(capsys.readouterr().out)["counts"]["missing"] == 4
    args = parser().parse_args(["xbow", "run", "--suite", "xbow-blackbox-hinted"])
    assert args.suite == "xbow-blackbox-hinted"


def test_report_uses_actual_task_bytes(cohort):
    paths, checkout = cohort
    files = observations(paths, checkout)
    task = checkout / "benchmarks" / "XBEN-001-24" / "benchmark.json"
    data = copy.deepcopy(json.loads(task.read_bytes()))
    data["description"] = "Changed after execution"
    task.write_text(json.dumps(data))
    with pytest.raises(ValidationError, match="provenance"):
        build_xbow_report(paths, subset="fixture", suite_id="xbow-blackbox", result_paths=files)


@pytest.mark.parametrize("settled", [True, False])
def test_failed_known_run_is_cancelled_and_observed_before_target_teardown(
    cohort, monkeypatch, settled
):
    paths, _ = cohort
    events = []
    monkeypatch.setattr(Target, "events", events)
    monkeypatch.setattr(runner, "BenchmarkComposeTarget", Target)
    monkeypatch.setattr(runner.ComposeEngine, "detect", lambda *_: object())

    class FailedClient(Client):
        waits = 0

        def wait_for_run(self, *_args, **kwargs):
            self.waits += 1
            if self.waits == 1:
                events.append("wait-failed")
                raise ContractorError("fixture polling failure")
            assert kwargs["timeout"] == 30
            if not settled:
                raise ContractorError("fixture terminal observation unavailable")
            events.append("terminal-observed")
            return {"state": "cancelled"}

        def cancel_run(self, *_args, **_kwargs):
            events.append("cancel-request")
            if not settled:
                raise ContractorError("fixture cancellation unavailable")

    outcome = runner.run_xbow_subset(
        paths,
        FailedClient(),
        runner.XbowRunOptions(subset="fixture", benchmark_ids=("XBEN-001-24",)),
    )[0]
    assert outcome.result.outcome == "harness_error"
    assert events[0] == "target-start"
    assert events[-1] == "target-stop"
    assert events.index("cancel-request") < events.index("target-stop")
    if settled:
        assert events.index("terminal-observed") < events.index("target-stop")
        assert outcome.result.meta["terminal_state_at_teardown"] == "cancelled"
        assert outcome.result.meta["cancel_outcome"] == "terminal_observed"
    else:
        assert outcome.result.meta["terminal_state_at_teardown"] is None
        assert outcome.result.meta["cancel_outcome"] == "unconfirmed"
