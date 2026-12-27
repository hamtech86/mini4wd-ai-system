import sqlite3
from types import SimpleNamespace

import pytest
from PyQt5.QtWidgets import QApplication

from ui import battery_tab_ui


class MessageBoxRecorder:
    Yes = 1
    No = 0
    warnings = []
    criticals = []
    infos = []

    @classmethod
    def question(cls, *args):
        return cls.Yes

    @classmethod
    def warning(cls, *args):
        cls.warnings.append(args)

    @classmethod
    def critical(cls, *args):
        cls.criticals.append(args)

    @classmethod
    def information(cls, *args):
        cls.infos.append(args)


@pytest.fixture
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def message_boxes(monkeypatch):
    MessageBoxRecorder.warnings = []
    MessageBoxRecorder.criticals = []
    MessageBoxRecorder.infos = []
    monkeypatch.setattr(battery_tab_ui, "QMessageBox", MessageBoxRecorder)
    monkeypatch.setattr(
        battery_tab_ui, "ensure_battery_session_schema", lambda db: None
    )


def create_registration_db(path):
    with sqlite3.connect(path) as db:
        db.executescript(
            """
            CREATE TABLE measurement_session (
                session_id TEXT PRIMARY KEY,
                instance_id TEXT,
                battery_instance_id TEXT,
                scope_key TEXT,
                device_type TEXT,
                device_model TEXT,
                firmware_version TEXT,
                start_datetime TEXT,
                end_datetime TEXT,
                operator TEXT,
                result TEXT,
                notes TEXT
            );
            CREATE TABLE measurement (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT,
                record_type TEXT,
                device_model TEXT,
                instance_id TEXT,
                scope_key TEXT,
                elapsed_time REAL,
                voltage1 REAL,
                voltage2 REAL,
                current1 REAL,
                current2 REAL,
                pwm INTEGER,
                state TEXT,
                power REAL
            );
            CREATE TABLE battery_benchmark_result (
                session_id TEXT,
                instance_id TEXT,
                analysis_version TEXT,
                measurement_count INTEGER,
                avg_voltage REAL,
                avg_current REAL,
                avg_power REAL,
                max_current REAL,
                max_power REAL,
                discharge_time_s REAL,
                capacity_mah REAL,
                energy_wh REAL
            );
            """
        )


def make_tab(app, path):
    tab = battery_tab_ui.BatteryTab(
        transport=SimpleNamespace(connected=False),
        database_available=False,
        raw_log_library=object(),
    )
    tab.db_path = str(path)
    tab.database_available = True
    for channel in (1, 2):
        tab.completed[channel] = True
        tab.measurement_anonymous[channel] = False
        tab.measurement_instance_id[channel] = f"BAT-{channel:03d}"
        tab.session_started[channel] = f"2026-12-27T10:0{channel}:00"
        tab.samples[channel] = [
            SimpleNamespace(
                channel=channel,
                voltage=1.30 - index * 0.01,
                current=4.2 + index * 0.1,
                elapsed_sec=float(index),
                pwm=255,
                state="RUN" if index == 0 else "COMPLETE",
            )
            for index in range(2)
        ]
    tab._update_register_button()
    return tab


def read_db(path):
    with sqlite3.connect(path) as db:
        sessions = db.execute(
            "SELECT session_id, scope_key, battery_instance_id "
            "FROM measurement_session ORDER BY scope_key"
        ).fetchall()
        measurements = db.execute(
            "SELECT session_id, scope_key, voltage1, voltage2, current1, current2 "
            "FROM measurement ORDER BY id"
        ).fetchall()
        benchmarks = db.execute(
            "SELECT session_id, instance_id FROM battery_benchmark_result"
        ).fetchall()
    return sessions, measurements, benchmarks


def test_channel_status_is_compact_and_attached_to_its_controls(app, tmp_path):
    tab = battery_tab_ui.BatteryTab(
        transport=SimpleNamespace(connected=False),
        database_available=False,
        raw_log_library=object(),
    )
    try:
        assert tab.status_labels["CH1"].text() == "CH1 / Idle"
        assert tab.status_labels["CH2"].text() == "CH2 / Idle"
        assert tab.status_labels["CH1"].parentWidget() is tab.all_action_label.parentWidget()
        assert tab.status_labels["CH2"].parentWidget() is tab.all_action_label.parentWidget()
        assert tab.all_action_label.text() == "ALL (CH1 + CH2)"
        assert not tab.status_labels["ALL"].isVisible()
    finally:
        tab.close()


def test_main_ui_exposes_independent_channel_registration_actions(app, tmp_path):
    path = tmp_path / "battery.sqlite"
    create_registration_db(path)
    tab = make_tab(app, path)
    try:
        assert tab.ch1_register_result_button.objectName() == "battery_ch1_register_result"
        assert tab.ch2_register_result_button.objectName() == "battery_ch2_register_result"
        assert tab.ch1_register_result_button.isEnabled()
        assert tab.ch2_register_result_button.isEnabled()
        assert tab.session_labels["CH1"].text() == "CH1 Session: Not registered"
        assert tab.session_labels["CH2"].text() == "CH2 Session: Not registered"
    finally:
        tab.close()


@pytest.mark.parametrize("channel", [1, 2])
def test_channel_registration_writes_only_selected_channel(app, tmp_path, channel):
    path = tmp_path / f"battery-ch{channel}.sqlite"
    create_registration_db(path)
    tab = make_tab(app, path)
    try:
        tab.register_results(channel)

        sessions, measurements, benchmarks = read_db(path)
        assert len(sessions) == 1
        assert sessions[0][1] == f"BATTERY:CH{channel}"
        assert sessions[0][2] == f"BAT-{channel:03d}"
        assert len(measurements) == 2
        assert all(row[1] == f"BATTERY:CH{channel}" for row in measurements)
        if channel == 1:
            assert all(row[3] in (None, 0.0) and row[5] in (None, 0.0) for row in measurements)
            assert all(row[2] > 0 and row[4] > 0 for row in measurements)
        else:
            assert all(row[2] in (None, 0.0) and row[4] in (None, 0.0) for row in measurements)
            assert all(row[3] > 0 and row[5] > 0 for row in measurements)
        assert len(benchmarks) == 1
        assert tab.registered_session_ids[channel] == str(sessions[0][0])
        assert tab.session_labels[f"CH{channel}"].text() == (
            f"CH{channel} Session: {sessions[0][0]}"
        )
        other = 2 if channel == 1 else 1
        assert tab.registered_session_ids[other] is None
        assert tab.session_labels[f"CH{other}"].text() == (
            f"CH{other} Session: Not registered"
        )
        assert tab.register_result_buttons[channel].isEnabled() is False
        assert tab.register_result_buttons[other].isEnabled() is True
    finally:
        tab.close()


def test_both_channels_keep_independent_session_ids_when_registered_separately(
    app, tmp_path
):
    path = tmp_path / "battery-both.sqlite"
    create_registration_db(path)
    tab = make_tab(app, path)
    try:
        tab.register_results(1)
        ch1_session = tab.registered_session_ids[1]
        assert ch1_session is not None
        assert tab.register_result_buttons[2].isEnabled()

        tab.register_results(2)
        ch2_session = tab.registered_session_ids[2]
        assert ch2_session is not None
        assert ch1_session != ch2_session
        assert tab.session_labels["CH1"].text() == f"CH1 Session: {ch1_session}"
        assert tab.session_labels["CH2"].text() == f"CH2 Session: {ch2_session}"

        sessions, _, benchmarks = read_db(path)
        assert {row[1] for row in sessions} == {"BATTERY:CH1", "BATTERY:CH2"}
        assert {row[0] for row in benchmarks} == {ch1_session, ch2_session}
    finally:
        tab.close()


def test_failed_registration_does_not_publish_session_id_or_partial_rows(
    app, tmp_path
):
    path = tmp_path / "battery-failure.sqlite"
    create_registration_db(path)
    with sqlite3.connect(path) as db:
        db.execute(
            """
            CREATE TRIGGER reject_benchmark
            BEFORE INSERT ON battery_benchmark_result
            BEGIN
                SELECT RAISE(ABORT, 'injected benchmark failure');
            END
            """
        )
    tab = make_tab(app, path)
    try:
        tab.register_results(1)

        sessions, measurements, benchmarks = read_db(path)
        assert sessions == []
        assert measurements == []
        assert benchmarks == []
        assert tab.registered_session_ids[1] is None
        assert tab.session_labels["CH1"].text() == "CH1 Session: Not registered"
        assert tab.register_result_buttons[1].isEnabled()
        assert MessageBoxRecorder.criticals
    finally:
        tab.close()


@pytest.mark.parametrize("channel", [1, 2])
def test_channel_registration_accepts_firmware_zero_current_samples(app, tmp_path, channel):
    path = tmp_path / f"battery-zero-current-ch{channel}.sqlite"
    create_registration_db(path)
    tab = make_tab(app, path)
    try:
        # Firmware deliberately maps absolute current below 0.01 A to 0.0 A.
        tab.samples[channel][0].current = 0.0
        tab.register_results(channel)

        sessions, measurements, benchmarks = read_db(path)
        assert len(sessions) == 1
        assert len(measurements) == 2
        selected_current_column = 4 if channel == 1 else 5
        assert measurements[0][selected_current_column] == 0.0
        assert len(benchmarks) == 1
        assert tab.registered_session_ids[channel] == str(sessions[0][0])
        assert not MessageBoxRecorder.warnings
    finally:
        tab.close()


def test_channel_registration_excludes_idle_stop_frames_without_mutating_capture(app, tmp_path):
    path = tmp_path / "battery-idle-stop.sqlite"
    create_registration_db(path)
    tab = make_tab(app, path)
    try:
        idle_frame = SimpleNamespace(
            channel=1, voltage=0.0, current=0.0, elapsed_sec=0.0,
            pwm=0, state="STOP",
        )
        tab.samples[1].insert(0, idle_frame)
        original_samples = list(tab.samples[1])

        tab.register_results(1)

        sessions, measurements, benchmarks = read_db(path)
        assert len(sessions) == 1
        assert len(measurements) == 2
        assert len(benchmarks) == 1
        assert tab.samples[1] == original_samples
        assert not MessageBoxRecorder.warnings
    finally:
        tab.close()


def test_channel_registration_rejects_zero_voltage_with_sample_diagnostic(app, tmp_path):
    path = tmp_path / "battery-zero-voltage.sqlite"
    create_registration_db(path)
    tab = make_tab(app, path)
    try:
        tab.samples[1][0].voltage = 0.0
        tab.register_results(1)

        sessions, measurements, benchmarks = read_db(path)
        assert sessions == []
        assert measurements == []
        assert benchmarks == []
        assert tab.registered_session_ids[1] is None
        assert MessageBoxRecorder.warnings
        assert "sample #1" in MessageBoxRecorder.warnings[-1][2]
        assert "voltage=0.000V" in MessageBoxRecorder.warnings[-1][2]
    finally:
        tab.close()


def test_channel_registration_rejects_non_finite_current_without_partial_rows(app, tmp_path):
    path = tmp_path / "battery-nan-current.sqlite"
    create_registration_db(path)
    tab = make_tab(app, path)
    try:
        tab.samples[2][0].current = float("nan")
        tab.register_results(2)

        sessions, measurements, benchmarks = read_db(path)
        assert sessions == []
        assert measurements == []
        assert benchmarks == []
        assert tab.registered_session_ids[2] is None
        assert MessageBoxRecorder.warnings
        assert "non-finite" in MessageBoxRecorder.warnings[-1][2]
    finally:
        tab.close()
