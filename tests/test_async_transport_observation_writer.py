"""Tests for bounded asynchronous G2 observation persistence."""
import threading
import time
import pytest

from raw_log_v2.async_transport_observation_writer import AsyncTransportObservationWriter
from raw_log_v2.transport_observation_store import PendingObservationError


class FakeWriter:
    def __init__(self, delay=0):
        self.stream_id = "test-stream"
        self.delay = delay
        self.events = []
        self.closed = False

    def record_bytes(self, data):
        if self.delay:
            time.sleep(self.delay)
        self.events.append(("bytes", data))

    def record_gap(self, reason):
        self.events.append(("gap", reason))

    def record_interruption(self, reason):
        self.events.append(("interruption", reason))

    def close(self):
        self.events.append(("closed",))
        self.closed = True


def test_background_writer_preserves_order_and_drains_before_close():
    raw = FakeWriter(delay=0.02)
    writer = AsyncTransportObservationWriter(raw, capacity=8)
    writer.record_bytes(b"CH1")
    writer.record_bytes(b"CH2")
    writer.record_bytes(b"CH1-next")
    writer.close(timeout=2)
    assert raw.events == [
        ("bytes", b"CH1"), ("bytes", b"CH2"),
        ("bytes", b"CH1-next"), ("closed",),
    ]



class RetryOnceWriter(FakeWriter):
    def __init__(self):
        super().__init__()
        self.fail_once = True
        self.pending = None

    def record_bytes(self, data):
        if self.fail_once:
            self.fail_once = False
            self.pending = data
            raise PendingObservationError("event awaits acknowledgement", self)
        super().record_bytes(data)

    def retry_pending(self):
        data = self.pending
        self.pending = None
        super().record_bytes(data)


def test_pending_retry_does_not_append_the_same_event_twice():
    raw = RetryOnceWriter()
    writer = AsyncTransportObservationWriter(raw, capacity=4)
    writer.record_bytes(b"first")
    writer.record_bytes(b"second")
    writer.close(timeout=2)

    assert raw.events == [
        ("bytes", b"first"),
        ("bytes", b"second"),
        ("closed",),
    ]


def test_slow_storage_does_not_block_enqueue_until_queue_capacity():
    raw = FakeWriter(delay=0.15)
    writer = AsyncTransportObservationWriter(raw, capacity=2)
    started = time.monotonic()
    writer.record_bytes(b"one")
    writer.record_bytes(b"two")
    elapsed = time.monotonic() - started
    assert elapsed < 0.08
    with pytest.raises(RuntimeError, match="queue overflow"):
        writer.record_bytes(b"three")
    with pytest.raises(RuntimeError, match="queue overflow"):
        writer.record_bytes(b"four")
    # Overflow is explicit; the caller must latch interruption, not silently
    # claim a complete stream.
    writer._thread.join(timeout=1)


def test_flush_timeout_does_not_claim_clean_close():
    raw = FakeWriter(delay=0.2)
    writer = AsyncTransportObservationWriter(raw, capacity=4)
    writer.record_bytes(b"pending")
    with pytest.raises(TimeoutError):
        writer.flush(timeout=0.01)
    writer.close(timeout=2)
    assert raw.closed


def test_overflow_close_persists_gap_and_interruption_before_closed():
    raw = FakeWriter(delay=0.15)
    writer = AsyncTransportObservationWriter(raw, capacity=1)
    writer.record_bytes(b"already-reading")
    time.sleep(0.02)  # let the worker take the first item
    writer.record_bytes(b"queued")
    with pytest.raises(RuntimeError, match="raw bytes lost"):
        writer.record_bytes(b"lost-at-overflow")
    writer.close(timeout=3)
    kinds = [event[0] for event in raw.events]
    assert kinds == ["bytes", "bytes", "gap", "interruption", "closed"]
    assert raw.closed


class BatchFakeWriter(FakeWriter):
    def __init__(self):
        super().__init__()
        self.batches = []
        self.first_batch_started = threading.Event()
        self.release_first_batch = threading.Event()
        self._first = True

    def record_bytes_batch(self, records):
        if self._first:
            self._first = False
            self.first_batch_started.set()
            assert self.release_first_batch.wait(timeout=2)
        self.batches.append(tuple(records))
        for record in records:
            self.events.append(("bytes", record))


def test_async_writer_coalesces_adjacent_records_and_preserves_order():
    raw = BatchFakeWriter()
    writer = AsyncTransportObservationWriter(raw, capacity=64)
    writer.record_bytes(b"sample-0")
    assert raw.first_batch_started.wait(timeout=2)
    for index in range(1, 20):
        writer.record_bytes(f"sample-{index}".encode())
    raw.release_first_batch.set()
    writer.close(timeout=2)

    flattened = [record for batch in raw.batches for record in batch]
    assert flattened == [f"sample-{index}".encode() for index in range(20)]
    assert len(raw.batches) == 2
    assert len(raw.batches[1]) == 19
    assert raw.closed
