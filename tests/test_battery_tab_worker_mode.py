import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtWidgets import QApplication, QMessageBox

from raw_log_library import RawLogLibrary
from ui.battery_tab_ui import BatteryTab


def qapp():
    return QApplication.instance() or QApplication([])


class FakeWorkerBridge:
    def __init__(self, *, start_accepted=True, stop_accepted=True):
        self.start_accepted = start_accepted
        self.stop_accepted = stop_accepted
        self.calls = []

    def start_channel(self, channel):
        self.calls.append(("START", channel))
        return self.start_accepted

    def stop_channel(self, channel):
        self.calls.append(("STOP", channel))
        return self.stop_accepted

    def acknowledge_batch(self, success=True, message=""):
        self.calls.append(("ACK", bool(success), str(message)))
        return True


def make_tab(tmp_path, bridge):
    tab = BatteryTab(
        db_path=None,
        transport=None,
        database_available=False,
        raw_log_library=RawLogLibrary(tmp_path / "raw_logs"),
        worker_bridge=bridge,
    )
    tab.ch1_instance.setCurrentIndex(1)
    tab.set_connected(True)
    return tab


def silence_warning(monkeypatch):
    monkeypatch.setattr(
        QMessageBox,
        "warning",
        staticmethod(lambda *args, **kwargs: None),
    )


def test_worker_interruption_preserves_completed_channel_status(
    tmp_path, monkeypatch
):
    app = qapp()
    silence_warning(monkeypatch)
    bridge = FakeWorkerBridge()
    tab = make_tab(tmp_path, bridge)

    try:
        tab._status(1, "COMPLETE")
        tab._status(2, "RUN")

        assert tab.completed[1] is True
        assert tab.completed[2] is False

        tab.handle_worker_interruption("simulated serial interruption")

        assert tab.latest_status[1] == "COMPLETE"
        assert tab.status_labels["CH1"].text() == "CH1: COMPLETE"
        assert "COMPLETE" in tab.result_labels["CH1"].text()
        assert tab.completed[1] is True

        assert tab.latest_status[2] == "ERROR"
        assert tab.status_labels["CH2"].text() == "CH2: SERIAL INTERRUPTED"
        assert "SERIAL INTERRUPTED" in tab.result_labels["CH2"].text()
        assert tab.completed[2] is False
        assert tab.status_labels["ALL"].text() == (
            "ALL: SERIAL INTERRUPTED / DISCONNECT REQUIRED"
        )
    finally:
        tab.close()


def test_worker_start_rejection_restores_channel_state(tmp_path, monkeypatch):
    app = qapp()
    silence_warning(monkeypatch)
    bridge = FakeWorkerBridge(start_accepted=False)
    tab = make_tab(tmp_path, bridge)

    try:
        tab.start_channel(1)

        assert bridge.calls == [("START", 1)]
        assert tab._pending_start_targets is None
        assert tab.latest_status[1] == "ERROR"
        assert tab.status_labels["CH1"].text() == "CH1: ERROR"
        assert tab.measurement_anonymous[1] is False
        assert tab.measurement_instance_id[1] is None
        assert tab.ch1_instance.isEnabled()
        assert tab.ch1_start.isEnabled()
        assert not tab._capture_active[1]
    finally:
        tab.close()


def test_worker_stop_immediate_rejection_restores_previous_status(
    tmp_path, monkeypatch
):
    app = qapp()
    silence_warning(monkeypatch)
    bridge = FakeWorkerBridge(stop_accepted=False)
    tab = make_tab(tmp_path, bridge)

    try:
        tab._status(1, "RUN")
        tab.stop_channel(1)

        assert bridge.calls == [("STOP", 1)]
        assert tab._pending_stop_targets is None
        assert tab._pending_stop_previous_status is None
        assert tab.latest_status[1] == "RUN"
        assert tab.status_labels["CH1"].text() == "CH1: RUN"
        assert tab.status_labels["ALL"].text() == "ALL: RUN / IDLE"
        assert tab.ch1_stop.isEnabled()
    finally:
        tab.close()


def test_worker_stop_async_failure_restores_previous_status(
    tmp_path, monkeypatch
):
    app = qapp()
    silence_warning(monkeypatch)
    bridge = FakeWorkerBridge(stop_accepted=True)
    tab = make_tab(tmp_path, bridge)

    try:
        tab._status(1, "RUN")
        tab.stop_channel(1)

        assert bridge.calls == [("STOP", 1)]
        assert tab.latest_status[1] == "STOPPING"
        assert tab._pending_stop_targets == (1,)

        tab.handle_worker_command_result(
            "STOP", 1, False, "simulated worker STOP failure"
        )

        assert tab._pending_stop_targets is None
        assert tab._pending_stop_previous_status is None
        assert tab.latest_status[1] == "RUN"
        assert tab.status_labels["CH1"].text() == "CH1: RUN"
        assert tab.status_labels["ALL"].text() == "ALL: RUN / IDLE"
        assert tab.ch1_stop.isEnabled()
    finally:
        tab.close()



def test_worker_allows_independent_start_requests_on_ch1_and_ch2(
    tmp_path, monkeypatch
):
    app = qapp()
    silence_warning(monkeypatch)
    bridge = FakeWorkerBridge()
    tab = make_tab(tmp_path, bridge)

    try:
        tab.ch2_instance.setCurrentIndex(1)

        tab.start_channel(1)
        tab.start_channel(2)

        assert bridge.calls == [("START", 1), ("START", 2)]
        assert tab._pending_start_requests == {
            1: (1,),
            2: (2,),
        }

        # Resolve CH1 only; CH2 must remain pending.
        tab.handle_worker_command_result("START", 1, True, "")
        assert tab._pending_start_requests == {2: (2,)}
        assert tab._pending_start_targets == (2,)
    finally:
        tab.close()


def test_worker_blocks_only_overlapping_start_stop_requests(
    tmp_path, monkeypatch
):
    app = qapp()
    silence_warning(monkeypatch)
    bridge = FakeWorkerBridge()
    tab = make_tab(tmp_path, bridge)

    try:
        tab.ch2_instance.setCurrentIndex(1)

        tab.start_channel(1)
        tab.stop_channel(1)  # Conflicts with pending CH1 START.
        tab.stop_channel(2)  # Independent CH2 operation is allowed.

        assert bridge.calls == [("START", 1), ("STOP", 2)]
        assert tab._pending_start_requests == {1: (1,)}
        assert 2 in tab._pending_stop_requests

        # ALL overlaps both channels and must be rejected while either is pending.
        tab.start_channel(None)
        assert bridge.calls == [("START", 1), ("STOP", 2)]
    finally:
        tab.close()


def test_worker_batch_rawlog_preserves_lines_after_terminal_status(
    tmp_path, monkeypatch
):
    app = qapp()
    silence_warning(monkeypatch)
    bridge = FakeWorkerBridge()
    tab = make_tab(tmp_path, bridge)

    try:
        tab.start_channel(1)
        assert bridge.calls == [("START", 1)]
        assert tab._capture_active[1] is False

        # Capture begins only after asynchronous START success.
        tab.handle_worker_command_result("START", 1, True, "")
        assert tab._capture_active[1] is True
        assert tab.measurement_anonymous[1] is True

        batch = [
            "STATUS,COMPLETE,IDLE\n",
            "TAIL,AFTER_TERMINAL_STATUS\n",
        ]
        tab.handle_worker_lines(batch)

        log_id = tab.local_raw_log_ids[1]
        assert log_id
        assert tab.raw_log_library.read_raw(log_id) == "".join(batch)
        assert tab.latest_status[1] == "COMPLETE"
        assert bridge.calls[-1] == ("ACK", True, "")
    finally:
        tab.close()


def test_worker_batch_processing_failure_sends_negative_ack(
    tmp_path, monkeypatch
):
    app = qapp()
    silence_warning(monkeypatch)
    bridge = FakeWorkerBridge()
    tab = make_tab(tmp_path, bridge)

    def fail_capture(_lines):
        raise RuntimeError("simulated RawLog capture failure")

    try:
        monkeypatch.setattr(tab, "_capture_worker_batch_raw", fail_capture)
        tab.handle_worker_lines(["STATUS,COMPLETE,IDLE\n"])

        assert bridge.calls[-1] == (
            "ACK", False, "simulated RawLog capture failure"
        )
        assert tab.latest_status[1] == "ERROR"
        assert "GUI PROCESSING FAILED" in tab.status_labels["ALL"].text()
        assert tab._batch_processing_failed is True
        assert not tab.ch1_start.isEnabled()
        assert not tab.ch2_start.isEnabled()
        assert not tab.all_start.isEnabled()

        # Direct invocation must be rejected too, not only the disabled UI button.
        tab.start_channel(1)
        assert not any(call[0] == "START" for call in bridge.calls)

        # Disconnect alone does not clear the failure latch.
        tab.set_connected(False)
        assert tab._batch_processing_failed is True

        # set_connected(True) represents the successful Worker connect signal.
        tab.set_connected(True)
        assert tab._batch_processing_failed is False
        assert tab.ch1_start.isEnabled()
    finally:
        tab.close()


def test_worker_batch_counts_rejected_v1_frames_and_keeps_valid_channel_data(
    tmp_path, monkeypatch
):
    app = qapp()
    silence_warning(monkeypatch)
    bridge = FakeWorkerBridge()
    tab = make_tab(tmp_path, bridge)

    try:
        legacy = "DATA,BATTERY_DISCHARGER,0,0,0,STOP\\n"
        valid_ch2 = (
            "DATA,BATTERY_DISCHARGER_V1,CH2,250,1.250,1.100,0,200,0,RUN\\n"
        )
        tab.handle_worker_lines([legacy, valid_ch2])

        assert tab.parser_rejection_counts == {"field_count": 1}
        assert tab.samples[1] == []
        assert len(tab.samples[2]) == 1
        assert tab.samples[2][0].channel == 2
        assert tab.samples[2][0].elapsed_sec == 0.25
        assert bridge.calls[-1] == ("ACK", True, "")
    finally:
        tab.close()
