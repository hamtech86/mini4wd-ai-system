from __future__ import annotations

import hashlib

import pytest

from raw_log_v2.transport_observation import (
    TransportChunkObservation,
    observe_transport_chunk,
)


@pytest.mark.parametrize("raw", [
    b"DATA,CH1\r\n",
    b"\xff\xfe\x00",
    b"\r\n",
    b"",
])
def test_transport_observation_preserves_exact_bytes_and_describes_integrity(raw):
    observed = observe_transport_chunk(raw)

    assert observed == TransportChunkObservation(
        raw_bytes=raw,
        content_hash=hashlib.sha256(raw).hexdigest(),
        byte_length=len(raw),
    )
    assert observed.raw_bytes == raw


@pytest.mark.parametrize("raw", ["DATA,CH1\n", bytearray(b"DATA,CH1\n"), memoryview(b"x")])
def test_transport_observation_rejects_decoded_or_mutable_input(raw):
    with pytest.raises(TypeError):
        observe_transport_chunk(raw)  # type: ignore[arg-type]


def test_transport_observation_does_not_create_capture_or_database_identity():
    observed = observe_transport_chunk(b"opaque")
    assert not hasattr(observed, "capture_id")
    assert not hasattr(observed, "measurement_id")
    assert not hasattr(observed, "raw_log_reference_id")
    assert not hasattr(observed, "scope_key")
