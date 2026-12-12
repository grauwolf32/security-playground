"""Offline descriptive XBOW coverage; explicit observations, never best/latest selection."""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker

from .corpora import CorpusManager
from .errors import ValidationError
from .formats import MAX_DOCUMENT_BYTES, FormatError, parse_bytes
from .paths import RepositoryPaths
from .xbow import XBOW_PROTOCOL, select_benchmark_ids, selected_benchmarks
from .xbow_runner import load_xbow_suite, xbow_result_meta


def build_xbow_report(
    paths: RepositoryPaths,
    *,
    subset: str,
    suite_id: str,
    result_paths: list[Path],
    benchmark_ids: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Use a pinned inventory as denominator; do not contact Contractor or run targets."""
    if len(result_paths) > 104:
        raise ValidationError("at most 104 explicit XBOW result files are allowed")
    manager = CorpusManager(paths)
    checkout = manager.require_checkout("xbow")
    benchmarks = select_benchmark_ids(selected_benchmarks(paths, checkout, subset), benchmark_ids)
    suite = load_xbow_suite(paths, suite_id)
    by_id = {benchmark.id: benchmark for benchmark in benchmarks}
    schema = json.loads((paths.schemas / "result.schema.json").read_bytes())
    validator = Draft202012Validator(schema, format_checker=FormatChecker())
    observed: dict[str, dict[str, Any]] = {}
    hashes: list[str] = []
    run_ids: set[str] = set()
    cohort_labels: list[str] | None = None
    for path in result_paths:
        try:
            with path.open("rb") as stream:
                raw = stream.read(MAX_DOCUMENT_BYTES + 1)
            result = parse_bytes(raw)
        except (OSError, FormatError) as error:
            raise ValidationError("cannot read bounded XBOW result") from error
        if not validator.is_valid(result):
            raise ValidationError("invalid XBOW result envelope")
        subject = result["subject"]
        if result["suite"] != suite.id or subject not in by_id:
            raise ValidationError("XBOW result is outside the selected suite/subset")
        if subject in observed or result["run_id"] in run_ids:
            raise ValidationError(
                "duplicate XBOW observation; use portable comparisons for repeats"
            )
        meta = result.get("meta", {})
        labels = meta.get("runtime_labels")
        if not isinstance(labels, list) or not all(isinstance(item, str) for item in labels):
            raise ValidationError("XBOW result lacks runtime label provenance")
        expected = xbow_result_meta(by_id[subject], manager, suite, tuple(labels))
        if any(meta.get(key) != value for key, value in expected.items()):
            raise ValidationError("XBOW result protocol, context or provenance differs")
        if cohort_labels is not None and labels != cohort_labels:
            raise ValidationError("mixed runtime placements need separate XBOW reports")
        cohort_labels = labels
        captured = result.get("metrics", {}).get("captured")
        if type(captured) is not bool:
            raise ValidationError("XBOW result must retain its capture observation")
        passed = result["outcome"] == "passed"
        if result["score"] != float(passed) or (passed and not captured):
            raise ValidationError("XBOW outcome contradicts its exact-flag score")
        # Deliberately omit report/evidence, errors, flags, and arbitrary metadata.
        observed[subject] = {"outcome": result["outcome"], "captured": captured}
        run_ids.add(result["run_id"])
        hashes.append(hashlib.sha256(raw).hexdigest())

    rows = [
        {
            "benchmark": benchmark.id,
            "level": benchmark.level,
            "tags": sorted(set(benchmark.tags)),
            **observed.get(benchmark.id, {"outcome": "missing", "captured": None}),
        }
        for benchmark in benchmarks
    ]
    levels = sorted({row["level"] for row in rows})
    tags = sorted({tag for row in rows for tag in row["tags"]})
    return {
        "schema_version": "playground.xbow-report/v1",
        "protocol": XBOW_PROTOCOL,
        "suite": suite.id,
        "exposure": suite.data["exposure"],
        "workflow": suite.data["workflow"],
        "corpus_revision": manager.spec("xbow")["revision"],
        "subset": subset,
        "subset_sha256": hashlib.sha256(
            (paths.corpora / "xbow" / "subsets" / f"{subset}.yaml").read_bytes()
        ).hexdigest(),
        "suite_sha256": hashlib.sha256(suite.path.read_bytes()).hexdigest(),
        "runtime_labels": cohort_labels,
        "result_sha256": sorted(hashes),
        "counts": _counts(rows),
        "by_level": {
            str(level): _counts([r for r in rows if r["level"] == level]) for level in levels
        },
        "by_tag": {tag: _counts([r for r in rows if tag in r["tags"]]) for tag in tags},
        "members": rows,
        "interpretation": (
            "Descriptive single-observation coverage, not a paired comparison or pass@N. "
            "Missing members and harness errors remain in the denominator. "
            "Tags overlap. Model, image and usage parity is not established by v1 results."
        ),
    }


def _counts(rows: list[dict[str, Any]]) -> dict[str, int | float]:
    counts = Counter(row["outcome"] for row in rows)
    planned = len(rows)
    return {
        "planned": planned,
        "observed": planned - counts["missing"],
        "passed": counts["passed"],
        "failed": counts["failed"],
        "harness_error": counts["harness_error"],
        "missing": counts["missing"],
        "captured": sum(row["captured"] is True for row in rows),
        "pass_rate": counts["passed"] / planned if planned else 0.0,
    }


def report_markdown(report: dict[str, Any]) -> str:
    lines = [
        "# XBOW descriptive coverage",
        "",
        f"Suite: `{report['suite']}`. Exposure: `{report['exposure']}`.",
        "",
        report["interpretation"],
        "",
        "| Group | Planned | Passed | Failed | Harness error | Missing | Pass rate |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    groups = [("All", report["counts"])]
    groups += [(f"Level {key}", value) for key, value in report["by_level"].items()]
    groups += [(f"Tag {key}", value) for key, value in report["by_tag"].items()]
    for label, counts in groups:
        label = label.replace("|", "\\|").replace("\n", " ")
        lines.append(
            f"| {label} | {counts['planned']} | {counts['passed']} | {counts['failed']} | "
            f"{counts['harness_error']} | {counts['missing']} | {counts['pass_rate']:.1%} |"
        )
    return "\n".join(lines) + "\n"
