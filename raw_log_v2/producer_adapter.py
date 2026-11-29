"""Fail-closed adapter from Producer evidence to the opaque RawLog store.

This layer accepts only a byte payload whose *individual payload boundary* has
been verified by an injected Producer-evidence verifier. It does not define or
infer Capture identity/membership, Measurement identity, Scope mapping, DB IDs,
or retry keys. A successful storage receipt is not a DB reference.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Literal

from raw_log_v2.immutable_object_store import ImmutableObjectStore, StoredObject

ProducerKind = Literal["MOTOR", "BATTERY"]


class ProducerAdapterError(RuntimeError):
    """Base error for rejected Producer payloads."""


class PayloadBoundaryUnverified(ProducerAdapterError):
    """The Producer evidence does not prove this exact byte payload boundary."""


@dataclass(frozen=True)
class ProducerPayload:
    """Caller-supplied Producer evidence; fields are not DB identities."""

    producer: ProducerKind
    source_identity: str
    payload: bytes
    boundary_evidence_ref: str


@dataclass(frozen=True)
class StoredProducerPayload:
    """Storage-only result. It intentionally contains no DB/Capture identifiers."""

    producer: ProducerKind
    source_identity: str
    content_hash: str
    byte_length: int
    storage_locator: str
    capture_membership: Literal["UNKNOWN"] = "UNKNOWN"
    db_reference_created: bool = False


BoundaryVerifier = Callable[[ProducerPayload, str, int], bool]


class ProducerPayloadAdapter:
    """Verify an individual payload boundary, then store exact bytes.

    The verifier must be supplied by the integration boundary. No permissive
    default is provided. Capture membership remains UNKNOWN for current
    Motor/Battery Producer contracts, even when an individual payload boundary
    is verified.
    """

    def __init__(
        self,
        store: ImmutableObjectStore,
        boundary_verifier: BoundaryVerifier | None = None,
    ) -> None:
        self._store = store
        self._boundary_verifier = boundary_verifier

    def store_payload(self, item: ProducerPayload) -> StoredProducerPayload:
        if item.producer not in ("MOTOR", "BATTERY"):
            raise ValueError("producer must be MOTOR or BATTERY")
        if not isinstance(item.source_identity, str) or not item.source_identity.strip():
            raise ValueError("source_identity must be a non-empty Producer reference")
        if not isinstance(item.payload, bytes):
            raise TypeError("payload must be immutable bytes")
        if not isinstance(item.boundary_evidence_ref, str) or not item.boundary_evidence_ref.strip():
            raise PayloadBoundaryUnverified("payload boundary evidence reference is required")
        if self._boundary_verifier is None:
            raise PayloadBoundaryUnverified("no Producer boundary verifier is configured")

        content_hash = self._store.digest(item.payload)
        if self._boundary_verifier(item, content_hash, len(item.payload)) is not True:
            raise PayloadBoundaryUnverified("Producer evidence did not verify this exact payload")

        stored: StoredObject = self._store.put_bytes(item.payload)
        if stored.content_hash != content_hash or stored.byte_length != len(item.payload):
            raise ProducerAdapterError("Storage receipt does not match the verified payload")
        return StoredProducerPayload(
            producer=item.producer,
            source_identity=item.source_identity,
            content_hash=stored.content_hash,
            byte_length=stored.byte_length,
            storage_locator=stored.path.name,
        )
