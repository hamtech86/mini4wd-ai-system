"""Integrated Battery operation tab.

Battery measurements remain in memory until a channel reports COMPLETE and the
operator explicitly registers the result. STOP/ERROR/CANCEL results are never
registered as benchmark results.
"""
import logging
import math
import sqlite3
import time
import uuid
from datetime import datetime
from PyQt5.QtCore import QTimer, Qt
from PyQt5.QtWidgets import QWidget, QVBoxLayout, QHBoxLayout, QGridLayout, QGroupBox, QLabel, QPushButton, QComboBox, QTabWidget, QScrollArea, QMessageBox
from battery_system.serial import BatterySerial
from battery_system.telemetry_timing import TelemetryTimingMetrics
from raw_log_library import RawLog, RawLogLibrary
from ui.battery_database_ui import BatteryDatabaseDialog
from database.path_resolver import connect_database, resolve_database_path
from database.migrations.battery_session_fk import ensure_battery_session_schema


logger = logging.getLogger(__name__)


class BatteryTab(QWidget):
    ANONYMOUS_SELECTION = "__ANONYMOUS__"
    def __init__(self, db_path=None, transport=None, parent=None, database_available=None, raw_log_library=None, transport_observation_store=None, worker_bridge=None):
        super().__init__(parent)
        if database_available is None:
            try:
                db_path = resolve_database_path(db_path, required_tables=("battery_model", "battery_instance", "battery_benchmark_result"))
                database_available = True
            except Exception:
                database_available = False
        self.database_available = bool(database_available)
        self.db_path = str(resolve_database_path(db_path, required_tables=("battery_model", "battery_instance", "battery_benchmark_result"))) if self.database_available else None
        self.worker_bridge = worker_bridge
        self._worker_mode = worker_bridge is not None
        self.transport = transport if transport is not None else (None if self._worker_mode else BatterySerial())
        self._connected = False
        self._batch_processing_failed = False
        self._transport_interruption_handled = False
        self._worker_batch_received_ns = None
        self._live_data_timing = TelemetryTimingMetrics()
        self._pending_start_targets = None
        self._pending_stop_targets = None
        self._pending_stop_previous_status = None
        # Requests are keyed by the original command channel (0 = ALL).
        # This permits independent CH1 / CH2 operations while preventing
        # overlapping START / STOP requests on the same channel.
        self._pending_start_requests = {}
        self._pending_stop_requests = {}
        # Injected only after the existing G2 root passes read-only startup checks.
        # BatterySerial opens its observation writer when the serial connection starts.
        self.transport_observation_store = transport_observation_store
        if (not self._worker_mode and self.transport_observation_store is not None
                and hasattr(self.transport, "set_transport_observation_store")):
            self.transport.set_transport_observation_store(
                self.transport_observation_store
            )
        self.raw_log_library = raw_log_library or RawLogLibrary()
        self.samples = {1: [], 2: []}
        self.latest_status = {1: "IDLE", 2: "IDLE"}
        self.session_started = {1: None, 2: None}
        self.completed = {1: False, 2: False}
        self.measurement_anonymous = {1: False, 2: False}
        self.measurement_instance_id = {1: None, 2: None}
        self._raw_capture = {1: [], 2: []}
        self._capture_active = {1: False, 2: False}
        self._capture_terminal_status = {1: None, 2: None}
        self.local_raw_log_ids = {1: None, 2: None}
        self.registered_session_ids = {1: None, 2: None}
        self._build()
        self._load_models_and_instances()
        self.timer = QTimer(self)
        self.timer.setInterval(100)
        self.timer.timeout.connect(self.poll_serial)
        self._set_controls_enabled(False)

    def _db(self):
        return connect_database(self.db_path)

    def _build(self):
        root = QVBoxLayout(self)
        tabs = QTabWidget()
        self.tabs = tabs
        operation = QWidget()
        op = QVBoxLayout(operation)

        # Per-channel status is placed directly above its START / STOP controls.
        # ALL is an operation scope (simultaneous CH1 + CH2), never a status.
        self.status_labels = {
            "CH1": QLabel("CH1 / Idle"),
            "CH2": QLabel("CH2 / Idle"),
            # Hidden compatibility/diagnostic label; not part of the operator UI.
            "ALL": QLabel("ALL: IDLE"),
        }

        controls = QGroupBox("5A DISCHARGE")
        cr = QGridLayout(controls)
        self.all_action_label = QLabel("ALL (CH1 + CH2)")
        self.all_action_label.setObjectName("battery_all_action_label")
        cr.addWidget(self.all_action_label, 0, 0)
        cr.addWidget(self.status_labels["CH1"], 0, 1)
        cr.addWidget(self.status_labels["CH2"], 0, 2)
        self.all_start = QPushButton("START")
        self.all_start.setObjectName("battery_all_start")
        self.ch1_start = QPushButton("START")
        self.ch1_start.setObjectName("battery_ch1_start")
        self.ch2_start = QPushButton("START")
        self.ch2_start.setObjectName("battery_ch2_start")
        self.all_stop = QPushButton("STOP")
        self.all_stop.setObjectName("battery_all_stop")
        self.ch1_stop = QPushButton("STOP")
        self.ch1_stop.setObjectName("battery_ch1_stop")
        self.ch2_stop = QPushButton("STOP")
        self.ch2_stop.setObjectName("battery_ch2_stop")
        for col, b in enumerate((self.all_start, self.ch1_start, self.ch2_start)):
            cr.addWidget(b, 1, col)
        for col, b in enumerate((self.all_stop, self.ch1_stop, self.ch2_stop)):
            cr.addWidget(b, 2, col)
        self.all_start.clicked.connect(lambda: self.start_channel(None))
        self.ch1_start.clicked.connect(lambda: self.start_channel(1))
        self.ch2_start.clicked.connect(lambda: self.start_channel(2))
        self.all_stop.clicked.connect(lambda: self.stop_channel(None))
        self.ch1_stop.clicked.connect(lambda: self.stop_channel(1))
        self.ch2_stop.clicked.connect(lambda: self.stop_channel(2))
        op.addWidget(controls)

        assignment = QGroupBox("BATTERY INSTANCE ASSIGNMENT")
        ar = QVBoxLayout(assignment)
        mr = QHBoxLayout()
        self.model = QComboBox()
        mr.addWidget(QLabel("Battery Model"))
        mr.addWidget(self.model)
        ar.addLayout(mr)
        ir = QHBoxLayout()
        self.ch1_instance = QComboBox()
        self.ch2_instance = QComboBox()
        ir.addWidget(QLabel("CH1 Instance"))
        ir.addWidget(self.ch1_instance)
        ir.addWidget(QLabel("CH2 Instance"))
        ir.addWidget(self.ch2_instance)
        ar.addLayout(ir)
        self.ch1_instance.currentIndexChanged.connect(self._instance_selection_changed)
        self.ch2_instance.currentIndexChanged.connect(self._instance_selection_changed)
        self.assignment_status = QLabel("Battery Model / Instanceを読み込み中...")
        self.assignment_status.setWordWrap(True)
        ar.addWidget(self.assignment_status)
        op.addWidget(assignment)

        live = QGroupBox("LIVE DATA")
        grid = QGridLayout(live)
        self.live_labels = {}
        fields = (("CH1", "Voltage"), ("CH1", "Current"), ("CH1", "PWM"), ("CH1", "Time"),
                  ("CH2", "Voltage"), ("CH2", "Current"), ("CH2", "PWM"), ("CH2", "Time"))
        for i, (ch, f) in enumerate(fields):
            self.live_labels[(ch, f)] = QLabel(f"{ch} {f}: --")
            grid.addWidget(self.live_labels[(ch, f)], i // 4, i % 4)
        op.addWidget(live)

        result = QGroupBox("RESULT / MANUAL REGISTRATION")
        rr = QGridLayout(result)
        self.result_labels = {}
        self.session_labels = {}
        self.register_result_buttons = {}
        for row, ch in enumerate(("CH1", "CH2")):
            channel = row + 1
            self.result_labels[ch] = QLabel(f"{ch} Result: no completed measurement")
            rr.addWidget(self.result_labels[ch], row, 0, 1, 2)
            self.session_labels[ch] = QLabel(f"{ch} Session: Not registered")
            rr.addWidget(self.session_labels[ch], row, 2)
            button = QPushButton(f"REGISTER {ch} RESULT")
            button.setObjectName(f"battery_ch{channel}_register_result")
            button.setEnabled(False)
            button.clicked.connect(lambda checked=False, selected=channel: self.register_results(selected))
            self.register_result_buttons[channel] = button
            rr.addWidget(button, row, 3)
        # Compatibility alias for code that only queried the old shared control.
        # It is deliberately not a combined registration action.
        self.ch1_register_result_button = self.register_result_buttons[1]
        self.ch2_register_result_button = self.register_result_buttons[2]
        # Hidden, disabled compatibility sentinel for legacy callers/tests.
        # It is not laid out and cannot perform registration; only the two
        # channel-specific buttons above are operator actions.
        self.register_result_button = QPushButton("REGISTER RESULT TO DATABASE", result)
        self.register_result_button.setObjectName("battery_register_result")
        self.register_result_button.setEnabled(False)
        self.register_result_button.setVisible(False)
        self.retry_raw_log_button = QPushButton("RETRY LOCAL RAWLOG SAVE")
        self.retry_raw_log_button.setObjectName("battery_retry_rawlog")
        self.retry_raw_log_button.setEnabled(False)
        self.retry_raw_log_button.clicked.connect(self.retry_anonymous_raw_log_saves)
        rr.addWidget(self.retry_raw_log_button, 2, 0, 1, 4)
        op.addWidget(result)
        op.addWidget(QLabel("正常終了(COMPLETE)した測定だけを、確認後に手動登録します。STOP/ERROR/CANCELはDB登録しません。"))
        self.operation_scroll_area = QScrollArea()
        self.operation_scroll_area.setObjectName("battery_operation_scroll")
        self.operation_scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.operation_scroll_area.setWidgetResizable(True)
        self.operation_scroll_area.setWidget(operation)
        tabs.addTab(self.operation_scroll_area, "5A DISCHARGE")

        db_page = QWidget()
        db_layout = QVBoxLayout(db_page)
        self.database_unavailable_reason = QLabel(
            "DATABASE UNAVAILABLE — DB-dependent operations are disabled."
            if not self.database_available else
            "Database-backed Battery Instance and result functions."
        )
        self.database_unavailable_reason.setWordWrap(True)
        db_layout.addWidget(self.database_unavailable_reason)
        db_button = QPushButton("OPEN BATTERY INSTANCE / RESULT DATABASE")
        db_button.setObjectName("battery_open_database")
        db_button.clicked.connect(self.open_database)
        db_button.setEnabled(self.database_available)
        if not self.database_available:
            db_button.setToolTip("Database unavailable; no database creation, migration, or repair is attempted.")
        self.database_button = db_button
        db_layout.addWidget(db_button)
        db_layout.addStretch(1)
        tabs.addTab(db_page, "DATABASE")
        root.addWidget(tabs)

    def _load_models_and_instances(self):
        self.model.clear()
        self.ch1_instance.clear()
        self.ch2_instance.clear()
        self.model.addItem("DATABASE AVAILABLE" if self.database_available else "DATABASE UNAVAILABLE", None)
        self.model.setEnabled(self.database_available)
        for combo in (self.ch1_instance, self.ch2_instance):
            combo.addItem("SELECT INSTANCE", None)
            combo.addItem("ANONYMOUS", self.ANONYMOUS_SELECTION)
        if not self.database_available:
            self.assignment_status.setText(
                "DATABASE UNAVAILABLE. Select ANONYMOUS explicitly for local RawLog-only measurement; "
                "assigned Instance selection requires the database."
            )
            return
        try:
            with self._db() as db:
                models = db.execute("SELECT battery_model_id,model_code,name FROM battery_model WHERE COALESCE(is_deleted,0)=0 ORDER BY model_code").fetchall()
                instances = db.execute("SELECT bi.instance_id,bi.battery_model_id,bi.nickname,bm.model_code FROM battery_instance bi LEFT JOIN battery_model bm ON bm.battery_model_id=bi.battery_model_id WHERE COALESCE(bi.is_deleted,0)=0 ORDER BY bi.instance_id").fetchall()
            for mid, code, name in models:
                self.model.addItem(f"{code} / {name}", mid)
            for iid, mid, nickname, code in instances:
                text = f"{iid} / {nickname or code or ''}".rstrip(" /")
                self.ch1_instance.addItem(text, iid)
                self.ch2_instance.addItem(text, iid)
            self.assignment_status.setText(
                "CH1 / CH2 Instanceを個別に指定するか、各Instance欄でANONYMOUSを明示選択してください。"
            )
        except sqlite3.Error as exc:
            self.assignment_status.setText(f"Battery Model / Instanceを読み込めません: {exc}")

    def _instance_combo(self, channel):
        return self.ch1_instance if channel == 1 else self.ch2_instance

    def _is_anonymous_channel(self, channel):
        return self._instance_combo(channel).currentData() == self.ANONYMOUS_SELECTION

    def _is_anonymous_measurement(self, channel):
        return bool(self.measurement_anonymous[channel])

    def is_anonymous_selected(self):
        return any(self._is_anonymous_channel(channel) for channel in (1, 2))

    @property
    def anonymous_mode(self):
        # Compatibility for report context: true only when Anonymous was
        # explicitly selected in at least one Battery Instance selector.
        return self.is_anonymous_selected()

    def _instance_selection_changed(self, *_):
        connected = self._connected if self._worker_mode else bool(self.transport.connected)
        self._set_controls_enabled(connected)
        self._update_register_button()

    def _set_controls_enabled(self, enabled):
        for channel, start, stop in (
            (1, self.ch1_start, self.ch1_stop),
            (2, self.ch2_start, self.ch2_stop),
        ):
            selected = self._instance_combo(channel).currentData() is not None
            start.setEnabled(enabled and selected and not self._batch_processing_failed)
            stop.setEnabled(enabled)
        both_selected = all(self._instance_combo(ch).currentData() is not None for ch in (1, 2))
        self.all_start.setEnabled(
            enabled and both_selected and not self._batch_processing_failed
        )
        self.all_stop.setEnabled(enabled)

    def set_connected(self, connected):
        self._connected = bool(connected)
        if self._connected:
            # This is called from the Worker connected_changed(True) signal,
            # emitted only after the transport connect succeeds.
            self._batch_processing_failed = False
            # A new serial session gets an independent timing window.
            self._worker_batch_received_ns = None
            self._live_data_timing.reset()
            # A new serial session must be able to report its own interruption.
            self._transport_interruption_handled = False
        self._set_controls_enabled(self._connected)
        if not self._worker_mode:
            if connected:
                self.timer.start()
            else:
                self.timer.stop()
        if not connected:
            for ch in (1, 2):
                if self._is_anonymous_measurement(ch) and self._capture_active[ch]:
                    terminal = self._capture_terminal_status[ch] or "DISCONNECTED_INCOMPLETE"
                    self._finalize_anonymous_raw_log(ch, terminal)
                self._instance_combo(ch).setEnabled(not self._capture_active[ch])

    def _status(self, ch, value):
        value = str(value).strip().upper()
        self.latest_status[ch] = value
        self.status_labels[f"CH{ch}"].setText(f"CH{ch} / {value.title()}")
        self.status_labels["ALL"].setText(f"ALL: {self.latest_status[1]} / {self.latest_status[2]}")
        if value == "COMPLETE":
            self.completed[ch] = True
            self.result_labels[f"CH{ch}"].setText(f"CH{ch} Result: COMPLETE / {len(self.samples[ch])} samples")
        elif value in ("STOPPED", "STOP", "TIMEOUT", "CANCEL", "CANCELLED", "ERROR"):
            self.completed[ch] = False
            self.result_labels[f"CH{ch}"].setText(f"CH{ch} Result: {value} / DB登録不可")
        if self._is_anonymous_measurement(ch) and value in ("COMPLETE", "STOPPED", "STOP", "TIMEOUT", "CANCEL", "CANCELLED", "ERROR"):
            self._finalize_anonymous_raw_log(ch, value)
        if value in ("COMPLETE", "STOPPED", "STOP", "TIMEOUT", "CANCEL", "CANCELLED", "ERROR"):
            self._instance_combo(ch).setEnabled(not self._capture_active[ch])
        self._update_register_button()

    def _update_register_button(self):
        # Keep the historical method name for existing callers, but update
        # each channel's action independently.
        for ch in (1, 2):
            eligible = (
                self.database_available
                and not self._is_anonymous_measurement(ch)
                and self.measurement_instance_id[ch] is not None
                and self.completed[ch]
                and bool(self.samples[ch])
                and self.registered_session_ids[ch] is None
            )
            self.register_result_buttons[ch].setEnabled(bool(eligible))

    def _finalize_anonymous_raw_log(self, channel, terminal_status):
        if not self._is_anonymous_measurement(channel) or not self._capture_active[channel]:
            return None
        body = "".join(self._raw_capture[channel])
        self._capture_terminal_status[channel] = terminal_status
        if not body:
            self._capture_active[channel] = False
            self._capture_terminal_status[channel] = None
            self.retry_raw_log_button.setEnabled(any(
                self._capture_active[ch] and self._capture_terminal_status[ch] for ch in (1, 2)
            ))
            return None
        started = self.session_started[channel] or datetime.now().isoformat(timespec="seconds")
        record = RawLog(
            device_type="BATTERY",
            device_model="BATTERY_5A",
            device_instance_id=None,
            channel=f"CH{channel}",
            battery_id=None,
            measurement_session_id=None,
            acquired_at=started,
            measurement_condition="ANONYMOUS_5A_DISCHARGE",
            notes=f"anonymous=true; terminal_status={terminal_status}; sample_count={len(self.samples[channel])}",
        )
        try:
            path = self.raw_log_library.register(record, body)
            self._capture_active[channel] = False
            self._capture_terminal_status[channel] = None
            self.local_raw_log_ids[channel] = record.log_id
            self.result_labels[f"CH{channel}"].setText(
                f"CH{channel} Result: {terminal_status} / LOCAL RAWLOG {record.log_id}"
            )
            self.retry_raw_log_button.setEnabled(any(
                self._capture_active[ch] and self._capture_terminal_status[ch] for ch in (1, 2)
            ))
            return path
        except Exception as exc:
            # Keep the exact capture active and retryable. A transient filesystem
            # or index error must not discard the only copy of the received data.
            self.retry_raw_log_button.setEnabled(True)
            self.result_labels[f"CH{channel}"].setText(
                f"CH{channel} Result: RAWLOG SAVE FAILED / RETRY AVAILABLE / {type(exc).__name__}: {exc}"
            )
            return None

    def retry_anonymous_raw_log_saves(self):
        for ch in (1, 2):
            terminal_status = self._capture_terminal_status[ch]
            if self._capture_active[ch] and terminal_status:
                self._finalize_anonymous_raw_log(ch, terminal_status)
            self._instance_combo(ch).setEnabled(not self._capture_active[ch])
        self.retry_raw_log_button.setEnabled(any(
            self._capture_active[ch] and self._capture_terminal_status[ch] for ch in (1, 2)
        ))

    def _same_instance_conflict(self, channel):
        a = self.ch1_instance.currentData()
        b = self.ch2_instance.currentData()
        if a is None or b is None or a == self.ANONYMOUS_SELECTION or b == self.ANONYMOUS_SELECTION or a != b:
            return False
        if channel is None:
            return True
        other = 2 if channel == 1 else 1
        return self.latest_status[other] not in ("IDLE", "STOPPED", "DISCONNECTED", "COMPLETE", "TIMEOUT", "ERROR", "CANCEL", "CANCELLED")

    @staticmethod
    def _command_key(channel):
        return 0 if channel is None else int(channel)

    @staticmethod
    def _targets_overlap(targets, requests):
        return any(
            set(targets).intersection(pending_targets)
            for pending_targets in requests.values()
        )

    def _sync_pending_compatibility_fields(self):
        # Keep the existing single-request fields meaningful for callers and
        # tests while the request dictionaries support concurrent CH work.
        self._pending_start_targets = (
            next(iter(self._pending_start_requests.values()))
            if len(self._pending_start_requests) == 1 else None
        )
        self._pending_stop_targets = (
            next(iter(self._pending_stop_requests.values()))[0]
            if len(self._pending_stop_requests) == 1 else None
        )
        self._pending_stop_previous_status = (
            next(iter(self._pending_stop_requests.values()))[1]
            if len(self._pending_stop_requests) == 1 else None
        )

    def start_channel(self, channel):
        if self._batch_processing_failed:
            return
        connected = self._connected if self._worker_mode else bool(self.transport.connected)
        if not connected:
            return
        targets = (1, 2) if channel is None else (channel,)
        request_key = self._command_key(channel)
        if (
            self._targets_overlap(targets, self._pending_start_requests)
            or self._targets_overlap(targets, self._pending_stop_requests)
        ):
            return
        for ch in targets:
            if self._instance_combo(ch).currentData() is None:
                QMessageBox.warning(
                    self, "Battery Instance",
                    f"CH{ch}: select an assigned Instance or explicitly select ANONYMOUS."
                )
                return
        pending_anonymous = [
            ch for ch in targets
            if self._is_anonymous_measurement(ch)
            and self._capture_active[ch]
            and self._capture_terminal_status[ch]
        ]
        if pending_anonymous:
            self.retry_anonymous_raw_log_saves()
            if any(self._capture_active[ch] and self._capture_terminal_status[ch] for ch in pending_anonymous):
                QMessageBox.warning(self, "Battery RawLog", "前回のRawLog保存が未完了です。保存を再試行してから放電を開始してください。")
                return
        assigned_targets = [ch for ch in targets if not self._is_anonymous_channel(ch)]
        if len(assigned_targets) == 2 and self._same_instance_conflict(None):
            a = self.ch1_instance.currentData()
            b = self.ch2_instance.currentData()
            QMessageBox.warning(self, "Battery Instance Conflict", f"CH1: {a}\nCH2: {b}\n\n同じBattery Instanceを同時に使用することはできません。\nInstanceを変更してください。")
            return
        if len(assigned_targets) == 1 and self._same_instance_conflict(assigned_targets[0]):
            QMessageBox.warning(self, "Battery Instance Conflict", "同じBattery Instanceを使用中の別チャンネルがあります。")
            return
        now = datetime.now().isoformat(timespec="seconds")
        for ch in targets:
            self.session_started[ch] = now
            self.samples[ch] = []
            self.completed[ch] = False
            self.registered_session_ids[ch] = None
            self.session_labels[f"CH{ch}"].setText(f"CH{ch} Session: Not registered")
            self.measurement_anonymous[ch] = self._is_anonymous_channel(ch)
            self.measurement_instance_id[ch] = (
                None if self.measurement_anonymous[ch] else self._instance_combo(ch).currentData()
            )
        if self._worker_mode:
            self._pending_start_requests[request_key] = tuple(targets)
            self._sync_pending_compatibility_fields()
            for ch in targets:
                self._instance_combo(ch).setEnabled(False)
                self._status(ch, "STARTING")
            self._update_register_button()
            accepted = self.worker_bridge.start_channel(channel)
            if not accepted:
                self.handle_worker_command_result(
                    "START", channel, False,
                    "Worker bridge rejected START request."
                )
            return

        if not self.transport.start(channel):
            for ch in targets:
                self.measurement_anonymous[ch] = False
                self.measurement_instance_id[ch] = None
            QMessageBox.warning(self, "Battery", "STARTコマンドを送信できませんでした。")
            return
        for ch in targets:
            self._instance_combo(ch).setEnabled(False)
            if self._is_anonymous_measurement(ch):
                self._raw_capture[ch] = []
                self._capture_active[ch] = True
                self.local_raw_log_ids[ch] = None
        for ch in targets:
            self._status(ch, "STARTING")
        self._update_register_button()

    def stop_channel(self, channel):
        connected = self._connected if self._worker_mode else bool(self.transport.connected)
        if not connected:
            return
        targets = (1, 2) if channel is None else (channel,)
        request_key = self._command_key(channel)
        if (
            self._targets_overlap(targets, self._pending_start_requests)
            or self._targets_overlap(targets, self._pending_stop_requests)
        ):
            return
        if self._worker_mode:
            previous_status = {
                ch: self.latest_status[ch] for ch in targets
            }
            self._pending_stop_requests[request_key] = (
                tuple(targets), previous_status
            )
            self._sync_pending_compatibility_fields()
            for ch in targets:
                self._status(ch, "STOPPING")
            accepted = self.worker_bridge.stop_channel(channel)
            if not accepted:
                self.handle_worker_command_result(
                    "STOP", channel, False,
                    "Worker bridge rejected STOP request."
                )
            return
        if not self.transport.stop(channel):
            QMessageBox.warning(self, "Battery", "STOPコマンドを送信できませんでした。")
            return
        for ch in targets:
            self._status(ch, "STOPPING")

    def poll_serial(self):
        if self._worker_mode:
            # Serial reads and interruption detection are owned by the worker.
            return
        if getattr(self.transport, "interrupted", False):
            if not self._transport_interruption_handled:
                self._transport_interruption_handled = True
                # Stop UI polling. set_connected(False) finalizes active
                # Anonymous captures as incomplete while preserving the G2
                # serial handle for explicit disconnect/close retry.
                self.set_connected(False)
                for ch in (1, 2):
                    self.latest_status[ch] = "ERROR"
                    self.status_labels[f"CH{ch}"].setText(
                        f"CH{ch} / Serial Interrupted"
                    )
                    self.result_labels[f"CH{ch}"].setText(
                        f"CH{ch} Result: SERIAL INTERRUPTED / DB登録不可"
                    )
                self.status_labels["ALL"].setText(
                    "ALL: SERIAL INTERRUPTED / DISCONNECT REQUIRED"
                )
                parent = self.parent()
                if parent is not None and hasattr(parent, "battery_serial_status"):
                    parent.battery_serial_status.setText(
                        "BATTERY: INTERRUPTED / DISCONNECT REQUIRED"
                    )
                if parent is not None and hasattr(parent, "_log_event"):
                    parent._log_event(
                        f"Battery serial interrupted: {self.transport.last_error}"
                    )
            return
        self._process_received_lines(self.transport.read_lines())

    def note_worker_batch_read_at(self, received_at_ns):
        """Receive-side monotonic timestamp paired with the next queued batch."""
        self._worker_batch_received_ns = int(received_at_ns)

    def live_data_timing_snapshot(self):
        return self._live_data_timing.snapshot()

    def handle_worker_lines(self, lines):
        received_at_ns = self._worker_batch_received_ns
        self._worker_batch_received_ns = None
        try:
            # Preserve the complete received batch before STATUS processing can
            # finalize an anonymous RawLog capture.
            self._capture_worker_batch_raw(lines)
            self._process_received_lines(
                lines,
                capture_raw=False,
                received_monotonic_ns=received_at_ns,
            )
        except Exception as exc:
            logger.exception("Battery GUI failed to process worker serial batch")
            self._batch_processing_failed = True
            self._set_controls_enabled(self._connected)
            for ch in (1, 2):
                self.latest_status[ch] = "ERROR"
                self.status_labels[f"CH{ch}"].setText(
                    f"CH{ch} / GUI Processing Failed"
                )
                self.result_labels[f"CH{ch}"].setText(
                    f"CH{ch} Result: GUI PROCESSING FAILED / DB登録不可"
                )
            self.status_labels["ALL"].setText(
                "ALL: GUI PROCESSING FAILED / DISCONNECT REQUIRED"
            )
            if self.worker_bridge is not None:
                self.worker_bridge.acknowledge_batch(
                    False, str(exc)
                )
            return

        # Worker polling remains paused until the entire batch is processed.
        if self.worker_bridge is not None:
            self.worker_bridge.acknowledge_batch(True, "")

    def _capture_worker_batch_raw(self, lines):
        for line in lines:
            raw_line = line
            text = line.strip()
            targets = ()

            if text.startswith("STATUS"):
                targets = (1, 2)
            elif text.startswith("DATA,"):
                sample = BatterySerial.parse_data(text)
                if sample is not None:
                    targets = (sample.channel,)
                else:
                    parts = text.split(",")
                    try:
                        raw_channel = int(
                            parts[2].replace("\\x00", "").strip()
                            .upper().replace("CH", "")
                        )
                    except (IndexError, TypeError, ValueError):
                        raw_channel = None
                    targets = (
                        (raw_channel,)
                        if raw_channel in (1, 2)
                        else (1, 2)
                    )
            else:
                targets = (1, 2)

            for ch in targets:
                if (
                    ch in (1, 2)
                    and self._is_anonymous_measurement(ch)
                    and self._capture_active[ch]
                ):
                    self._raw_capture[ch].append(raw_line)

    def _process_received_lines(self, lines, capture_raw=True, received_monotonic_ns=None):
        for line in lines:
            raw_line = line
            text = line.strip()
            if text.startswith("STATUS"):
                for ch in (1, 2):
                    if capture_raw and self._is_anonymous_measurement(ch) and self._capture_active[ch]:
                        self._raw_capture[ch].append(raw_line)
                parts = text.split(',')
                if len(parts) >= 3:
                    self._status(1, parts[1])
                    self._status(2, parts[2])
                continue
            sample = BatterySerial.parse_data(text)
            if sample is None:
                # Preserve malformed DATA frames too. If the channel field is
                # still readable, attach the exact line to that channel;
                # otherwise retain it in every active channel capture.
                if text.startswith("DATA,"):
                    parts = text.split(",")
                    try:
                        raw_channel = int(parts[2].strip().upper().replace("CH", ""))
                    except (IndexError, TypeError, ValueError):
                        raw_channel = None
                    targets = (raw_channel,) if raw_channel in (1, 2) else (1, 2)
                    for target in targets:
                        if capture_raw and self._is_anonymous_measurement(target) and self._capture_active[target]:
                            self._raw_capture[target].append(raw_line)
                continue
            ch = sample.channel
            if ch not in self.samples:
                for target in (1, 2):
                    if capture_raw and self._is_anonymous_measurement(target) and self._capture_active[target]:
                        self._raw_capture[target].append(raw_line)
                continue
            if capture_raw and self._is_anonymous_measurement(ch) and self._capture_active[ch]:
                self._raw_capture[ch].append(raw_line)
            prefix = f"CH{ch}"
            self.samples[ch].append(sample)
            self.live_labels[(prefix, "Voltage")].setText(f"{prefix} Voltage: {sample.voltage:.3f} V")
            self.live_labels[(prefix, "Current")].setText(f"{prefix} Current: {sample.current:.3f} A")
            self.live_labels[(prefix, "PWM")].setText(f"{prefix} PWM: {sample.pwm}")
            self.live_labels[(prefix, "Time")].setText(f"{prefix} Time: {sample.elapsed_sec:.1f} s")
            if str(sample.state).strip().upper() == "COMPLETE":
                self._status(ch, "COMPLETE")
            elif str(sample.state).strip().upper() in ("ERROR", "CANCEL", "CANCELLED", "STOPPED", "TIMEOUT"):
                self._status(ch, sample.state)
            else:
                self.result_labels[prefix].setText(f"{prefix} Result: {len(self.samples[ch])} samples / latest {sample.voltage:.3f} V, {sample.current:.3f} A")
            if received_monotonic_ns is not None:
                # QLabel state has been updated for this valid DATA frame.
                # This measures receive-to-GUI-display-update, not the later
                # physical screen paint or the G2 persistence completion.
                self._live_data_timing.record(
                    ch,
                    received_monotonic_ns,
                    time.monotonic_ns(),
                )

    def handle_worker_command_result(self, action, channel, success, message):
        action = str(action).strip().upper()

        request_key = self._command_key(channel)

        if action == "START":
            targets = self._pending_start_requests.pop(request_key, None)
            self._sync_pending_compatibility_fields()
            if targets is None:
                return
            if not success:
                for ch in targets:
                    self.measurement_anonymous[ch] = False
                    self.measurement_instance_id[ch] = None
                    self._instance_combo(ch).setEnabled(True)
                    self._status(ch, "ERROR")
                self._set_controls_enabled(self._connected)
                QMessageBox.warning(
                    self, "Battery START",
                    "STARTコマンドを送信できませんでした。\n" + str(message)
                )
                return
            for ch in targets:
                if self._is_anonymous_measurement(ch):
                    self._raw_capture[ch] = []
                    self._capture_active[ch] = True
                    self._capture_terminal_status[ch] = None
                    self.local_raw_log_ids[ch] = None
            self._update_register_button()
            return

        if action == "STOP":
            pending = self._pending_stop_requests.pop(request_key, None)
            self._sync_pending_compatibility_fields()
            if pending is None:
                return
            targets, previous_status = pending
            if not success:
                # Restore the pre-request status; STOPPING was provisional.
                for ch in targets:
                    previous = previous_status.get(ch, "ERROR")
                    self.latest_status[ch] = previous
                    self.status_labels[f"CH{ch}"].setText(
                        f"CH{ch} / {previous.title()}"
                    )
                self.status_labels["ALL"].setText(
                    f"ALL: {self.latest_status[1]} / {self.latest_status[2]}"
                )
                self._update_register_button()
                self._set_controls_enabled(self._connected)
                QMessageBox.warning(
                    self, "Battery STOP",
                    "STOPコマンドを送信できませんでした。\n" + str(message)
                )
            return

    def handle_worker_interruption(self, message):
        if self._transport_interruption_handled:
            return
        self._transport_interruption_handled = True
        # Do not call set_connected(False) here: worker batch lines have
        # already been captured, and finalization must happen only afterward.
        self._connected = False
        self._set_controls_enabled(False)
        if not self._worker_mode:
            self.timer.stop()
        terminal_statuses = {
            "COMPLETE", "STOPPED", "STOP", "TIMEOUT",
            "CANCEL", "CANCELLED", "ERROR",
        }
        for ch in (1, 2):
            current_status = str(self.latest_status[ch]).strip().upper()
            is_terminal = current_status in terminal_statuses

            if not is_terminal:
                self.latest_status[ch] = "ERROR"
                self.status_labels[f"CH{ch}"].setText(
                    f"CH{ch} / Serial Interrupted"
                )
                self.result_labels[f"CH{ch}"].setText(
                    f"CH{ch} Result: SERIAL INTERRUPTED / DB登録不可"
                )

            # Preserve an already-recorded terminal outcome if RawLog save
            # previously failed; otherwise unfinished captures are incomplete.
            if self._is_anonymous_measurement(ch) and self._capture_active[ch]:
                terminal = (
                    self._capture_terminal_status[ch]
                    or (current_status if is_terminal else "DISCONNECTED_INCOMPLETE")
                )
                self._finalize_anonymous_raw_log(ch, terminal)
        self.status_labels["ALL"].setText(
            "ALL: SERIAL INTERRUPTED / DISCONNECT REQUIRED"
        )
        parent = self.parent()
        if parent is not None and hasattr(parent, "_log_event"):
            parent._log_event(str(message))

    @staticmethod
    def _stats(samples):
        samples = sorted(samples, key=lambda x: x.elapsed_sec)
        n = len(samples)
        avg_v = sum(x.voltage for x in samples) / n
        avg_i = sum(x.current for x in samples) / n
        powers = [x.voltage * x.current for x in samples]
        avg_p = sum(powers) / n
        max_i = max(x.current for x in samples)
        max_p = max(powers)
        duration = max(x.elapsed_sec for x in samples) - min(x.elapsed_sec for x in samples)
        cap = 0.0
        energy = 0.0
        for a, b in zip(samples, samples[1:]):
            dt = max(0.0, b.elapsed_sec - a.elapsed_sec) / 3600.0
            cap += (a.current + b.current) * 0.5 * dt * 1000.0
            energy += (a.voltage * a.current + b.voltage * b.current) * 0.5 * dt
        return n, avg_v, avg_i, avg_p, max_i, max_p, duration, cap, energy

    @staticmethod
    def _table_columns(db, table):
        return {row[1] for row in db.execute(f"PRAGMA table_info({table})").fetchall()}

    @staticmethod
    def _insert_available(db, table, values):
        cols = BatteryTab._table_columns(db, table)
        data = {k: v for k, v in values.items() if k in cols}
        if not data:
            raise sqlite3.OperationalError(f"No compatible columns for {table}")
        names = ",".join(data.keys())
        marks = ",".join("?" for _ in data)
        db.execute(f"INSERT INTO {table}({names}) VALUES({marks})", tuple(data.values()))

    @staticmethod
    def _validated_registration_samples(channel, samples):
        """Select only discharge-state samples and validate measured values.

        The firmware emits STOP frames continuously while a channel is idle.
        Its current sensor also intentionally reports 0.0 A below 0.01 A, so
        zero current is a valid measurement and must not invalidate a trace.
        """
        accepted = []
        for index, sample in enumerate(samples, start=1):
            state = str(getattr(sample, "state", "")).strip().upper()
            if state == "STOP":
                # Idle/pre-START serial backlog is not part of the discharge.
                continue
            if state not in ("RUN", "COMPLETE"):
                return None, (
                    f"CH{channel}: sample #{index} has unsupported state "
                    f"{state or '<empty>'}; only RUN/COMPLETE samples can be registered."
                )
            sample_channel = getattr(sample, "channel", channel)
            if sample_channel != channel:
                return None, (
                    f"CH{channel}: sample #{index} belongs to CH{sample_channel}, "
                    "not the selected channel."
                )
            try:
                voltage = float(sample.voltage)
                current = float(sample.current)
                elapsed = float(sample.elapsed_sec)
            except (TypeError, ValueError, AttributeError):
                return None, (
                    f"CH{channel}: sample #{index} has missing or non-numeric "
                    "voltage/current/elapsed data."
                )
            if not all(math.isfinite(value) for value in (voltage, current, elapsed)):
                return None, (
                    f"CH{channel}: sample #{index} contains a non-finite value "
                    f"(voltage={voltage}, current={current}, elapsed={elapsed})."
                )
            if voltage <= 0.0:
                return None, (
                    f"CH{channel}: sample #{index} (state={state}, "
                    f"elapsed={elapsed:.3f}s) has invalid voltage={voltage:.3f}V; "
                    "registration rejected."
                )
            if current < 0.0:
                return None, (
                    f"CH{channel}: sample #{index} (state={state}, "
                    f"elapsed={elapsed:.3f}s) has invalid current={current:.3f}A; "
                    "registration rejected."
                )
            if elapsed < 0.0:
                return None, (
                    f"CH{channel}: sample #{index} has negative elapsed time "
                    f"({elapsed:.3f}s); registration rejected."
                )
            accepted.append(sample)

        if not accepted:
            return None, (
                f"CH{channel}: no RUN/COMPLETE discharge samples remain after "
                "excluding idle STOP frames; registration rejected."
            )
        return accepted, None

    def register_results(self, channel=None):
        # A channel is mandatory: there is intentionally no combined CH1+CH2
        # registration path from the Main UI.
        if channel not in (1, 2):
            QMessageBox.warning(self, "Battery Result", "CH1またはCH2を個別に選択して登録してください。")
            return
        ch = int(channel)
        if not self.database_available or not self.db_path:
            QMessageBox.information(self, "Database Unavailable", "The original local RawLog is retained; database registration is unavailable.")
            return
        iid = self.measurement_instance_id[ch]
        samples = self.samples[ch]
        if (
            not self.completed[ch]
            or self._is_anonymous_measurement(ch)
            or not samples
            or iid is None
            or self.registered_session_ids[ch] is not None
        ):
            QMessageBox.warning(self, "Battery Result", f"CH{ch}: COMPLETEかつ未登録の割当済み測定だけ登録できます。")
            return
        registration_samples, validation_error = self._validated_registration_samples(ch, samples)
        if validation_error:
            QMessageBox.warning(self, "Battery Result", validation_error)
            return
        if QMessageBox.question(
            self, f"CH{ch} Battery Result",
            f"CH{ch}のCOMPLETE結果（{len(registration_samples)} samples / idle STOP frames excluded）をデータベースへ登録しますか?",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No
        ) != QMessageBox.Yes:
            return
        sid = None
        try:
            stats = self._stats(registration_samples)
            n, av, ai, ap, mi, mp, dur, cap, energy = stats
            with self._db() as db:
                # Preserve the existing explicit registration-time compatibility check.
                ensure_battery_session_schema(db)
                session_columns = self._table_columns(db, "measurement_session")
                measurement_columns = self._table_columns(db, "measurement")
                if "scope_key" not in session_columns or "scope_key" not in measurement_columns:
                    raise sqlite3.OperationalError(
                        "Scope Key migration is required for Session and Measurement."
                    )
                sid = int(uuid.uuid4().int % 2147483647)
                start = self.session_started[ch] or datetime.now().isoformat(timespec="seconds")
                end = datetime.now().isoformat(timespec="seconds")
                scope_key = f"BATTERY:CH{ch}"
                self._insert_available(db, "measurement_session", {
                    "session_id": sid, "instance_id": None, "battery_instance_id": iid,
                    "scope_key": scope_key, "device_type": "EVALUATION",
                    "device_model": "BATTERY_5A", "firmware_version": "UNKNOWN",
                    "start_datetime": start, "end_datetime": end, "operator": "USER",
                    "result": "COMPLETE", "notes": "Integrated Battery UI; per-channel manual result registration"
                })
                for sample in registration_samples:
                    self._insert_available(db, "measurement", {
                        "session_id": sid, "record_type": "BATTERY_5A", "device_model": "BATTERY_5A",
                        "instance_id": iid, "scope_key": scope_key, "elapsed_time": sample.elapsed_sec,
                        f"voltage{ch}": sample.voltage, f"current{ch}": sample.current,
                        "pwm": sample.pwm, "state": sample.state, "power": sample.voltage * sample.current
                    })
                self._insert_available(db, "battery_benchmark_result", {
                    "session_id": sid, "instance_id": iid, "analysis_version": "battery-benchmark-v2",
                    "measurement_count": n, "avg_voltage": av, "avg_current": ai, "avg_power": ap,
                    "max_current": mi, "max_power": mp, "discharge_time_s": dur,
                    "capacity_mah": cap, "energy_wh": energy
                })
                db.commit()
            # Publish the Session ID only after the DB context committed successfully.
            self.registered_session_ids[ch] = str(sid)
            self.session_labels[f"CH{ch}"].setText(f"CH{ch} Session: {sid}")
            self.result_labels[f"CH{ch}"].setText(
                f"CH{ch} Result: REGISTERED / {n} samples"
            )
            QMessageBox.information(
                self, f"CH{ch} Battery Result",
                f"CH{ch} Measurement / Benchmark Result registered. Session ID: {sid}"
            )
        except (sqlite3.Error, ValueError) as exc:
            # The ID remains unpublished on any failure/rollback.
            self.registered_session_ids[ch] = None
            self.session_labels[f"CH{ch}"].setText(f"CH{ch} Session: Not registered")
            QMessageBox.critical(self, f"CH{ch} Battery Result", f"登録できません。\\n{exc}")
        finally:
            self._update_register_button()

    def open_database(self):
        if not self.database_available or not self.db_path:
            QMessageBox.information(self, "Database Unavailable", "Battery database functions are unavailable. No database was created or repaired.")
            return
        dialog = BatteryDatabaseDialog(self.db_path, self)
        dialog.exec_()
        self._load_models_and_instances()
