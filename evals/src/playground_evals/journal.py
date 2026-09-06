"""Exclusive local experiment authority with immutable records and fsynced indexes."""

from __future__ import annotations

import copy
import fcntl
import os
import tempfile
from contextlib import suppress
from pathlib import Path, PurePosixPath
from typing import Any

from .adapters.base import Intent, Receipt, require
from .formats import FrozenRecord, digest, freeze_record, json_bytes, load_document, parse_bytes


class Journal:
    """One writer per bundle; no distributed writer or label-based reconstruction."""

    def __init__(self, root: Path):
        self.root = root.resolve()
        self._lock = None
        self._index_cache = None

    def __enter__(self) -> Journal:
        self._index_cache = None
        missing = []
        parent = self.root
        while not parent.exists():
            missing.append(parent)
            parent = parent.parent
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        for directory in reversed(missing):
            self._sync_directory(directory.parent)
        lock = self.root / ".writer.lock"
        require(not lock.is_symlink(), "journal lock cannot be a symlink")
        self._lock = lock.open("a+b")
        try:
            fcntl.flock(self._lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self._lock.close()
            self._lock = None
            require(False, "experiment bundle already has a writer", "journal_locked")
        return self

    def __exit__(self, *args: object) -> None:
        if self._lock is not None:
            fcntl.flock(self._lock.fileno(), fcntl.LOCK_UN)
            self._lock.close()
            self._lock = None

    def _owned(self) -> None:
        require(
            self._lock is not None, "journal write requires the exclusive lock", "journal_locked"
        )

    def path(self, resource: str) -> Path:
        require(
            isinstance(resource, str) and resource and "\\" not in resource,
            "invalid journal resource",
        )
        logical = PurePosixPath(resource)
        require(
            not logical.is_absolute()
            and all(part not in {"", ".", ".."} for part in resource.split("/")),
            "journal resource must be bundle-relative",
        )
        path = self.root
        for part in logical.parts:
            path /= part
            require(not path.is_symlink(), "journal resources cannot be symlinks")
        require(path.resolve().is_relative_to(self.root), "resource escapes experiment bundle")
        return path

    @staticmethod
    def _sync_directory(directory: Path) -> None:
        descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def _write(self, resource: str, raw: bytes, *, replace: bool = False) -> None:
        self._owned()
        path = self.path(resource)
        if not replace and path.is_file():
            require(path.read_bytes() == raw, "immutable journal resource changed", "pin_mismatch")
            return
        missing_parents = []
        parent = path.parent
        while not parent.exists():
            missing_parents.append(parent)
            parent = parent.parent
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        for parent in reversed(missing_parents):
            self._sync_directory(parent.parent)
        descriptor, temporary = tempfile.mkstemp(prefix=".pending-", dir=path.parent)
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            if replace:
                os.replace(temporary, path)
            else:
                try:
                    os.link(temporary, path)
                except FileExistsError:
                    require(
                        path.read_bytes() == raw,
                        "immutable journal resource changed",
                        "pin_mismatch",
                    )
                os.unlink(temporary)
            self._sync_directory(path.parent)
        finally:
            with suppress(FileNotFoundError):
                os.unlink(temporary)

    def put(self, resource: str, raw: bytes) -> None:
        require(resource not in {".writer.lock", "index.json"}, "reserved journal resource")
        self._write(resource, raw)

    def read(self, ref: dict[str, Any]) -> bytes:
        path = self.path(ref["resource"])
        require(path.is_file(), "retained journal resource missing", "output_missing")
        raw = path.read_bytes()
        require(digest(raw) == ref["sha256"], "retained journal resource changed", "pin_mismatch")
        return raw

    def record(self, record: FrozenRecord, group: str) -> dict[str, str]:
        resource = f"records/{group}/{record.sha256[7:]}.json"
        self.put(resource, record.raw)
        return {"resource": resource, "sha256": record.sha256}

    MEMBER_TABLES = (
        "results",
        "submissions",
        "observed_tokens",
        "targets",
        "submission_order",
        "cancellations",
    )

    @property
    def index(self) -> dict[str, Any]:
        if self._index_cache is not None:
            return copy.deepcopy(self._index_cache)
        path = self.path("index.json")
        require(path.is_file(), "experiment bundle has no initialized index", "journal_missing")
        disk = parse_bytes(path.read_bytes())
        require(
            isinstance(disk, dict) and disk.get("schema_version") == "playground.journal-index/v1",
            "invalid journal index",
        )
        value = {key: item for key, item in disk.items() if key != "members"}
        value.update({table: {} for table in self.MEMBER_TABLES})
        for mid, ref in disk["members"].items():
            state = parse_bytes(self.read(ref))
            require(
                state.get("member_id") == mid
                and state.get("plan_sha256") == disk["plan_ref"]["sha256"],
                "member index belongs to another plan",
                "member_conflict",
            )
            for table in self.MEMBER_TABLES:
                if table in state:
                    value[table][mid] = state[table]
        self._index_cache = value
        return copy.deepcopy(value)

    def save_index(self, value: dict[str, Any]) -> None:
        # Per-member shards keep the index bounded when a case has many inputs.
        # Every immutable shard is durable before the single authority pointer advances.
        disk = {key: item for key, item in value.items() if key not in self.MEMBER_TABLES}
        members = set().union(*(value.get(table, {}).keys() for table in self.MEMBER_TABLES))
        disk["members"] = {}
        for mid in sorted(members):
            state = {"member_id": mid, "plan_sha256": value["plan_ref"]["sha256"]}
            state.update(
                {
                    table: value[table][mid]
                    for table in self.MEMBER_TABLES
                    if mid in value.get(table, {})
                }
            )
            raw = json_bytes(state)
            resource = f"state/members/{digest(raw)[7:]}.json"
            self.put(resource, raw)
            disk["members"][mid] = {"resource": resource, "sha256": digest(raw)}
        self._write("index.json", json_bytes(disk), replace=True)
        self._index_cache = copy.deepcopy(value)

    def initialize(self, plan_ref: dict[str, str]) -> None:
        plan = load_document(self.read(plan_ref))
        require(plan.data["schema_version"] == "playground.plan/v1", "expected a frozen plan")
        if self.path("index.json").exists():
            require(
                self.index["plan_ref"] == plan_ref, "bundle belongs to another plan", "pin_mismatch"
            )
            return
        self.save_index(
            {
                "schema_version": "playground.journal-index/v1",
                "plan_ref": plan_ref,
                "started_at": None,
                "deadline_at": None,
                "results": {},
                "submissions": {},
                "observed_tokens": {},
                "diagnostics": [],
                "targets": {},
                "submission_order": {},
                "cancellations": {},
            }
        )

    def submission(self, member_id: str, operation: str) -> FrozenRecord | None:
        ref = self.index["submissions"].get(member_id, {}).get(operation)
        if not ref:
            return None
        record = load_document(self.read(ref))
        require(
            record.data["member_id"] == member_id
            and record.data["operation"] == operation
            and record.data["plan_sha256"] == self.index["plan_ref"]["sha256"],
            "submission index changed membership",
            "member_conflict",
        )
        return record

    def prepare(
        self, member_id: str, intent: Intent, stamp: str, *, cancellation: bool = False
    ) -> FrozenRecord:
        previous = self.submission(member_id, intent.operation)
        if previous is not None:
            data = previous.data
            require(
                data["request_sha256"] == intent.sha256
                and data["idempotency_key"] == intent.idempotency_key
                and data["provider"] == intent.provider
                and data["connection_id"] == intent.connection_id,
                "durable intent changed",
                "submission_conflict",
            )
            require(
                self.read(data["request"]) == intent.raw,
                "durable request changed",
                "submission_conflict",
            )
            return previous
        self.put(intent.ref["resource"], intent.raw)
        record = freeze_record(
            {
                "schema_version": "playground.submission/v1",
                "member_id": member_id,
                "plan_sha256": self.index["plan_ref"]["sha256"],
                "operation": intent.operation,
                "idempotency_key": intent.idempotency_key,
                "request_sha256": intent.sha256,
                "request": intent.ref,
                "provider": intent.provider,
                "connection_id": intent.connection_id,
                "created_at": stamp,
                "status": "prepared",
                "receipts": [],
                "diagnostics": [],
            }
        )
        self._select_submission(member_id, intent.operation, record, cancellation=cancellation)
        return record

    def _select_submission(
        self, member_id: str, operation: str, record: FrozenRecord, *, cancellation: bool = False
    ) -> None:
        ref = self.record(record, "submissions")
        index = self.index
        operations = index["submissions"].setdefault(member_id, {})
        if operation not in operations:
            index["submission_order"].setdefault(member_id, []).append(operation)
        operations[operation] = ref
        if cancellation:
            index["cancellations"][member_id] = operation
        self.save_index(index)

    def accept(self, member_id: str, receipt: Receipt, stamp: str) -> FrozenRecord:
        previous = self.prepare(member_id, receipt.intent, stamp)
        data = previous.data
        # A different accepted execution for the same operation is a membership
        # conflict, never last-write-wins. Preserve the conflict observation.
        accepted = [item for item in data["receipts"] if item["status"] == "accepted"]
        refs = list(receipt.execution_refs)
        conflict = receipt.status == "accepted" and any(
            old["execution_refs"] != refs for old in accepted
        )
        new = {
            "observed_at": stamp,
            "status": receipt.status,
            "execution_refs": refs,
            "diagnostics": [{"code": code, "message": code} for code in receipt.diagnostics],
        }
        data["receipts"].append(new)
        data["status"] = receipt.status
        if receipt.status == "accepted" or not accepted:
            data["extensions"] = {"playground:adapter-receipt": {"private": receipt.private}}
        if conflict:
            data["diagnostics"].append(
                {"code": "member_conflict", "message": "different accepted execution receipts"}
            )
        record = freeze_record(data)
        self._select_submission(member_id, receipt.intent.operation, record)
        require(not conflict, "two executions claim one member operation", "member_conflict")
        return record

    def receipts(self, member_id: str) -> dict[str, Receipt]:
        result = {}
        index = self.index
        order = index["submission_order"].get(member_id, [])
        require(
            set(order) == set(index["submissions"].get(member_id, {}))
            and len(order) == len(set(order)),
            "journal operation order changed",
            "submission_conflict",
        )
        for operation in order:
            record = self.submission(member_id, operation)
            assert record is not None
            data = record.data
            require(
                not any(d["code"] == "member_conflict" for d in data["diagnostics"]),
                "unresolved execution membership conflict",
                "member_conflict",
            )
            intent = Intent(
                data["provider"],
                data["connection_id"],
                operation,
                data["idempotency_key"],
                self.read(data["request"]),
            )
            accepted = [item for item in data["receipts"] if item["status"] == "accepted"]
            matching = accepted or data["receipts"]
            latest = matching[-1] if matching else {"execution_refs": [], "diagnostics": []}
            result[operation] = Receipt(
                intent,
                "accepted" if accepted else data["status"],
                tuple(latest["execution_refs"]),
                data.get("extensions", {}).get("playground:adapter-receipt", {}).get("private", {}),
                tuple(d["code"] for d in latest["diagnostics"]),
            )
        return result
