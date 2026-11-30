from __future__ import annotations

from battery_system.serial import BatterySerial


class FakeSerial:
    def __init__(self, chunks):
        self.chunks = list(chunks)

    @property
    def in_waiting(self):
        return sum(len(chunk) for chunk in self.chunks)

    def readline(self):
        return self.chunks.pop(0)


def connected_transport(chunks):
    transport = BatterySerial()
    transport.serial = FakeSerial(chunks)
    transport.connected = True
    return transport


def test_read_raw_chunks_preserves_exact_bytes_without_decoding():
    chunks = [b"DEBUG,CH1,SHUNT=1.2\r\n", b"DATA,\xff,CH1\n", b"\x00\xfe\r"]
    transport = connected_transport(chunks)

    observed = transport.read_raw_chunks()

    assert observed == chunks
    assert all(type(chunk) is bytes for chunk in observed)


def test_read_raw_chunks_does_not_filter_blank_or_non_utf8_chunks():
    chunks = [b"\r\n", b"\xff\xfe", b"  \n"]
    transport = connected_transport(chunks)

    assert transport.read_raw_chunks() == chunks


def test_read_lines_keeps_legacy_decode_and_blank_filter_behavior():
    chunks = [b"DATA,1,CH1\n", b"  \r\n", b"DATA,\xff,CH2\n"]
    transport = connected_transport(chunks)

    lines = transport.read_lines()

    assert lines == ["DATA,1,CH1\n", "DATA,\ufffd,CH2\n"]


def test_read_raw_chunks_returns_empty_when_disconnected():
    transport = BatterySerial()

    assert transport.read_raw_chunks() == []



def test_iter_raw_chunks_yields_one_read_at_a_time_without_batch_collection():
    chunks = [b"first\r\n", b"second\xff\n"]
    transport = connected_transport(chunks)

    iterator = transport.iter_raw_chunks()

    assert next(iterator) == chunks[0]
    assert transport.serial.chunks == [chunks[1]]
    assert next(iterator) == chunks[1]
    assert transport.serial.chunks == []
