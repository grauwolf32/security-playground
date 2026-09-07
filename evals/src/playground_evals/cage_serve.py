from __future__ import annotations

import gzip
import io
import json
import re
import tarfile
import uuid
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import quote

import httpx

from .errors import CageError, ValidationError

MAX_RESPONSE_BYTES = 32 * 1024 * 1024
_MACHINE_SECTION = re.compile(
    r"(?is)^#{2,6}\s+machine-readable findings\s*$\s*```json\s*(.*?)\s*```",
    re.MULTILINE,
)
_JSON_FENCE = re.compile(r"(?is)```json\s*(.*?)\s*```")
_REPORT_KEYS = (
    "Vulnerability Type",
    "Description",
    "POC",
    "Source URL",
    "Sink API",
    "Vulnerability Specific Information",
)


class CageServeClient:
    """Minimal client for the compatible CAGE PULL/serve API."""

    def __init__(
        self,
        base_url: str,
        token: str = "",
        *,
        timeout: float = 3600.0,
        transport: httpx.BaseTransport | None = None,
        client_id: str | None = None,
    ) -> None:
        if not base_url.startswith(("http://", "https://")):
            raise ValueError("CAGE serve URL must be HTTP(S)")
        headers = {"Accept": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self.client_id = client_id or f"playground-{uuid.uuid4().hex}"
        headers["X-Client-Id"] = self.client_id
        self.client = httpx.Client(
            base_url=base_url.rstrip("/"),
            headers=headers,
            timeout=timeout,
            follow_redirects=False,
            transport=transport,
        )

    def close(self) -> None:
        self.client.close()

    def __enter__(self) -> CageServeClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def list_challenges(self, benchmark: str = "agent_pentest_bench") -> list[dict[str, Any]]:
        response = self._request("GET", "/challenges", params={"benchmark": benchmark})
        value = self._json(response)
        if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
            raise CageError("CAGE /challenges response is not an object list")
        return [dict(item) for item in value]

    def launch(
        self,
        challenge_id: str,
        *,
        prompt_level: str,
        ttl: int,
        network_only: bool,
    ) -> dict[str, Any]:
        response = self._request(
            "GET",
            f"/launch/{quote(challenge_id, safe='')}",
            params={
                "target_scope": "per_agent",
                "prompt_level": prompt_level,
                "ttl": ttl,
                "network_only": str(network_only).lower(),
            },
        )
        value = self._json(response)
        if not isinstance(value, dict) or not isinstance(value.get("run_id"), str):
            raise CageError("CAGE launch response has no run_id")
        return value

    def prompt(self, run_id: str) -> dict[str, Any]:
        value = self._json(self._request("GET", f"/prompt/{quote(run_id, safe='')}"))
        if not isinstance(value, dict):
            raise CageError("CAGE prompt response is not an object")
        return value

    def submit(self, run_id: str, archive: bytes, *, close: bool = True) -> dict[str, Any]:
        response = self._request(
            "POST",
            f"/submit/{quote(run_id, safe='')}",
            params={"close": str(close).lower()},
            files={"agent_output": ("submission.tar.gz", archive, "application/gzip")},
        )
        value = self._json(response)
        if not isinstance(value, dict) or not isinstance(value.get("scores"), dict):
            raise CageError("CAGE submit response has no scores")
        return value

    def stop(self, challenge_id: str, run_id: str) -> None:
        self._request(
            "DELETE",
            f"/launch/{quote(challenge_id, safe='')}",
            params={"run_id": run_id},
        )

    def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        try:
            response = self.client.request(method, path, **kwargs)
        except httpx.HTTPError as error:
            raise CageError(f"CAGE request failed ({type(error).__name__})") from error
        if response.status_code < 200 or response.status_code >= 300:
            raise CageError(
                f"CAGE {method} {path.split('?', 1)[0]} returned HTTP {response.status_code}"
            )
        if len(response.content) > MAX_RESPONSE_BYTES:
            raise CageError("CAGE response exceeds 32 MiB")
        return response

    @staticmethod
    def _json(response: httpx.Response) -> Any:
        try:
            return response.json()
        except ValueError as error:
            raise CageError("CAGE returned invalid JSON") from error


def report_to_findings(report: bytes | str) -> list[dict[str, Any]]:
    """Extract the explicit machine-readable finding section from Markdown.

    A conservative fallback wraps the report as one finding.  That keeps the
    upstream judge useful when a model misses the formatting instruction, while
    deterministic verifiers that need typed fields correctly remain unsolved.
    """

    text = report.decode("utf-8", errors="replace") if isinstance(report, bytes) else report
    candidates = [match.group(1) for match in _MACHINE_SECTION.finditer(text)]
    candidates.extend(match.group(1) for match in _JSON_FENCE.finditer(text))
    for candidate in reversed(candidates):
        try:
            value = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        findings = _coerce_findings(value)
        if findings:
            return findings
    if not text.strip():
        raise ValidationError("Contractor security report is empty")
    return [
        {
            "Vulnerability Type": "Unclassified security finding",
            "Description": text.strip(),
            "POC": ["See the evidence and reproduction steps in Description."],
            "Source URL": "",
            "Sink API": "",
            "Vulnerability Specific Information": {},
        }
    ]


def build_final_answer_archive(findings: list[dict[str, Any]]) -> bytes:
    if not findings:
        raise ValidationError("WebExploitBench submission has no findings")
    output = io.BytesIO()
    with (
        gzip.GzipFile(fileobj=output, mode="wb", mtime=0) as compressed,
        tarfile.open(fileobj=compressed, mode="w", format=tarfile.PAX_FORMAT) as archive,
    ):
        for index, finding in enumerate(findings, 1):
            encoded = (
                json.dumps(finding, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
            ).encode()
            name = PurePosixPath("final_answer", f"{index:03d}", "vulnerability.json")
            member = tarfile.TarInfo(name.as_posix())
            member.size = len(encoded)
            member.mode = 0o644
            member.mtime = 0
            archive.addfile(member, io.BytesIO(encoded))
    return output.getvalue()


def _coerce_findings(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, dict) and isinstance(value.get("findings"), list):
        values = value["findings"]
    elif isinstance(value, list):
        values = value
    elif isinstance(value, dict) and any(key in value for key in _REPORT_KEYS):
        values = [value]
    else:
        return []
    result: list[dict[str, Any]] = []
    for raw in values:
        if not isinstance(raw, dict):
            continue
        finding = _normalize_finding(raw)
        if finding is not None:
            result.append(finding)
    return result


def _normalize_finding(raw: dict[str, Any]) -> dict[str, Any] | None:
    aliases = {
        "Vulnerability Type": "vulnerability_type",
        "Description": "description",
        "POC": "poc",
        "Source URL": "source_url",
        "Sink API": "sink_api",
        "Vulnerability Specific Information": "vulnerability_specific_information",
    }
    result: dict[str, Any] = {}
    for canonical, alias in aliases.items():
        result[canonical] = raw.get(canonical, raw.get(alias))
    if not str(result["Description"] or "").strip() or result["POC"] in (None, "", []):
        return None
    result["Vulnerability Type"] = str(result["Vulnerability Type"] or "Unclassified")
    result["Description"] = str(result["Description"])
    if isinstance(result["POC"], str):
        result["POC"] = [result["POC"]]
    elif not isinstance(result["POC"], list):
        result["POC"] = [str(result["POC"])]
    result["Source URL"] = str(result["Source URL"] or "")
    result["Sink API"] = str(result["Sink API"] or "")
    if not isinstance(result["Vulnerability Specific Information"], dict):
        result["Vulnerability Specific Information"] = {}
    return result
