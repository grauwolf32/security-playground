from __future__ import annotations

import hashlib
import json
from pathlib import Path

from playground_evals.archive import archive_file_names, build_source_archive
from playground_evals.catalog import Catalog
from playground_evals.yamlio import load_yaml


def test_vulnbank_snapshot_matches_exact_upstream_pin(catalog: Catalog) -> None:
    project = catalog.project("vulnbank")
    lock = json.loads((project.directory / "upstream.lock.json").read_text())
    assert lock["revision"] == project.data["metadata"]["commit_sha"]
    assert lock["revision"] == project.data["provenance"]["source_revision"]
    assert lock["tree"] == project.data["provenance"]["source_tree"]
    assert lock["repository"] == project.data["metadata"]["repo_url"]
    source = project.directory / project.source["path"]
    files = {
        path.relative_to(source).as_posix(): path for path in source.rglob("*") if path.is_file()
    }
    assert files.keys() == lock["files"].keys()
    for name, path in files.items():
        assert not path.is_symlink(), name
        content = path.read_bytes()
        assert hashlib.sha256(content).hexdigest() == lock["files"][name]["sha256"], name
        git_blob = b"blob " + str(len(content)).encode() + b"\0" + content
        assert hashlib.sha1(git_blob).hexdigest() == lock["files"][name]["git_blob"], name
    assert (source / "LICENSE.md").is_file()
    assert project.data.get("ground_truth", {}) == {}


def test_vulnbank_source_archive_excludes_upstream_answers(catalog: Catalog) -> None:
    project = catalog.project("vulnbank")
    source = project.directory / project.source["path"]
    archive = build_source_archive(source, project.source["exclude"])
    assert archive == build_source_archive(source, project.source["exclude"])
    names = archive_file_names(archive.data)
    assert {
        "app.py",
        "auth.py",
        "database.py",
        "merchant_payments.py",
        "transaction_graphql.py",
    } <= set(names)
    assert "templates/dashboard.html" in names
    assert "static/dashboard.js" in names
    assert not any(Path(name).name == "README.md" for name in names)
    assert not any(name.startswith(("tests/", ".github/")) for name in names)
    assert "static/openapi.json" not in names
    assert ".env.example" not in names
    assert "upstream.lock.json" not in names
    # Do not silently rewrite hints inside upstream implementation files.
    assert b"# Broken Object Level Authorization" in (source / "app.py").read_bytes()


def test_vulnbank_target_has_only_a_loopback_web_port(catalog: Catalog) -> None:
    project = catalog.project("vulnbank")
    target_path = catalog.paths.root / project.data["target"]
    target = load_yaml(target_path)
    compose = load_yaml(target_path.parent / target["compose"])
    assert target["readiness"] == {"path": "/healthz", "accepted_statuses": [200]}
    assert set(compose["services"]) == {"web", "db"}
    assert not compose["networks"]["target"].get("external")
    web = compose["services"]["web"]
    assert web["ports"] == ["127.0.0.1::5000"]
    assert web["environment"]["DEEPSEEK_API_KEY"] == "demo-key"
    assert "@sha256:" in compose["services"]["db"]["image"]
    for name, service in compose["services"].items():
        assert not service.get("privileged"), name
        assert not service.get("network_mode"), name
        assert not service.get("restart"), name
        assert service["pids_limit"] > 0
        assert service["networks"] == ["target"]
        assert not service.get("env_file"), name
        if name != "web":
            assert not service.get("ports"), name
        for mount in service.get("volumes", []):
            assert mount.split(":", 1)[0] in compose["volumes"], mount
