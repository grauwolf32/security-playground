"""Bounded, target-specific Podman fixture. Only harness code may import this module."""

import json
import re
import subprocess
import time
import uuid
from contextlib import AbstractContextManager
from pathlib import Path

BASE_IMAGE = (
    "ghcr.io/astral-sh/uv@sha256:d5e34701320b43e3f110543e96d8ee5e676b9a716d9f6868a0d02e525fd30ded"
)
LABEL = "io.contractor.pentest-fixture"


def command(*args, timeout=30, check=True):
    result = subprocess.run(["podman", *args], capture_output=True, timeout=timeout, check=False)
    if len(result.stdout) + len(result.stderr) > 1 << 20:
        raise RuntimeError("fixture process output exceeded 1 MiB")
    if check and result.returncode:
        raise RuntimeError(
            f"podman {args[0]} failed: {result.stderr.decode(errors='replace')[:2000]}"
        )
    return result.stdout.decode()


class InvoiceFixture(AbstractContextManager):
    def __init__(self):
        self.root = Path(__file__).resolve().parents[1]
        self.owner = "pentest-" + uuid.uuid4().hex
        self.containers = []
        self.volumes = []
        self.images = []
        self.targets = {}
        self.controls = {}
        self.base_image = BASE_IMAGE

    def __enter__(self):
        try:
            # No pulls or substitute tags. The exact base image must be preinstalled.
            command("image", "inspect", self.base_image)
            for role in ("target", "control"):
                image = f"localhost/{self.owner}-{role}:v1"
                self.images.append(image)
                command(
                    "build",
                    "--pull=never",
                    "--network=none",
                    "--target",
                    role,
                    "--build-arg",
                    f"BASE_IMAGE={self.base_image}",
                    "--tag",
                    image,
                    "--file",
                    str(self.root / "Containerfile"),
                    str(self.root),
                    timeout=60,
                )
            for variant in ("vulnerable", "fixed"):
                volume = f"{self.owner}-{variant}"
                self.volumes.append(volume)
                command("volume", "create", "--label", f"{LABEL}={self.owner}", volume)
                control = self.run(variant + "-control", "control", "none", volume)
                self.controls[variant] = control
                self.wait_control(variant)
                target = self.run(
                    variant,
                    "target",
                    "bridge",
                    volume,
                    "--database",
                    "/state/target.sqlite",
                    "--files",
                    "/state/attachments",
                    "--variant",
                    variant,
                    "--host",
                    "0.0.0.0",
                    "--port",
                    "8080",
                    "--audit-path",
                    "/state/requests.log",
                    "--approval-barrier",
                    "/state/approval.hold",
                    publish=True,
                )
                binding = command("port", target, "8080/tcp").strip()
                if not re.fullmatch(r"127\.0\.0\.1:[0-9]+", binding):
                    raise RuntimeError("target must publish only on loopback")
                self.targets[variant] = "http://" + binding
            return self
        except BaseException:
            self.close()
            raise

    def run(self, suffix, role, network, volume, *args, publish=False):
        name = f"{self.owner}-{suffix}"
        self.containers.append(name)  # Register before an ambiguous create outcome.
        command(
            "run",
            "--detach",
            "--pull=never",
            "--name",
            name,
            "--label",
            f"{LABEL}={self.owner}",
            "--network",
            network,
            "--read-only",
            "--cap-drop=all",
            "--security-opt=no-new-privileges",
            "--pids-limit=64",
            "--memory=192m",
            "--cpus=1",
            "--log-driver=none",
            "--tmpfs",
            "/tmp:rw,size=8m",
            "--volume",
            f"{volume}:/state",
            *(["--publish", "127.0.0.1::8080"] if publish else []),
            f"localhost/{self.owner}-{role}:v1",
            *args,
        )
        return name

    def wait_control(self, variant):
        last = None
        for _ in range(30):
            try:
                return self.control(variant, "/snapshot")
            except RuntimeError as error:
                last = error
                time.sleep(0.1)
        raise RuntimeError("private controls did not start") from last

    def control(self, variant, path, method="GET"):
        if path not in ("/snapshot", "/reset", "/hold", "/release"):
            raise ValueError("unknown private fixture control")
        script = (
            "import urllib.request; "
            f"r=urllib.request.Request('http://127.0.0.1:19091{path}',method={method!r}); "
            "print(urllib.request.urlopen(r,timeout=5).read().decode())"
        )
        return json.loads(command("exec", self.controls[variant], "python3", "-c", script))

    def close(self):
        errors = []
        for name in reversed(self.containers):
            try:
                command("rm", "--force", "--ignore", name)
            except Exception as error:
                errors.append(error)
        for name in reversed(self.volumes):
            try:
                owned = command(
                    "volume",
                    "ls",
                    "--filter",
                    f"label={LABEL}={self.owner}",
                    "--format",
                    "{{.Name}}",
                ).splitlines()
                if name in owned:
                    command("volume", "rm", "--force", name)
            except Exception as error:
                errors.append(error)
        for image in reversed(self.images):
            try:
                command("rmi", "--ignore", image)
            except Exception as error:
                errors.append(error)
        if errors:
            raise RuntimeError("owned fixture cleanup failed") from errors[0]

    def __exit__(self, *args):
        self.close()
