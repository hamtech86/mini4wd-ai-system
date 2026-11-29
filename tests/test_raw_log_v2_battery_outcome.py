import pytest

from raw_log_v2.battery_outcome import MeasurementOutcome, map_battery_outcome


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        ("COMPLETE", MeasurementOutcome.COMPLETE),
        ("STOP", MeasurementOutcome.STOP),
        ("TIMEOUT", MeasurementOutcome.INCOMPLETE),
        ("ERROR", MeasurementOutcome.UNKNOWN),
        ("COMPLETE ", MeasurementOutcome.COMPLETE),
    ],
)
def test_firmware_data_state_uses_cc_cr07_mapping(state, expected):
    assert map_battery_outcome(firmware_data_state=state) is expected


def test_firmware_error_requires_boundary_and_correlation_proof():
    assert map_battery_outcome(
        firmware_data_state="ERROR",
        firmware_error_capture_boundary_verified=True,
    ) is MeasurementOutcome.UNKNOWN
    assert map_battery_outcome(
        firmware_data_state="ERROR",
        firmware_error_correlation_verified=True,
    ) is MeasurementOutcome.UNKNOWN
    assert map_battery_outcome(
        firmware_data_state="ERROR",
        firmware_error_capture_boundary_verified=True,
        firmware_error_correlation_verified=True,
    ) is MeasurementOutcome.ERROR


@pytest.mark.parametrize(
    ("event", "expected"),
    [
        ("CANCEL", MeasurementOutcome.CANCEL),
        ("INTERRUPTED", MeasurementOutcome.INCOMPLETE),
        ("DISCONNECT", MeasurementOutcome.INCOMPLETE),
        ("FIRMWARE_CANCEL", MeasurementOutcome.UNKNOWN),
        ("", MeasurementOutcome.UNKNOWN),
    ],
)
def test_host_events_are_mapped_without_firmware_event_invention(event, expected):
    assert map_battery_outcome(host_event=event) is expected


def test_ambiguous_or_missing_evidence_fails_closed():
    assert map_battery_outcome() is MeasurementOutcome.UNKNOWN
    assert map_battery_outcome(
        firmware_data_state="COMPLETE",
        host_event="CANCEL",
    ) is MeasurementOutcome.UNKNOWN
