"""TEMPORARY CI-only geometry probe for PR #223; remove after one diagnostic run."""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PyQt5.QtWidgets import QApplication, QGroupBox, QScrollArea, QWidget
from battery_system.serial import BatterySerial
from raw_log_library import RawLogLibrary
from ui.battery_tab_ui import BatteryTab


class _Transport:
    connected = True
    def start(self, channel=None): return True
    def stop(self, channel=None): return True
    def read_lines(self): return []
    parse_data = staticmethod(BatterySerial.parse_data)


def test_dump_small_window_battery_layout_geometry(tmp_path):
    app = QApplication.instance() or QApplication([])
    tab = BatteryTab(db_path=None, transport=_Transport(), database_available=False,
                     raw_log_library=RawLogLibrary(tmp_path / "raw_logs"))
    try:
        tab.ch1_instance.setCurrentIndex(1)
        tab.ch2_instance.setCurrentIndex(1)
        tab.resize(420, 260)
        tab.show()
        tab.set_connected(True)
        app.processEvents()
        scroll = tab.operation_scroll_area
        scroll.ensureWidgetVisible(tab.ch2_stop)
        app.processEvents()
        operation = scroll.widget()
        lines = [
            f"window={tab.size().width()}x{tab.size().height()}",
            f"viewport={scroll.viewport().geometry()} size={scroll.viewport().size()}",
            f"viewport_rect={scroll.viewport().rect()}",
            f"operation geometry={operation.geometry()} size={operation.size()} "
            f"minimum={operation.minimumSize()} minimumSizeHint={operation.minimumSizeHint()} "
            f"sizeHint={operation.sizeHint()}",
            f"scroll H policy={scroll.horizontalScrollBarPolicy()} "
            f"H max={scroll.horizontalScrollBar().maximum()} H value={scroll.horizontalScrollBar().value()} "
            f"V max={scroll.verticalScrollBar().maximum()} V value={scroll.verticalScrollBar().value()}",
            f"ch2_stop geometry={tab.ch2_stop.geometry()} mapped="
            f"{tab.ch2_stop.mapTo(scroll.viewport(), tab.ch2_stop.rect().topLeft())}",
        ]
        for widget in operation.findChildren(QWidget):
            name = widget.objectName() or widget.text() if hasattr(widget, "text") else widget.objectName()
            if isinstance(widget, QGroupBox):
                name = f"GROUP[{widget.title()}]"
            layout = widget.layout()
            layout_info = ""
            if layout is not None:
                m = layout.contentsMargins()
                layout_info = (f" layout={type(layout).__name__} layout_min={layout.minimumSize()} "
                               f"layout_hint={layout.sizeHint()} margins=({m.left()},{m.top()},{m.right()},{m.bottom()}) "
                               f"spacing={layout.spacing()}")
            lines.append(
                f"WIDGET {type(widget).__name__} name={name!r} geom={widget.geometry()} "
                f"min={widget.minimumSize()} minHint={widget.minimumSizeHint()} hint={widget.sizeHint()} "
                f"policy=({widget.sizePolicy().horizontalPolicy()},{widget.sizePolicy().verticalPolicy()})"
                + layout_info
            )
        pytest.fail("\\n".join(lines))
    finally:
        tab.close()
