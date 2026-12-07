import os
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import QApplication, QPushButton, QScrollArea


def _app():
    return QApplication.instance() or QApplication([])


def test_base_main_window_initial_size_fits_available_screen():
    from ui.main_window import MainWindow

    app = _app()
    window = MainWindow({"database_available": False, "database_error": "test-only"})
    try:
        available = app.primaryScreen().availableGeometry()
        assert window.width() <= available.width()
        assert window.height() <= available.height()
    finally:
        window.close()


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
