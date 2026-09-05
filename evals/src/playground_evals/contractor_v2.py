from __future__ import annotations

import time
from collections.abc import Iterable
from typing import Any
from urllib.parse import quote

import httpx

from .errors import ContractorError

MAX_RESPONSE_BYTES = 16 * 1024 * 1024
TERMINAL_STATES = {"succeeded", "failed", "cancelled"}


class ContractorV2Client:
    """Small black-box adapter over the public Contractor v2 HTTP API."""

    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        timeout: float = 30.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        if not base_url.startswith(("http://", "https://")):
            raise ValueError("Contractor API URL must be HTTP(S)")
        headers = {"Accept": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self.client = httpx.Client(
            base_url=base_url.rstrip("/"),
            headers=headers,
            timeout=timeout,
            follow_redirects=False,
            transport=transport,
        )

    def close(self) -> None:
        self.client.close()

    def __enter__(self) -> ContractorV2Client:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def create_evaluation_project(
        self,
        *,
        name: str,
        description: str,
        idempotency_key: str,
    ) -> dict[str, Any]:
        response = self._request(
            "POST",
            "/v1/projects",
            json={"kind": "evaluation", "name": name, "description": description},
            headers={"Idempotency-Key": idempotency_key},
            expected={200, 201},
        )
        return self._json_object(response)

    def get_project(self, project_id: str) -> tuple[dict[str, Any], str]:
        response = self._request("GET", f"/v1/projects/{_segment(project_id)}", expected={200})
        return self._json_object(response), response.headers.get("ETag", "")

    def set_project_http_target(self, project_id: str, target_url: str) -> dict[str, Any]:
        _, etag = self.get_project(project_id)
        if not etag:
            raise ContractorError("Contractor Project response has no ETag")
        response = self._request(
            "PATCH",
            f"/v1/projects/{_segment(project_id)}",
            json={"httpTarget": {"url": target_url}},
            headers={"If-Match": etag},
            expected={200},
        )
        return self._json_object(response)

    def put_project_artifact(
        self,
        project_id: str,
        *,
        namespace: str,
        name: str,
        media_type: str,
        data: bytes,
    ) -> dict[str, str]:
        path = (
            f"/v1/projects/{_segment(project_id)}/artifacts/{_segment(namespace)}/{_segment(name)}"
        )
        response = self._request(
            "PUT",
            path,
            content=data,
            headers={"Content-Type": media_type, "If-None-Match": "*"},
            expected={201, 409, 412},
        )
        if response.status_code == 201:
            payload = self._json_object(response)
            artifact = payload.get("artifact")
            if not isinstance(artifact, dict):
                raise ContractorError("Contractor artifact response has no artifact ref")
            return {str(key): str(value) for key, value in artifact.items() if value is not None}
        # A content-addressed name is reused. A versionless Project ref resolves
        # to the already-created immutable binding when the Run is created.
        return {"namespace": namespace, "name": name}

    def create_project_run(
        self,
        project_id: str,
        *,
        workflow: str,
        parameters: dict[str, str],
        artifacts: dict[str, dict[str, str]],
        runtime_labels: Iterable[str] = (),
        labels: dict[str, str] | None = None,
        idempotency_key: str,
    ) -> dict[str, Any]:
        response = self._request(
            "POST",
            f"/v1/projects/{_segment(project_id)}/runs",
            json={
                "workflow": workflow,
                "parameters": parameters,
                "artifacts": artifacts,
                "runtimeLabels": sorted(set(runtime_labels)),
                "labels": labels or {},
            },
            headers={"Idempotency-Key": idempotency_key},
            expected={202},
        )
        return self._json_object(response)

    def get_run(self, run_id: str) -> dict[str, Any]:
        response = self._request("GET", f"/v1/runs/{_segment(run_id)}", expected={200})
        return self._json_object(response)

    def wait_for_run(
        self,
        run_id: str,
        *,
        timeout: float,
        poll_interval: float = 1.0,
    ) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        last: dict[str, Any] = {}
        while time.monotonic() < deadline:
            last = self.get_run(run_id)
            if last.get("state") in TERMINAL_STATES:
                return last
            time.sleep(poll_interval)
        self.cancel_run(run_id, reason="playground evaluation deadline exceeded")
        raise ContractorError(
            f"Contractor Run {run_id} exceeded {timeout:.0f}s (last state {last.get('state')!r})"
        )

    def cancel_run(self, run_id: str, *, reason: str) -> None:
        self._request(
            "POST",
            f"/v1/runs/{_segment(run_id)}/cancel",
            json={"reason": reason},
            expected={200, 202, 409},
        )

    def download_output(self, run_id: str, output: str) -> bytes:
        response = self._request(
            "GET", f"/v1/runs/{_segment(run_id)}/outputs/{_segment(output)}", expected={200}
        )
        return self._bounded_content(response)

    def list_run_artifacts(self, run_id: str) -> list[dict[str, Any]]:
        response = self._request(
            "GET", f"/v1/runs/{_segment(run_id)}/artifacts?limit=200", expected={200}
        )
        payload = self._json_object(response)
        items = payload.get("items")
        if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
            raise ContractorError("Contractor artifact list has an invalid shape")
        return items

    def download_run_artifact(self, run_id: str, namespace: str, name: str) -> bytes:
        response = self._request(
            "GET",
            f"/v1/runs/{_segment(run_id)}/artifacts/{_segment(namespace)}/{_segment(name)}",
            expected={200},
        )
        return self._bounded_content(response)

    def collect_agent_evidence(
        self,
        run_id: str,
        *,
        allowed_namespaces: set[str],
        excluded_namespaces: set[str] | None = None,
    ) -> list[bytes]:
        excluded = excluded_namespaces or {"inputs", "skills"}
        evidence: list[bytes] = []
        for metadata in self.list_run_artifacts(run_id):
            artifact = metadata.get("artifact")
            if not isinstance(artifact, dict):
                continue
            namespace = artifact.get("namespace")
            name = artifact.get("name")
            if (
                not isinstance(namespace, str)
                or not isinstance(name, str)
                or namespace in excluded
                or namespace not in allowed_namespaces
            ):
                continue
            media_type = str(metadata.get("mediaType", ""))
            if not media_type.startswith("text/") and media_type not in {
                "application/json",
                "application/yaml",
            }:
                continue
            evidence.append(self.download_run_artifact(run_id, namespace, name))
        return evidence

    def _request(
        self,
        method: str,
        path: str,
        *,
        expected: set[int],
        **kwargs: Any,
    ) -> httpx.Response:
        try:
            response = self.client.request(method, path, **kwargs)
        except httpx.HTTPError as error:
            raise ContractorError(f"Contractor request failed ({type(error).__name__})") from error
        if response.status_code not in expected:
            code = "unknown"
            try:
                payload = response.json()
                if isinstance(payload, dict):
                    candidate = payload.get("code")
                    if candidate is None and isinstance(payload.get("error"), dict):
                        candidate = payload["error"].get("code")
                    if isinstance(candidate, str) and len(candidate) <= 128:
                        code = candidate
            except ValueError:
                pass
            raise ContractorError(
                f"Contractor {method} {path.split('?', 1)[0]} returned "
                f"HTTP {response.status_code} ({code})"
            )
        return response

    @staticmethod
    def _json_object(response: httpx.Response) -> dict[str, Any]:
        if len(response.content) > MAX_RESPONSE_BYTES:
            raise ContractorError("Contractor JSON response exceeds 16 MiB")
        try:
            value = response.json()
        except ValueError as error:
            raise ContractorError("Contractor returned invalid JSON") from error
        if not isinstance(value, dict):
            raise ContractorError("Contractor JSON response is not an object")
        return value

    @staticmethod
    def _bounded_content(response: httpx.Response) -> bytes:
        data = response.content
        if len(data) > MAX_RESPONSE_BYTES:
            raise ContractorError("Contractor artifact exceeds 16 MiB")
        return data


def _segment(value: str) -> str:
    return quote(value, safe="")
