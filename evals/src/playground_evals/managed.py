"""Native Managed Evals: visible datasets and explicit server-owned commands."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

from .archive import MAX_SOURCE_ARCHIVE_BYTES, build_source_archive
from .catalog import Catalog
from .contractor_v2 import ContractorV2Client, _segment
from .corpora import CorpusManager, materialize_project_source
from .errors import ContractorError, ValidationError
from .formats import FormatError, digest, json_bytes, parse_bytes

CONTRACT = Path(__file__).parent / "schemas/contractor-managed-v1.json"
if not CONTRACT.is_file():
    CONTRACT = Path(__file__).resolve().parents[2] / "schemas/contractor-managed-v1.json"
MAX_NATIVE_MEMBERS = 1000
MAX_IMPORT_BYTES = 512 * 1024 * 1024


def validate(value: Any, kind: str) -> None:
    schema = json.loads(CONTRACT.read_text())
    schema["$ref"] = f"#/$defs/{kind}"
    # The portable codec also rejects duplicate keys, NUL, surrogates and depth.
    try:
        parse_bytes(json_bytes(value))
    except FormatError as error:
        raise ValidationError("invalid or oversized native Eval document") from error
    if next(Draft202012Validator(schema).iter_errors(value), None) is not None:
        raise ValidationError(f"invalid Contractor {kind}; check the current public contract")


class ManagedClient(ContractorV2Client):
    def _managed(
        self, method, path, *, kind, body=None, key=None, etag=None, params=None, expected=None
    ):
        headers = {}
        if key is not None:
            if not key.strip():
                raise ValidationError("an explicit nonempty idempotency key is required")
            headers["Idempotency-Key"] = key
        if etag is not None:
            if not etag:
                raise ValidationError("an explicit experiment ETag is required")
            headers["If-Match"] = etag
        response = self._request(
            method,
            path,
            content=json_bytes(body) if body is not None else None,
            headers={
                **headers,
                **({"Content-Type": "application/json"} if body is not None else {}),
            },
            params=params,
            expected=expected or ({200} if method == "GET" else {201}),
        )
        try:
            value = parse_bytes(self._bounded_content(response))
        except FormatError as error:
            raise ContractorError("invalid native Eval response") from error
        validate(value, kind)
        return value, response.headers.get("ETag")

    def import_dataset(self, project_id, data, *, key):
        validate(data, "EvalDatasetInput")
        return self._managed(
            "POST",
            f"/v1/projects/{_segment(project_id)}/eval-datasets",
            kind="EvalDataset",
            body=data,
            key=key,
        )[0]

    def create_native(self, project_id, request, *, key):
        validate(request, "EvalCreateExperiment")
        if request["controlMode"] != "server":
            raise ValidationError("managed create requires native server control")
        draft = request["draft"]
        count = len(draft["caseIds"]) * len(draft["variants"]) * draft["repetitions"]
        if count > min(MAX_NATIVE_MEMBERS, draft["budgets"]["maxMembers"]):
            raise ValidationError("native member matrix exceeds the effective budget")
        return self._managed(
            "POST",
            f"/v1/projects/{_segment(project_id)}/eval-experiments",
            kind="EvalExperimentReceipt",
            body=request,
            key=key,
        )

    def command(self, experiment_id, body, *, key, etag):
        validate(body, "EvalCommand")
        if body["kind"] in {"duplicate", "finalize"}:
            raise ValidationError("use the Contractor UI for duplicate; finalize is external-only")
        return self._managed(
            "POST",
            f"/v1/eval-experiments/{_segment(experiment_id)}/commands",
            kind="EvalCommandReceipt",
            body=body,
            key=key,
            etag=etag,
            expected={202},
        )

    def experiment(self, experiment_id):
        return self._managed(
            "GET", f"/v1/eval-experiments/{_segment(experiment_id)}", kind="EvalExperiment"
        )

    def command_status(self, experiment_id, command_id):
        return self._managed(
            "GET",
            f"/v1/eval-experiments/{_segment(experiment_id)}/commands/{_segment(command_id)}",
            kind="EvalCommandReceipt",
        )[0]

    def report(self, experiment_id):
        return self._managed(
            "GET", f"/v1/eval-experiments/{_segment(experiment_id)}/report", kind="EvalReport"
        )[0]

    def capabilities(self):
        return self._pages("/v1/eval-capabilities", "EvalCapabilities", "bindings")

    def members(self, experiment_id):
        return self._pages(
            f"/v1/eval-experiments/{_segment(experiment_id)}/members", "EvalMemberPage", "items"
        )

    def _pages(self, path, kind, field):
        cursor, seen, result, snapshot = None, set(), None, None
        for _ in range(100):
            params = {"limit": 100}
            if cursor:
                params["cursor"] = cursor
            if snapshot:
                params["viewSnapshot"] = snapshot
            page, _ = self._managed("GET", path, kind=kind, params=params)
            if result is None:
                result = page
                snapshot = page.get("viewSnapshot")
            else:
                if page.get("viewSnapshot") != snapshot:
                    raise ContractorError("Eval view changed during pagination")
                result[field].extend(page[field])
            if len(result[field]) > 10000:
                raise ContractorError("Eval collection exceeds the evaluator bound")
            if not page["page"]["hasMore"]:
                result["page"] = page["page"]
                return result
            cursor = page["page"]["nextCursor"]
            if not cursor or cursor in seen:
                raise ContractorError("invalid Eval pagination cursor")
            seen.add(cursor)
        raise ContractorError("Eval pagination exceeds the evaluator bound")


def import_projects(client, catalog: Catalog, *, project_id, dataset_id, suite_id, projects, key):
    """Package only manifest-declared public inputs; never serialize project truth."""
    if not projects or len(projects) > 1000 or len(projects) != len(set(projects)):
        raise ValidationError("select 1..1000 distinct project IDs")
    suite = catalog.suite(suite_id)
    if not key.strip():
        raise ValidationError("an explicit nonempty idempotency key is required")
    audit = suite.data.get("adapter") == "contractor-v2-audit"
    if suite.data.get("corpus") in {"xbow", "webexploitbench"}:
        raise ValidationError(
            "this track requires an external target/oracle; native import unsupported"
        )
    if audit:
        selector = suite.data["profile"]
        client.get_audit_profile(selector["name"], selector["version"])
        outputs = {"report": {"mediaTypes": ["application/json"], "required": True}}
    else:
        name, version = suite.data["workflow"].split("@")
        config = client.get_workflow(name, version)
        outputs = {
            name: {"mediaTypes": slot["mediaTypes"], "required": slot.get("required", False)}
            for name, slot in config["outputs"].items()
        }
    inputs_spec = suite.data.get("audit" if audit else "run", {}).get("inputs", {})
    blobs, cases = {}, []
    retained_bytes = 0
    for selected in projects:
        project = catalog.project(selected)
        inputs = {}
        for slot, item in inputs_spec.items():
            source = item["from"] if isinstance(item, dict) else item
            if source == "project.source":
                root = materialize_project_source(project, CorpusManager(catalog.paths))
                data = build_source_archive(root, project.source.get("exclude", [])).data
                media = "application/zip"
            elif source.startswith("project.inputs."):
                data = project.referenced(
                    "inputs", source.removeprefix("project.inputs.")
                ).read_bytes()
                media = item["media_type"]
            else:
                raise ValidationError("native imports allow only declared source and seeded inputs")
            if len(data) > MAX_SOURCE_ARCHIVE_BYTES:
                raise ValidationError("native input exceeds the Contractor artifact bound")
            blob_id = digest(data)
            if (blob_id, media) not in blobs:
                retained_bytes += len(data)
                if retained_bytes > MAX_IMPORT_BYTES:
                    raise ValidationError("native input bundle exceeds 512 MiB")
            blobs[(blob_id, media)] = data
            inputs[slot] = (blob_id, media)
        scope = suite.data.get("audit", {}).get("scope", {})
        parameters = {k: v for k, v in scope.items() if k != "objective"}
        objective = scope.get("objective") or suite.data.get("run", {}).get("objective")
        selected_cases = [None]
        if "cases.trace" in suite.data.get("requires", []):
            from .yamlio import load_yaml

            selected_cases = load_yaml(project.referenced("cases", "trace"))["cases"]
        for case in selected_cases:
            if len(cases) >= 1000:
                raise ValidationError("native import requires 1..1000 visible cases")
            params = dict(parameters)
            if case is not None:
                # Only the reviewed entrypoint is execution-visible; descriptions,
                # expected traces and critical operations remain evaluator-private.
                params["target"] = json.dumps(case.get("entrypoint", case.get("intent", "")))
            cases.append(
                {
                    "id": project.id + ("." + case["id"] if case else ""),
                    "task": {
                        "kind": "audit" if audit else "source-review",
                        "objective": objective
                        or "Analyze the supplied target using source evidence.",
                        "parameters": params,
                    },
                    "inputs": inputs,
                    "outputs": outputs,
                    "requires": [
                        "input.artifact@1",
                        "output.artifact@1",
                        "audit.run@1" if audit else "workflow.run@1",
                    ],
                    "source": {
                        "system": "playground",
                        "id": project.id,
                        "revision": project.data.get("provenance", {}).get("source_revision"),
                        "sourceSha256": digest(project.path.read_bytes()),
                    },
                }
            )
    if not cases or len(cases) > 1000:
        raise ValidationError("native import requires 1..1000 visible cases")

    # Validate the whole payload before the first write. Placeholder refs have
    # the same shape as the immutable uploaded refs, which are validated again.
    def payload(refs):
        return {
            "datasetId": dataset_id,
            "name": dataset_id,
            "privateChecks": [],
            "cases": [
                {**case, "inputs": {slot: refs[blob] for slot, blob in case["inputs"].items()}}
                for case in cases
            ],
        }

    def artifact(blob_id, media, revision):
        return {
            "scope": "project",
            "scopeId": project_id,
            "namespace": "eval-inputs",
            "name": blob_id[7:] + "-" + digest(media.encode())[7:15],
            "revision": revision,
            "sha256": blob_id,
            "mediaType": media,
            "sizeBytes": len(blobs[(blob_id, media)]),
        }

    refs = {blob: artifact(*blob, "preflight") for blob in blobs}
    validate(payload(refs), "EvalDatasetInput")
    project, _ = client.get_project(project_id)
    if project.get("kind") != "evaluation":
        raise ValidationError("native import requires an existing evaluation Project")
    for blob, data in blobs.items():
        ref = refs[blob]
        exact = client.put_exact_project_artifact(
            project_id,
            namespace=ref["namespace"],
            name=ref["name"],
            media_type=ref["mediaType"],
            data=data,
        )
        refs[blob] = artifact(*blob, exact["revision"])
    return client.import_dataset(project_id, payload(refs), key=key)
