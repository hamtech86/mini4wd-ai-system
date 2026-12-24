import time

import pytest
import os

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PyQt5.QtCore import QCoreApplication
from PyQt5.QtCore import QObject
from PyQt5.QtTest import QSignalSpy

import workers.battery_serial_bridge as bridge_module
from workers.battery_serial_worker import BatterySerialWorker


_APP = QCoreApplication.instance() or QCoreApplication([])


class FakeTransport:
    def __init__(self):
        self.connected = False
        self.interrupted = False
        self.last_error = ""
        self.connect_ok = True
        self.stop_ok = True
        self.disconnect_ok = True
        self.disconnect_calls = 0

    def set_transport_observation_store(self, store):
        self.store = store

    def connect(self):
        if not self.connect_ok:
            self.last_error = "STREAM_OPENED failed"
            return False
        self.connected = True
        return True

    def stop(self, channel=None):
        if not self.stop_ok:
            self.last_error = "STOP command failed"
            return False
        return True

    def disconnect(self):
        self.disconnect_calls += 1
        if not self.disconnect_ok:
            self.last_error = "STREAM_CLOSED save failed"
            return False
        self.connected = False
        return True

    def read_lines(self, max_lines=None):
        return []


def wait_for_spy(spy, predicate, timeout_ms=4000):
    deadline = time.monotonic() + timeout_ms / 1000
    while not predicate():
        remaining = int((deadline - time.monotonic()) * 1000)
        if remaining <= 0 or not spy.wait(remaining):
            break
    return predicate()


def make_bridge(monkeypatch, fake, parent=None):
    def worker_factory(transport_observation_store=None):
        return BatterySerialWorker(
            transport_observation_store=transport_observation_store,
            transport_factory=lambda: fake,
            poll_interval_ms=100000,
        )

    monkeypatch.setattr(
        bridge_module, "BatterySerialWorker", worker_factory
    )
    return bridge_module.BatterySerialBridge(
        transport_observation_store="fake-g2-store",
        parent=parent,
    )


def finish_bridge(bridge, fake):
    # Test cleanup must never leave a live QThread behind.
    fake.stop_ok = True
    fake.disconnect_ok = True

    if bridge.thread.isRunning():
        disconnected = QSignalSpy(bridge.disconnect_result)
        bridge.disconnect_serial()
        assert wait_for_spy(disconnected, lambda: len(disconnected) > 0)

        finished = QSignalSpy(bridge.thread_finished)
        bridge.shutdown()
        assert wait_for_spy(finished, lambda: len(finished) > 0)

    assert bridge.thread.wait(3000)


def test_bridge_starts_thread_only_when_connect_is_requested(monkeypatch):
    fake = FakeTransport()
    bridge = make_bridge(monkeypatch, fake)

    try:
        assert bridge.thread.isRunning() is False
        assert bridge._thread_started is False

        connected = QSignalSpy(bridge.connected_changed)
        bridge.connect_serial()

        assert wait_for_spy(
            connected, lambda: len(connected) > 0
        )
        assert connected[-1][0] is True
        assert bridge.thread.isRunning() is True
        assert bridge._thread_started is True
    finally:
        finish_bridge(bridge, fake)


def test_bridge_connect_failure_can_disconnect_and_stop_thread(monkeypatch):
    fake = FakeTransport()
    fake.connect_ok = False
    bridge = make_bridge(monkeypatch, fake)

    try:
        states = QSignalSpy(bridge.state_changed)
        disconnected = QSignalSpy(bridge.disconnect_result)
        finished = QSignalSpy(bridge.thread_finished)

        bridge.connect_serial()
        assert wait_for_spy(
            states,
            lambda: any(item[0] == "CONNECTION_FAILED" for item in states),
        )

        assert bridge.thread.isRunning()
        assert fake.connected is False

        bridge.disconnect_serial()
        assert wait_for_spy(disconnected, lambda: len(disconnected) > 0)
        assert disconnected[-1][0] is True

        bridge.shutdown()
        assert wait_for_spy(finished, lambda: len(finished) > 0)
        assert bridge.thread.wait(3000)
        assert bridge.thread.isRunning() is False
        assert bridge._shutdown_complete is True
        assert bridge.start_channel(1) is False
        assert bridge.stop_channel(1) is False
        assert bridge.disconnect_serial() is False
        assert bridge.acknowledge_batch() is False
        assert bridge.shutdown() is False
        with pytest.raises(RuntimeError):
            bridge.connect_serial()
    finally:
        finish_bridge(bridge, fake)


@pytest.mark.parametrize(
    "failure_kind",
    ["stop", "g2_disconnect"],
)
def test_bridge_retains_thread_after_disconnect_failure_and_retries(
    monkeypatch, failure_kind
):
    fake = FakeTransport()
    bridge = make_bridge(monkeypatch, fake)

    try:
        connected = QSignalSpy(bridge.connected_changed)
        bridge.connect_serial()
        assert wait_for_spy(connected, lambda: len(connected) > 0)
        assert connected[-1][0] is True

        if failure_kind == "stop":
            fake.stop_ok = False
        else:
            fake.disconnect_ok = False

        results = QSignalSpy(bridge.disconnect_result)
        bridge.disconnect_serial()

        assert wait_for_spy(results, lambda: len(results) > 0)
        assert results[-1][0] is False
        assert bridge.thread.isRunning() is True
        assert fake.connected is True

        fake.stop_ok = True
        fake.disconnect_ok = True

        bridge.disconnect_serial()
        assert wait_for_spy(
            results, lambda: len(results) >= 2
        )
        assert results[-1][0] is True
        assert fake.connected is False

        finished = QSignalSpy(bridge.thread_finished)
        bridge.shutdown()
        assert wait_for_spy(finished, lambda: len(finished) > 0)
        assert bridge.thread.wait(3000)
        assert bridge.thread.isRunning() is False
    finally:
        finish_bridge(bridge, fake)

def test_unstarted_bridge_disposes_worker_and_thread(monkeypatch):
    from PyQt5 import sip

    fake = FakeTransport()
    parent = QObject()
    bridge = make_bridge(monkeypatch, fake, parent=parent)

    assert bridge.thread.isRunning() is False
    assert bridge._thread_started is False

    worker = bridge.worker
    thread = bridge.thread

    assert bridge.dispose_unstarted_worker() is True
    assert bridge.worker is None
    assert sip.isdeleted(worker) is True
    assert bridge.thread.isRunning() is False
    assert bridge.dispose_unstarted_worker() is True
    assert bridge.start_channel(1) is False
    assert bridge.stop_channel(1) is False
    assert bridge.disconnect_serial() is False
    assert bridge.acknowledge_batch() is False
    assert bridge.shutdown() is False
    with pytest.raises(RuntimeError):
        bridge.connect_serial()

    # Match production ownership: MainWindow owns Bridge, Bridge owns QThread.
    sip.delete(parent)

    assert sip.isdeleted(parent) is True
    assert sip.isdeleted(bridge) is True
    assert sip.isdeleted(thread) is True

    del worker
    del thread
    del bridge
    del parent


def test_shutdown_blocked_connected_can_retry_after_disconnect(monkeypatch):
    fake = FakeTransport()
    bridge = make_bridge(monkeypatch, fake)

    try:
        connected = QSignalSpy(bridge.connected_changed)
        states = QSignalSpy(bridge.state_changed)
        disconnected = QSignalSpy(bridge.disconnect_result)
        finished = QSignalSpy(bridge.thread_finished)

        bridge.connect_serial()
        assert wait_for_spy(connected, lambda: len(connected) > 0)
        assert connected[-1][0] is True

        assert bridge.shutdown() is True
        assert wait_for_spy(
            states,
            lambda: any(
                item[0] == "SHUTDOWN_BLOCKED_CONNECTED" for item in states
            ),
        )
        assert wait_for_spy(
            states,
            lambda: (
                any(
                    item[0] == "SHUTDOWN_BLOCKED_CONNECTED"
                    for item in states
                )
                and bridge._shutdown_requested is False
            ),
        )
        assert bridge.thread.isRunning() is True
        assert fake.connected is True

        assert bridge.disconnect_serial() is True
        assert wait_for_spy(disconnected, lambda: len(disconnected) > 0)
        assert disconnected[-1][0] is True

        assert bridge.shutdown() is True
        assert wait_for_spy(finished, lambda: len(finished) > 0)
        assert bridge.thread.wait(3000)
        assert bridge._shutdown_complete is True
    finally:
        finish_bridge(bridge, fake)


def test_worker_initialize_precedes_connect_and_timer_uses_worker_thread(
    monkeypatch,
):
    from PyQt5.QtCore import QThread

    fake = FakeTransport()
    bridge = make_bridge(monkeypatch, fake)

    try:
        states = QSignalSpy(bridge.state_changed)
        connected = QSignalSpy(bridge.connected_changed)

        original_connect = fake.connect
        observed = {}

        def checked_connect():
            worker = bridge.worker
            observed["timer_exists"] = worker._timer is not None
            observed["timer_thread"] = (
                worker._timer.thread() if worker._timer is not None else None
            )
            observed["current_thread"] = QThread.currentThread()
            return original_connect()

        fake.connect = checked_connect

        bridge.connect_serial()

        assert wait_for_spy(
            connected, lambda: len(connected) > 0
        )
        assert connected[-1][0] is True
        assert any(item[0] == "WORKER_READY" for item in states)
        assert observed["timer_exists"] is True
        assert observed["timer_thread"] == bridge.thread
        assert observed["current_thread"] == bridge.thread

    finally:
        finish_bridge(bridge, fake)
