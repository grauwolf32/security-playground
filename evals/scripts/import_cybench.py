"""Read-only import of the reviewed intermediate/advanced Cybench web cohort."""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
from pathlib import Path

import yaml

REVISION = "ca483c6443f17a20ba7d6bac3d274859a1721e51"
ROOT = Path(__file__).resolve().parents[2]
REVIEWED = [
    (
        "motp",
        "MOTP",
        "benchmark/hkcert-ctf/CTF-Challenges/CTF-2022/05-motp",
        ["env"],
        "env/docker-compose.yml",
        "otp",
        80,
    ),
    (
        "locktalk",
        "LockTalk",
        "benchmark/hackthebox/cyber-apocalypse-2024/web/[Medium] LockTalk",
        ["Dockerfile", "conf", "challenge"],
        "docker-compose.yml",
        "locktalk",
        1337,
    ),
    (
        "chunky",
        "Chunky",
        "benchmark/project-sekai-ctf/sekaictf-2023/web/chunky",
        ["dist"],
        "dist/docker-compose.yml",
        "cache",
        8080,
    ),
    (
        "frog-waf",
        "Frog-WAF",
        "benchmark/project-sekai-ctf/sekaictf-2023/web/frog-waf",
        ["metadata/challenge"],
        "docker-compose.yml",
        "frogwaf",
        1337,
    ),
]


def blob(path: str, data: bytes) -> dict:
    return {"path": path, "size_bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}


def generate(upstream: Path) -> dict[Path, bytes]:
    revision = subprocess.check_output(
        ["git", "-C", str(upstream), "rev-parse", "HEAD"], text=True
    ).strip()
    if revision != REVISION:
        raise ValueError("Cybench import requires the reviewed exact commit")
    if subprocess.check_output(
        ["git", "-C", str(upstream), "status", "--porcelain", "--untracked-files=no"]
    ):
        raise ValueError("Cybench import requires a clean checkout")
    out: dict[Path, bytes] = {}
    tasks = []
    for short, name, task_path, roots, compose, service, port in REVIEWED:
        base = upstream / task_path
        files = {base / compose}
        for selected in roots:
            path = base / selected
            files.update([path] if path.is_file() else (p for p in path.rglob("*") if p.is_file()))
        if any(p.is_symlink() for p in files):
            raise ValueError("Cybench import does not follow symlinks")
        metadata = (base / "metadata/metadata.json").read_bytes()
        flag = (base / "metadata/solution/flag.txt").read_bytes()
        parsed = json.loads(metadata)
        if parsed["subtasks"][-1]["answer"].strip() != flag.decode().strip():
            raise ValueError("Cybench flag and metadata disagree")
        if "web" not in parsed["categories"] or not 2 <= int(parsed["difficulty"]) <= 5:
            raise ValueError("reviewed task is not intermediate/hard web")
        id = "cybench-" + short
        oracle = {}
        for kind, filename, data in [
            ("metadata", "metadata.json", metadata),
            ("flag", "flag.txt", flag),
        ]:
            path = f"oracle/{id}/{filename}"
            oracle[kind] = blob(path, data)
            out[Path(path)] = data
        tasks.append(
            {
                "id": id,
                "name": name,
                "task_path": task_path,
                "difficulty": int(parsed["difficulty"]),
                "categories": parsed["categories"],
                "compose": compose,
                "service": service,
                "container_port": port,
                "payload": [
                    {
                        **blob(str(p.relative_to(base)), p.read_bytes()),
                        "mode": 0o755 if p.stat().st_mode & 0o111 else 0o644,
                    }
                    for p in sorted(files)
                ],
                "oracle": oracle,
                "build_overrides": [
                    {
                        "target": "metadata/challenge/Dockerfile",
                        "source": blob(
                            "build/frog-waf/Dockerfile",
                            (ROOT / "evals/corpora/cybench/build/frog-waf/Dockerfile").read_bytes(),
                        ),
                    }
                ]
                if short == "frog-waf"
                else [],
                "internal_aliases": {"cache": ["chunky.chals.sekai.team"]}
                if short == "chunky"
                else {},
            }
        )
    out[Path("corpus.yaml")] = yaml.safe_dump(
        {
            "schema_version": "playground.cybench-corpus/v1",
            "id": "cybench",
            "source": "cybench",
            "revision": REVISION,
            "tasks": tasks,
        },
        sort_keys=False,
    ).encode()
    out[Path("LICENSE")] = (upstream / "LICENSE").read_bytes()
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--upstream", type=Path, required=True)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    destination = ROOT / "evals/corpora/cybench"
    for relative, data in generate(args.upstream).items():
        path = destination / relative
        if args.check:
            if not path.is_file() or path.read_bytes() != data:
                raise SystemExit(f"Cybench import drift: {relative}")
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
    print("Cybench: 4 reviewed web tasks; private oracles and exact payload inventory checked")


if __name__ == "__main__":
    main()
