"""Normalize one authoritative snapshot per Run and stage attempt."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from .base import unknown_usage

METRICS = {
    "input_tokens": "inputTokens",
    "output_tokens": "outputTokens",
    "total_tokens": "totalTokens",
    "model_calls": "modelCalls",
    "tool_calls": "toolCalls",
    "tool_failures": "toolFailures",
}


def execution_time(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if stamp.tzinfo is None or stamp.utcoffset().total_seconds() != 0:
            return None
        return stamp.isoformat().replace("+00:00", "Z")
    except (ValueError, OverflowError):
        return None


def normalize_usage(
    runs: dict[str, dict[str, Any]],
    *,
    member_id: str,
    execution_refs: list[dict[str, str]],
    source_refs: list[dict[str, str]],
    start: str | None,
    end: str | None,
    missing_runs: list[str] | None = None,
) -> dict[str, Any]:
    """Use Run attempts once, including retries; never add Audit parent totals."""
    result = unknown_usage(member_id, execution_refs, "usage_unavailable")
    base_missing = list(missing_runs or [])
    observations: list[dict[str, Any]] = []
    missing = list(base_missing)
    for run_id, run in runs.items():
        attempts = run.get("attempts")
        if not isinstance(attempts, list) or not attempts:
            missing.append(f"run {run_id}: attempts unavailable")
            continue
        seen: dict[str, dict[str, Any]] = {}
        conflicting = set()
        for attempt in attempts:
            if not isinstance(attempt, dict) or not isinstance(
                attempt.get("stageExecutionId"), str
            ):
                missing.append(f"run {run_id}: invalid attempt identity")
                continue
            identifier = attempt["stageExecutionId"]
            if identifier in seen:
                if seen[identifier] != attempt:
                    missing.append(f"run {run_id}: conflicting attempt snapshot")
                    conflicting.add(identifier)
                continue
            seen[identifier] = attempt
        for identifier, attempt in seen.items():
            if identifier in conflicting:
                continue
            metrics = attempt.get("metrics")
            if not isinstance(metrics, dict):
                missing.append(f"run {run_id}: attempt metrics unavailable")
                continue
            observations.append(metrics)
        if run.get("state") not in {"succeeded", "failed", "cancelled"}:
            missing.append(f"run {run_id}: nonterminal usage")
    for name, field in METRICS.items():
        values = []
        gaps = list(missing)
        for metrics in observations:
            value = metrics.get(field)
            if type(value) is int and value >= 0:
                values.append(value)
            else:
                gaps.append("counter unavailable")
            if metrics.get("reportsComplete") is not True or metrics.get("truncated") is not False:
                gaps.append("incomplete or truncated execution reports")
        measure = result[name]
        if values:
            measure["value"] = sum(values)
            measure["completeness"] = "partial" if gaps else "complete"
            # A partial zero is not a known total or a valid lower-bound measure.
            if not measure["value"] and gaps:
                measure["value"] = None
                measure["completeness"] = "unavailable"
            measure["source_refs"] = source_refs
        measure["scope"]["missing"] = sorted(set(gaps)) if values else ["counter unavailable"]
    result["cached_input_tokens"]["scope"]["missing"] = ["provider does not expose cached tokens"]
    if start and end:
        duration = int(
            (
                datetime.fromisoformat(end.replace("Z", "+00:00"))
                - datetime.fromisoformat(start.replace("Z", "+00:00"))
            ).total_seconds()
            * 1000
        )
        if duration >= 0:
            result["wall_ms"].update(
                value=duration, completeness="complete", source_refs=source_refs
            )
            result["wall_ms"]["scope"].update(missing=[], interval={"start": start, "end": end})
    return result
