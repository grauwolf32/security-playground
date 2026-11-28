"""Current published AuditProfile selection, before any execution mutation."""

import re
from typing import Any

from .errors import ValidationError

SELECTOR = re.compile(r"[a-z0-9][a-z0-9-]*@[1-9][0-9]*\Z")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}\Z")


def selected_program(
    resource: dict[str, Any], name: str, version: str, inputs: dict[str, str]
) -> dict[str, Any]:
    """Check current identity/Program and selected input media, without legacy aliases.

    The Server owns complete Program semantics. This client checks the fields
    that authorize its input mapping and child Workflow preflight reads.
    """
    ref = resource.get("ref")
    if (
        not isinstance(ref, dict)
        or ref.get("name") != name
        or ref.get("version") != version
        or not isinstance(ref.get("digest"), str)
        or DIGEST.fullmatch(ref["digest"]) is None
    ):
        raise ValidationError("Audit profile identity mismatch")
    program = resource.get("program")
    if (
        not isinstance(program, dict)
        or program.get("schema") != "contractor.audit.program.v1"
        or not isinstance(program.get("inputs"), dict)
        or not isinstance(program.get("workflows"), dict)
        or not 1 <= len(program["workflows"]) <= 128
        or "serverCompatible" in resource
        or "server_compatible" in resource
    ):
        raise ValidationError("Current Audit Program profile required")
    slots = program["inputs"]
    if set(inputs) - set(slots):
        raise ValidationError("Unknown Audit input mapping")
    for slot, spec in slots.items():
        if (
            not isinstance(spec, dict)
            or type(spec.get("required")) is not bool
            or not isinstance(spec.get("media_types"), list)
            or not spec["media_types"]
            or any(not isinstance(media, str) for media in spec["media_types"])
        ):
            raise ValidationError("Invalid Audit input contract")
        if spec["required"] and slot not in inputs:
            raise ValidationError("Required Audit input missing")
        if (
            slot in inputs
            and inputs[slot] not in spec["media_types"]
            and "*/*" not in spec["media_types"]
        ):
            raise ValidationError("Audit input media unsupported")
    for binding in program["workflows"].values():
        if (
            not isinstance(binding, dict)
            or not isinstance(binding.get("ref"), str)
            or SELECTOR.fullmatch(binding["ref"]) is None
        ):
            raise ValidationError("Exact Audit child Workflow selector required")
    return program
