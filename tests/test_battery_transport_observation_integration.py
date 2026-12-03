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


def test_battery_serial_retries_pending_observation_before_next_read(monkeypatch):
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
    assert transport.read_lines() == ["second\r\n"]
    assert observed == [b"first\r\n", b"second\r\n"]
    assert transport.disconnect() is True


def test_disconnect_keeps_connection_when_stream_close_is_unacknowledged(monkeypatch):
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
