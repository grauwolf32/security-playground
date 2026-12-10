import copy

import pytest

from playground_evals.audit_profile import selected_program
from playground_evals.errors import ValidationError


def profile():
    return {
        "ref": {"name": "research", "version": "2", "digest": "sha256:" + "a" * 64},
        "program": {
            "schema": "contractor.audit.program.v1",
            "inputs": {"material": {"required": True, "media_types": ["text/plain"]}},
            "workflows": {"generate": {"ref": "generate-hypotheses@2"}},
        },
    }


def test_current_program_profile_needs_no_compatibility_flag():
    value = profile()
    assert selected_program(value, "research", "2", {"material": "text/plain"}) == value["program"]


@pytest.mark.parametrize(
    "change",
    [
        lambda v: v.pop("program"),
        lambda v: v.update(serverCompatible=True),
        lambda v: v.update(server_compatible=True),
        lambda v: v["ref"].update(version="3"),
        lambda v: v["ref"].update(digest="unversioned"),
        lambda v: v["program"].update(schema="wrong"),
        lambda v: v["program"].update(workflows={}),
        lambda v: v["program"]["workflows"]["generate"].update(ref="unversioned"),
        lambda v: v["program"]["inputs"]["material"].update(required="true"),
        lambda v: v["program"]["inputs"]["material"].update(media_types=[]),
    ],
)
def test_legacy_invalid_or_mismatched_profile_rejected(change):
    value = copy.deepcopy(profile())
    change(value)
    with pytest.raises(ValidationError):
        selected_program(value, "research", "2", {"material": "text/plain"})


@pytest.mark.parametrize("inputs", [{}, {"material": "application/zip"}, {"unknown": "text/plain"}])
def test_required_slot_unknown_slot_and_media_checked(inputs):
    with pytest.raises(ValidationError):
        selected_program(profile(), "research", "2", inputs)
