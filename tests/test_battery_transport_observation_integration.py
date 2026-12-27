from types import SimpleNamespace

import battery_system.serial as battery_serial_module
from battery_system.serial import BatterySerial
from raw_log_v2.immutable_object_store import ImmutableObjectStore
from raw_log_v2.transport_observation_store import (
    PendingObservationError,
    read_transport_stream,
)


class FakeSerialPort:
    def __init__(self, *args, **kwargs):
        self.pending = [
            b"STATUS,RUN,IDLE\r\n",
            b"DATA,1,CH1,100,2.3,1.4,0,255,0,RUN\r\n",
            b"\xff\x00raw\r\n",
        ]
        self.closed = False
        self.writes = []

    @property
    def in_waiting(self):
        return len(self.pending)

    def readline(self):
        return self.pending.pop(0)

    def write(self, data):
        self.writes.append(data)
        return len(data)

    def close(self):
        self.closed = True


class SynchronousObservationAdapter:
    """Preserve unit-test control over writer failures; async behavior has dedicated tests."""
    def __init__(self, writer):
        self.writer = writer

    @property
    def stream_id(self):
        return self.writer.stream_id

    def record_bytes(self, raw_bytes):
        return self.writer.record_bytes(raw_bytes)

    def record_gap(self, reason):
        return self.writer.record_gap(reason)

    def record_interruption(self, reason):
        return self.writer.record_interruption(reason)

    def retry_pending(self):
        return self.writer.retry_pending()

    def close(self):
        return self.writer.close()


def test_battery_serial_records_exact_bytes_before_legacy_decode(tmp_path, monkeypatch):
    port = FakeSerialPort()
    monkeypatch.setattr(
        battery_serial_module, "serial", SimpleNamespace(Serial=lambda *a, **k: port)
    )
    store = ImmutableObjectStore(tmp_path)
    transport = BatterySerial()
    transport.set_transport_observation_store(store)

    assert transport.connect()
    stream_id = transport._observation_writer.stream_id
    lines = transport.read_lines()

    # Legacy UI receives decoded non-empty lines unchanged, including CRLF.
    assert lines[0] == "STATUS,RUN,IDLE\r\n"
    assert lines[1].endswith("\r\n")
    assert len(lines) == 3
    assert transport.disconnect() is True
    assert port.closed

    snapshot = read_transport_stream(store, stream_id)
    assert snapshot.closed
    assert snapshot.complete
    received = [event for event in snapshot.events if event["event_type"] == "BYTES_RECEIVED"]
    assert len(received) == 3
    assert [store.get_bytes(event["payload_hash"]) for event in received] == [
        b"STATUS,RUN,IDLE\r\n",
        b"DATA,1,CH1,100,2.3,1.4,0,255,0,RUN\r\n",
        b"\xff\x00raw\r\n",
    ]


def test_battery_serial_read_lines_respects_max_lines(monkeypatch):
    port = FakeSerialPort()
    monkeypatch.setattr(
        battery_serial_module, "serial", SimpleNamespace(Serial=lambda *a, **k: port)
    )
    transport = BatterySerial()
    assert transport.connect()

    first = transport.read_lines(max_lines=2)
    assert len(first) == 2
    assert len(port.pending) == 1

    second = transport.read_lines(max_lines=1)
    assert len(second) == 1
    assert port.pending == []
    assert transport.disconnect() is True


def test_battery_serial_read_lines_zero_limit_does_not_read(monkeypatch):
    port = FakeSerialPort()
    monkeypatch.setattr(
        battery_serial_module, "serial", SimpleNamespace(Serial=lambda *a, **k: port)
    )
    transport = BatterySerial()
    assert transport.connect()

    assert transport.read_lines(max_lines=0) == []
    assert len(port.pending) == 3
    assert transport.disconnect() is True


def test_battery_serial_read_lines_rejects_invalid_limit():
    transport = BatterySerial()
    for value in (-1, True, 1.5, "2"):
        try:
            transport.read_lines(max_lines=value)
        except ValueError:
            pass
        else:
            raise AssertionError(f"invalid max_lines accepted: {value!r}")


def test_battery_serial_latches_interruption_after_observation_failure(monkeypatch):
    monkeypatch.setattr(
        battery_serial_module,
        "AsyncTransportObservationWriter",
        SynchronousObservationAdapter,
    )
    port = FakeSerialPort()
    port.pending = [b"first\r\n", b"second\r\n"]
    monkeypatch.setattr(
        battery_serial_module, "serial", SimpleNamespace(Serial=lambda *a, **k: port)
    )
    observed = []

    class RetryWriter:
        def __init__(self, store):
            self.stream_id = "test-stream"
            self.first = True
            self.pending = False

        def record_bytes(self, raw_bytes):
            observed.append(raw_bytes)
            if self.first:
                self.first = False
                self.pending = True
                raise PendingObservationError("simulated write failure", self)

        def retry_pending(self):
            assert self.pending
            self.pending = False

        def close(self):
            return None

    monkeypatch.setattr(battery_serial_module, "TransportObservationWriter", RetryWriter)
    transport = BatterySerial()
    transport.set_transport_observation_store(object())
    assert transport.connect()

    assert transport.read_lines() == []
    assert observed == [b"first\r\n"]
    # Retry the pending event, but fail closed instead of resuming reads.
    assert transport.read_lines() == []
    assert transport.interrupted
    assert observed == [b"first\r\n"]
    assert port.pending == [b"second\r\n"]
    assert transport.disconnect() is True


def test_disconnect_keeps_connection_when_stream_close_is_unacknowledged(monkeypatch):
    monkeypatch.setattr(
        battery_serial_module,
        "AsyncTransportObservationWriter",
        SynchronousObservationAdapter,
    )
    port = FakeSerialPort()
    port.pending = []
    monkeypatch.setattr(
        battery_serial_module, "serial", SimpleNamespace(Serial=lambda *a, **k: port)
    )

    class CloseRetryWriter:
        def __init__(self, store):
            self.stream_id = "test-stream"
            self.pending = False
            self.fail_close_once = True

        def retry_pending(self):
            self.pending = False

        def close(self):
            if self.fail_close_once:
                self.fail_close_once = False
                self.pending = True
                raise PendingObservationError("simulated close failure", self)

    monkeypatch.setattr(battery_serial_module, "TransportObservationWriter", CloseRetryWriter)
    transport = BatterySerial()
    transport.set_transport_observation_store(object())
    assert transport.connect()

    assert transport.disconnect() is False
    assert transport.connected
    assert not port.closed
    assert transport.disconnect() is True
    assert not transport.connected
    assert port.closed



class RaisingReadPort(FakeSerialPort):
    def __init__(self, failure_point):
        super().__init__()
        self.failure_point = failure_point
        self.in_waiting_calls = 0

    @property
    def in_waiting(self):
        self.in_waiting_calls += 1
        if self.failure_point == "in_waiting":
            raise OSError("simulated USB serial disconnect")
        return 1

    def readline(self):
        if self.failure_point == "readline":
            raise OSError("simulated USB serial disconnect")
        return b"unused\r\n"


def test_battery_serial_records_interruption_for_in_waiting_exception(tmp_path, monkeypatch):
    port = RaisingReadPort("in_waiting")
    monkeypatch.setattr(
        battery_serial_module, "serial", SimpleNamespace(Serial=lambda *a, **k: port)
    )
    store = ImmutableObjectStore(tmp_path)
    transport = BatterySerial()
    transport.set_transport_observation_store(store)

    assert transport.connect()
    stream_id = transport._observation_writer.stream_id
    assert transport.read_lines() == []
    assert transport.interrupted
    assert "Battery serial interrupted" in transport.last_error
    assert transport.disconnect() is True

    snapshot = read_transport_stream(store, stream_id)
    event_types = [event["event_type"] for event in snapshot.events]
    assert event_types == ["STREAM_OPENED", "INTERRUPTED", "STREAM_CLOSED"]
    assert snapshot.closed and snapshot.complete


def test_battery_serial_records_interruption_for_readline_exception(tmp_path, monkeypatch):
    port = RaisingReadPort("readline")
    monkeypatch.setattr(
        battery_serial_module, "serial", SimpleNamespace(Serial=lambda *a, **k: port)
    )
    store = ImmutableObjectStore(tmp_path)
    transport = BatterySerial()
    transport.set_transport_observation_store(store)

    assert transport.connect()
    stream_id = transport._observation_writer.stream_id
    assert transport.read_lines() == []
    assert transport.interrupted
    assert transport.disconnect() is True

    snapshot = read_transport_stream(store, stream_id)
    event_types = [event["event_type"] for event in snapshot.events]
    assert event_types == ["STREAM_OPENED", "INTERRUPTED", "STREAM_CLOSED"]
    assert snapshot.closed and snapshot.complete


def test_interruption_retry_does_not_resume_serial_reads(monkeypatch):
    monkeypatch.setattr(
        battery_serial_module,
        "AsyncTransportObservationWriter",
        SynchronousObservationAdapter,
    )
    port = RaisingReadPort("in_waiting")
    monkeypatch.setattr(
        battery_serial_module, "serial", SimpleNamespace(Serial=lambda *a, **k: port)
    )

    class InterruptionRetryWriter:
        def __init__(self, store):
            self.stream_id = "interruption-retry"
            self.pending = False
            self.fail_interruption_once = True
            self.closed = False

        def record_interruption(self, reason):
            assert reason
            if self.fail_interruption_once:
                self.fail_interruption_once = False
                self.pending = True
                raise PendingObservationError("simulated interruption write failure", self)

        def retry_pending(self):
            assert self.pending
            self.pending = False

        def close(self):
            assert not self.pending
            self.closed = True

    monkeypatch.setattr(
        battery_serial_module, "TransportObservationWriter", InterruptionRetryWriter
    )
    transport = BatterySerial()
    transport.set_transport_observation_store(object())
    assert transport.connect()

    assert transport.read_lines() == []
    assert transport.interrupted
    assert transport._observation_pending
    first_read_count = port.in_waiting_calls

    assert transport.read_lines() == []
    assert not transport._observation_pending
    assert port.in_waiting_calls == first_read_count
    assert transport.disconnect() is True
    assert not transport.connected



def test_serial_close_failure_retries_without_reclosing_g2_writer(monkeypatch):
    class CloseOncePort(FakeSerialPort):
        def __init__(self):
            super().__init__()
            self.close_calls = 0

        def close(self):
            self.close_calls += 1
            if self.close_calls == 1:
                raise OSError("simulated serial close failure")
            self.closed = True

    port = CloseOncePort()
    monkeypatch.setattr(
        battery_serial_module, "serial", SimpleNamespace(Serial=lambda *a, **k: port)
    )

    class CloseCountingWriter:
        def __init__(self, store):
            self.stream_id = "test-stream"
            self.close_calls = 0

        def close(self):
            self.close_calls += 1

    writer_holder = []

    def make_writer(store):
        writer = CloseCountingWriter(store)
        writer_holder.append(writer)
        return writer

    monkeypatch.setattr(
        battery_serial_module, "TransportObservationWriter", make_writer
    )

    transport = BatterySerial()
    transport.set_transport_observation_store(object())
    assert transport.connect()

    writer = writer_holder[0]
    assert transport.disconnect() is False
    assert transport.connected is True
    assert transport.serial is port
    assert transport._serial_close_pending is True
    assert writer.close_calls == 1
    assert port.close_calls == 1

    assert transport.disconnect() is True
    assert transport.connected is False
    assert transport.serial is None
    assert transport._serial_close_pending is False
    assert writer.close_calls == 1
    assert port.close_calls == 2
