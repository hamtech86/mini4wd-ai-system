"""Opaque Battery transport-byte observations.

A transport chunk is the exact bytes returned by one host serial read call.
It is not a Capture, RawLog payload, sample, sequence, Scope, or Measurement.
The digest is an integrity descriptor only, never a DB identity.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass


@dataclass(frozen=True)
class TransportChunkObservation:
    raw_bytes: bytes
    content_hash: str
    byte_length: int


def observe_transport_chunk(raw_bytes: bytes) -> TransportChunkObservation:
    """Create an immutable, DB-free observation without decoding or framing."""
    if not isinstance(raw_bytes, bytes):
        raise TypeError("transport observation requires immutable bytes")
    return TransportChunkObservation(
        raw_bytes=raw_bytes,
        content_hash=hashlib.sha256(raw_bytes).hexdigest(),
        byte_length=len(raw_bytes),
    )
