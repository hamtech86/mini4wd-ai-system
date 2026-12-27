"""GUI-thread bridge for the dedicated asynchronous BatterySerial worker."""

from PyQt5 import sip
from PyQt5.QtCore import QObject, QThread, Qt, pyqtSignal

from workers.battery_serial_worker import BatterySerialWorker


class BatterySerialBridge(QObject):
    connect_requested = pyqtSignal()
    start_requested = pyqtSignal(int)
    stop_requested = pyqtSignal(int)
    disconnect_requested = pyqtSignal()
    acknowledge_requested = pyqtSignal(bool, str)
    shutdown_requested = pyqtSignal()

    state_changed = pyqtSignal(str)
    connected_changed = pyqtSignal(bool)
    lines_received = pyqtSignal(list)
    batch_read_at = pyqtSignal(object)
    command_result = pyqtSignal(str, int, bool, str)
    disconnect_result = pyqtSignal(bool, str)
    worker_error = pyqtSignal(str)
    metrics_updated = pyqtSignal(object)
    thread_finished = pyqtSignal()

    def __init__(self, transport_observation_store=None, parent=None):
        super().__init__(parent)

        self.thread = QThread(self)
        self.worker = BatterySerialWorker(
            transport_observation_store=transport_observation_store
        )
        self.worker.moveToThread(self.thread)

        self.thread.started.connect(self.worker.initialize)

        self.connect_requested.connect(
            self.worker.connect_serial, Qt.QueuedConnection
        )
        self.start_requested.connect(
            self.worker.start_channel, Qt.QueuedConnection
        )
        self.stop_requested.connect(
            self.worker.stop_channel, Qt.QueuedConnection
        )
        self.disconnect_requested.connect(
            self.worker.disconnect_serial, Qt.QueuedConnection
        )
        self.acknowledge_requested.connect(
            self.worker.acknowledge_batch, Qt.QueuedConnection
        )
        self.shutdown_requested.connect(
            self.worker.shutdown, Qt.QueuedConnection
        )

        self.worker.state_changed.connect(self.state_changed)
        self.worker.connected_changed.connect(self.connected_changed)
        self.worker.lines_received.connect(self.lines_received)
        self.worker.batch_read_at.connect(self.batch_read_at)
        self.worker.command_result.connect(self.command_result)
        self.worker.disconnect_result.connect(self.disconnect_result)
        self.worker.worker_error.connect(self.worker_error)
        self.worker.metrics_updated.connect(self.metrics_updated)

        self.worker.state_changed.connect(self._worker_state)
        self.thread.finished.connect(self.worker.deleteLater)
        self.thread.finished.connect(self.thread_finished.emit)
        self._thread_started = False
        self._disposed = False
        self._shutdown_requested = False
        self._shutdown_complete = False

    def dispose_unstarted_worker(self):
        """Dispose the worker when its thread has never been started."""
        if self._thread_started or self.thread.isRunning():
            return False

        if self._disposed:
            return True

        worker = self.worker
        if worker is None:
            self._disposed = True
            return True

        sip.delete(worker)
        self.worker = None
        self._disposed = True
        return True

    def _ensure_thread_started(self):
        if self._disposed or self.worker is None:
            raise RuntimeError("Battery worker bridge has been disposed.")
        if self._shutdown_requested or self._shutdown_complete:
            raise RuntimeError("Battery worker bridge is shutting down or stopped.")
        if self.thread.isRunning():
            return
        if self._thread_started:
            raise RuntimeError("Battery worker thread has already stopped.")
        self.thread.start()
        self._thread_started = True

    def connect_serial(self):
        self._ensure_thread_started()
        self.connect_requested.emit()

    def start_channel(self, channel):
        if self._disposed or self._shutdown_requested or self._shutdown_complete:
            return False
        if self.worker is None:
            return False
        self.start_requested.emit(0 if channel is None else int(channel))
        return True

    def stop_channel(self, channel):
        if self._disposed or self._shutdown_requested or self._shutdown_complete:
            return False
        if self.worker is None:
            return False
        self.stop_requested.emit(0 if channel is None else int(channel))
        return True

    def disconnect_serial(self):
        if self._disposed or self._shutdown_requested or self._shutdown_complete:
            return False
        if self.worker is None or not self.thread.isRunning():
            return False
        self.disconnect_requested.emit()
        return True

    def acknowledge_batch(self, success=True, message=""):
        if self._disposed or self._shutdown_requested or self._shutdown_complete:
            return False
        if self.worker is None or not self.thread.isRunning():
            return False
        self.acknowledge_requested.emit(bool(success), str(message))
        return True

    def shutdown(self):
        if self._disposed or self._shutdown_requested or self._shutdown_complete:
            return False
        if self.worker is None or not self.thread.isRunning():
            return False
        self._shutdown_requested = True
        self.shutdown_requested.emit()
        return True

    def _worker_state(self, state):
        if state == "SHUTDOWN_BLOCKED_CONNECTED":
            # The worker retained its live transport; allow disconnect/retry.
            self._shutdown_requested = False
        elif state == "WORKER_STOPPED":
            self._shutdown_complete = True
            self.thread.quit()
