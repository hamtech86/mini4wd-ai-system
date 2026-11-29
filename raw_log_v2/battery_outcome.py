"""Pure mapping for the Battery Owner's already-decided CC-CR07 outcomes.

This module does not infer Capture boundaries, correlate arbitrary timestamps,
persist an Outcome, or decide Quality/Eligibility. Unknown or ambiguous source
evidence maps to UNKNOWN.
"""
from __future__ import annotations

from enum import Enum


class MeasurementOutcome(str, Enum):
    COMPLETE = "COMPLETE"
    STOP = "STOP"
    INCOMPLETE = "INCOMPLETE"
    ERROR = "ERROR"
    CANCEL = "CANCEL"
    UNKNOWN = "UNKNOWN"


def map_battery_outcome(
    *,
    firmware_data_state: str | None = None,
    host_event: str | None = None,
    firmware_error_capture_boundary_verified: bool = False,
    firmware_error_correlation_verified: bool = False,
) -> MeasurementOutcome:
    """Map exactly one explicit Battery observation under CC-CR07.

    Firmware ERROR maps to ERROR only when both the Capture boundary and the
    event-to-Capture correlation are independently verified. This function
    never derives either fact from timestamps, arrival order, or START intent.
    """
    if firmware_data_state is not None and host_event is not None:
        return MeasurementOutcome.UNKNOWN

    if host_event is not None:
        host = host_event.strip().upper()
        if host == "CANCEL":
            return MeasurementOutcome.CANCEL
        if host in {"INTERRUPTED", "DISCONNECT"}:
            return MeasurementOutcome.INCOMPLETE
        return MeasurementOutcome.UNKNOWN

    if firmware_data_state is None:
        return MeasurementOutcome.UNKNOWN

    state = firmware_data_state.strip().upper()
    if state == "COMPLETE":
        return MeasurementOutcome.COMPLETE
    if state == "STOP":
        return MeasurementOutcome.STOP
    if state == "TIMEOUT":
        return MeasurementOutcome.INCOMPLETE
    if state == "ERROR":
        if firmware_error_capture_boundary_verified and firmware_error_correlation_verified:
            return MeasurementOutcome.ERROR
        return MeasurementOutcome.UNKNOWN
    return MeasurementOutcome.UNKNOWN
