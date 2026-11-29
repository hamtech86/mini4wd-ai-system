from __future__ import annotations

import hashlib

import pytest

from raw_log_v2.integration_contracts import (
    ExportArtifact,
    ExportConflict,
    IntegrationContractError,
    ReceiptEvidence,
    ReceiptState,
    ReceiptTransitionGuard,
    require_explicit_battery_scope,
    send_only_retry,
    verify_storage_payload,
)
from raw_log_v2.immutable_object_store import ImmutableObjectStore


def test_storage_payload_readback_is_not_a_db_reference(tmp_path):
    store = ImmutableObjectStore(tmp_path)
    payload = b"raw\r\n\xff"
    stored = store.put_bytes(payload)
    verified = verify_storage_payload(store, stored.content_hash, stored.content_hash, len(payload))
    assert verified.storage_locator == stored.content_hash
    assert verified.content_hash == hashlib.sha256(payload).hexdigest()
    assert verified.byte_length == len(payload)
    assert not hasattr(verified, "raw_log_object_id")
    assert not hasattr(verified, "reference_id")


@pytest.mark.parametrize("scope", ["BATTERY:CH1", "BATTERY:CH2"])
def test_only_explicit_existing_battery_scope_keys_are_accepted(scope):
    assert require_explicit_battery_scope(scope) == scope


@pytest.mark.parametrize("scope", ["CH1", "CH2", "BATTERY", "BATTERY:CH3", "", None])
def test_scope_is_never_inferred_or_created(scope):
    with pytest.raises((IntegrationContractError, TypeError)):
        require_explicit_battery_scope(scope)


def test_receipt_requires_persisted_intent_before_prepared():
    with pytest.raises(IntegrationContractError):
        ReceiptTransitionGuard.validate(None, ReceiptState.PREPARED, ReceiptEvidence())
    ReceiptTransitionGuard.validate(
        None,
        ReceiptState.PREPARED,
        ReceiptEvidence(intent_and_envelope_persisted=True),
    )


def test_receipt_requires_exact_order_and_evidence_for_each_transition():
    ReceiptTransitionGuard.validate(
        ReceiptState.PREPARED,
        ReceiptState.SOURCE_COMMITTED,
        ReceiptEvidence(source_commit_verified=True),
    )
    ReceiptTransitionGuard.validate(
        ReceiptState.SOURCE_COMMITTED,
        ReceiptState.DB_COMMITTED,
        ReceiptEvidence(db_marker_and_mirror_atomic_verified=True),
    )
    ReceiptTransitionGuard.validate(
        ReceiptState.DB_COMMITTED,
        ReceiptState.VERIFIED,
        ReceiptEvidence(all_dependencies_verified=True),
    )
    with pytest.raises(IntegrationContractError):
        ReceiptTransitionGuard.validate(
            ReceiptState.PREPARED,
            ReceiptState.DB_COMMITTED,
            ReceiptEvidence(db_marker_and_mirror_atomic_verified=True),
        )


def test_abort_requires_explicit_cancel_and_proof_source_commit_absent():
    with pytest.raises(IntegrationContractError):
        ReceiptTransitionGuard.validate(
            ReceiptState.PREPARED,
            ReceiptState.ABORTED,
            ReceiptEvidence(explicit_cancel_requested=True),
        )
    ReceiptTransitionGuard.validate(
        ReceiptState.PREPARED,
        ReceiptState.ABORTED,
        ReceiptEvidence(
            explicit_cancel_requested=True,
            source_commit_absence_verified=True,
        ),
    )


def test_quarantine_requires_evidence_and_is_terminal():
    with pytest.raises(IntegrationContractError):
        ReceiptTransitionGuard.validate(ReceiptState.PREPARED, ReceiptState.QUARANTINED, ReceiptEvidence())
    ReceiptTransitionGuard.validate(
        ReceiptState.PREPARED,
        ReceiptState.QUARANTINED,
        ReceiptEvidence(anomaly_evidence_ref="fixture:anomaly"),
    )
    with pytest.raises(IntegrationContractError):
        ReceiptTransitionGuard.validate(
            ReceiptState.QUARANTINED,
            ReceiptState.PREPARED,
            ReceiptEvidence(intent_and_envelope_persisted=True),
        )


class FakeRemote:
    def __init__(self):
        self.hashes = {}
        self.sent = []

    def lookup_hash(self, path):
        return self.hashes.get(path)

    def send_immutable(self, path, payload, content_hash):
        self.sent.append((path, payload))
        self.hashes[path] = content_hash
        return content_hash


def artifact(path, payload):
    return ExportArtifact(path, payload, hashlib.sha256(payload).hexdigest())


def test_send_only_retry_sends_missing_and_skips_same_hash():
    remote = FakeRemote()
    a = artifact("battery/run-a/raw.bin", b"raw-a")
    b = artifact("battery/run-b/raw.bin", b"raw-b")
    remote.hashes[a.path] = a.content_hash

    result = send_only_retry(remote, (a, b))

    assert result.already_present == (a.path,)
    assert result.sent == (b.path,)
    assert [path for path, _ in remote.sent] == [b.path]


def test_send_only_retry_never_overwrites_different_hash():
    remote = FakeRemote()
    item = artifact("battery/run-a/raw.bin", b"expected")
    remote.hashes[item.path] = hashlib.sha256(b"different").hexdigest()

    with pytest.raises(ExportConflict):
        send_only_retry(remote, (item,))
    assert remote.sent == []


def test_send_only_retry_rejects_tampered_payload_and_unsafe_path():
    remote = FakeRemote()
    item = ExportArtifact("battery/raw.bin", b"tampered", hashlib.sha256(b"original").hexdigest())
    with pytest.raises(IntegrationContractError):
        send_only_retry(remote, (item,))
    unsafe = artifact("../escape.bin", b"x")
    with pytest.raises(IntegrationContractError):
        send_only_retry(remote, (unsafe,))
    assert remote.sent == []


def test_send_only_retry_rejects_remote_readback_mismatch():
    class BadRemote(FakeRemote):
        def send_immutable(self, path, payload, content_hash):
            self.sent.append((path, payload))
            return "0" * 64

    remote = BadRemote()
    with pytest.raises(ExportConflict):
        send_only_retry(remote, (artifact("battery/raw.bin", b"x"),))
