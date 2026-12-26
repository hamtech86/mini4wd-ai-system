"""Append-only serial transport observations in the existing G2 object store."""
from __future__ import annotations
import json
import threading
import uuid
from dataclasses import dataclass
from typing import Literal
from raw_log_v2.immutable_object_store import ImmutableObjectStore, StoredObject

_EVENT_KIND = "mini4wd.transport-observation.v1"
_EVENT_BATCH_KIND = "mini4wd.transport-observation-batch.v1"
EventType = Literal["STREAM_OPENED", "BYTES_RECEIVED", "GAP", "INTERRUPTED", "STREAM_CLOSED"]

class TransportObservationError(RuntimeError):
    """Base transport observation error."""

class PendingObservationError(TransportObservationError):
    """An event is unacknowledged; retry it before submitting later events."""
    def __init__(self, message: str, writer: "TransportObservationWriter") -> None:
        super().__init__(message)
        self.writer = writer

@dataclass(frozen=True)
class TransportObservationReceipt:
    stream_id: str
    observation_id: str
    ordinal: int
    event_type: EventType
    event_locator: str
    payload_hash: str | None
    byte_length: int | None
    payload_locator: str | None

@dataclass(frozen=True)
class TransportStreamSnapshot:
    stream_id: str
    events: tuple[dict, ...]
    missing_ordinals: tuple[int, ...]
    closed: bool
    @property
    def complete(self) -> bool:
        return self.closed and not self.missing_ordinals

class TransportObservationWriter:
    """Single writer per serial-reader lifetime; restart always opens a new stream."""
    def __init__(self, store: ImmutableObjectStore) -> None:
        self._store = store
        self.stream_id = str(uuid.uuid4())
        self._next_ordinal = 0
        self._pending: tuple[dict, bytes | None] | None = None
        self._pending_batch: tuple[tuple[dict, ...], tuple[bytes, ...]] | None = None
        self._closed = False
        self._lock = threading.RLock()
        self._append("STREAM_OPENED")

    def storage_stage_metrics(self):
        """Expose immutable object-store timing snapshots for diagnostics."""
        snapshot = getattr(self._store, "storage_stage_metrics", None)
        return snapshot() if callable(snapshot) else ()

    def record_bytes(self, raw_bytes: bytes) -> TransportObservationReceipt:
        if not isinstance(raw_bytes, bytes):
            raise TypeError("raw_bytes must be immutable bytes")
        return self._append("BYTES_RECEIVED", raw_bytes=raw_bytes)

    def record_bytes_batch(self, raw_records: list[bytes]) -> tuple[TransportObservationReceipt, ...]:
        """Persist several exact serial reads in order using a batched store commit."""
        records = tuple(raw_records)
        if not records:
            return ()
        if any(not isinstance(raw, bytes) for raw in records):
            raise TypeError("all raw_records must be immutable bytes")
        with self._lock:
            if self._closed:
                raise TransportObservationError("transport stream is already closed")
            if self._pending is not None or self._pending_batch is not None:
                raise PendingObservationError("previous event is unacknowledged; retry_pending() first", self)
            events = []
            unique_payloads = {}
            for offset, raw in enumerate(records):
                digest = self._store.digest(raw)
                unique_payloads.setdefault(digest, raw)
                event = {
                    "kind": _EVENT_KIND, "stream_id": self.stream_id,
                    "observation_id": str(uuid.uuid4()),
                    "ordinal": self._next_ordinal + offset,
                    "event_type": "BYTES_RECEIVED",
                    "payload_hash": digest, "byte_length": len(raw),
                    "payload_locator": digest,
                }
                events.append(event)
            batch_envelope = json.dumps(
                {"kind": _EVENT_BATCH_KIND, "stream_id": self.stream_id,
                 "events": events},
                sort_keys=True, separators=(",", ":"), ensure_ascii=True,
            ).encode("ascii")
            # Raw payloads remain independently content-addressed and readable.
            # The per-observation envelopes are committed together in one
            # immutable batch object, amortizing one file fsync per batch.
            objects = list(unique_payloads.values()) + [batch_envelope]
            self._pending_batch = (tuple(events), records)
            return self._persist_batch(events, records, objects)

    def record_gap(self, reason: str) -> TransportObservationReceipt:
        return self._append("GAP", reason=reason)

    def record_interruption(self, reason: str) -> TransportObservationReceipt:
        return self._append("INTERRUPTED", reason=reason)

    def close(self) -> TransportObservationReceipt:
        receipt = self._append("STREAM_CLOSED")
        self._closed = True
        return receipt

    def retry_pending(self) -> TransportObservationReceipt:
        with self._lock:
            if self._pending_batch is not None:
                events, records = self._pending_batch
                unique_payloads = {}
                for event, raw in zip(events, records):
                    unique_payloads.setdefault(event["payload_hash"], raw)
                batch_envelope = json.dumps(
                    {"kind": _EVENT_BATCH_KIND, "stream_id": self.stream_id,
                     "events": list(events)},
                    sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                ).encode("ascii")
                objects = list(unique_payloads.values()) + [batch_envelope]
                return self._persist_batch(list(events), records, objects)
            if self._pending is None:
                raise TransportObservationError("there is no pending event to retry")
            event, raw_bytes = self._pending
            receipt = self._persist(event, raw_bytes)
            if event["event_type"] == "STREAM_CLOSED":
                self._closed = True
            return receipt

    def _append(self, event_type: EventType, *, raw_bytes: bytes | None = None,
                reason: str | None = None) -> TransportObservationReceipt:
        with self._lock:
            if self._closed:
                raise TransportObservationError("transport stream is already closed")
            if self._pending is not None or self._pending_batch is not None:
                raise PendingObservationError("previous event is unacknowledged; retry_pending() first", self)
            if event_type in ("GAP", "INTERRUPTED") and (not isinstance(reason, str) or not reason.strip()):
                raise ValueError("gap/interruption reason is required")
            if event_type == "BYTES_RECEIVED" and raw_bytes is None:
                raise ValueError("BYTES_RECEIVED requires raw bytes")
            event = {
                "kind": _EVENT_KIND, "stream_id": self.stream_id,
                "observation_id": str(uuid.uuid4()), "ordinal": self._next_ordinal,
                "event_type": event_type,
            }
            if raw_bytes is not None:
                digest = self._store.digest(raw_bytes)
                event.update(payload_hash=digest, byte_length=len(raw_bytes), payload_locator=digest)
            if reason is not None:
                event["reason"] = reason
            self._pending = (event, raw_bytes)
            return self._persist(event, raw_bytes)

    def _persist_batch(self, events: list[dict], records: tuple[bytes, ...],
                       objects: list[bytes]) -> tuple[TransportObservationReceipt, ...]:
        try:
            stored = self._store.put_bytes_many(objects)
            payload_count = len(objects) - 1
            payload_receipts = {
                receipt.content_hash: receipt for receipt in stored[:payload_count]
            }
            batch_receipt = stored[-1]
            for event in events:
                payload_receipt = payload_receipts.get(event["payload_hash"])
                if (payload_receipt is None
                        or payload_receipt.byte_length != event["byte_length"]):
                    raise TransportObservationError("payload object receipt mismatch")
            receipts = [
                TransportObservationReceipt(
                    stream_id=event["stream_id"], observation_id=event["observation_id"],
                    ordinal=event["ordinal"], event_type=event["event_type"],
                    event_locator=batch_receipt.content_hash,
                    payload_hash=event["payload_hash"], byte_length=event["byte_length"],
                    payload_locator=event["payload_locator"],
                )
                for event in events
            ]
        except Exception as exc:
            raise PendingObservationError(
                f"batch beginning at ordinal {events[0]['ordinal']} is unacknowledged; retry the same batch: {exc}", self
            ) from exc
        self._pending_batch = None
        self._next_ordinal += len(events)
        return tuple(receipts)

    def _persist(self, event: dict, raw_bytes: bytes | None) -> TransportObservationReceipt:
        try:
            payload_receipt: StoredObject | None = None
            if raw_bytes is not None:
                payload_receipt = self._store.put_bytes(raw_bytes)
                if payload_receipt.content_hash != event["payload_hash"] or payload_receipt.byte_length != event["byte_length"]:
                    raise TransportObservationError("payload object receipt mismatch")
            envelope = json.dumps(event, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")
            event_receipt = self._store.put_bytes(envelope)
            if self._store.get_bytes(event_receipt.content_hash) != envelope:
                raise TransportObservationError("event envelope read-back mismatch")
        except Exception as exc:
            raise PendingObservationError(
                f"event ordinal {event['ordinal']} is unacknowledged; retry the same event: {exc}", self
            ) from exc
        self._pending = None
        self._next_ordinal += 1
        return TransportObservationReceipt(
            stream_id=event["stream_id"], observation_id=event["observation_id"],
            ordinal=event["ordinal"], event_type=event["event_type"],
            event_locator=event_receipt.content_hash,
            payload_hash=event.get("payload_hash"), byte_length=event.get("byte_length"),
            payload_locator=event.get("payload_locator"),
        )

def read_transport_stream(store: ImmutableObjectStore, stream_id: str) -> TransportStreamSnapshot:
    """Reconstruct event order from immutable envelopes; do not infer Capture semantics."""
    try:
        uuid.UUID(stream_id)
    except (ValueError, TypeError, AttributeError) as exc:
        raise ValueError("stream_id must be a UUID") from exc
    events=[]
    for object_hash in store.iter_content_hashes():
        try:
            stored_value = json.loads(store.get_bytes(object_hash).decode("ascii"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue
        if not isinstance(stored_value, dict):
            continue
        candidates = []
        if (stored_value.get("kind") == _EVENT_KIND
                and stored_value.get("stream_id") == stream_id):
            candidates = [stored_value]
        elif (stored_value.get("kind") == _EVENT_BATCH_KIND
                and stored_value.get("stream_id") == stream_id):
            batch_events = stored_value.get("events")
            if not isinstance(batch_events, list):
                raise TransportObservationError("invalid observation batch envelope")
            candidates = batch_events
        for candidate in candidates:
            if not isinstance(candidate, dict):
                raise TransportObservationError("invalid event in observation batch")
            event = dict(candidate)
            if event.get("kind") != _EVENT_KIND or event.get("stream_id") != stream_id:
                raise TransportObservationError("batch event identity mismatch")
            ordinal = event.get("ordinal")
            if not isinstance(ordinal, int) or isinstance(ordinal, bool) or ordinal < 0:
                raise TransportObservationError("invalid event ordinal in persisted stream")
            if event.get("event_type") == "BYTES_RECEIVED":
                payload_hash = event.get("payload_hash")
                if not isinstance(payload_hash, str):
                    raise TransportObservationError("received event has no payload hash")
                payload = store.get_bytes(payload_hash)
                if len(payload) != event.get("byte_length"):
                    raise TransportObservationError("received event payload length mismatch")
            event["event_locator"] = object_hash
            events.append(event)
    events.sort(key=lambda item:item["ordinal"])
    ordinals=[item["ordinal"] for item in events]
    if len(ordinals)!=len(set(ordinals)):
        raise TransportObservationError("duplicate ordinal detected in persisted stream")
    expected=set(range(max(ordinals)+1)) if ordinals else set()
    missing=tuple(sorted(expected-set(ordinals)))
    closed=bool(events and events[-1]["event_type"]=="STREAM_CLOSED")
    return TransportStreamSnapshot(stream_id,tuple(events),missing,closed)
