"""Locally owned provider schemas and capability declarations."""

from ..formats import ProviderRegistration, Registrations

ID = {"type": "string", "pattern": "^[a-z0-9][a-z0-9._-]*$", "maxLength": 128}
TEXT = {"type": "string", "minLength": 1, "maxLength": 8192}
NAMES = {"type": "array", "items": TEXT, "maxItems": 128, "uniqueItems": True}


def obj(properties, required=()):
    return {
        "type": "object",
        "properties": properties,
        "required": list(required),
        "additionalProperties": False,
    }


def mapping(value):
    return {
        "type": "object",
        "propertyNames": ID,
        "additionalProperties": value,
        "maxProperties": 128,
    }


ARTIFACT = obj({"namespace": TEXT, "name": TEXT}, ("namespace", "name"))
INPUT = obj(
    {"slot": TEXT, "namespace": TEXT, "media_type": TEXT}, ("slot", "namespace", "media_type")
)
OUTPUT = {
    "oneOf": [
        obj({"kind": {"const": "run_output"}, "name": TEXT}, ("kind", "name")),
        obj(
            {"kind": {"const": "run_artifact"}, "namespace": TEXT, "name": TEXT},
            ("kind", "namespace", "name"),
        ),
        obj(
            {
                "kind": {
                    "enum": [
                        "audit",
                        "audit_items",
                        "audit_coverage",
                        "audit_coverage_normalized",
                        "audit_report",
                    ]
                }
            },
            ("kind",),
        ),
    ]
}
SETTINGS = obj(
    {
        "mode": {"enum": ["workflow", "audit"]},
        "workflow": {
            "type": "string",
            "pattern": "^[a-z0-9][a-z0-9-]*@[1-9][0-9]*$",
            "maxLength": 256,
        },
        "audit_profile": obj(
            {"name": TEXT, "version": {"type": "string", "pattern": "^[1-9][0-9]*$"}},
            ("name", "version"),
        ),
        "scope": obj({"objective": TEXT, "target": TEXT, "authorizationScope": TEXT}),
        "runtime_labels": NAMES,
        "parameter_mapping": mapping(
            {"type": "string", "pattern": "^(objective|parameters\\.[a-z0-9._-]+)$"}
        ),
        "evidence_mapping": mapping(ARTIFACT),
        "evidence_selection": obj(
            {
                "scan": obj({"outputs": NAMES, "artifact_namespaces": NAMES}),
                "exclude_namespaces": NAMES,
            }
        ),
    },
    ("mode",),
)
SETTINGS["allOf"] = [
    {
        "if": {"properties": {"mode": {"const": "workflow"}}},
        "then": {"required": ["workflow"], "not": {"required": ["audit_profile"]}},
    },
    {
        "if": {"properties": {"mode": {"const": "audit"}}},
        "then": {"required": ["audit_profile"], "not": {"required": ["workflow"]}},
    },
]
CONTRACTOR_CONFIGURATION_SCHEMA = obj(
    {"settings": SETTINGS, "input_mapping": mapping(INPUT), "output_mapping": mapping(OUTPUT)},
    ("settings", "input_mapping", "output_mapping"),
)
CAPABILITIES = frozenset(
    {
        "source.archive@1",
        "output.openapi@1",
        "output.report@1",
        "output.trace@1",
        "output.findings@1",
        "audit.coverage@1",
    }
)
CONTRACTOR_REGISTRATION = ProviderRegistration(CONTRACTOR_CONFIGURATION_SCHEMA, CAPABILITIES)
CONTRACTOR_REGISTRATIONS = Registrations(providers={"contractor@1": CONTRACTOR_REGISTRATION})
RECORDED_REGISTRATION = ProviderRegistration(
    obj(
        {
            "settings": {
                **obj({"fixture": ID, "fixtures": mapping(ID)}),
                "oneOf": [{"required": ["fixture"]}, {"required": ["fixtures"]}],
            },
            "input_mapping": mapping(ID),
            "output_mapping": mapping(ID),
        },
        ("settings", "input_mapping", "output_mapping"),
    ),
    CAPABILITIES,
)
RECORDED_REGISTRATIONS = Registrations(providers={"recorded@1": RECORDED_REGISTRATION})
