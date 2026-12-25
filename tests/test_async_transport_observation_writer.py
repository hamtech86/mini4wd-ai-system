"""Tests for bounded asynchronous G2 observation persistence."""
import threading
import time
import pytest

from raw_log_v2.async_transport_observation_writer import AsyncTransportObservationWriter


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
