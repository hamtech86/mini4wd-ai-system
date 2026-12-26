"""Bounded background persistence adapter for ordered G2 transport observations.

Serial reads enqueue immutable byte records and return without waiting for disk
publication. One daemon writer owns the underlying observation writer, retries
the exact pending event in order, and refuses clean close until the queue drains.
"""
from __future__ import annotations

import queue
import threading
import time
from dataclasses import dataclass

from raw_log_v2.transport_observation_store import PendingObservationError


@dataclass(frozen=True)
class WriterMetrics:
    """Immutable, best-effort performance snapshot; never part of RawLog data."""

    stream_id: str
    capacity: int
    snapshot_monotonic: float
    queue_depth: int
    queue_high_water: int
    accepted_records: int
    accepted_bytes: int
    rejected_records: int
    rejected_bytes: int
    enqueue_latency_total_ms: float
    enqueue_latency_max_ms: float
    persisted_records: int
    persisted_bytes: int
    batches: int
    batch_size_histogram: tuple[tuple[int, int], ...]
    storage_latency_total_ms: float
    storage_latency_max_ms: float
    retry_count: int
    failure_count: int
    overflow_count: int
    terminal_enqueued: int
    terminal_acknowledged: int
    terminal_latency_total_ms: float
    terminal_latency_max_ms: float
    close_latency_ms: float
    storage_stage_metrics: tuple[tuple[str, int, float, float], ...] = ()


class AsyncTransportObservationWriter:
    """Single ordered background writer with bounded fail-closed buffering."""

    _CLOSE = object()

    def __init__(self, writer, capacity=512, retry_interval=0.25):
        if capacity < 1:
            raise ValueError("capacity must be >= 1")
        self._writer = writer
        self._queue = queue.Queue(maxsize=capacity)
        self._capacity = capacity
        self._retry_interval = retry_interval
        self._failure = None
        self._overflowed = False
        self._closed = False
        self._close_enqueued = False
        self._metrics_lock = threading.Lock()
        self._metrics = {
            "queue_high_water": 0, "accepted_records": 0, "accepted_bytes": 0,
            "rejected_records": 0, "rejected_bytes": 0,
            "enqueue_latency_total_ms": 0.0, "enqueue_latency_max_ms": 0.0,
            "persisted_records": 0, "persisted_bytes": 0, "batches": 0,
            "batch_size_histogram": {}, "storage_latency_total_ms": 0.0,
            "storage_latency_max_ms": 0.0, "retry_count": 0,
            "failure_count": 0, "overflow_count": 0,
            "terminal_enqueued": 0, "terminal_acknowledged": 0,
            "terminal_latency_total_ms": 0.0, "terminal_latency_max_ms": 0.0,
            "close_latency_ms": 0.0,
        }
        self._thread = threading.Thread(
            target=self._run, name="battery-g2-observation-writer", daemon=True
        )
        self._thread.start()

    @property
    def stream_id(self):
        return self._writer.stream_id

    @property
    def failure(self):
        return self._failure

    def metrics_snapshot(self):
        """Return an immutable snapshot without touching the persistence path."""
        with self._metrics_lock:
            values = dict(self._metrics)
            values["batch_size_histogram"] = tuple(
                sorted(values["batch_size_histogram"].items())
            )
        stage_snapshot = getattr(self._writer, "storage_stage_metrics", None)
        stage_metrics = stage_snapshot() if callable(stage_snapshot) else ()
        return WriterMetrics(
            stream_id=self.stream_id,
            capacity=self._capacity,
            snapshot_monotonic=time.monotonic(),
            queue_depth=self._queue.qsize(),
            storage_stage_metrics=stage_metrics,
            **values,
        )

    def _observe_enqueue(self, started, accepted, byte_count=0, terminal=False):
        elapsed_ms = (time.monotonic() - started) * 1000.0
        with self._metrics_lock:
            self._metrics["enqueue_latency_total_ms"] += elapsed_ms
            self._metrics["enqueue_latency_max_ms"] = max(
                self._metrics["enqueue_latency_max_ms"], elapsed_ms
            )
            if accepted:
                if terminal:
                    self._metrics["terminal_enqueued"] += 1
                else:
                    self._metrics["accepted_records"] += 1
                    self._metrics["accepted_bytes"] += byte_count
                self._metrics["queue_high_water"] = max(
                    self._metrics["queue_high_water"], self._queue.qsize()
                )
            elif not terminal:
                self._metrics["rejected_records"] += 1
                self._metrics["rejected_bytes"] += byte_count
                self._metrics["overflow_count"] += 1

    def _record_retry(self):
        with self._metrics_lock:
            self._metrics["retry_count"] += 1

    def _record_failure(self):
        with self._metrics_lock:
            self._metrics["failure_count"] += 1

    def _record_terminal_latency(self, started):
        elapsed_ms = (time.monotonic() - started) * 1000.0
        with self._metrics_lock:
            self._metrics["terminal_latency_total_ms"] += elapsed_ms
            self._metrics["terminal_latency_max_ms"] = max(
                self._metrics["terminal_latency_max_ms"], elapsed_ms
            )

    def _record_storage(self, started, records=0, byte_count=0, batch_size=0):
        elapsed_ms = (time.monotonic() - started) * 1000.0
        with self._metrics_lock:
            self._metrics["storage_latency_total_ms"] += elapsed_ms
            self._metrics["storage_latency_max_ms"] = max(
                self._metrics["storage_latency_max_ms"], elapsed_ms
            )
            if records:
                self._metrics["persisted_records"] += records
                self._metrics["persisted_bytes"] += byte_count
                self._metrics["batches"] += 1
                histogram = self._metrics["batch_size_histogram"]
                histogram[batch_size] = histogram.get(batch_size, 0) + 1

    def record_bytes(self, raw_bytes):
        if self._closed or self._close_enqueued:
            raise RuntimeError("async observation writer is closing")
        if self._failure:
            raise RuntimeError(f"G2 background writer failed: {self._failure}")
        payload = bytes(raw_bytes)
        started = time.monotonic()
        try:
            self._queue.put_nowait(("bytes", payload))
        except queue.Full as exc:
            self._overflowed = True
            self._observe_enqueue(started, False, len(payload))
            raise RuntimeError(
                "G2 observation queue overflow; raw bytes lost and stream interrupted"
            ) from exc
        self._observe_enqueue(started, True, len(payload))

    def record_gap(self, reason):
        self._enqueue_terminal(("gap", reason))

    def record_interruption(self, reason):
        self._enqueue_terminal(("interruption", reason))

    def _enqueue_terminal(self, item, timeout=1.0):
        if self._failure:
            raise RuntimeError(f"G2 background writer failed: {self._failure}")
        started = time.monotonic()
        try:
            self._queue.put(item, timeout=timeout)
        except queue.Full:
            self._observe_enqueue(started, False, terminal=True)
            raise
        self._observe_enqueue(started, True, terminal=True)

    def flush(self, timeout=10.0):
        deadline = time.monotonic() + timeout
        while self._queue.unfinished_tasks:
            if self._failure:
                raise RuntimeError(f"G2 background writer failed: {self._failure}")
            if time.monotonic() >= deadline:
                raise TimeoutError("timed out draining G2 observation queue")
            time.sleep(0.01)
        if self._failure:
            raise RuntimeError(f"G2 background writer failed: {self._failure}")

    def close(self, timeout=10.0):
        if self._closed:
            return
        close_started = time.monotonic()
        if not self._close_enqueued:
            self.flush(timeout)
            if self._overflowed:
                self._enqueue_terminal(
                    ("gap", "async G2 queue overflow: host-read bytes not persisted"),
                    timeout=max(0.1, timeout),
                )
                self._enqueue_terminal(
                    ("interruption", "async G2 observation queue overflow"),
                    timeout=max(0.1, timeout),
                )
                self.flush(timeout)
            self._queue.put(self._CLOSE, timeout=max(0.1, timeout))
            self._close_enqueued = True
        self._thread.join(timeout)
        elapsed_ms = (time.monotonic() - close_started) * 1000.0
        with self._metrics_lock:
            self._metrics["close_latency_ms"] += elapsed_ms
        if self._thread.is_alive():
            raise TimeoutError("G2 observation writer did not confirm STREAM_CLOSED")
        if self._failure:
            raise RuntimeError(f"G2 background writer failed: {self._failure}")
        self._closed = True

    def retry_pending(self):
        # Retry is owned by the background thread; the caller must wait for it.
        self.flush()

    def _retry_until_acknowledged(self, writer):
        while True:
            self._record_retry()
            try:
                writer.retry_pending()
                return
            except Exception:
                self._record_failure()
                time.sleep(self._retry_interval)

    def _run(self):
        deferred = None
        while True:
            item = deferred if deferred is not None else self._queue.get()
            deferred = None
            if item is self._CLOSE:
                try:
                    while True:
                        try:
                            self._writer.close()
                            return
                        except PendingObservationError as exc:
                            pending = getattr(exc.writer, "_pending", None)
                            pending_type = pending[0].get("event_type") if isinstance(pending, tuple) and pending and isinstance(pending[0], dict) else None
                            self._retry_until_acknowledged(exc.writer)
                            if pending_type == "STREAM_CLOSED":
                                return
                        except Exception as exc:
                            self._failure = f"{type(exc).__name__}: {exc}"
                            self._record_failure()
                            return
                finally:
                    self._queue.task_done()

            if not (isinstance(item, tuple) and item and item[0] == "bytes"):
                started = time.monotonic()
                try:
                    kind, value = item
                    while True:
                        try:
                            if kind == "gap":
                                self._writer.record_gap(value)
                            else:
                                self._writer.record_interruption(value)
                            with self._metrics_lock:
                                self._metrics["terminal_acknowledged"] += 1
                            break
                        except PendingObservationError as exc:
                            self._retry_until_acknowledged(exc.writer)
                            with self._metrics_lock:
                                self._metrics["terminal_acknowledged"] += 1
                            break
                        except Exception as exc:
                            self._failure = f"{type(exc).__name__}: {exc}"
                            self._record_failure()
                            return
                finally:
                    self._record_terminal_latency(started)
                    self._queue.task_done()
                continue

            batch = [item[1]]
            task_count = 1
            # Coalesce adjacent byte observations without reordering terminal markers.
            while len(batch) < 32:
                try:
                    following = self._queue.get_nowait()
                except queue.Empty:
                    break
                if isinstance(following, tuple) and following and following[0] == "bytes":
                    batch.append(following[1])
                    task_count += 1
                else:
                    deferred = following
                    break

            started = time.monotonic()
            persisted = 0
            try:
                if hasattr(self._writer, "record_bytes_batch"):
                    while True:
                        try:
                            self._writer.record_bytes_batch(tuple(batch))
                            persisted = len(batch)
                            break
                        except PendingObservationError as exc:
                            self._retry_until_acknowledged(exc.writer)
                            persisted = len(batch)
                            break
                        except Exception as exc:
                            self._failure = f"{type(exc).__name__}: {exc}"
                            self._record_failure()
                            return
                else:
                    for raw in batch:
                        while True:
                            try:
                                self._writer.record_bytes(raw)
                                persisted += 1
                                break
                            except PendingObservationError as exc:
                                self._retry_until_acknowledged(exc.writer)
                                persisted += 1
                                break
                            except Exception as exc:
                                self._failure = f"{type(exc).__name__}: {exc}"
                                self._record_failure()
                                return
            finally:
                self._record_storage(
                    started,
                    records=persisted,
                    byte_count=sum(len(raw) for raw in batch[:persisted]),
                    batch_size=len(batch) if persisted == len(batch) else persisted,
                )
                for _ in range(task_count):
                    self._queue.task_done()
