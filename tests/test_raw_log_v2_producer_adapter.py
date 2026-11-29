from __future__ import annotations

import pytest

from raw_log_v2.immutable_object_store import ImmutableObjectStore
from raw_log_v2.producer_adapter import (
    PayloadBoundaryUnverified,
    ProducerPayload,
    ProducerPayloadAdapter,
)


def test_verified_battery_payload_is_stored_byte_exact_and_unlinked(tmp_path):
    payload = b"ACK\r\nDATA,1,2\n\xff\x00"
    store = ImmutableObjectStore(tmp_path)
    seen = []

    def verify(item, digest, byte_length):
        seen.append((item.producer, item.source_identity, item.boundary_evidence_ref, digest, byte_length))
        return True

    adapter = ProducerPayloadAdapter(store, verify)
    result = adapter.store_payload(
        ProducerPayload(
            producer="BATTERY",
            source_identity="host-record:fixture-01",
            payload=payload,
            boundary_evidence_ref="fixture-evidence:payload-boundary-01",
        )
    )

    assert store.get_bytes(result.content_hash) == payload
    assert result.byte_length == len(payload)
    assert result.storage_locator == result.content_hash
    assert result.capture_membership == "UNKNOWN"
    assert result.db_reference_created is False
    assert seen[0][0:3] == (
        "BATTERY",
        "host-record:fixture-01",
        "fixture-evidence:payload-boundary-01",
    )


def test_motor_payload_uses_the_same_opaque_byte_contract(tmp_path):
    payload = b"manifest\x00records\r\n"
    adapter = ProducerPayloadAdapter(ImmutableObjectStore(tmp_path), lambda *_: True)
    result = adapter.store_payload(
        ProducerPayload(
            producer="MOTOR",
            source_identity="package-file:fixture-01",
            payload=payload,
            boundary_evidence_ref="fixture-evidence:file-01",
        )
    )
    assert result.producer == "MOTOR"
    assert result.content_hash == ImmutableObjectStore.digest(payload)
    assert result.db_reference_created is False


def test_missing_verifier_fails_closed_before_storage(tmp_path):
    adapter = ProducerPayloadAdapter(ImmutableObjectStore(tmp_path))
    with pytest.raises(PayloadBoundaryUnverified):
        adapter.store_payload(
            ProducerPayload("BATTERY", "host-record:1", b"raw", "evidence:1")
        )
    assert list(tmp_path.iterdir()) == []


def test_unverified_boundary_fails_closed_before_storage(tmp_path):
    adapter = ProducerPayloadAdapter(ImmutableObjectStore(tmp_path), lambda *_: False)
    with pytest.raises(PayloadBoundaryUnverified):
        adapter.store_payload(
            ProducerPayload("BATTERY", "host-record:1", b"raw", "evidence:1")
        )
    assert list(tmp_path.iterdir()) == []


def test_missing_boundary_evidence_fails_closed(tmp_path):
    adapter = ProducerPayloadAdapter(ImmutableObjectStore(tmp_path), lambda *_: True)
    with pytest.raises(PayloadBoundaryUnverified):
        adapter.store_payload(ProducerPayload("BATTERY", "host-record:1", b"raw", ""))
    assert list(tmp_path.iterdir()) == []


def test_mutable_or_text_payload_is_rejected(tmp_path):
    adapter = ProducerPayloadAdapter(ImmutableObjectStore(tmp_path), lambda *_: True)
    with pytest.raises(TypeError):
        adapter.store_payload(ProducerPayload("BATTERY", "host-record:1", bytearray(b"x"), "evidence:1"))  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        adapter.store_payload(ProducerPayload("BATTERY", "host-record:1", "x", "evidence:1"))  # type: ignore[arg-type]
    assert list(tmp_path.iterdir()) == []


def test_storage_failure_does_not_return_a_reference(tmp_path, monkeypatch):
    from raw_log_v2.immutable_object_store import ImmutableObjectStore

    store = ImmutableObjectStore(tmp_path)
    adapter = ProducerPayloadAdapter(store, lambda *_: True)

    def fail(_payload):
        raise OSError("injected storage failure")

    monkeypatch.setattr(store, "put_bytes", fail)
    with pytest.raises(OSError):
        adapter.store_payload(
            ProducerPayload("BATTERY", "host-record:1", b"raw", "evidence:1")
        )
