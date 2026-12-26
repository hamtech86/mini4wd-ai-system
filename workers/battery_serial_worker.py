"""Dedicated asynchronous worker for BatterySerial.

All serial and transport-observation store operations must run in this
worker's Qt thread. The GUI receives signals and acknowledges each batch
before the worker resumes polling.
"""

import time

from PyQt5.QtCore import QObject, QTimer, pyqtSignal, pyqtSlot

from battery_system.serial import BatterySerial


class BatterySerialWorker(QObject):
    state_changed = pyqtSignal(str)
    connected_changed = pyqtSignal(bool)
    lines_received = pyqtSignal(list)
    batch_read_at = pyqtSignal(object)
    command_result = pyqtSignal(str, int, bool, str)
    disconnect_result = pyqtSignal(bool, str)
    worker_error = pyqtSignal(str)
    metrics_updated = pyqtSignal(object)

    def __init__(
        self,
        transport_observation_store=None,
        transport_factory=None,
        poll_interval_ms=50,
        max_lines_per_batch=8,
    ):
        super().__init__()

        if poll_interval_ms < 1:
            raise ValueError("poll_interval_ms must be >= 1")
        if max_lines_per_batch < 1:
            raise ValueError("max_lines_per_batch must be >= 1")

        self._store = transport_observation_store
        self._transport_factory = transport_factory or BatterySerial
        self._poll_interval_ms = poll_interval_ms
        self._max_lines_per_batch = max_lines_per_batch

        self._transport = None
        self._timer = None
        self._connected = False
        self._batch_pending = False
        self._stopping = False
        self._interrupted_latched = False
        self._pending_interruption_message = None
        self._batch_processing_failed = False
        self._disconnecting = False
        self._disconnect_requested = False
        self._last_metrics_emit = 0.0

    @pyqtSlot()
    def initialize(self):
        """Create timer in the worker thread after moveToThread()."""
        if self._timer is not None:
            return

        self._timer = QTimer(self)
        self._timer.setInterval(self._poll_interval_ms)
        self._timer.timeout.connect(self._poll)
        self._timer.start()
        self.state_changed.emit("WORKER_READY")

    @pyqtSlot()
    def connect_serial(self):
        if self._disconnecting:
            self.state_changed.emit("CONNECT_REJECTED_DISCONNECT_PENDING")
            self.worker_error.emit(
                "Battery reconnect rejected while disconnect is pending"
            )
            return

        if self._connected:
            self.connected_changed.emit(True)
            return

        try:
            # Construct BatterySerial inside the worker thread only once.
            # Retain it after a failed connect so any pending G2 Writer can
            # recover in BatterySerial.connect() on the next retry.
            if self._transport is None:
                self._transport = self._transport_factory()

            if self._store is not None:
                self._transport.set_transport_observation_store(
                    self._store
                )

            ok = bool(self._transport.connect())
            self._connected = ok
            self._disconnecting = False

            if ok:
                # Clear failure/interruption state only after the transport
                # confirms a successful new connection.
                self._interrupted_latched = False
                self._pending_interruption_message = None
                self._batch_processing_failed = False
                if self._timer is not None:
                    self._timer.start(self._poll_interval_ms)
                self.state_changed.emit("CONNECTED")
                self.connected_changed.emit(True)
            else:
                # A failed attempt must not clear a prior session's failure
                # diagnosis or permit START through a stale UI/worker state.
                self.state_changed.emit("CONNECTION_FAILED")
                self.worker_error.emit(
                    str(getattr(self._transport, "last_error", "Connect failed"))
                )

        except Exception as exc:
            self._connected = False
            self.state_changed.emit("CONNECTION_FAILED")
            self.worker_error.emit(f"Battery connect failed: {exc}")

        finally:
            # A connect attempt must never discard an outstanding GUI batch.
            # Batch state is owned by _poll() / acknowledge_batch().
            pass

    @pyqtSlot(int)
    def start_channel(self, channel):
        self._execute_command("START", None if channel == 0 else channel)

    @pyqtSlot(int)
    def stop_channel(self, channel):
        self._execute_command("STOP", None if channel == 0 else channel)

    def _execute_command(self, action, channel):
        success = False
        message = ""

        try:
            if self._stopping:
                message = "Battery worker is stopping; command rejected"
            elif self._disconnecting:
                message = "Battery disconnect is pending; command rejected"
            elif not self._connected or self._transport is None:
                message = "Battery transport is not connected"
            elif action == "START" and self._batch_processing_failed:
                message = "START rejected: GUI batch processing failure; disconnect and reconnect required"
            elif action == "START" and self._interrupted_latched:
                message = "START rejected: serial interruption is latched; disconnect and reconnect required"
            elif action == "START" and self._batch_pending:
                message = "START rejected: received telemetry batch is awaiting GUI acknowledgement"
            elif action == "START":
                success = bool(self._transport.start(channel))
            elif action == "STOP":
                success = bool(self._transport.stop(channel))
            else:
                message = f"Unsupported action: {action}"

            if not success and not message:
                message = str(
                    getattr(self._transport, "last_error", "Command failed")
                )

        except Exception as exc:
            message = str(exc)

        # Keep the Qt signal payload compatible with its int channel type.
        # Channel 0 represents ALL; the transport receives None internally.
        signal_channel = 0 if channel is None else int(channel)
        self.command_result.emit(action, signal_channel, success, message)

    @pyqtSlot()
    def disconnect_serial(self):
        # Never close Serial / G2 Writer while the GUI still owns an
        # unacknowledged batch. Stop polling and defer disconnect until ACK.
        if self._batch_pending:
            self._disconnect_requested = True
            self._disconnecting = True
            if self._timer is not None:
                self._timer.stop()
            self.state_changed.emit("DISCONNECT_WAITING_BATCH_ACK")
            return

        self._disconnect_requested = False
        disconnected = False
        message = ""
        self._disconnecting = True
        if self._timer is not None:
            self._timer.stop()

        try:
            if self._transport is None:
                disconnected = True
            else:
                # A failed connect may leave an uncommitted G2 Writer even
                # though no serial port was opened. STOP is only valid when
                # the underlying serial transport is actually connected.
                transport_connected = bool(
                    getattr(self._transport, "connected", self._connected)
                )

                serial_close_pending = bool(
                    getattr(self._transport, "_serial_close_pending", False)
                )

                if transport_connected and not serial_close_pending:
                    try:
                        stop_ok = bool(self._transport.stop())
                    except Exception as exc:
                        stop_ok = False
                        message = f"STOP failed before disconnect: {exc}"

                    if not stop_ok:
                        if not message:
                            message = str(
                                getattr(
                                    self._transport,
                                    "last_error",
                                    "STOP failed before disconnect",
                                )
                            )
                        # Keep the serial handle and G2 Writer retryable.
                        self._connected = True
                        self._disconnecting = False
                        if self._timer is not None and not self._interrupted_latched:
                            self._timer.start(self._poll_interval_ms)
                        self.state_changed.emit("DISCONNECT_FAILED")
                        self.disconnect_result.emit(False, message)
                        return

                # BatterySerial.disconnect() also closes/retries a pending
                # G2 Writer when the serial port itself is not connected.
                try:
                    disconnected = bool(self._transport.disconnect())
                except Exception as exc:
                    disconnected = False
                    message = f"Disconnect failed: {exc}"

                if not disconnected and not message:
                    message = str(
                        getattr(
                            self._transport,
                            "last_error",
                            "Disconnect / STREAM_CLOSED was not confirmed",
                        )
                    )

            self._connected = not disconnected
            if disconnected:
                self._disconnecting = False
                self._interrupted_latched = False
                self.state_changed.emit("DISCONNECTED")
                self.connected_changed.emit(False)
            else:
                self._disconnecting = True
                self.state_changed.emit("DISCONNECT_FAILED")

        except Exception as exc:
            disconnected = False
            self._connected = bool(
                getattr(self._transport, "connected", False)
            )
            self._disconnecting = True
            message = str(exc)
            self.state_changed.emit("DISCONNECT_FAILED")

        self.disconnect_result.emit(disconnected, message)

    @pyqtSlot(bool, str)
    def acknowledge_batch(self, success=True, message=""):
        if not self._batch_pending:
            return

        self._batch_pending = False

        if not success:
            self._batch_processing_failed = True
            self._interrupted_latched = True
            if self._timer is not None:
                self._timer.stop()
            detail = str(message or "GUI failed to process received Battery batch")
            self.state_changed.emit("BATCH_PROCESSING_FAILED")
            self.worker_error.emit(detail)
        elif self._pending_interruption_message is not None:
            detail = self._pending_interruption_message
            self._pending_interruption_message = None
            self._emit_interruption(detail)

        # Disconnect only after the GUI has finished handling the batch.
        # Negative ACK still allows explicit disconnect, but preserves the
        # processing-failure diagnosis and stops further reads.
        if self._disconnect_requested:
            self.disconnect_serial()

    def _transport_has_retained_resources(self):
        transport = self._transport
        if transport is None:
            return False

        checker = getattr(transport, "has_retained_resources", None)
        if callable(checker):
            try:
                return bool(checker())
            except Exception:
                # An uncertain lifecycle state must fail closed.
                return True

        # Compatibility for test doubles and alternate transports.
        return bool(
            getattr(transport, "connected", False)
            or getattr(transport, "serial", None) is not None
            or getattr(transport, "_observation_writer", None) is not None
            or getattr(transport, "_observation_pending", False)
            or getattr(transport, "_serial_close_pending", False)
        )

    @pyqtSlot()
    def shutdown(self):
        # Never silently abandon an open serial handle or pending G2 Writer.
        # Check the transport itself: a failed connect can leave a G2 Writer
        # behind while the worker's local _connected flag is still False.
        if self._connected or self._transport_has_retained_resources():
            self.state_changed.emit("SHUTDOWN_BLOCKED_CONNECTED")
            self.worker_error.emit(
                "Worker shutdown blocked: disconnect must succeed first; "
                "retained serial/G2 resources must be released"
            )
            return

        self._stopping = True
        if self._timer is not None:
            self._timer.stop()
        self.state_changed.emit("WORKER_STOPPED")

    def _emit_interruption(self, message):
        self.state_changed.emit("INTERRUPTED")
        self.worker_error.emit(str(message))

    def _emit_observation_metrics(self):
        if not self._connected or self._transport is None:
            return
        getter = getattr(self._transport, "observation_metrics", None)
        if not callable(getter):
            return
        try:
            snapshot = getter()
            if snapshot is not None:
                self.metrics_updated.emit(snapshot)
        except Exception as exc:
            self.worker_error.emit(
                f"G2 writer metrics snapshot failed: {type(exc).__name__}: {exc}"
            )
        self._last_metrics_emit = time.monotonic()

    @pyqtSlot()
    def _poll(self):
        if (
            self._connected
            and self._transport is not None
            and time.monotonic() - self._last_metrics_emit >= 5.0
        ):
            self._emit_observation_metrics()

        if (
            self._stopping
            or not self._connected
            or self._transport is None
            or self._batch_pending
            or self._disconnecting
            or self._interrupted_latched
        ):
            return

        try:
            lines = self._transport.read_lines(
                max_lines=self._max_lines_per_batch
            )

            if lines:
                # Timestamp immediately after the serial read returns. This is
                # the receive-side origin for receive-to-LiveData timing; G2
                # persistence is asynchronous and must not be conflated with
                # GUI processing time.
                received_at_ns = time.monotonic_ns()
                # Stop polling until GUI finishes processing this batch.
                self._batch_pending = True
                self.batch_read_at.emit(received_at_ns)
                self.lines_received.emit(list(lines))

            if getattr(self._transport, "interrupted", False):
                # Capture the final counters immediately; the periodic timer
                # is stopped below once interruption is latched.
                self._emit_observation_metrics()
                self._interrupted_latched = True
                if self._timer is not None:
                    self._timer.stop()

                detail = str(
                    getattr(self._transport, "last_error", "Serial interrupted")
                )
                if self._batch_pending:
                    # The GUI must finish preserving this batch before the
                    # interruption can finalize any active RawLog.
                    self._pending_interruption_message = detail
                else:
                    self._emit_interruption(detail)

        except Exception as exc:
            self._emit_observation_metrics()
            self._interrupted_latched = True
            if self._timer is not None:
                self._timer.stop()
            # Treat an unexpected reader exception exactly like a transport
            # interruption: stop accepting START and require explicit
            # disconnect/reconnect before the reader can resume.
            self.state_changed.emit("INTERRUPTED")
            self.worker_error.emit(f"Battery read failed: {exc}")
