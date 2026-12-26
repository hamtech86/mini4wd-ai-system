"""Bounded receive-to-LiveData timing metrics for Battery telemetry."""

from collections import deque
from statistics import median


class TelemetryTimingMetrics:
    """Keep bounded latency and per-channel display interval samples."""

    def __init__(self, max_samples=4096):
        if int(max_samples) < 1:
            raise ValueError("max_samples must be >= 1")
        self._max_samples = int(max_samples)
        self._latency_ms = deque(maxlen=self._max_samples)
        self._interval_ms = {
            1: deque(maxlen=self._max_samples),
            2: deque(maxlen=self._max_samples),
        }
        self._last_display_ns = {1: None, 2: None}

    def reset(self):
        self._latency_ms.clear()
        for channel in (1, 2):
            self._interval_ms[channel].clear()
            self._last_display_ns[channel] = None

    def record(self, channel, received_at_ns, displayed_at_ns):
        channel = int(channel)
        if channel not in (1, 2):
            return False
        received_at_ns = int(received_at_ns)
        displayed_at_ns = int(displayed_at_ns)
        if received_at_ns <= 0 or displayed_at_ns < received_at_ns:
            return False

        self._latency_ms.append(
            (displayed_at_ns - received_at_ns) / 1_000_000.0
        )
        previous = self._last_display_ns[channel]
        if previous is not None and displayed_at_ns >= previous:
            self._interval_ms[channel].append(
                (displayed_at_ns - previous) / 1_000_000.0
            )
        self._last_display_ns[channel] = displayed_at_ns
        return True

    @staticmethod
    def _summary(values):
        ordered = sorted(values)
        if not ordered:
            return {
                "count": 0,
                "median_ms": None,
                "p95_ms": None,
                "max_ms": None,
                "over_1s": 0,
                "over_6s": 0,
            }
        p95_index = max(0, (95 * len(ordered) + 99) // 100 - 1)
        return {
            "count": len(ordered),
            "median_ms": median(ordered),
            "p95_ms": ordered[p95_index],
            "max_ms": ordered[-1],
            "over_1s": sum(value > 1000.0 for value in ordered),
            "over_6s": sum(value > 6000.0 for value in ordered),
        }

    def snapshot(self):
        return {
            "receive_to_display": self._summary(self._latency_ms),
            "inter_update": {
                channel: self._summary(self._interval_ms[channel])
                for channel in (1, 2)
            },
        }
