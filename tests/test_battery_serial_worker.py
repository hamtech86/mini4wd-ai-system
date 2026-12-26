import os
import time

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PyQt5.QtWidgets import QApplication
from PyQt5.QtTest import QSignalSpy

from workers.battery_serial_worker import BatterySerialWorker


_APP = QApplication.instance() or QApplication([])


class FakeTransport:
    def __init__(self):
        self.connected = False
        self.interrupted = False
        self.last_error = ""
        self.store = None
        self.read_limits = []
        self.lines = ["DATA,1,1.30,2.00", "STATUS,CH1,OK", "STATUS,CH2,OK"]
        self.commands = []
        self.stop_ok = True
        self.disconnect_ok = True
        self.disconnect_calls = 0
        self.serial = None
        self._observation_writer = None
        self._observation_pending = False
        self._serial_close_pending = False

    def set_transport_observation_store(self, store):
        self.store = store

    def connect(self):
        self.connected = True
        return True

    def start(self, channel):
        self.commands.append(("START", channel))
        return True

    def stop(self, channel=None):
        self.commands.append(("STOP", channel))
        if not self.stop_ok:
            self.last_error = "STOP command failed"
            return False
        return True

    def read_lines(self, max_lines=None):
        self.read_limits.append(max_lines)
        result = self.lines[:max_lines]
        self.lines = self.lines[max_lines:]
        return result

    def disconnect(self):
        self.disconnect_calls += 1
        if self.disconnect_ok:
            # Match BatterySerial.disconnect(): successful cleanup must
            # release retained G2 writer and serial-close state as well.
            self.connected = False
            self._observation_writer = None
            self._observation_pending = False
            self.serial = None
            self._serial_close_pending = False
            return True

        self.last_error = "STREAM_CLOSED save failed"
        return False


def make_worker():
    fake = FakeTransport()
    worker = BatterySerialWorker(
        transport_observation_store="fake-g2-store",
        transport_factory=lambda: fake,
        poll_interval_ms=100000,
        max_lines_per_batch=2,
    )
    worker.initialize()
    return worker, fake


def test_worker_default_batch_limit_bounds_stop_command_queue_delay():
    fake = FakeTransport()
    worker = BatterySerialWorker(transport_factory=lambda: fake)
    worker.connect_serial()

    worker._poll()

    assert fake.read_limits == [8]
    assert worker._batch_pending is True


def test_worker_constructs_transport_and_injects_store_on_connect():
    worker, fake = make_worker()
    states = QSignalSpy(worker.state_changed)
    connected = QSignalSpy(worker.connected_changed)

    worker.connect_serial()

    assert fake.store == "fake-g2-store"
    assert worker._connected is True
    assert states[-1][0] == "CONNECTED"
    assert connected[-1][0] is True


def test_worker_reads_bounded_batch_and_waits_for_ack():
    worker, fake = make_worker()
    worker.connect_serial()
    batches = QSignalSpy(worker.lines_received)

    worker._poll()

    assert fake.read_limits == [2]
    assert len(batches) == 1
    assert batches[0][0] == [
        "DATA,1,1.30,2.00",
        "STATUS,CH1,OK",
    ]
    assert worker._batch_pending is True

    worker._poll()
    assert fake.read_limits == [2]
    assert len(batches) == 1

    worker.acknowledge_batch()
    worker._poll()

    assert fake.read_limits == [2, 2]
    assert len(batches) == 2


def test_worker_emits_receive_timestamp_before_gui_batch():
    worker, fake = make_worker()
    worker.connect_serial()
    events = []
    worker.batch_read_at.connect(
        lambda timestamp: events.append(("timestamp", timestamp))
    )
    worker.lines_received.connect(
        lambda lines: events.append(("lines", lines))
    )

    worker._poll()

    assert [event[0] for event in events] == ["timestamp", "lines"]
    assert events[0][1] > 2**31  # monotonic_ns must not be truncated to a C++ int
    assert events[1][1] == [
        "DATA,1,1.30,2.00",
        "STATUS,CH1,OK",
    ]


def test_worker_start_is_rejected_while_gui_batch_is_pending_but_stop_is_allowed():
    worker, fake = make_worker()
    worker.connect_serial()
    worker._poll()

    assert worker._batch_pending is True
    results = QSignalSpy(worker.command_result)

    worker.start_channel(2)
    assert ("START", 2) not in fake.commands
    assert results[-1][0:3] == ["START", 2, False]
    assert "awaiting GUI acknowledgement" in results[-1][3]

    # STOP remains available as the recovery/safety command.
    worker.stop_channel(2)
    assert ("STOP", 2) in fake.commands
    assert results[-1][0:3] == ["STOP", 2, True]


def test_unexpected_read_exception_latches_interruption_and_blocks_start():
    worker, fake = make_worker()
    worker.connect_serial()

    def fail_read(max_lines=None):
        raise OSError("simulated reader failure")

    fake.read_lines = fail_read
    states = QSignalSpy(worker.state_changed)
    errors = QSignalSpy(worker.worker_error)
    results = QSignalSpy(worker.command_result)

    worker._poll()

    assert worker._interrupted_latched is True
    assert worker._timer.isActive() is False
    assert "INTERRUPTED" in [entry[0] for entry in states]
    assert errors[-1][0] == "Battery read failed: simulated reader failure"

    worker.start_channel(1)
    assert ("START", 1) not in fake.commands
    assert results[-1][0:3] == ["START", 1, False]
    assert "interruption is latched" in results[-1][3]

    worker.stop_channel(1)
    assert ("STOP", 1) in fake.commands
    assert results[-1][0:3] == ["STOP", 1, True]


def test_worker_start_stop_commands_report_results():
    worker, fake = make_worker()
    worker.connect_serial()
    results = QSignalSpy(worker.command_result)

    worker.start_channel(1)
    worker.stop_channel(2)

    assert fake.commands == [("START", 1), ("STOP", 2)]
    assert len(results) == 2
    assert results[0][0] == "START"
    assert results[0][1] == 1
    assert results[0][2] is True
    assert results[1][0] == "STOP"
    assert results[1][1] == 2
    assert results[1][2] is True


def test_worker_all_commands_map_zero_to_none():
    worker, fake = make_worker()
    worker.connect_serial()

    results = QSignalSpy(worker.command_result)
    worker.start_channel(0)
    worker.stop_channel(0)

    assert fake.commands == [
        ("START", None),
        ("STOP", None),
    ]
    assert len(results) == 2
    assert results[0][0:3] == ["START", 0, True]
    assert results[1][0:3] == ["STOP", 0, True]

    worker.disconnect_serial()
    worker.shutdown()


def test_failed_disconnect_keeps_worker_connected_for_retry():
    worker, fake = make_worker()
    worker.connect_serial()
    results = QSignalSpy(worker.disconnect_result)

    fake.disconnect_ok = False
    worker.disconnect_serial()

    assert results[-1][0] is False
    assert "STREAM_CLOSED" in results[-1][1]
    assert worker._connected is True

    fake.disconnect_ok = True
    worker.disconnect_serial()

    assert results[-1][0] is True
    assert worker._connected is False


def test_stop_failure_keeps_transport_open_and_allows_disconnect_retry():
    worker, fake = make_worker()
    worker.connect_serial()

    results = QSignalSpy(worker.disconnect_result)
    states = QSignalSpy(worker.state_changed)

    # First attempt: STOPALL fails. Serial and G2 must remain open.
    fake.stop_ok = False
    worker.disconnect_serial()

    assert fake.commands[-1] == ("STOP", None)
    assert fake.disconnect_calls == 0
    assert fake.connected is True
    assert worker._connected is True
    assert worker._disconnecting is False
    assert worker._timer.isActive() is True
    assert results[-1][0] is False
    assert "STOP command failed" in results[-1][1]
    assert states[-1][0] == "DISCONNECT_FAILED"

    # Retry: STOPALL succeeds, then disconnect is allowed.
    fake.stop_ok = True
    worker.disconnect_serial()

    assert fake.disconnect_calls == 1
    assert fake.connected is False
    assert worker._connected is False
    assert results[-1][0] is True
    assert states[-1][0] == "DISCONNECTED"
    assert worker._timer.isActive() is False

    worker.shutdown()


def test_worker_reports_interrupt_after_read():
    worker, fake = make_worker()
    worker.connect_serial()
    states = QSignalSpy(worker.state_changed)
    errors = QSignalSpy(worker.worker_error)

    fake.lines = []
    fake.interrupted = True
    fake.last_error = "serial read interrupted"
    worker._poll()

    assert "INTERRUPTED" in [entry[0] for entry in states]
    assert len(errors) >= 1
    assert errors[-1][0] == "serial read interrupted"


def test_worker_connect_runs_in_qthread():
    from PyQt5.QtCore import QThread, Qt, pyqtSignal, QObject, QEventLoop, QTimer

    class ThreadProbeTransport(FakeTransport):
        def connect(self):
            self.connect_thread = QThread.currentThread()
            return super().connect()

    class TestInvoker(QObject):
        invoke_connect = pyqtSignal()

    fake = ThreadProbeTransport()
    worker = BatterySerialWorker(
        transport_factory=lambda: fake,
        poll_interval_ms=100000,
    )
    thread = QThread()
    invoker = TestInvoker()
    loop = QEventLoop()

    worker.moveToThread(thread)

    # Match production bridge lifecycle: destroy the worker in its
    # owning thread when that thread finishes.
    thread.finished.connect(worker.deleteLater)

    invoker.invoke_connect.connect(
        worker.connect_serial,
        Qt.QueuedConnection,
    )

    worker.state_changed.connect(
        lambda state: loop.quit() if state == "CONNECTED" else None
    )

    thread.started.connect(invoker.invoke_connect)
    thread.start()

    QTimer.singleShot(3000, loop.quit)
    loop.exec()

    thread.quit()
    assert thread.wait(3000), "Worker thread did not finish"
    assert hasattr(fake, "connect_thread"), "Worker connect was not invoked"
    assert fake.connect_thread != QThread.currentThread()


def test_worker_reconnect_restarts_poll_timer():
    worker, fake = make_worker()

    worker.connect_serial()
    assert worker._timer.isActive()

    worker.disconnect_serial()
    assert worker._timer.isActive() is False

    worker.connect_serial()
    assert worker._timer.isActive() is True
    assert worker._connected is True

    worker.shutdown()


def test_failed_connect_retains_transport_for_g2_recovery_retry():
    class FailOnceTransport(FakeTransport):
        def __init__(self):
            super().__init__()
            self.connect_calls = 0

        def connect(self):
            self.connect_calls += 1
            if self.connect_calls == 1:
                self.last_error = "STREAM_OPENED pending"
                return False
            self.connected = True
            return True

    fake = FailOnceTransport()
    factory_calls = []

    def factory():
        factory_calls.append(True)
        return fake

    worker = BatterySerialWorker(
        transport_observation_store="fake-g2-store",
        transport_factory=factory,
        poll_interval_ms=100000,
    )
    worker.initialize()

    worker.connect_serial()
    assert worker._connected is False
    assert worker._transport is fake

    worker.connect_serial()
    assert worker._connected is True
    assert worker._transport is fake
    assert fake.connect_calls == 2
    assert len(factory_calls) == 1


def test_shutdown_is_blocked_until_disconnect_succeeds():
    worker, fake = make_worker()
    worker.connect_serial()

    errors = QSignalSpy(worker.worker_error)
    states = QSignalSpy(worker.state_changed)

    worker.shutdown()

    assert worker._connected is True
    assert worker._stopping is False
    assert worker._timer.isActive() is True
    assert states[-1][0] == "SHUTDOWN_BLOCKED_CONNECTED"
    assert "disconnect must succeed first" in errors[-1][0]

    worker.disconnect_serial()
    assert worker._connected is False

    worker.shutdown()
    assert worker._stopping is True
    assert worker._timer.isActive() is False
    assert states[-1][0] == "WORKER_STOPPED"

def test_worker_rejects_start_while_disconnect_is_pending():
    worker, fake = make_worker()
    worker.connect_serial()
    results = QSignalSpy(worker.command_result)
    worker._disconnecting = True

    worker.start_channel(1)

    assert fake.commands == []
    assert len(results) == 1
    assert results[-1][0] == "START"
    assert results[-1][1] == 1
    assert results[-1][2] is False
    assert "disconnect is pending" in results[-1][3]


def test_worker_rejects_stop_while_disconnect_is_pending():
    worker, fake = make_worker()
    worker.connect_serial()
    results = QSignalSpy(worker.command_result)
    worker._disconnecting = True

    worker.stop_channel(2)

    assert fake.commands == []
    assert len(results) == 1
    assert results[-1][0] == "STOP"
    assert results[-1][1] == 2
    assert results[-1][2] is False
    assert "disconnect is pending" in results[-1][3]


def test_worker_rejects_start_while_stopping():
    worker, fake = make_worker()
    worker.connect_serial()
    results = QSignalSpy(worker.command_result)
    worker._stopping = True

    worker.start_channel(1)

    assert fake.commands == []
    assert len(results) == 1
    assert results[-1][0] == "START"
    assert results[-1][1] == 1
    assert results[-1][2] is False
    assert "worker is stopping" in results[-1][3]



def test_disconnect_after_failed_connect_retries_pending_g2_writer():
    class PendingWriterTransport(FakeTransport):
        def __init__(self):
            super().__init__()
            self.writer_pending = True
            self._observation_writer = object()
            self._observation_pending = True
            self.disconnect_ok = False

        def connect(self):
            self.connected = False
            self.last_error = "STREAM_OPENED pending"
            return False

        def disconnect(self):
            self.disconnect_calls += 1
            if not self.disconnect_ok:
                self.last_error = "STREAM_CLOSED save failed"
                return False
            self.writer_pending = False
            self._observation_writer = None
            self._observation_pending = False
            self.connected = False
            return True

    fake = PendingWriterTransport()
    worker = BatterySerialWorker(
        transport_observation_store="fake-g2-store",
        transport_factory=lambda: fake,
        poll_interval_ms=100000,
    )
    worker.initialize()

    worker.connect_serial()
    assert worker._connected is False
    assert worker._transport is fake
    assert fake.writer_pending is True

    results = QSignalSpy(worker.disconnect_result)
    worker.disconnect_serial()

    assert fake.disconnect_calls == 1
    assert results[-1][0] is False
    assert fake.writer_pending is True
    assert worker._transport is fake

    fake.disconnect_ok = True
    worker.disconnect_serial()

    assert fake.disconnect_calls == 2
    assert results[-1][0] is True
    assert fake.writer_pending is False
    assert worker._connected is False
    assert worker._disconnecting is False



def test_disconnect_retry_skips_stop_after_serial_close_failure():
    worker, fake = make_worker()
    worker.connect_serial()

    fake._serial_close_pending = True
    results = QSignalSpy(worker.disconnect_result)
    stop_count_before = len(fake.commands)

    worker.disconnect_serial()

    assert results[-1][0] is True
    assert worker._connected is False
    assert fake.disconnect_calls == 1
    assert len(fake.commands) == stop_count_before


def test_worker_preserves_received_batch_when_interruption_occurs_same_poll():
    worker, fake = make_worker()
    worker.connect_serial()

    batches = QSignalSpy(worker.lines_received)
    states = QSignalSpy(worker.state_changed)
    errors = QSignalSpy(worker.worker_error)

    # The same read returns valid data and reports a serial interruption.
    fake.interrupted = True
    fake.last_error = "serial disconnected after receiving data"

    worker._poll()

    assert len(batches) == 1
    assert batches[0][0] == [
        "DATA,1,1.30,2.00",
        "STATUS,CH1,OK",
    ]
    assert worker._batch_pending is True
    assert worker._interrupted_latched is True
    assert worker._timer.isActive() is False
    assert "INTERRUPTED" not in [entry[0] for entry in states]
    assert len(errors) == 0

    # Interruption is published only after the GUI acknowledges the batch.
    worker.acknowledge_batch(True, "")
    assert worker._batch_pending is False
    assert "INTERRUPTED" in [entry[0] for entry in states]
    assert errors[-1][0] == "serial disconnected after receiving data"

    # ACK must not resume reads after the interruption latch is set.
    worker._poll()

    assert fake.read_limits == [2]
    assert len(batches) == 1
    assert fake.lines == ["STATUS,CH2,OK"]


def test_disconnect_waits_for_batch_ack_before_stop_or_transport_close():
    worker, fake = make_worker()
    worker.connect_serial()

    worker._poll()
    assert worker._batch_pending is True

    states = QSignalSpy(worker.state_changed)
    disconnects = QSignalSpy(worker.disconnect_result)
    stop_count_before = len(fake.commands)

    worker.disconnect_serial()

    assert worker._disconnect_requested is True
    assert worker._disconnecting is True
    assert worker._timer.isActive() is False
    assert len(fake.commands) == stop_count_before
    assert fake.disconnect_calls == 0
    assert len(disconnects) == 0
    assert "DISCONNECT_WAITING_BATCH_ACK" in [entry[0] for entry in states]

    worker.acknowledge_batch(True, "")

    assert worker._batch_pending is False
    assert worker._disconnect_requested is False
    assert worker._connected is False
    assert fake.connected is False
    assert fake.disconnect_calls == 1
    assert ("STOP", None) in fake.commands
    assert disconnects[-1][0] is True


def test_negative_batch_ack_runs_deferred_disconnect_and_keeps_failure_latched():
    worker, fake = make_worker()
    worker.connect_serial()
    worker._poll()

    states = QSignalSpy(worker.state_changed)
    errors = QSignalSpy(worker.worker_error)
    disconnects = QSignalSpy(worker.disconnect_result)

    worker.disconnect_serial()
    assert fake.disconnect_calls == 0
    assert len(disconnects) == 0

    worker.acknowledge_batch(False, "GUI batch failed")

    assert worker._batch_pending is False
    # Disconnect success clears the interruption latch so a later
    # explicit reconnect can proceed; the processing-failure diagnosis
    # remains recorded until connect_serial() resets it.
    assert worker._batch_processing_failed is True
    assert worker._interrupted_latched is False
    assert worker._disconnect_requested is False
    assert worker._connected is False
    assert fake.disconnect_calls == 1
    assert disconnects[-1][0] is True
    assert "BATCH_PROCESSING_FAILED" in [entry[0] for entry in states]
    assert errors[0][0] == "GUI batch failed"


def test_worker_negative_batch_ack_latches_failure_and_allows_disconnect():
    worker, fake = make_worker()
    worker.connect_serial()
    states = QSignalSpy(worker.state_changed)
    errors = QSignalSpy(worker.worker_error)
    disconnects = QSignalSpy(worker.disconnect_result)

    worker._poll()
    assert worker._batch_pending is True

    worker.acknowledge_batch(False, "GUI processing failed")

    assert worker._batch_pending is False
    assert worker._batch_processing_failed is True
    assert worker._interrupted_latched is True
    assert worker._timer.isActive() is False
    assert "BATCH_PROCESSING_FAILED" in [entry[0] for entry in states]
    assert errors[-1][0] == "GUI processing failed"

    command_results = QSignalSpy(worker.command_result)
    worker.start_channel(1)
    assert not any(command[0] == "START" for command in fake.commands)
    assert command_results[-1][0:3] == ["START", 1, False]
    assert "processing failure" in command_results[-1][3].lower()

    # Recovery STOP remains permitted while the failure latch is active.
    worker.stop_channel(1)
    assert ("STOP", 1) in fake.commands
    assert command_results[-1][0:3] == ["STOP", 1, True]

    worker.disconnect_serial()

    assert disconnects[-1][0] is True
    assert worker._connected is False
    assert fake.connected is False
    assert ("STOP", None) in fake.commands


def test_shutdown_is_blocked_when_failed_connect_retains_g2_writer():
    class PendingWriterTransport(FakeTransport):
        def connect(self):
            self._observation_writer = object()
            self._observation_pending = True
            self.last_error = "STREAM_OPENED pending"
            return False

        def disconnect(self):
            self.disconnect_calls += 1
            if not self.disconnect_ok:
                self.last_error = "STREAM_CLOSED save failed"
                return False
            self._observation_writer = None
            self._observation_pending = False
            self.connected = False
            return True

    fake = PendingWriterTransport()
    worker = BatterySerialWorker(
        transport_observation_store="fake-g2-store",
        transport_factory=lambda: fake,
        poll_interval_ms=100000,
    )
    worker.initialize()
    states = QSignalSpy(worker.state_changed)
    errors = QSignalSpy(worker.worker_error)

    worker.connect_serial()
    assert worker._connected is False
    assert worker._transport is fake

    worker.shutdown()
    assert worker._stopping is False
    assert states[-1][0] == "SHUTDOWN_BLOCKED_CONNECTED"
    assert "retained serial/G2 resources" in errors[-1][0]

    # A failed explicit cleanup must continue to block shutdown.
    fake.disconnect_ok = False
    results = QSignalSpy(worker.disconnect_result)
    worker.disconnect_serial()
    assert results[-1][0] is False
    worker.shutdown()
    assert worker._stopping is False

    # Only a confirmed cleanup permits worker shutdown.
    fake.disconnect_ok = True
    worker.disconnect_serial()
    assert results[-1][0] is True
    assert fake._observation_writer is None
    assert fake._observation_pending is False

    worker.shutdown()
    assert worker._stopping is True
    assert states[-1][0] == "WORKER_STOPPED"


def test_shutdown_is_blocked_when_physical_serial_close_is_pending():
    worker, fake = make_worker()
    worker.connect_serial()

    # Isolate the retained physical handle from the worker's local flag.
    worker._connected = False
    fake.connected = False
    fake.serial = object()
    fake._serial_close_pending = True
    states = QSignalSpy(worker.state_changed)

    worker.shutdown()

    assert worker._stopping is False
    assert states[-1][0] == "SHUTDOWN_BLOCKED_CONNECTED"

    # Simulate confirmed physical close after an explicit retry.
    fake.serial = None
    fake._serial_close_pending = False
    worker.shutdown()

    assert worker._stopping is True
    assert states[-1][0] == "WORKER_STOPPED"


def test_connect_exception_retains_transport_for_explicit_cleanup_and_shutdown():
    class RaisingConnectTransport(FakeTransport):
        def connect(self):
            self._observation_writer = object()
            self._observation_pending = True
            self.last_error = "connect raised after opening G2 writer"
            raise RuntimeError(self.last_error)

    fake = RaisingConnectTransport()
    worker = BatterySerialWorker(
        transport_observation_store="fake-g2-store",
        transport_factory=lambda: fake,
        poll_interval_ms=100000,
    )
    worker.initialize()

    states = QSignalSpy(worker.state_changed)
    errors = QSignalSpy(worker.worker_error)
    disconnects = QSignalSpy(worker.disconnect_result)

    worker.connect_serial()

    assert worker._connected is False
    assert worker._transport is fake
    assert states[-1][0] == "CONNECTION_FAILED"
    assert "connect raised after opening G2 writer" in errors[-1][0]
    assert fake._observation_pending is True

    worker.shutdown()
    assert worker._stopping is False

    worker.disconnect_serial()

    assert disconnects[-1][0] is True
    assert fake._observation_writer is None
    assert fake._observation_pending is False
    assert worker._transport is fake

    worker.shutdown()
    assert worker._stopping is True
    assert states[-1][0] == "WORKER_STOPPED"


def test_disconnect_exception_can_retry_and_then_shutdown():
    class RaiseOnceDisconnectTransport(FakeTransport):
        def __init__(self):
            super().__init__()
            self.raise_disconnect_once = True

        def disconnect(self):
            if self.raise_disconnect_once:
                self.raise_disconnect_once = False
                raise RuntimeError("injected disconnect exception")
            return super().disconnect()

    fake = RaiseOnceDisconnectTransport()
    worker = BatterySerialWorker(
        transport_observation_store="fake-g2-store",
        transport_factory=lambda: fake,
        poll_interval_ms=100000,
    )
    worker.initialize()
    worker.connect_serial()

    results = QSignalSpy(worker.disconnect_result)
    states = QSignalSpy(worker.state_changed)
    errors = QSignalSpy(worker.worker_error)

    worker.disconnect_serial()

    assert results[-1][0] is False
    assert "injected disconnect exception" in results[-1][1]
    assert worker._connected is True
    assert worker._disconnecting is True
    assert fake.connected is True
    assert states[-1][0] == "DISCONNECT_FAILED"

    worker.disconnect_serial()

    assert results[-1][0] is True
    assert worker._connected is False
    assert fake.connected is False
    assert states[-1][0] == "DISCONNECTED"

    worker.shutdown()
    assert worker._stopping is True
    assert states[-1][0] == "WORKER_STOPPED"



def test_failed_connect_preserves_worker_failure_latches_until_successful_retry():
    class FailOnceTransport(FakeTransport):
        def __init__(self):
            super().__init__()
            self.connect_calls = 0

        def connect(self):
            self.connect_calls += 1
            if self.connect_calls == 1:
                self.last_error = "STREAM_OPENED pending"
                return False
            self.connected = True
            return True

    fake = FailOnceTransport()
    worker = BatterySerialWorker(
        transport_observation_store="fake-g2-store",
        transport_factory=lambda: fake,
        poll_interval_ms=100000,
    )
    worker.initialize()

    worker._interrupted_latched = True
    worker._pending_interruption_message = "previous interruption"
    worker._batch_processing_failed = True

    try:
        worker.connect_serial()

        assert worker._connected is False
        assert worker._interrupted_latched is True
        assert worker._pending_interruption_message == "previous interruption"
        assert worker._batch_processing_failed is True

        worker.connect_serial()

        assert worker._connected is True
        assert worker._interrupted_latched is False
        assert worker._pending_interruption_message is None
        assert worker._batch_processing_failed is False
    finally:
        worker.disconnect_serial()
        worker.shutdown()


def test_connect_exception_preserves_worker_failure_latches():
    class RaisingTransport(FakeTransport):
        def connect(self):
            raise RuntimeError("injected connect exception")

    fake = RaisingTransport()
    worker = BatterySerialWorker(
        transport_observation_store="fake-g2-store",
        transport_factory=lambda: fake,
        poll_interval_ms=100000,
    )
    worker.initialize()

    worker._interrupted_latched = True
    worker._pending_interruption_message = "previous interruption"
    worker._batch_processing_failed = True

    try:
        worker.connect_serial()

        assert worker._connected is False
        assert worker._interrupted_latched is True
        assert worker._pending_interruption_message == "previous interruption"
        assert worker._batch_processing_failed is True
    finally:
        worker.disconnect_serial()
        worker.shutdown()



def test_worker_emits_g2_metrics_at_low_rate_even_while_batch_ack_is_pending():
    worker, fake = make_worker()
    snapshot = object()
    fake.observation_metrics = lambda: snapshot
    worker._connected = True
    worker._transport = fake
    worker._batch_pending = True
    worker._last_metrics_emit = 0.0
    metrics = QSignalSpy(worker.metrics_updated)

    worker._poll()

    assert len(metrics) == 1
    assert metrics[0][0] is snapshot

    # A second poll in the same five-second window must not flood the GUI log.
    worker._poll()
    assert len(metrics) == 1



def test_worker_emits_final_metrics_when_transport_interrupts():
    worker, fake = make_worker()
    snapshot = object()
    fake.observation_metrics = lambda: snapshot
    fake.interrupted = True
    worker._connected = True
    worker._transport = fake
    worker._last_metrics_emit = time.monotonic()
    metrics = QSignalSpy(worker.metrics_updated)

    worker._poll()

    assert len(metrics) == 1
    assert metrics[0][0] is snapshot
    assert worker._interrupted_latched is True
