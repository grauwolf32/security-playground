from __future__ import annotations

import json
import time
from collections.abc import Callable, Iterable
from typing import Any
from urllib.parse import quote

import httpx

from .errors import ContractorError

MAX_RESPONSE_BYTES = 16 * 1024 * 1024
MAX_COLLECTION_ITEMS = 10_000
TERMINAL_STATES = {"succeeded", "failed", "cancelled"}
AUDIT_TERMINAL_STATES = {"completed", "failed", "cancelled"}


class ContractorRequestError(ContractorError):
    """Transport/status context for explicit uncertainty handling, without payloads."""

    def __init__(self, message: str, *, status_code: int | None = None):
        self.status_code = status_code
        super().__init__(message)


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
        return self.create_project(
            kind="evaluation",
            name=name,
            description=description,
            idempotency_key=idempotency_key,
        )

    def create_project(
        self,
        *,
        kind: str,
        name: str,
        description: str,
        idempotency_key: str,
    ) -> dict[str, Any]:
        response = self._request(
            "POST",
            "/v1/projects",
            json={"kind": kind, "name": name, "description": description},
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
            if not isinstance(artifact, dict) or not all(
                isinstance(artifact.get(key), str) and artifact[key]
                for key in ("namespace", "name", "revision")
            ):
                raise ContractorError("Contractor artifact response has no exact artifact ref")
            if artifact["namespace"] != namespace or artifact["name"] != name:
                raise ContractorError("Contractor upload returned a different artifact identity")
            return {key: artifact[key] for key in ("namespace", "name", "revision")}
        # A content-addressed name is reused. A versionless Project ref resolves
        # to the already-created immutable binding when the Run is created.
        return {"namespace": namespace, "name": name}

    def cas_project_artifact(
        self,
        project_id: str,
        *,
        namespace: str,
        name: str,
        media_type: str,
        data: bytes,
        expected_revision: str | None,
    ) -> dict[str, str]:
        """Write one exact artifact CAS; conflicts remain explicit to the caller."""
        if expected_revision is not None and not expected_revision:
            raise ContractorError("artifact CAS requires a nonempty exact revision")
        headers = {"Content-Type": media_type}
        headers["If-None-Match" if expected_revision is None else "If-Match"] = (
            "*" if expected_revision is None else json.dumps(expected_revision)
        )
        response = self._request(
            "PUT",
            f"/v1/projects/{_segment(project_id)}/artifacts/{_segment(namespace)}/{_segment(name)}",
            content=data,
            headers=headers,
            expected={200, 201},
        )
        artifact = self._json_object(response).get("artifact")
        if (
            not isinstance(artifact, dict)
            or artifact.get("namespace") != namespace
            or artifact.get("name") != name
            or not isinstance(artifact.get("revision"), str)
            or not artifact["revision"]
        ):
            raise ContractorError("artifact CAS returned a different or inexact identity")
        return {key: artifact[key] for key in ("namespace", "name", "revision")}

    def get_project_artifact_metadata(
        self,
        project_id: str,
        *,
        namespace: str,
        name: str,
        revision: str | None = None,
    ) -> dict[str, Any]:
        path = (
            f"/v1/projects/{_segment(project_id)}/artifacts/"
            f"{_segment(namespace)}/{_segment(name)}/metadata"
        )
        response = self._request(
            "GET", path, params={"revision": revision} if revision else None, expected={200}
        )
        return self._json_object(response)

    def download_project_artifact(
        self,
        project_id: str,
        *,
        namespace: str,
        name: str,
        revision: str | None = None,
    ) -> bytes:
        path = (
            f"/v1/projects/{_segment(project_id)}/artifacts/{_segment(namespace)}/{_segment(name)}"
        )
        params = {"revision": revision} if revision else None
        response = self._request("GET", path, params=params, expected={200})
        return self._bounded_content(response)

    def put_exact_project_artifact(
        self,
        project_id: str,
        *,
        namespace: str,
        name: str,
        media_type: str,
        data: bytes,
    ) -> dict[str, str]:
        artifact = self.put_project_artifact(
            project_id,
            namespace=namespace,
            name=name,
            media_type=media_type,
            data=data,
        )
        if artifact.get("revision"):
            if artifact.get("namespace") != namespace or artifact.get("name") != name:
                raise ContractorError("Contractor upload returned a different artifact identity")
            return artifact
        # Resolve one immutable revision before reading bytes. A current-content
        # read followed by current metadata could mix two different revisions.
        metadata = self.get_project_artifact_metadata(
            project_id,
            namespace=namespace,
            name=name,
        )
        exact = metadata.get("artifact")
        if (
            not isinstance(exact, dict)
            or not isinstance(exact.get("revision"), str)
            or not exact["revision"]
        ):
            raise ContractorError("Contractor artifact metadata has no exact artifact ref")
        if exact.get("namespace") != namespace or exact.get("name") != name:
            raise ContractorError("Contractor artifact metadata has a different identity")
        if metadata.get("mediaType") != media_type or metadata.get("size") != len(data):
            raise ContractorError("content-addressed Project artifact metadata differs")
        current = self.download_project_artifact(
            project_id,
            namespace=namespace,
            name=name,
            revision=exact["revision"],
        )
        if current != data:
            raise ContractorError("content-addressed Project artifact name has different bytes")
        return {str(key): str(value) for key, value in exact.items() if value is not None}

    def get_audit_profile(self, name: str, version: str) -> dict[str, Any]:
        response = self._request(
            "GET",
            f"/v1/audit-profiles/{_segment(name)}/versions/{_segment(version)}",
            expected={200},
        )
        return self._json_object(response)

    def create_audit(
        self,
        project_id: str,
        *,
        profile: dict[str, str],
        inputs: dict[str, dict[str, str]],
        scope: dict[str, str] | None = None,
        runtime_labels: Iterable[str] = (),
        idempotency_key: str,
    ) -> tuple[dict[str, Any], str]:
        response = self._request(
            "POST",
            f"/v1/projects/{_segment(project_id)}/audits",
            json={
                "profile": profile,
                "inputs": inputs,
                "scope": scope or {},
                "runtimeLabels": sorted(set(runtime_labels)),
            },
            headers={"Idempotency-Key": idempotency_key},
            expected={200, 201},
        )
        return self._json_object(response), response.headers.get("ETag", "")

    def get_audit(self, audit_id: str) -> tuple[dict[str, Any], str]:
        response = self._request("GET", f"/v1/audits/{_segment(audit_id)}", expected={200})
        return self._json_object(response), response.headers.get("ETag", "")

    def start_audit(
        self,
        audit_id: str,
        *,
        etag: str,
        idempotency_key: str,
    ) -> tuple[dict[str, Any], str]:
        if not etag:
            raise ContractorError("Contractor Audit response has no ETag")
        response = self._request(
            "POST",
            f"/v1/audits/{_segment(audit_id)}/start",
            headers={"If-Match": etag, "Idempotency-Key": idempotency_key},
            expected={200},
        )
        payload = self._json_object(response)
        audit = payload.get("audit")
        if not isinstance(audit, dict):
            raise ContractorError("Contractor Audit start response has no audit")
        return audit, response.headers.get("ETag", "")

    def wait_for_audit(
        self,
        audit_id: str,
        *,
        timeout: float,
        poll_interval: float = 1.0,
        on_poll: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        last: dict[str, Any] = {}
        etag = ""
        while time.monotonic() < deadline:
            last, etag = self.get_audit(audit_id)
            if on_poll is not None:
                on_poll(last)
            if last.get("state") in AUDIT_TERMINAL_STATES:
                return last
            time.sleep(poll_interval)
        if etag:
            self.cancel_audit(
                audit_id,
                etag=etag,
                idempotency_key=f"playground-audit-timeout-{audit_id}",
            )
        raise ContractorError(
            f"Contractor Audit {audit_id} exceeded {timeout:.0f}s "
            f"(last state {last.get('state')!r})"
        )

    def cancel_audit(self, audit_id: str, *, etag: str, idempotency_key: str) -> None:
        if not etag:
            raise ContractorError("Contractor Audit response has no ETag")
        self._request(
            "POST",
            f"/v1/audits/{_segment(audit_id)}/cancel",
            headers={"If-Match": etag, "Idempotency-Key": idempotency_key},
            expected={202, 409},
        )

    def list_audit_items(self, audit_id: str) -> list[dict[str, Any]]:
        return self._list_audit_collection(audit_id, "items")

    def list_audit_findings(self, audit_id: str) -> list[dict[str, Any]]:
        return self._list_audit_collection(audit_id, "findings")

    def get_audit_coverage(self, audit_id: str) -> dict[str, Any]:
        return {"items": self._list_audit_collection(audit_id, "coverage")}

    def get_audit_report(self, audit_id: str) -> dict[str, Any]:
        response = self._request(
            "GET",
            f"/v1/audits/{_segment(audit_id)}/report",
            expected={200},
        )
        return self._json_object(response)

    def _list_audit_collection(self, audit_id: str, collection: str) -> list[dict[str, Any]]:
        return self._list_collection(f"/v1/audits/{_segment(audit_id)}/{collection}")

    def _list_collection(self, path: str) -> list[dict[str, Any]]:
        """Collect every bounded public page; incomplete pagination is an error."""
        result: list[dict[str, Any]] = []
        cursor: str | None = None
        seen: set[str] = set()
        while True:
            params: dict[str, str | int] = {"limit": 100}
            if cursor:
                params["cursor"] = cursor
            response = self._request("GET", path, params=params, expected={200})
            payload = self._json_object(response)
            items = payload.get("items")
            if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
                raise ContractorError("Contractor collection page has an invalid shape")
            result.extend(items)
            if len(result) > MAX_COLLECTION_ITEMS or len(seen) >= 1024:
                raise ContractorError("Contractor collection exceeds the evaluator bound")
            page = payload.get("page")
            if not isinstance(page, dict):
                raise ContractorError("Contractor collection has no pagination metadata")
            next_cursor = page.get("nextCursor") or page.get("next_cursor")
            if not next_cursor:
                if page.get("hasMore") is True:
                    raise ContractorError("Contractor collection has more rows but no cursor")
                return result
            if not isinstance(next_cursor, str) or next_cursor in seen:
                raise ContractorError("Contractor collection pagination repeated or invalid cursor")
            seen.add(next_cursor)
            cursor = next_cursor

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
        return self._list_collection(f"/v1/runs/{_segment(run_id)}/artifacts")

    def get_run_artifact_metadata(
        self,
        run_id: str,
        namespace: str,
        name: str,
        *,
        revision: str | None = None,
    ) -> dict[str, Any]:
        response = self._request(
            "GET",
            f"/v1/runs/{_segment(run_id)}/artifacts/{_segment(namespace)}/{_segment(name)}/metadata",
            params={"revision": revision} if revision else None,
            expected={200},
        )
        return self._json_object(response)

    def download_run_artifact(
        self,
        run_id: str,
        namespace: str,
        name: str,
        *,
        revision: str | None = None,
    ) -> bytes:
        response = self._request(
            "GET",
            f"/v1/runs/{_segment(run_id)}/artifacts/{_segment(namespace)}/{_segment(name)}",
            params={"revision": revision} if revision else None,
            expected={200},
        )
        return self._bounded_content(response)

    def get_agent_instructions(self, name: str, version: str) -> dict[str, Any]:
        response = self._request(
            "GET",
            f"/v1/configurations/agent-templates/{_segment(name)}/versions/{_segment(version)}/instructions",
            expected={200},
        )
        return self._json_object(response)

    def get_workflow(self, name: str, version: str) -> dict[str, Any]:
        response = self._request(
            "GET",
            f"/v1/workflows/{_segment(name)}/versions/{_segment(version)}",
            expected={200},
        )
        return self._json_object(response)

    def collect_agent_evidence(
        self,
        run_id: str,
        *,
        allowed_namespaces: set[str],
        excluded_namespaces: set[str] | None = None,
        max_artifacts: int = 64,
        max_bytes: int = 8 * 1024 * 1024,
    ) -> list[bytes]:
        excluded = excluded_namespaces or {"inputs", "skills"}
        evidence: list[bytes] = []
        collected_bytes = 0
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
            if len(evidence) >= max_artifacts:
                raise ContractorError("auxiliary evidence artifact budget exceeded")
            declared_size = metadata.get("size")
            if isinstance(declared_size, int) and declared_size > max_bytes - collected_bytes:
                raise ContractorError("auxiliary evidence byte budget exceeded")
            data = self.download_run_artifact(run_id, namespace, name)
            collected_bytes += len(data)
            if collected_bytes > max_bytes:
                raise ContractorError("auxiliary evidence byte budget exceeded")
            evidence.append(data)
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
            raise ContractorRequestError(
                f"Contractor request failed ({type(error).__name__})"
            ) from error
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
            raise ContractorRequestError(
                f"Contractor {method} {path.split('?', 1)[0]} returned "
                f"HTTP {response.status_code} ({code})",
                status_code=response.status_code,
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
