"""Offline release parity: the same v2 Case and pinned scorer cross provider boundaries."""

import json

import httpx
from test_adapters import (
    END,
    MEMBER,
    START,
    Server,
    execute,
    portable_case,
    recorded_binding,
    workflow_binding,
)

from playground_evals.adapters.base import result_record
from playground_evals.adapters.contractor import ContractorAdapter
from playground_evals.adapters.recorded import RecordedAdapter, RecordedFixture
from playground_evals.assessments import ScoringInput
from playground_evals.contractor_v2 import ContractorV2Client
from playground_evals.formats import (
    digest,
    execution_projection,
    freeze_record,
    json_bytes,
    resolve_bytes,
)
from playground_evals.publishers import projection_markdown, safe_projection
from playground_evals.scorers.portable import builtins


def test_unchanged_v2_case_and_pinned_scorer_have_provider_parity_and_safe_projection():
    expected = {
        "openapi": "3.1.0",
        "info": {"title": "HIDDEN_SENTINEL", "version": "1"},
        "tags": [{"name": "widgets"}],
        "paths": {
            "/widgets": {
                "get": {
                    "tags": ["widgets"],
                    "x-operation-files": ["app.py"],
                    "responses": {"200": {"description": "ok"}},
                }
            }
        },
    }
    truth = json_bytes(expected)
    actual = json_bytes({**expected, "info": {"title": "observed API", "version": "1"}})
    private_case = portable_case().data
    private_case["outputs"] = {"openapi": private_case["outputs"]["document"]}
    private_case["evaluation"]["ground_truth"] = {
        "truth": {
            "resource": "private/EXPECTED_SENTINEL.json",
            "sha256": digest(truth),
            "size_bytes": len(truth),
            "media_type": "application/json",
        }
    }
    case_record = freeze_record(private_case)
    visible = execution_projection(case_record)
    visible_pin = digest(json_bytes(visible))
    scorer = builtins()["openapi-coverage@2"]
    scorer_pin = scorer.registration.implementation_sha256
    workflow = workflow_binding().data
    workflow["output_mapping"] = {"openapi": workflow["output_mapping"]["document"]}
    workflow = freeze_record(workflow)
    recording = recorded_binding().data
    recording["output_mapping"] = {"openapi": "openapi"}
    recording = freeze_record(recording)
    server = Server(actual)
    recorded = RecordedAdapter(
        {
            "fixture": RecordedFixture(
                visible_pin, "succeeded", START, END, {"openapi": (actual, "application/yaml")}
            )
        }
    )
    judgments, output_refs = [], []
    with ContractorV2Client(
        "https://contractor.test", "secret", transport=httpx.MockTransport(server)
    ) as client:
        for adapter, binding, api in (
            (ContractorAdapter(client, "local"), workflow, server),
            (recorded, recording, None),
        ):
            assert adapter.preflight(visible, binding).status == "supported"
            receipt, _ = execute(adapter, visible, binding, api)
            observation = adapter.observe(receipt, member_id=MEMBER)
            collection = adapter.collect(visible, binding, observation)
            assert not collection.gaps
            outputs = {
                role: resolve_bytes(ref, collection.resources)
                for role, ref in collection.outputs.items()
            }
            judgments.append(scorer.evaluate(ScoringInput(outputs, expected, {}, {})))
            output_refs.append(collection.outputs)
            assert digest(json_bytes(visible)) == visible_pin
            assert scorer.registration.implementation_sha256 == scorer_pin
            record = result_record(
                experiment_id="experiment",
                member_id=MEMBER,
                plan_sha256=digest(b"plan"),
                observed_at=END,
                observation=observation,
                collection=collection,
            )
            projection = safe_projection(record)
            for raw in (json_bytes(projection), projection_markdown(projection)):
                assert b"HIDDEN_SENTINEL" not in raw and b"EXPECTED_SENTINEL" not in raw
                assert b"private/" not in raw and b'"resource"' not in raw
    assert judgments[0] == judgments[1] and judgments[0].status == "pass"
    assert output_refs[0] == output_refs[1]
    assert all(
        b"HIDDEN_SENTINEL" not in request.content and b"EXPECTED_SENTINEL" not in request.content
        for request in server.requests
    )
    assert json.loads(case_record.raw)["evaluation"]["ground_truth"]["truth"]["sha256"] == digest(
        truth
    )
