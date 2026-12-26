"""Bounded background persistence adapter for ordered G2 transport observations.

Serial reads enqueue immutable byte records and return without waiting for disk
publication. One daemon writer owns the underlying observation writer, retries
the exact pending event in order, and refuses clean close until the queue drains.
"""
from __future__ import annotations

import queue
import threading
import time

from raw_log_v2.transport_observation_store import PendingObservationError


class AsyncTransportObservationWriter:
    """Single ordered background writer with bounded fail-closed buffering."""

    _CLOSE = object()

    def __init__(self, writer, capacity=512, retry_interval=0.25):
        if capacity < 1:
            raise ValueError("capacity must be >= 1")
        self._writer = writer
        self._queue = queue.Queue(maxsize=capacity)
        self._retry_interval = retry_interval
        self._failure = None
        self._overflowed = False
        self._closed = False
        self._close_enqueued = False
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

    def record_bytes(self, raw_bytes):
        if self._closed or self._close_enqueued:
            raise RuntimeError("async observation writer is closing")
        if self._failure:
            raise RuntimeError(f"G2 background writer failed: {self._failure}")
        try:
            self._queue.put_nowait(("bytes", bytes(raw_bytes)))
        except queue.Full as exc:
            # Serial bytes were already consumed. Latch loss for explicit GAP on close.
            self._overflowed = True
            raise RuntimeError(
                "G2 observation queue overflow; raw bytes lost and stream interrupted"
            ) from exc

    def record_gap(self, reason):
        self._enqueue_terminal(("gap", reason))

    def record_interruption(self, reason):
        self._enqueue_terminal(("interruption", reason))

    def _enqueue_terminal(self, item):
        if self._failure:
            raise RuntimeError(f"G2 background writer failed: {self._failure}")
        self._queue.put(item, timeout=1.0)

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
        if not self._close_enqueued:
            self.flush(timeout)
            if self._overflowed:
                self._queue.put(("gap", "async G2 queue overflow: host-read bytes not persisted"), timeout=max(0.1, timeout))
                self._queue.put(("interruption", "async G2 observation queue overflow"), timeout=max(0.1, timeout))
                self.flush(timeout)
            self._queue.put(self._CLOSE, timeout=max(0.1, timeout))
            self._close_enqueued = True
        self._thread.join(timeout)
        if self._thread.is_alive():
            raise TimeoutError("G2 observation writer did not confirm STREAM_CLOSED")
        if self._failure:
            raise RuntimeError(f"G2 background writer failed: {self._failure}")
        self._closed = True

    def retry_pending(self):
        # Retry is owned by the background thread; the caller must wait for it.
        self.flush()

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
                            try:
                                exc.writer.retry_pending()
                            except Exception:
                                time.sleep(self._retry_interval)
                                continue
                            if pending_type == "STREAM_CLOSED":
                                return
                        except Exception as exc:
                            self._failure = f"{type(exc).__name__}: {exc}"
                            return
                finally:
                    self._queue.task_done()
            if not (isinstance(item, tuple) and item and item[0] == "bytes"):
                try:
                    kind, value = item
                    while True:
                        try:
                            if kind == "gap":
                                self._writer.record_gap(value)
                            else:
                                self._writer.record_interruption(value)
                            break
                        except PendingObservationError as exc:
                            while True:
                                try:
                                    exc.writer.retry_pending()
                                    break
                                except Exception:
                                    time.sleep(self._retry_interval)
                            break
                        except Exception as exc:
                            self._failure = f"{type(exc).__name__}: {exc}"
                            return
                finally:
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
            try:
                if hasattr(self._writer, "record_bytes_batch"):
                    while True:
                        try:
                            self._writer.record_bytes_batch(tuple(batch))
                            break
                        except PendingObservationError as exc:
                            while True:
                                try:
                                    exc.writer.retry_pending()
                                    break
                                except Exception:
                                    time.sleep(self._retry_interval)
                            break
                        except Exception as exc:
                            self._failure = f"{type(exc).__name__}: {exc}"
                            return
                else:
                    for raw in batch:
                        while True:
                            try:
                                self._writer.record_bytes(raw)
                                break
                            except PendingObservationError as exc:
                                while True:
                                    try:
                                        exc.writer.retry_pending()
                                        break
                                    except Exception:
                                        time.sleep(self._retry_interval)
                                break
                            except Exception as exc:
                                self._failure = f"{type(exc).__name__}: {exc}"
                                return
            finally:
                for _ in range(task_count):
                    self._queue.task_done()

