from __future__ import annotations

import hashlib
import json
import os
import stat
import pytest

from raw_log_v2.immutable_object_store import ImmutableObjectStore
from raw_log_v2.transport_observation_store import (
    PendingObservationError,
    TransportObservationError,
    TransportObservationWriter,
    read_transport_stream,
)


def test_identical_bytes_are_one_payload_object_but_two_observations(tmp_path):
    store = ImmutableObjectStore(tmp_path)
    writer = TransportObservationWriter(store)
    first = writer.record_bytes(b"same\r\nbytes")
    second = writer.record_bytes(b"same\r\nbytes")
    writer.close()

    assert first.payload_hash == hashlib.sha256(b"same\r\nbytes").hexdigest()
    assert first.payload_locator == second.payload_locator
    assert first.observation_id != second.observation_id
    assert first.event_locator != second.event_locator
    assert first.ordinal + 1 == second.ordinal
    assert store.get_bytes(first.payload_locator) == b"same\r\nbytes"
    snapshot = read_transport_stream(store, writer.stream_id)
    received = [e for e in snapshot.events if e["event_type"] == "BYTES_RECEIVED"]
    assert len(received) == 2
    assert [e["ordinal"] for e in received] == [1, 2]
    assert len({e["observation_id"] for e in received}) == 2
    assert snapshot.complete


def test_order_gap_interruption_and_empty_read_are_reconstructed(tmp_path):
    store = ImmutableObjectStore(tmp_path)
    writer = TransportObservationWriter(store)
    writer.record_bytes(b"first")
    writer.record_gap("serial reconnect detected")
    writer.record_bytes(b"")
    writer.record_interruption("serial port disconnected")
    writer.record_bytes(b"last")
    writer.close()

    snapshot = read_transport_stream(store, writer.stream_id)
    assert [e["event_type"] for e in snapshot.events] == [
        "STREAM_OPENED", "BYTES_RECEIVED", "GAP", "BYTES_RECEIVED",
        "INTERRUPTED", "BYTES_RECEIVED", "STREAM_CLOSED",
    ]
    empty = snapshot.events[3]
    assert empty["byte_length"] == 0
    assert store.get_bytes(empty["payload_locator"]) == b""
    assert snapshot.missing_ordinals == ()
    assert snapshot.complete


def test_failed_persistence_blocks_later_events_and_retry_is_idempotent(tmp_path, monkeypatch):
    store = ImmutableObjectStore(tmp_path)
    writer = TransportObservationWriter(store)
    real_put = store.put_bytes
    calls = {"count": 0}

    def fail_event_envelope_once(payload):
        calls["count"] += 1
        # call 1 is payload; call 2 is its event envelope
        if calls["count"] == 2:
            raise OSError("injected event-envelope failure")
        return real_put(payload)

    monkeypatch.setattr(store, "put_bytes", fail_event_envelope_once)
    with pytest.raises(PendingObservationError) as caught:
        writer.record_bytes(b"retry me")
    pending_writer = caught.value.writer

    with pytest.raises(PendingObservationError):
        pending_writer.record_bytes(b"must wait")

    monkeypatch.setattr(store, "put_bytes", real_put)
    retried = pending_writer.retry_pending()
    assert retried.ordinal == 1
    assert retried.payload_hash == hashlib.sha256(b"retry me").hexdigest()
    closed = pending_writer.close()
    assert closed.ordinal == 2

    snapshot = read_transport_stream(store, writer.stream_id)
    received = [e for e in snapshot.events if e["event_type"] == "BYTES_RECEIVED"]
    assert len(received) == 1
    assert received[0]["observation_id"] == retried.observation_id
    assert snapshot.complete


def test_failed_payload_publication_can_be_retried_without_new_observation(tmp_path, monkeypatch):
    store = ImmutableObjectStore(tmp_path)
    writer = TransportObservationWriter(store)
    real_put = store.put_bytes
    failed = {"done": False}

    def fail_once(payload):
        if payload == b"payload" and not failed["done"]:
            failed["done"] = True
            raise OSError("injected payload failure")
        return real_put(payload)

    monkeypatch.setattr(store, "put_bytes", fail_once)
    with pytest.raises(PendingObservationError):
        writer.record_bytes(b"payload")
    monkeypatch.setattr(store, "put_bytes", real_put)
    receipt = writer.retry_pending()
    writer.close()
    assert store.get_bytes(receipt.payload_locator) == b"payload"
    assert read_transport_stream(store, writer.stream_id).complete


def test_unclosed_stream_is_reported_incomplete(tmp_path):
    store = ImmutableObjectStore(tmp_path)
    writer = TransportObservationWriter(store)
    writer.record_bytes(b"received")
    snapshot = read_transport_stream(store, writer.stream_id)
    assert not snapshot.closed
    assert not snapshot.complete


def test_restart_uses_new_stream_identity(tmp_path):
    store = ImmutableObjectStore(tmp_path)
    first = TransportObservationWriter(store)
    first.record_bytes(b"before restart")
    second = TransportObservationWriter(store)
    second.record_bytes(b"after restart")
    second.close()
    assert first.stream_id != second.stream_id
    assert read_transport_stream(store, first.stream_id).complete is False
    assert read_transport_stream(store, second.stream_id).complete is True


def test_gap_and_interruption_require_explicit_reason(tmp_path):
    writer = TransportObservationWriter(ImmutableObjectStore(tmp_path))
    with pytest.raises(ValueError):
        writer.record_gap("")
    with pytest.raises(ValueError):
        writer.record_interruption("  ")


def test_closed_stream_rejects_more_events(tmp_path):
    writer = TransportObservationWriter(ImmutableObjectStore(tmp_path))
    writer.close()
    with pytest.raises(TransportObservationError):
        writer.record_bytes(b"late")



def test_batch_bytes_preserve_individual_events_and_order(tmp_path):
    store = ImmutableObjectStore(tmp_path)
    writer = TransportObservationWriter(store)
    receipts = writer.record_bytes_batch((b"ch1", b"ch2", b"ch1-next", b""))
    assert [receipt.ordinal for receipt in receipts] == [1, 2, 3, 4]
    assert [receipt.byte_length for receipt in receipts] == [3, 3, 8, 0]
    writer.close()

    snapshot = read_transport_stream(store, writer.stream_id)
    received = [event for event in snapshot.events if event["event_type"] == "BYTES_RECEIVED"]
    assert [store.get_bytes(event["payload_locator"]) for event in received] == [
        b"ch1", b"ch2", b"ch1-next", b""
    ]
    assert [event["ordinal"] for event in received] == [1, 2, 3, 4]
    assert len({event["observation_id"] for event in received}) == 4
    assert len({event["event_locator"] for event in received}) == 1
    assert snapshot.complete


def test_batch_persistence_uses_one_event_envelope_for_all_records(tmp_path):
    store = ImmutableObjectStore(tmp_path)
    writer = TransportObservationWriter(store)
    before = dict((name, calls) for name, calls, total, maximum in store.storage_stage_metrics())
    receipts = writer.record_bytes_batch((b"repeat", b"repeat", b"other"))
    after = dict((name, calls) for name, calls, total, maximum in store.storage_stage_metrics())

    # Two unique payload objects plus one batch envelope: three file fsyncs,
    # not one payload and one event-envelope fsync per observation.
    assert after["file_fsync"] - before.get("file_fsync", 0) == 3
    assert len({receipt.event_locator for receipt in receipts}) == 1
    assert len({receipt.payload_locator for receipt in receipts}) == 2
    writer.close()
    snapshot = read_transport_stream(store, writer.stream_id)
    received = [event for event in snapshot.events if event["event_type"] == "BYTES_RECEIVED"]
    assert [store.get_bytes(event["payload_locator"]) for event in received] == [
        b"repeat", b"repeat", b"other"
    ]
    assert len({event["observation_id"] for event in received}) == 3
    assert snapshot.complete


def test_batch_retry_reuses_same_observation_ids_and_ordinals(tmp_path, monkeypatch):
    store = ImmutableObjectStore(tmp_path)
    writer = TransportObservationWriter(store)
    real_put_many = store.put_bytes_many
    calls = {"count": 0}

    def fail_once(payloads):
        calls["count"] += 1
        if calls["count"] == 1:
            raise OSError("injected batch publication failure")
        return real_put_many(payloads)

    monkeypatch.setattr(store, "put_bytes_many", fail_once)
    with pytest.raises(PendingObservationError) as caught:
        writer.record_bytes_batch((b"one", b"two"))
    pending_writer = caught.value.writer
    pending_events = pending_writer._pending_batch[0]

    monkeypatch.setattr(store, "put_bytes_many", real_put_many)
    retried = pending_writer.retry_pending()
    assert [receipt.ordinal for receipt in retried] == [1, 2]
    assert [receipt.observation_id for receipt in retried] == [
        event["observation_id"] for event in pending_events
    ]
    writer.close()
    snapshot = read_transport_stream(store, writer.stream_id)
    received = [event for event in snapshot.events if event["event_type"] == "BYTES_RECEIVED"]
    assert len(received) == 2
    assert [event["ordinal"] for event in received] == [1, 2]
    assert snapshot.complete

def test_batch_retry_after_publication_but_before_ack_is_idempotent(tmp_path, monkeypatch):
    store = ImmutableObjectStore(tmp_path)
    writer = TransportObservationWriter(store)
    real_put_many = store.put_bytes_many
    calls = {"count": 0}

    def publish_then_lose_ack(payloads):
        calls["count"] += 1
        result = real_put_many(payloads)
        if calls["count"] == 1:
            raise OSError("simulated acknowledgement loss after durable publication")
        return result

    monkeypatch.setattr(store, "put_bytes_many", publish_then_lose_ack)
    with pytest.raises(PendingObservationError) as caught:
        writer.record_bytes_batch((b"one", b"two", b"one"))
    pending_writer = caught.value.writer
    pending_events = pending_writer._pending_batch[0]
    published_hashes_before_retry = set(store.iter_content_hashes())

    monkeypatch.setattr(store, "put_bytes_many", real_put_many)
    receipts = pending_writer.retry_pending()
    assert [receipt.observation_id for receipt in receipts] == [
        event["observation_id"] for event in pending_events
    ]
    assert [receipt.ordinal for receipt in receipts] == [1, 2, 3]
    assert set(store.iter_content_hashes()) == published_hashes_before_retry

    pending_writer.close()
    snapshot = read_transport_stream(store, writer.stream_id)
    received = [event for event in snapshot.events if event["event_type"] == "BYTES_RECEIVED"]
    assert len(received) == 3
    assert [event["ordinal"] for event in received] == [1, 2, 3]
    assert len({event["observation_id"] for event in received}) == 3
    assert snapshot.complete

def test_batch_retry_after_partial_payload_publication_is_idempotent(tmp_path, monkeypatch):
    store = ImmutableObjectStore(tmp_path)
    writer = TransportObservationWriter(store)
    real_put_many = store.put_bytes_many
    calls = {"count": 0}

    def publish_first_payload_then_fail(payloads):
        calls["count"] += 1
        if calls["count"] == 1:
            # Simulate a crash after one content-addressed payload is durable,
            # but before the remaining payload and batch envelope are published.
            real_put_many(payloads[:1])
            raise OSError("simulated interruption during partial batch publication")
        return real_put_many(payloads)

    monkeypatch.setattr(store, "put_bytes_many", publish_first_payload_then_fail)
    with pytest.raises(PendingObservationError) as caught:
        writer.record_bytes_batch((b"first-payload", b"second-payload"))
    pending_writer = caught.value.writer
    pending_events = pending_writer._pending_batch[0]
    hashes_after_partial_publish = set(store.iter_content_hashes())
    assert hashlib.sha256(b"first-payload").hexdigest() in hashes_after_partial_publish
    assert hashlib.sha256(b"second-payload").hexdigest() not in hashes_after_partial_publish

    monkeypatch.setattr(store, "put_bytes_many", real_put_many)
    receipts = pending_writer.retry_pending()
    assert [receipt.observation_id for receipt in receipts] == [
        event["observation_id"] for event in pending_events
    ]
    assert [receipt.ordinal for receipt in receipts] == [1, 2]

    pending_writer.close()
    snapshot = read_transport_stream(store, writer.stream_id)
    received = [event for event in snapshot.events if event["event_type"] == "BYTES_RECEIVED"]
    assert [store.get_bytes(event["payload_locator"]) for event in received] == [
        b"first-payload", b"second-payload"
    ]
    assert len({event["observation_id"] for event in received}) == 2
    assert snapshot.complete



def test_batch_retry_reestablishes_directory_fsync_after_failed_barrier(tmp_path, monkeypatch):
    store = ImmutableObjectStore(tmp_path)
    writer = TransportObservationWriter(store)
    real_fsync = os.fsync
    directory_fsync_attempts = {"count": 0}

    def fail_first_directory_fsync(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            directory_fsync_attempts["count"] += 1
            if directory_fsync_attempts["count"] == 1:
                raise OSError("simulated directory fsync failure after publication")
        return real_fsync(fd)

    monkeypatch.setattr("raw_log_v2.immutable_object_store.os.fsync", fail_first_directory_fsync)
    with pytest.raises(PendingObservationError) as caught:
        writer.record_bytes_batch((b"durability-one", b"durability-two"))

    pending_writer = caught.value.writer
    assert directory_fsync_attempts["count"] == 1
    # Keep the one-shot failure injector installed: retry must issue a second
    # directory fsync even though all content-addressed names now exist.
    receipts = pending_writer.retry_pending()
    assert directory_fsync_attempts["count"] == 2
    assert [receipt.ordinal for receipt in receipts] == [1, 2]

    pending_writer.close()
    snapshot = read_transport_stream(store, writer.stream_id)
    received = [event for event in snapshot.events if event["event_type"] == "BYTES_RECEIVED"]
    assert [store.get_bytes(event["payload_locator"]) for event in received] == [
        b"durability-one", b"durability-two"
    ]
    assert snapshot.complete
