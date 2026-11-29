"""Pure, DB-free guards for the RawLog v2 integration boundary.

These helpers validate evidence and state transitions only. They do not create
DB identities, Capture IDs, RUN_SCOPE records, Measurement records, Journal
files, Receipt files, DB markers, or operational database writes.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from enum import Enum
from pathlib import PurePosixPath
from typing import Protocol

_HASH_RE = re.compile(r"^[0-9a-f]{64}$")
_BATTERY_SCOPE_KEYS = frozenset({"BATTERY:CH1", "BATTERY:CH2"})


class IntegrationContractError(RuntimeError):
    """A requested integration step lacks contract evidence."""


@dataclass(frozen=True)
class VerifiedStoragePayload:
    """Verified G2 payload facts; not a RawLogObject or DB Reference."""

    storage_locator: str
    content_hash: str
    byte_length: int


def verify_storage_payload(store, locator: str, expected_hash: str, expected_length: int) -> VerifiedStoragePayload:
    """Read back G2 bytes and verify exact hash/length without issuing DB IDs."""
    if not isinstance(locator, str) or not _HASH_RE.fullmatch(locator):
        raise IntegrationContractError("storage locator is not a canonical SHA-256 locator")
    if not isinstance(expected_hash, str) or not _HASH_RE.fullmatch(expected_hash):
        raise IntegrationContractError("expected hash is not canonical SHA-256")
    if locator != expected_hash:
        raise IntegrationContractError("storage locator and expected payload hash differ")
    if not isinstance(expected_length, int) or isinstance(expected_length, bool) or expected_length < 0:
        raise IntegrationContractError("expected byte length must be a non-negative integer")
    payload = store.get_bytes(locator)
    actual_hash = hashlib.sha256(payload).hexdigest()
    if actual_hash != expected_hash or len(payload) != expected_length:
        raise IntegrationContractError("stored payload read-back does not match expected evidence")
    return VerifiedStoragePayload(locator, actual_hash, len(payload))


def require_explicit_battery_scope(scope_key: str) -> str:
    """Accept only an explicitly supplied, already-defined Battery Scope Key."""
    if scope_key not in _BATTERY_SCOPE_KEYS:
        raise IntegrationContractError("Battery Scope Key must be explicitly BATTERY:CH1 or BATTERY:CH2")
    return scope_key


class ReceiptState(str, Enum):
    PREPARED = "PREPARED"
    SOURCE_COMMITTED = "SOURCE_COMMITTED"
    DB_COMMITTED = "DB_COMMITTED"
    VERIFIED = "VERIFIED"
    ABORTED = "ABORTED"
    QUARANTINED = "QUARANTINED"


@dataclass(frozen=True)
class ReceiptEvidence:
    intent_and_envelope_persisted: bool = False
    source_commit_verified: bool = False
    db_marker_and_mirror_atomic_verified: bool = False
    all_dependencies_verified: bool = False
    explicit_cancel_requested: bool = False
    source_commit_absence_verified: bool = False
    anomaly_evidence_ref: str | None = None


class ReceiptTransitionGuard:
    """Validate v0.8.3 Receipt ordering without performing persistence."""

    @staticmethod
    def validate(current: ReceiptState | None, target: ReceiptState, evidence: ReceiptEvidence) -> None:
        if target is ReceiptState.QUARANTINED:
            if not evidence.anomaly_evidence_ref:
                raise IntegrationContractError("QUARANTINED requires an anomaly evidence reference")
            if current in (ReceiptState.VERIFIED, ReceiptState.ABORTED, ReceiptState.QUARANTINED):
                raise IntegrationContractError("terminal Receipt state cannot be changed")
            return

        if current is None and target is ReceiptState.PREPARED:
            if not evidence.intent_and_envelope_persisted:
                raise IntegrationContractError("PREPARED requires persisted Intent and Receipt Envelope evidence")
            return
        if current is ReceiptState.PREPARED and target is ReceiptState.SOURCE_COMMITTED:
            if not evidence.source_commit_verified:
                raise IntegrationContractError("SOURCE_COMMITTED requires verified Source Commit evidence")
            return
        if current is ReceiptState.SOURCE_COMMITTED and target is ReceiptState.DB_COMMITTED:
            if not evidence.db_marker_and_mirror_atomic_verified:
                raise IntegrationContractError("DB_COMMITTED requires atomic DB Marker/Mirror verification")
            return
        if current is ReceiptState.DB_COMMITTED and target is ReceiptState.VERIFIED:
            if not evidence.all_dependencies_verified:
                raise IntegrationContractError("VERIFIED requires all dependency read-back checks")
            return
        if current is ReceiptState.PREPARED and target is ReceiptState.ABORTED:
            if not (evidence.explicit_cancel_requested and evidence.source_commit_absence_verified):
                raise IntegrationContractError("ABORTED requires explicit cancel and verified absence of Source Commit")
            return
        raise IntegrationContractError(f"illegal Receipt transition: {current!s} -> {target.value}")


@dataclass(frozen=True)
class ExportArtifact:
    """Already-created immutable artifact supplied to the send-only retry layer."""

    path: str
    payload: bytes
    content_hash: str


class RemoteArtifactStore(Protocol):
    def lookup_hash(self, path: str) -> str | None: ...
    def send_immutable(self, path: str, payload: bytes, content_hash: str) -> str: ...


@dataclass(frozen=True)
class ExportRetryResult:
    sent: tuple[str, ...]
    already_present: tuple[str, ...]


class ExportConflict(IntegrationContractError):
    """Remote path exists with different bytes; no overwrite is permitted."""


def send_only_retry(remote: RemoteArtifactStore, artifacts: tuple[ExportArtifact, ...]) -> ExportRetryResult:
    """Send missing artifacts only; never regenerate or overwrite existing artifacts."""
    sent: list[str] = []
    present: list[str] = []
    seen: set[str] = set()
    for artifact in artifacts:
        path = artifact.path
        if not isinstance(path, str) or not path or path.startswith("/") or "\\" in path:
            raise IntegrationContractError("export path must be a non-empty relative POSIX path")
        parts = PurePosixPath(path).parts
        if any(part in ("", ".", "..") for part in parts):
            raise IntegrationContractError("export path contains an unsafe path component")
        if path in seen:
            raise IntegrationContractError("duplicate export path in one retry batch")
        seen.add(path)
        if not isinstance(artifact.payload, bytes):
            raise TypeError("export payload must be immutable bytes")
        actual_hash = hashlib.sha256(artifact.payload).hexdigest()
        if not isinstance(artifact.content_hash, str) or actual_hash != artifact.content_hash:
            raise IntegrationContractError("artifact bytes do not match their immutable content hash")
        remote_hash = remote.lookup_hash(path)
        if remote_hash is not None:
            if remote_hash != actual_hash:
                raise ExportConflict(f"remote artifact conflict at {path}; overwrite is forbidden")
            present.append(path)
            continue
        published_hash = remote.send_immutable(path, artifact.payload, actual_hash)
        if published_hash != actual_hash:
            raise ExportConflict(f"remote read-back hash mismatch at {path}")
        sent.append(path)
    return ExportRetryResult(tuple(sent), tuple(present))
