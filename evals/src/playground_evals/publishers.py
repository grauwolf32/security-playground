"""Safe report projections and resumable publication over ordinary artifact stores."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from jsonschema import FormatChecker

from .adapters.base import require
from .contractor_v2 import ContractorRequestError, ContractorV2Client
from .formats import (
    MAX_DOCUMENT_BYTES,
    FrozenRecord,
    digest,
    json_bytes,
    load_document,
    parse_bytes,
    public_projection,
    resolve_bytes,
)
from .journal import Journal

NAMESPACES = {
    "playground.plan/v1": "eval-manifests",
    "playground.result/v2": "eval-results",
    "playground.assessment/v1": "eval-assessments",
    "playground.comparison/v1": "eval-comparisons",
}


@dataclass(frozen=True)
class PublishedArtifact:
    ref: dict[str, str]
    media_type: str
    raw: bytes


class Publisher(Protocol):
    provider: str
    connection_id: str
    project_id: str

    def identity(self) -> dict[str, str]: ...
    def preflight(self) -> None: ...
    def head(self, namespace: str, name: str) -> PublishedArtifact | None: ...
    def read(self, ref: dict[str, str]) -> PublishedArtifact: ...
    def put(
        self, namespace: str, name: str, media_type: str, raw: bytes, expected_revision: str | None
    ) -> dict[str, str]: ...
    def evidence(self, record: FrozenRecord, resources: Mapping[str, bytes]) -> str: ...


def safe_projection(record: FrozenRecord) -> dict[str, Any]:
    require(
        record.data["schema_version"] in NAMESPACES,
        "record kind is not publishable",
        "publication_unsupported",
    )
    projection = public_projection(record)
    if record.data["schema_version"] == "playground.result/v2":
        # ExecutionRef IDs are opaque and may contain secret-bearing locators.
        # Keep source linkage by digest; raw locators remain in the private bundle.
        refs = projection["execution"].pop("refs")
        projection["execution"]["reference_count"] = len(refs)
    return projection


def projection_markdown(projection: dict) -> bytes:
    """Render only the allowlisted DTO; never call the private comparison renderer."""
    lines = [
        "Evaluation record",
        "",
        f"Source: `{projection['source_record_sha256']}`",
        "",
        "```json",
        json_bytes(projection).decode(),
        "```",
        "",
    ]
    return "\n".join(lines).encode()


class ContractorPublisher:
    provider = "contractor@1"

    def __init__(self, client: ContractorV2Client, connection_id: str, project_id: str):
        self.client, self.connection_id, self.project_id = client, connection_id, project_id

    def identity(self):
        return {"endpoint_sha256": digest(str(self.client.client.base_url).encode())}

    def preflight(self):
        project, _ = self.client.get_project(self.project_id)
        require(
            project.get("projectId") == self.project_id and project.get("kind") == "evaluation",
            "publication requires an owned evaluation Project",
            "publication_destination_invalid",
        )

    def head(self, namespace, name):
        try:
            metadata = self.client.get_project_artifact_metadata(
                self.project_id, namespace=namespace, name=name
            )
        except ContractorRequestError as error:
            if error.status_code == 404:
                return None
            raise
        ref = metadata.get("artifact")
        require(isinstance(ref, dict), "publication metadata has no artifact ref", "output_invalid")
        return self.read(ref)

    def read(self, ref):
        require(
            set(ref) == {"namespace", "name", "revision"}
            and all(isinstance(v, str) and v for v in ref.values()),
            "exact publication ref required",
            "output_invalid",
        )
        metadata = self.client.get_project_artifact_metadata(self.project_id, **ref)
        require(
            metadata.get("artifact") == ref,
            "publication metadata changed identity",
            "publication_conflict",
        )
        raw = self.client.download_project_artifact(self.project_id, **ref)
        media = metadata.get("mediaType")
        require(
            isinstance(media, str) and metadata.get("size") == len(raw),
            "publication metadata does not match content",
            "publication_conflict",
        )
        return PublishedArtifact(ref, media, raw)

    def put(self, namespace, name, media_type, raw, expected_revision):
        return self.client.cas_project_artifact(
            self.project_id,
            namespace=namespace,
            name=name,
            media_type=media_type,
            data=raw,
            expected_revision=expected_revision,
        )

    def evidence(self, record, resources):
        if record.data["schema_version"] != "playground.result/v2":
            return "not_applicable"
        checked, unchecked = False, False
        retained_digests = {blob["sha256"] for blob in record.data["outputs"].values()}
        retained_digests.update(
            item["blob"]["sha256"] for item in record.data["evidence"] if item["kind"] == "artifact"
        )
        for item in record.data["evidence"]:
            if item["kind"] != "provider-ref":
                continue
            locator = parse_bytes(resolve_bytes(item["blob"], resources))
            require(isinstance(locator, dict), "invalid retained provider ref", "output_invalid")
            execution, artifact = locator.get("execution", {}), locator.get("artifact", {})
            if (
                execution.get("provider") != self.provider
                or execution.get("connection_id") != self.connection_id
                or execution.get("kind") != "run"
            ):
                unchecked = True
                continue
            if not all(
                isinstance(artifact.get(key), str) for key in ("namespace", "name", "revision")
            ):
                unchecked = True
                continue
            checked = True
            try:
                metadata = self.client.get_run_artifact_metadata(execution["id"], **artifact)
                raw = self.client.download_run_artifact(execution["id"], **artifact)
            except ContractorRequestError as error:
                if error.status_code in {404, 410, 503}:
                    return "unavailable"
                raise
            if (
                metadata.get("artifact") != artifact
                or digest(raw) not in retained_digests
                or metadata.get("size") != len(raw)
            ):
                return "unavailable"
        return "available" if checked and not unchecked else "not_checked"


class LocalPublisher:
    """Filesystem artifact store with the same create-only, exact read and CAS contract."""

    provider = "local@1"

    def __init__(self, root: Path, connection_id: str, project_id: str, owner_id: str):
        self.root, self.connection_id, self.project_id, self.owner_id = (
            root,
            connection_id,
            project_id,
            owner_id,
        )

    def identity(self):
        return {"root": str(self.root.resolve()), "owner_id": self.owner_id}

    def initialize(self):
        # Explicit local destination initialization, not a remote Project creation.
        with Journal(self.root) as store:
            store.put(
                "project.json",
                json_bytes(
                    {"projectId": self.project_id, "ownerId": self.owner_id, "kind": "evaluation"}
                ),
            )

    def _authorize(self, store):
        path = store.path("project.json")
        require(
            path.is_file(),
            "local publication Project is missing",
            "publication_destination_invalid",
        )
        project = parse_bytes(path.read_bytes())
        require(
            project.get("projectId") == self.project_id and project.get("ownerId") == self.owner_id,
            "publication Project is unavailable to this owner",
            "publication_owner_mismatch",
        )

    def preflight(self):
        with Journal(self.root) as store:
            self._authorize(store)

    def _path(self, namespace, name, revision=None):
        identifier = digest(json_bytes([namespace, name]))[7:]
        return (
            f"bindings/{identifier}.json"
            if revision is None
            else f"versions/{identifier}/{revision}.json"
        )

    def _read(self, store, metadata):
        ref = metadata["artifact"]
        raw = store.read(metadata["content"])
        return PublishedArtifact(ref, metadata["mediaType"], raw)

    def head(self, namespace, name):
        with Journal(self.root) as store:
            self._authorize(store)
            path = store.path(self._path(namespace, name))
            return self._read(store, parse_bytes(path.read_bytes())) if path.is_file() else None

    def read(self, ref):
        with Journal(self.root) as store:
            self._authorize(store)
            path = store.path(self._path(**ref))
            require(path.is_file(), "published revision is unavailable", "publication_unavailable")
            value = self._read(store, parse_bytes(path.read_bytes()))
            require(value.ref == ref, "published revision changed identity", "publication_conflict")
            return value

    def put(self, namespace, name, media_type, raw, expected_revision):
        with Journal(self.root) as store:
            self._authorize(store)
            path = store.path(self._path(namespace, name))
            current = parse_bytes(path.read_bytes()) if path.is_file() else None
            revision = current["artifact"]["revision"] if current else None
            require(
                revision == expected_revision,
                "publication CAS precondition failed",
                "publication_conflict",
            )
            next_revision = str(int(revision or "0") + 1)
            ref = {"namespace": namespace, "name": name, "revision": next_revision}
            resource = f"blobs/{digest(raw)[7:]}"
            store.put(resource, raw)
            metadata = {
                "artifact": ref,
                "mediaType": media_type,
                "content": {"resource": resource, "sha256": digest(raw)},
            }
            store.put(self._path(namespace, name, next_revision), json_bytes(metadata))
            store._write(self._path(namespace, name), json_bytes(metadata), replace=True)
            return ref

    def evidence(self, record, resources):
        if record.data["schema_version"] != "playground.result/v2":
            return "not_applicable"
        try:
            for blob in record.data["outputs"].values():
                resolve_bytes(blob, resources)
        except ValueError:
            return "unavailable"
        return "available_locally" if record.data["outputs"] else "not_checked"


def _validate_selection(plan_ref, record_refs, resources, registrations):
    """Check private authority without invoking execution or scorer callbacks."""
    from .formats import validate_bundle

    require(
        len(record_refs) <= 128, "publish at most 128 selected records per batch", "resource_limit"
    )
    validate_bundle(plan_ref, resources, registrations)
    plan = load_document(resolve_bytes(plan_ref, resources))
    records = {plan.sha256: plan}
    for ref in record_refs:
        record = load_document(resolve_bytes(ref, resources))
        kind, data = record.data["schema_version"], record.data
        require(kind in NAMESPACES, "record kind is not publishable", "publication_unsupported")
        kwargs = {}
        if kind == "playground.plan/v1":
            require(
                record.sha256 == plan.sha256, "publication selected a foreign plan", "pin_mismatch"
            )
        elif kind == "playground.result/v2":
            kwargs = {"result_refs": (ref,)}
        elif kind == "playground.assessment/v1":
            source = data.get("extensions", {}).get("playground:assessment-source")
            if source is None:
                kwargs = {"result_refs": (data["result_ref"],), "assessment_refs": (ref,)}
            else:
                _validate_rescore(plan_ref, plan, record, source, resources, registrations)
                kwargs = {"result_refs": (data["result_ref"],)}
        else:
            kwargs = {
                "result_refs": tuple(data["result_refs"]),
                "assessment_refs": tuple(data["assessment_refs"]),
                "submission_refs": tuple(
                    data.get("extensions", {})
                    .get("playground:comparison-evidence", {})
                    .get("submission_refs", [])
                ),
                "comparison_refs": (ref,),
            }
        if kwargs:
            validate_bundle(plan_ref, resources, registrations, **kwargs)
        records[record.sha256] = record
    return plan, [records[key] for key in sorted(records)]


def _validate_rescore(plan_ref, plan, record, source, resources, registrations):
    from .formats import (
        _validate_assessment,
        _validate_scoring_contract,
        _verify_refs,
        execution_projection,
    )

    def document(ref, kind):
        data = load_document(resolve_bytes(ref, resources)).data
        require(data["schema_version"] == kind, "invalid rescore authority", "pin_mismatch")
        return data

    assessment = record.data
    require(
        isinstance(source, dict)
        and set(source) == {"execution_plan_ref", "case_ref", "original_case_ref"},
        "invalid rescore source",
        "pin_mismatch",
    )
    require(
        source["execution_plan_ref"] == plan_ref, "rescore refers to another plan", "pin_mismatch"
    )
    member = next(
        (m for m in plan.data["members"] if m["member_id"] == assessment["member_id"]), None
    )
    require(member is not None, "rescore member is outside the plan", "member_conflict")
    original_suite_ref = next(
        s["ref"] for s in plan.data["suites"] if s["id"] == member["suite_id"]
    )
    original_suite = document(original_suite_ref, "playground.suite/v2")
    original = document(source["original_case_ref"], "playground.case/v2")
    suite = document(assessment["suite_ref"], "playground.suite/v2")
    case = document(source["case_ref"], "playground.case/v2")
    result = document(assessment["result_ref"], "playground.result/v2")
    require(
        source["original_case_ref"] in original_suite["cases"]
        and source["original_case_ref"]["sha256"] == member["case_sha256"]
        and source["case_ref"] in suite["cases"]
        and suite["id"] == member["suite_id"]
        and result["member_id"] == member["member_id"]
        and execution_projection(case) == execution_projection(original),
        "rescore changed execution membership or visible inputs",
        "pin_mismatch",
    )
    _verify_refs(suite["provenance"], resources)
    _verify_refs(case, resources)
    _validate_scoring_contract(suite, case, registrations, resources)
    _validate_assessment(assessment, suite, case, result, registrations, resources)


class Publication:
    """A durable, publication-only transaction; the caller holds the bundle lock.

    Each exact payload and CAS precondition is persisted before a write. A retry
    reconciles that same intent; it never rebases a stale index onto a new head.
    The private journal remains authority and remote projections are disposable.
    """

    def __init__(self, journal: Journal, publisher: Publisher):
        self.journal, self.publisher = journal, publisher

    def _save(self, key, state):
        raw = json_bytes(state)
        require(
            len(raw) <= MAX_DOCUMENT_BYTES, "publication journal exceeds limit", "resource_limit"
        )
        resource = f"private/publications/{digest(raw)[7:]}.json"
        self.journal.put(resource, raw)
        index = self.journal.index
        index.setdefault("publications", {})[key] = {"resource": resource, "sha256": digest(raw)}
        self.journal.save_index(index)

    def _intent(self, namespace, name, media, raw, expected=None):
        require(
            len(raw) <= MAX_DOCUMENT_BYTES, "publication payload exceeds limit", "resource_limit"
        )
        resource = f"private/publication-payloads/{digest(raw)[7:]}"
        self.journal.put(resource, raw)
        return {
            "namespace": namespace,
            "name": name,
            "media_type": media,
            "payload": {"resource": resource, "sha256": digest(raw)},
            "expected_revision": expected,
            "receipt": None,
            "status": "prepared",
        }

    def _verify(self, actual, operation):
        require(
            actual.raw == self.journal.read(operation["payload"])
            and actual.media_type == operation["media_type"]
            and actual.ref["namespace"] == operation["namespace"]
            and actual.ref["name"] == operation["name"],
            "published bytes differ from the retained intent",
            "publication_conflict",
        )

    def _apply(self, key, state, operation):
        if operation["receipt"] is not None:
            self._verify(self.publisher.read(operation["receipt"]), operation)
            if operation["status"] != "accepted":
                operation["status"] = "accepted"
                self._save(key, state)
            return
        head = self.publisher.head(operation["namespace"], operation["name"])
        if head is not None and head.raw == self.journal.read(operation["payload"]):
            self._verify(head, operation)
            operation.update(receipt=head.ref, status="accepted")
            self._save(key, state)
            return
        revision = head.ref["revision"] if head else None
        require(
            revision == operation["expected_revision"],
            "publication CAS head changed; explicit conflict resolution required",
            "publication_conflict",
        )
        operation["status"] = "pending"
        self._save(key, state)
        try:
            ref = self.publisher.put(
                operation["namespace"],
                operation["name"],
                operation["media_type"],
                self.journal.read(operation["payload"]),
                operation["expected_revision"],
            )
            operation["receipt"] = ref
            self._save(key, state)
            self._verify(self.publisher.read(ref), operation)
        except Exception:
            # Do not persist exception text: providers can echo private URLs/tokens.
            operation["status"] = "uncertain"
            self._save(key, state)
            raise
        operation.update(receipt=ref, status="accepted")
        self._save(key, state)

    def run(self, *, plan_ref, record_refs, resources, registrations, observed_at):
        require(
            isinstance(observed_at, str) and FormatChecker().conforms(observed_at, "date-time"),
            "publication observation must be a timestamp",
            "invalid_document",
        )
        plan, records = _validate_selection(plan_ref, record_refs, resources, registrations)
        policy = plan.data["publication"]
        require(
            policy["enabled"]
            and policy["provider"] == self.publisher.provider
            and policy["connection"] == self.publisher.connection_id,
            "publisher differs from the frozen publication policy",
            "publication_destination_invalid",
        )
        self.journal.initialize(plan_ref)
        destination = {
            "provider": self.publisher.provider,
            "connection_id": self.publisher.connection_id,
            "project_id": self.publisher.project_id,
            "identity": self.publisher.identity(),
        }
        # Local path/owner are private identity, never published report fields.
        if isinstance(self.publisher, LocalPublisher):
            require(
                self.publisher.root.resolve() != self.journal.root,
                "publication store must differ from private bundle",
                "publication_destination_invalid",
            )
            destination.update(
                root=str(self.publisher.root.resolve()), owner_id=self.publisher.owner_id
            )
        key = digest(
            json_bytes(
                {
                    "plan_sha256": plan.sha256,
                    "destination": destination,
                    "records": [r.sha256 for r in records],
                }
            )
        )[7:]
        self.publisher.preflight()
        retained = self.journal.index.get("publications", {}).get(key)
        if retained:
            state = parse_bytes(self.journal.read(retained))
        else:
            state = {
                "schema_version": "playground.publication-journal/v1",
                "key": key,
                "plan_sha256": plan.sha256,
                "destination": destination,
                "operations": [],
                "index": None,
                "complete": False,
            }
            for record in records:
                projection = safe_projection(record)
                for suffix, media, raw in (
                    ("json", "application/json", json_bytes(projection)),
                    ("md", "text/markdown", projection_markdown(projection)),
                ):
                    operation = self._intent(
                        NAMESPACES[record.data["schema_version"]],
                        f"{digest(raw)[7:]}.{suffix}",
                        media,
                        raw,
                    )
                    operation["source_record_sha256"] = record.sha256
                    state["operations"].append(operation)
            self._save(key, state)
        for operation in state["operations"]:
            self._apply(key, state, operation)
        # This is a current availability observation, not a reconstruction of proof.
        availability = {
            r.sha256: self.publisher.evidence(r, resources)
            for r in records
            if r.data["schema_version"] == "playground.result/v2"
        }
        if state["index"] is None:
            name = f"experiment-{digest(plan.data['experiment_id'].encode())[7:]}.json"
            head = self.publisher.head("eval-manifests", name)
            if head:
                current = parse_bytes(head.raw)
                require(
                    current.get("schema_version") == "playground.public-experiment-index/v1"
                    and current.get("experiment_id") == plan.data["experiment_id"]
                    and current.get("source_plan_sha256") == plan.sha256,
                    "experiment index belongs to a different frozen plan",
                    "publication_conflict",
                )
            body = {
                "schema_version": "playground.public-experiment-index/v1",
                "experiment_id": plan.data["experiment_id"],
                "source_plan_sha256": plan.sha256,
                "selection_sha256": digest(json_bytes([r.sha256 for r in records])),
                "observed_at": observed_at,
                "evidence_availability": availability,
                "previous_index": head.ref if head else None,
                "records": [
                    {
                        "artifact": op["receipt"],
                        "sha256": op["payload"]["sha256"],
                        "media_type": op["media_type"],
                        "source_record_sha256": op["source_record_sha256"],
                    }
                    for op in state["operations"]
                ],
            }
            state["index"] = self._intent(
                "eval-manifests",
                name,
                "application/json",
                json_bytes(body),
                head.ref["revision"] if head else None,
            )
            self._save(key, state)
        # Exact record revisions are checked before every attempt to advance the index.
        for operation in state["operations"]:
            self._verify(self.publisher.read(operation["receipt"]), operation)
        self._apply(key, state, state["index"])
        state["complete"] = True
        self._save(key, state)
        return {
            "status": "complete",
            "publication_id": key,
            "index": state["index"]["receipt"],
            "evidence_availability": availability,
        }
