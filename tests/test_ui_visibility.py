import os
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtCore import Qt
from PyQt5 import sip
from PyQt5.QtWidgets import QApplication, QPushButton, QScrollArea


def _app():
    return QApplication.instance() or QApplication([])


def test_base_main_window_preserves_confirmed_initial_size():
    from ui.main_window import MainWindow

    app = _app()
    window = MainWindow({"database_available": False, "database_error": "test-only"})
    try:
        assert window.size().width() == 700
        assert window.size().height() == 1080
        assert window.minimumSize().width() == 620
        assert window.minimumSize().height() == 600
    finally:
        window.close()
        app.processEvents()
        sip.delete(window)


def test_battery_operation_controls_are_present_and_scroll_reachable():
    from ui.battery_tab_ui import BatteryTab

    app = _app()
    tab = BatteryTab(
        database_available=False,
        transport=SimpleNamespace(connected=False),
        raw_log_library=object(),
    )
    try:
        scroll = tab.findChild(QScrollArea, "battery_operation_scroll")
        assert scroll is not None
        assert scroll.widgetResizable()
        assert scroll.horizontalScrollBarPolicy() == Qt.ScrollBarAlwaysOff
        content = scroll.widget()
        expected = {
            "battery_all_start", "battery_ch1_start", "battery_ch2_start",
            "battery_all_stop", "battery_ch1_stop", "battery_ch2_stop",
            "battery_register_result", "battery_retry_rawlog",
        }
        actual = {button.objectName() for button in content.findChildren(QPushButton)}
        assert expected <= actual
        assert tab.findChild(QPushButton, "battery_open_database") is not None

        tab.resize(420, 260)
        tab.show()
        app.processEvents()
        assert scroll.verticalScrollBar().maximum() > 0
    finally:
        tab.close()


def test_integrated_main_window_keeps_operator_controls_in_composition(monkeypatch):
    import ui.main_window as base_ui
    import app.main as main_app
    from PyQt5.QtWidgets import QWidget

    class FakeBatteryTab(QWidget):
        def __init__(self, *args, **kwargs):
            super().__init__(kwargs.get("parent"))

        def set_connected(self, connected):
            self.connected = connected

    def unavailable_database(**kwargs):
        raise RuntimeError("test-only database unavailable")

    monkeypatch.setattr(base_ui, "resolve_database_path", unavailable_database)
    monkeypatch.setattr(main_app, "BatteryTab", FakeBatteryTab)
    app = _app()
    window = main_app.MainWindow({
        "breakin_controller": None,
        "serial_controller": None,
        "battery_serial_controller": None,
    })
    try:
        required = (
            "motor_connect", "motor_disconnect", "motor_arm",
            "battery_connect", "battery_disconnect", "emergency_stop_fixed",
            "instance", "recipe", "start", "copy_error_button",
            "ui_log", "error_code_label", "error_message_label",
        )
        assert all(getattr(window, name, None) is not None for name in required)
        assert window.size().width() == 700
        assert window.size().height() == 1080
        assert window.minimumSize().width() == 620
        assert window.minimumSize().height() == 600
    finally:
        window.close()
        app.processEvents()
        sip.delete(window)
