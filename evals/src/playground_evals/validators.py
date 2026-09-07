from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from .scorers.base import Failure

MAX_VALIDATOR_OUTPUT = 1024 * 1024
VALIDATOR_TIMEOUT = 90


def validate_openapi(data: bytes, *, strict_execution: bool = False) -> list[Failure]:
    executable = shutil.which("vacuum")
    if executable is None:
        return [Failure("openapi.validator_unavailable", "Vacuum executable is unavailable")]
    with tempfile.TemporaryFile() as output:
        try:
            completed = subprocess.run(
                [executable, "spectral-report", "-i", "-o"],
                input=data,
                stdout=output,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=VALIDATOR_TIMEOUT,
            )
        except (OSError, subprocess.TimeoutExpired):
            return [
                Failure(
                    "openapi.validator_error" if strict_execution else "openapi.validator",
                    "Vacuum validation could not be executed",
                )
            ]
        if completed.returncode not in {0, 1}:
            return [
                Failure(
                    "openapi.validator_error" if strict_execution else "openapi.validator",
                    "Vacuum validation could not be executed",
                )
            ]
        if output.tell() > MAX_VALIDATOR_OUTPUT:
            return [
                Failure(
                    "openapi.validator_error" if strict_execution else "openapi.validator",
                    "Vacuum validation output exceeded 1 MiB",
                )
            ]
        output.seek(0)
        try:
            issues = json.load(output)
        except (UnicodeDecodeError, json.JSONDecodeError):
            return [
                Failure(
                    "openapi.validator_error" if strict_execution else "openapi.validator",
                    "Vacuum returned invalid JSON",
                )
            ]
    if not isinstance(issues, list):
        return [
            Failure(
                "openapi.validator_error" if strict_execution else "openapi.validator",
                "Vacuum returned an unexpected result",
            )
        ]
    serious = [
        issue for issue in issues if isinstance(issue, dict) and issue.get("severity") in {0, 1}
    ]
    if serious:
        return [Failure("openapi.validator", "Vacuum reported a serious OpenAPI issue")]
    return []


def validate_likec4(data: bytes, *, strict_execution: bool = False) -> list[Failure]:
    executable = shutil.which("likec4")
    if executable is None:
        return [Failure("likec4.validator_unavailable", "LikeC4 executable is unavailable")]
    with tempfile.TemporaryDirectory(prefix="playground-likec4-") as temporary:
        root = Path(temporary)
        source = root / "main.c4"
        source.write_bytes(data)
        source.chmod(0o600)
        with tempfile.TemporaryFile() as output:
            environment = {
                "PATH": os.environ.get("PATH", ""),
                "LANG": "C.UTF-8",
                "CI": "1",
                "NO_COLOR": "1",
                "NO_UPDATE_NOTIFIER": "1",
            }
            try:
                completed = subprocess.run(
                    [
                        executable,
                        "validate",
                        "--json",
                        "--no-layout",
                        "--file",
                        str(source),
                        str(root),
                    ],
                    cwd=root,
                    stdin=subprocess.DEVNULL,
                    stdout=output,
                    stderr=subprocess.DEVNULL,
                    env=environment,
                    check=False,
                    timeout=VALIDATOR_TIMEOUT,
                )
            except (OSError, subprocess.TimeoutExpired):
                return [
                    Failure(
                        "likec4.validator_error" if strict_execution else "likec4.validator",
                        "LikeC4 validation could not be executed",
                    )
                ]
            if completed.returncode not in {0, 1}:
                return [
                    Failure(
                        "likec4.validator_error" if strict_execution else "likec4.validator",
                        "LikeC4 validation could not be executed",
                    )
                ]
            if output.tell() > MAX_VALIDATOR_OUTPUT:
                return [
                    Failure(
                        "likec4.validator_error" if strict_execution else "likec4.validator",
                        "LikeC4 validation output exceeded 1 MiB",
                    )
                ]
            output.seek(0)
            raw = output.read()
    parsed = _extract_json(raw)
    if parsed is None:
        return [
            Failure(
                "likec4.validator_error" if strict_execution else "likec4.validator",
                "LikeC4 returned invalid JSON",
            )
        ]
    if isinstance(parsed, list):
        diagnostics = parsed
    elif isinstance(parsed, dict) and isinstance(parsed.get("errors"), list):
        diagnostics = parsed["errors"]
        if parsed.get("valid") is False:
            return [Failure("likec4.validator", "LikeC4 reported an invalid document")]
    else:
        return [
            Failure(
                "likec4.validator_error" if strict_execution else "likec4.validator",
                "LikeC4 returned an unexpected result",
            )
        ]
    if diagnostics:
        return [Failure("likec4.validator", "LikeC4 reported DSL errors")]
    return []


def _extract_json(raw: bytes) -> object | None:
    decoder = json.JSONDecoder()
    text = raw.decode("utf-8", errors="replace")
    for index, character in enumerate(text):
        if character not in "[{":
            continue
        try:
            value, _ = decoder.raw_decode(text[index:])
            return value
        except json.JSONDecodeError:
            continue
    return None
