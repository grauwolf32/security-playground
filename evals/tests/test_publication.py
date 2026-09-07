from __future__ import annotations

import json
from contextlib import ExitStack

import httpx
import pytest
from portable_fixtures import HIDDEN, PRIVATE, STAMP, build
from test_comparison import REGISTRATIONS

from playground_evals.contractor_v2 import ContractorRequestError, ContractorV2Client
from playground_evals.formats import FormatError, digest, json_bytes, load_document
from playground_evals.journal import Journal
from playground_evals.publishers import (
    ContractorPublisher,
    LocalPublisher,
    Publication,
    safe_projection,
)


def bundle(provider="local@1"):
    def policy(value):
        value["publication"] = {"provider": provider, "connection": "reports", "enabled": True}

    return build({"experiment": policy, "plan": policy})


def retained(root, data):
    with Journal(root) as journal:
        for name, raw in data["resources"].items():
            journal.put(name, raw)
        journal.initialize(data["plan_ref"])


def publish(root, publisher, data, refs=None):
    with Journal(root) as journal:
        return Publication(journal, publisher).run(
            plan_ref=data["plan_ref"],
            record_refs=refs
            if refs is not None
            else (*data["result_refs"], *data["assessment_refs"], *data["comparison_refs"]),
            resources=data["resources"],
            registrations=REGISTRATIONS,
            observed_at=STAMP,
        )


class Server:
    """Public artifact API fixture: owner, immutable revisions, real CAS preconditions."""

    def __init__(self):
        self.versions, self.heads, self.requests = {}, {}, []
        self.lose = None
        self.conflict = False
        self.fail_status = None
        self.deleted = set()
        self.run_artifact = None

    def handler(self, request):
        self.requests.append(request)
        if request.headers.get("authorization") != "Bearer owner":
            return httpx.Response(404)
        path = request.url.path.split("/")
        if request.url.path == "/v1/projects/project":
            return httpx.Response(200, json={"projectId": "project", "kind": "evaluation"})
        assert request.method in {"GET", "PUT"}, "publication must never submit execution"
        assert path[2] in {"projects", "runs"} and path[4] == "artifacts"
        namespace, name = path[5:7]
        key = (namespace, name)
        if path[2] == "runs":
            assert request.method == "GET" and request.url.params["revision"] == "original"
            if self.run_artifact is None:
                return httpx.Response(404)
            raw, media = self.run_artifact
            meta = {
                "artifact": {"namespace": namespace, "name": name, "revision": "original"},
                "size": len(raw),
                "mediaType": media,
            }
            return (
                httpx.Response(200, json=meta)
                if path[-1] == "metadata"
                else httpx.Response(200, content=raw)
            )
        if request.method == "PUT":
            if self.fail_status:
                return httpx.Response(self.fail_status)
            previous = self.heads.get(key)
            if self.conflict and name.startswith("experiment-"):
                self.conflict = False
                # Simulate another writer between head read and conditional PUT.
                self.heads[key] = "rival"
                self.versions[*key, "rival"] = (b"{}", "application/json")
            previous = self.heads.get(key)
            if request.headers.get("if-none-match") == "*":
                if previous:
                    return httpx.Response(412)
            else:
                assert "if-match" in request.headers
                if json.loads(request.headers["if-match"]) != previous:
                    return httpx.Response(412)
            revision = f"revision-{len(self.versions) + 1}"
            self.heads[key] = revision
            self.versions[*key, revision] = (request.content, request.headers["content-type"])
            if (
                self.lose == "record"
                and not name.startswith("experiment-")
                or self.lose == "index"
                and name.startswith("experiment-")
            ):
                self.lose = None
                raise httpx.ReadError("lost response", request=request)
            return httpx.Response(
                200 if previous else 201,
                json={"artifact": {"namespace": namespace, "name": name, "revision": revision}},
            )
        revision = request.url.params.get("revision", self.heads.get(key))
        exact = (*key, revision)
        if exact not in self.versions or exact in self.deleted:
            return httpx.Response(404)
        raw, media = self.versions[exact]
        if path[-1] == "metadata":
            return httpx.Response(
                200,
                json={
                    "artifact": {"namespace": namespace, "name": name, "revision": revision},
                    "size": len(raw),
                    "mediaType": media,
                },
            )
        return httpx.Response(200, content=raw)

    @property
    def writes(self):
        return [r for r in self.requests if r.method == "PUT"]


def remote(stack, server, token="owner"):
    client = stack.enter_context(
        ContractorV2Client(
            "https://contractor.test", token, transport=httpx.MockTransport(server.handler)
        )
    )
    return ContractorPublisher(client, "reports", "project")


@pytest.mark.parametrize("provider", ["local@1", "contractor@1"])
def test_safe_projections_and_exact_index_with_independent_publishers(tmp_path, provider):
    data = bundle(provider)
    root = tmp_path / "private"
    retained(root, data)
    server = Server()
    with ExitStack() as stack:
        if provider == "local@1":
            publisher = LocalPublisher(tmp_path / "public", "reports", "project", "owner")
            publisher.initialize()
        else:
            publisher = remote(stack, server)
        result = publish(root, publisher, data)
        index = json.loads(publisher.read(result["index"]).raw)
        assert index["source_plan_sha256"] == data["plan_ref"]["sha256"]
        assert index["previous_index"] is None
        assert len(index["records"]) == 2 * (
            1 + len(data["result_refs"]) + len(data["assessment_refs"]) + 1
        )
        for entry in index["records"]:
            artifact = publisher.read(entry["artifact"])
            assert digest(artifact.raw) == entry["sha256"] != entry["source_record_sha256"]
            for secret in (
                HIDDEN,
                PRIVATE,
                "ground_truth",
                "expected_refs",
                "resource",
                "private/",
            ):
                assert secret.encode() not in artifact.raw
        again = publish(root, publisher, data)
        assert result == again
        if provider == "contractor@1":
            assert len(server.writes) == len(index["records"]) + 1
            assert all("outputs/" not in r.url.path for r in server.requests)


@pytest.mark.parametrize("loss", ["record", "index"])
def test_lost_response_reconciles_same_intent_without_new_write(tmp_path, loss):
    data, server = bundle("contractor@1"), Server()
    retained(tmp_path, data)
    server.lose = loss
    with ExitStack() as stack:
        publisher = remote(stack, server)
        with pytest.raises(ContractorRequestError):
            publish(tmp_path, publisher, data, [])
        with Journal(tmp_path) as journal:
            state = json.loads(journal.read(next(iter(journal.index["publications"].values()))))
            assert any(
                op["status"] == "uncertain"
                for op in (*state["operations"], state["index"] or {})
                if op
            )
        result = publish(tmp_path, publisher, data, [])
        assert result["status"] == "complete"
        assert len(server.writes) == 3  # plan JSON/Markdown and index, exactly once each


def test_stale_index_cas_is_not_silently_rebased_on_resume(tmp_path):
    data, server = bundle("contractor@1"), Server()
    retained(tmp_path, data)
    server.conflict = True
    with ExitStack() as stack:
        publisher = remote(stack, server)
        with pytest.raises(ContractorRequestError):
            publish(tmp_path, publisher, data, [])
        writes = len(server.writes)
        with pytest.raises(FormatError, match="publication_conflict"):
            publish(tmp_path, publisher, data, [])
        assert len(server.writes) == writes


@pytest.mark.parametrize("provider", ["local@1", "contractor@1"])
def test_foreign_owner_cannot_publish(tmp_path, provider):
    data, server = bundle(provider), Server()
    retained(tmp_path / "private", data)
    with ExitStack() as stack:
        if provider == "contractor@1":
            publisher = remote(stack, server, "foreign")
            error = ContractorRequestError
        else:
            LocalPublisher(tmp_path / "public", "reports", "project", "owner").initialize()
            publisher = LocalPublisher(tmp_path / "public", "reports", "project", "foreign")
            error = FormatError
        with pytest.raises(error):
            publish(tmp_path / "private", publisher, data, [])
        assert not server.writes


@pytest.mark.parametrize("status", [409, 413, 503])
def test_deleting_project_size_and_storage_errors_keep_pending_intent(tmp_path, status):
    data, server = bundle("contractor@1"), Server()
    retained(tmp_path, data)
    server.fail_status = status
    with ExitStack() as stack:
        publisher = remote(stack, server)
        with pytest.raises(ContractorRequestError):
            publish(tmp_path, publisher, data, [])
        assert not server.heads
        server.fail_status = None
        assert publish(tmp_path, publisher, data, [])["status"] == "complete"


def test_deleted_published_revision_is_unavailable_not_recreated(tmp_path):
    data, server = bundle("contractor@1"), Server()
    retained(tmp_path, data)
    with ExitStack() as stack:
        publisher = remote(stack, server)
        result = publish(tmp_path, publisher, data, [])
        index = json.loads(publisher.read(result["index"]).raw)
        ref = index["records"][0]["artifact"]
        server.deleted.add((ref["namespace"], ref["name"], ref["revision"]))
        before = len(server.writes)
        with pytest.raises(ContractorRequestError):
            publish(tmp_path, publisher, data, [])
        assert len(server.writes) == before


def test_index_advances_only_after_exact_records_are_durable(tmp_path):
    data = bundle()
    root = tmp_path / "private"
    retained(root, data)
    publisher = LocalPublisher(tmp_path / "public", "reports", "project", "owner")
    publisher.initialize()
    first = publish(root, publisher, data, [])
    second = publish(root, publisher, data, data["result_refs"][:1])
    assert first["index"]["name"] == second["index"]["name"]
    assert first["index"]["revision"] != second["index"]["revision"]
    assert json.loads(publisher.read(second["index"]).raw)["previous_index"] == first["index"]
    assert json.loads(publisher.read(first["index"]).raw)["previous_index"] is None


def test_no_secret_bearing_execution_locator_enters_projection():
    data = bundle()
    result = json.loads(data["resources"]["result-0.json"])
    result["execution"]["refs"][0]["id"] = "https://private/?token=LOCATOR-SECRET"
    result["execution"]["reason"] = "PRIVATE-FAILURE-SECRET"
    result["extensions"] = {"vendor:secrets": {"value": "EXTENSION-SECRET"}}
    for measure in result["usage"].values():
        measure["scope"]["execution_refs"] = result["execution"]["refs"]
    raw = json_bytes(safe_projection(load_document(json_bytes(result))))
    assert b"SECRET" not in raw and b"https://private/?token=LOCATOR-SECRET" not in raw


def test_exact_run_evidence_deletion_and_retained_proof_digest(tmp_path):
    data = bundle()
    value = json.loads(data["resources"]["result-0.json"])
    output = next(iter(value["outputs"].values()))
    locator = json_bytes(
        {
            "execution": {
                "provider": "contractor@1",
                "connection_id": "reports",
                "kind": "run",
                "id": "source-run",
            },
            "artifact": {"namespace": "trace", "name": "proof", "revision": "original"},
        }
    )
    data["resources"]["locator.json"] = locator
    value["evidence"].append(
        {
            "id": "run-proof",
            "kind": "provider-ref",
            "location": None,
            "blob": {
                "resource": "locator.json",
                "sha256": digest(locator),
                "media_type": "application/json",
                "size_bytes": len(locator),
            },
        }
    )
    record, server = load_document(json_bytes(value)), Server()
    with ExitStack() as stack:
        publisher = remote(stack, server)
        assert publisher.evidence(record, data["resources"]) == "unavailable"
        server.run_artifact = (data["resources"][output["resource"]], output["media_type"])
        assert publisher.evidence(record, data["resources"]) == "available"
        server.run_artifact = (b"changed proof", "application/json")
        assert publisher.evidence(record, data["resources"]) == "unavailable"
        assert not server.writes


def test_cli_publish_is_publication_only_and_resumes(tmp_path, monkeypatch, capsys):
    from playground_evals.cli import parser
    from playground_evals.experiment_cli import command
    from playground_evals.experiments import ExperimentRunner

    data = bundle()
    retained(tmp_path / "private", data)
    selection = tmp_path / "selection.json"
    selection.write_bytes(
        json_bytes({"plan_sha256": data["plan_ref"]["sha256"], "record_refs": []})
    )
    env = tmp_path / "environment.json"
    env.write_bytes(
        json_bytes(
            {
                "schema_version": "playground.execution-environment/v1",
                "connections": {
                    "unused": {
                        "provider": "contractor@1",
                        "api_url": "https://unused.test",
                        "token_env": "UNAVAILABLE-TOKEN",
                    }
                },
                "scorers": {},
                "publisher_connections": {
                    "reports": {"provider": "local@1", "root": "public", "owner_id": "owner"}
                },
            }
        )
    )
    monkeypatch.setattr(
        "playground_evals.experiment_cli.environment", lambda *a, **kw: (REGISTRATIONS, {}, None)
    )
    monkeypatch.setattr(ExperimentRunner, "run", lambda self: pytest.fail("must never execute"))
    args = parser().parse_args(
        [
            "experiment",
            "publish",
            "--plan",
            str(tmp_path / "private/plan.json"),
            "--selection",
            str(selection),
            "--environment",
            str(env),
            "--project",
            "project",
            "--initialize-local",
        ]
    )
    assert command(args) == 0
    first = json.loads(capsys.readouterr().out)
    args.initialize_local = False
    assert command(args) == 0
    assert json.loads(capsys.readouterr().out) == first


def test_content_addressed_conflict_verifies_bytes_and_media(tmp_path):
    data, server = bundle("contractor@1"), Server()
    retained(tmp_path, data)
    record = load_document(data["resources"]["plan.json"])
    raw = json_bytes(safe_projection(record))
    name = f"{digest(raw)[7:]}.json"
    server.heads["eval-manifests", name] = "foreign"
    server.versions["eval-manifests", name, "foreign"] = (raw, "text/plain")
    with ExitStack() as stack:
        publisher = remote(stack, server)
        with pytest.raises(FormatError, match="publication_conflict"):
            publish(tmp_path, publisher, data, [])
        assert not server.writes


def test_deletion_before_index_write_never_publishes_dangling_index(tmp_path, monkeypatch):
    data = bundle()
    root = tmp_path / "private"
    retained(root, data)
    publisher = LocalPublisher(tmp_path / "public", "reports", "project", "owner")
    publisher.initialize()
    original = publisher.put
    published = []

    def put(*args):
        ref = original(*args)
        published.append(ref)
        if len(published) == 2:
            (publisher.root / publisher._path(**published[0])).unlink()
        return ref

    monkeypatch.setattr(publisher, "put", put)
    with pytest.raises(FormatError, match="publication_unavailable"):
        publish(root, publisher, data, [])
    assert len(published) == 2 and all(
        not ref["name"].startswith("experiment-") for ref in published
    )


def test_deleted_run_evidence_is_reported_in_index_without_uploading_proof(tmp_path):
    from playground_evals.formats import freeze_record

    data, server = bundle("contractor@1"), Server()
    value = load_document(data["resources"]["result-0.json"]).data
    locator = json_bytes(
        {
            "execution": {
                "provider": "contractor@1",
                "connection_id": "reports",
                "kind": "run",
                "id": "deleted-source",
            },
            "artifact": {"namespace": "trace", "name": "proof", "revision": "original"},
        }
    )
    data["resources"]["locator.json"] = locator
    value["evidence"].append(
        {
            "id": "run-proof",
            "kind": "provider-ref",
            "location": None,
            "blob": {
                "resource": "locator.json",
                "sha256": digest(locator),
                "media_type": "application/json",
                "size_bytes": len(locator),
            },
        }
    )
    record = freeze_record(value)
    data["resources"]["result-with-ref.json"] = record.raw
    retained(tmp_path, data)
    with ExitStack() as stack:
        publisher = remote(stack, server)
        result = publish(
            tmp_path,
            publisher,
            data,
            [{"resource": "result-with-ref.json", "sha256": record.sha256}],
        )
        index = json.loads(publisher.read(result["index"]).raw)
        assert index["evidence_availability"][record.sha256] == "unavailable"
        assert all(b"deleted-source" not in request.content for request in server.writes)


def test_invalid_plan_selection_and_disabled_policy_fail_before_provider_io(tmp_path):
    data, server = build(), Server()
    retained(tmp_path, data)
    with ExitStack() as stack:
        publisher = remote(stack, server)
        with pytest.raises(FormatError, match="publication_destination_invalid"):
            publish(tmp_path, publisher, data, [])
        assert not server.requests


def test_rescored_assessment_publishes_without_replacing_old_judgment(tmp_path):
    from playground_evals.formats import freeze_record

    data = bundle()
    old = load_document(data["resources"]["assessment-0.json"])
    plan = load_document(data["resources"]["plan.json"]).data
    member = next(m for m in plan["members"] if m["member_id"] == old.data["member_id"])
    suite = load_document(data["resources"][old.data["suite_ref"]["resource"]]).data
    original_ref = next(ref for ref in suite["cases"] if ref["sha256"] == member["case_sha256"])
    case = load_document(data["resources"][original_ref["resource"]]).data
    truth = json_bytes({"truth": "CHANGED-HIDDEN-SENTINEL"})
    data["resources"]["private/new-truth.json"] = truth
    case["evaluation"]["ground_truth"]["truth"] = {
        "resource": "private/new-truth.json",
        "sha256": digest(truth),
        "size_bytes": len(truth),
        "media_type": "application/json",
    }
    changed_case = freeze_record(case)
    case_ref = {"resource": "new-case.json", "sha256": changed_case.sha256}
    data["resources"][case_ref["resource"]] = changed_case.raw
    suite["cases"] = [case_ref if ref == original_ref else ref for ref in suite["cases"]]
    changed_suite = freeze_record(suite)
    suite_ref = {"resource": "new-suite.json", "sha256": changed_suite.sha256}
    data["resources"][suite_ref["resource"]] = changed_suite.raw
    new = old.data
    new.update(
        id="rescore",
        suite_ref=suite_ref,
        expected_refs=case["evaluation"]["ground_truth"],
        extensions={
            "playground:assessment-source": {
                "execution_plan_ref": data["plan_ref"],
                "case_ref": case_ref,
                "original_case_ref": original_ref,
            }
        },
    )
    changed = freeze_record(new)
    data["resources"]["new-assessment.json"] = changed.raw
    retained(tmp_path / "private", data)
    publisher = LocalPublisher(tmp_path / "public", "reports", "project", "owner")
    publisher.initialize()
    result = publish(
        tmp_path / "private",
        publisher,
        data,
        [data["assessment_refs"][0], {"resource": "new-assessment.json", "sha256": changed.sha256}],
    )
    index = json.loads(publisher.read(result["index"]).raw)
    sources = {row["source_record_sha256"] for row in index["records"]}
    assert old.sha256 in sources and changed.sha256 in sources
    assert all(
        b"CHANGED-HIDDEN" not in publisher.read(row["artifact"]).raw for row in index["records"]
    )


def test_successful_receipt_survives_deletion_before_verification(tmp_path, monkeypatch):
    data = bundle()
    root = tmp_path / "private"
    retained(root, data)
    publisher = LocalPublisher(tmp_path / "public", "reports", "project", "owner")
    publisher.initialize()
    original = publisher.put
    writes = []

    def put(*args):
        ref = original(*args)
        writes.append(ref)
        (publisher.root / publisher._path(**ref)).unlink()
        (publisher.root / publisher._path(ref["namespace"], ref["name"])).unlink()
        return ref

    monkeypatch.setattr(publisher, "put", put)
    for _ in range(2):
        with pytest.raises(FormatError, match="publication_unavailable"):
            publish(root, publisher, data, [])
    assert len(writes) == 1
