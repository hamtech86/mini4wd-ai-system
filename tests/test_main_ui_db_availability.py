import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtWidgets import QApplication

from app.main import MainWindow
from ui.battery_tab_ui import BatteryTab
from raw_log_library import RawLogLibrary


def _qapp():
    return QApplication.instance() or QApplication([])


class _Transport:
    connected = False

    def start(self, channel):
        return True

    def stop(self, channel):
        return True

    def read_lines(self):
        return []


def test_main_database_unavailable_status_does_not_claim_anonymous():
    text = MainWindow.database_status_text(False, "missing schema")
    assert "DATABASE: UNAVAILABLE" in text
    assert "ANONYMOUS" not in text
    assert "DB-dependent operations are disabled" in text


def test_battery_anonymous_requires_explicit_instance_selection(tmp_path):
    app = _qapp()
    transport = _Transport()
    transport.connected = True
    tab = BatteryTab(
        db_path=tmp_path / "must-not-be-created.db",
        transport=transport,
        database_available=False,
        raw_log_library=RawLogLibrary(tmp_path / "raw-logs"),
    )
    assert tab.database_available is False
    assert tab.db_path is None
    assert tab.anonymous_mode is False
    assert tab.ch1_instance.currentData() is None
    assert tab.ch2_instance.currentData() is None

    tab.ch1_instance.setCurrentIndex(1)
    assert tab._is_anonymous_channel(1) is True
    assert tab._is_anonymous_channel(2) is False
    tab.start_channel(1)
    assert tab.measurement_anonymous[1] is True
    assert tab.measurement_anonymous[2] is False
    assert tab.ch1_instance.isEnabled() is False
    assert tab.ch2_instance.isEnabled() is True
    assert tab.anonymous_mode is True
    assert not (tmp_path / "must-not-be-created.db").exists()


def test_battery_database_tab_stays_visible_when_unavailable(tmp_path):
    app = _qapp()
    tab = BatteryTab(
        db_path=tmp_path / "not-created.db",
        transport=_Transport(),
        database_available=False,
    )
    assert tab.tabs.count() >= 2
    database_index = next(i for i in range(tab.tabs.count()) if tab.tabs.tabText(i) == "DATABASE")
    assert tab.tabs.isTabEnabled(database_index) is True
    assert tab.database_button.isEnabled() is False
    assert "UNAVAILABLE" in tab.database_unavailable_reason.text()
    assert not (tmp_path / "not-created.db").exists()


def test_battery_ch1_anonymous_selection_does_not_select_ch2(tmp_path):
    app = _qapp()
    transport = _Transport()
    transport.connected = True
    tab = BatteryTab(
        db_path=tmp_path / "not-created.db",
        transport=transport,
        database_available=False,
    )
    tab.ch1_instance.setCurrentIndex(1)
    tab._instance_selection_changed()
    assert tab.ch1_start.isEnabled() is True
    assert tab.ch2_start.isEnabled() is False
    assert tab.all_start.isEnabled() is False
    assert tab._is_anonymous_channel(1) is True
    assert tab._is_anonymous_channel(2) is False
