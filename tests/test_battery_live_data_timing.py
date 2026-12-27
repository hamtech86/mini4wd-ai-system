from battery_system.telemetry_timing import TelemetryTimingMetrics


def test_receive_to_display_and_per_channel_intervals_report_percentiles_and_stalls():
    metrics = TelemetryTimingMetrics(max_samples=8)
    origin = 10_000_000_000

    assert metrics.record(1, origin, origin + 100_000_000)
    assert metrics.record(1, origin + 1_000_000_000, origin + 2_200_000_000)
    assert metrics.record(2, origin + 2_000_000_000, origin + 8_100_000_000)

    snapshot = metrics.snapshot()
    latency = snapshot["receive_to_display"]
    assert latency["count"] == 3
    assert latency["median_ms"] == 1200.0
    assert latency["p95_ms"] == 6100.0
    assert latency["max_ms"] == 6100.0
    assert latency["over_1s"] == 2
    assert latency["over_6s"] == 1

    ch1 = snapshot["inter_update"][1]
    assert ch1["count"] == 1
    assert ch1["median_ms"] == 2100.0
    assert ch1["over_1s"] == 1
    assert snapshot["inter_update"][2]["count"] == 0


def test_timing_metrics_are_bounded_and_resettable():
    metrics = TelemetryTimingMetrics(max_samples=2)
    origin = 1_000_000_000
    for index in range(4):
        received = origin + index * 10_000_000
        assert metrics.record(1, received, received + 5_000_000)

    snapshot = metrics.snapshot()
    assert snapshot["receive_to_display"]["count"] == 2
    assert snapshot["inter_update"][1]["count"] == 2

    metrics.reset()
    assert metrics.snapshot()["receive_to_display"]["count"] == 0
    assert metrics.snapshot()["inter_update"][1]["count"] == 0
