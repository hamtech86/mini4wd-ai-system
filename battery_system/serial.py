"""Battery Arduino serial transport.

This is the transport from the physically verified Battery 5A standalone
implementation. The Arduino firmware/protocol is intentionally unchanged.
"""
from dataclasses import dataclass
import csv
import io
from raw_log_v2.transport_observation_store import TransportObservationWriter
try:
    import serial
except ImportError:
    serial = None

@dataclass
class BatterySample:
    channel: int = 0
    voltage: float | None = None
    current: float | None = None
    pwm: int | None = None
    elapsed_sec: float | None = None
    state: str = "--"
    raw: str = ""

class BatterySerial:
    BAUDRATE = 57600
    DEFAULT_PORT = "/dev/ttyUSB0"
    def __init__(self, port=DEFAULT_PORT, baudrate=BAUDRATE):
        self.port = port
        self.baudrate = baudrate
        self.serial = None
        self.connected = False
        self.last_error = ""
        self.transport_observation_store = None
        self._observation_writer = None
        self._observation_pending = False
        self._serial_close_pending = False
        self.interrupted = False

    def has_retained_resources(self):
        """Return True while any serial/G2 lifecycle resource remains open."""
        return bool(
            self.connected
            or self.serial is not None
            or self._observation_writer is not None
            or self._observation_pending
            or self._serial_close_pending
        )

    def set_transport_observation_store(self, store):
        """Inject an already-validated G2 store before opening the serial port."""
        if self.connected:
            raise RuntimeError("cannot change transport observation store while connected")
        self.transport_observation_store = store

    def connect(self):
        if self.connected:
            return True
        # If STREAM_OPENED could not be acknowledged during an earlier
        # connection attempt, recover and close that incomplete reader stream
        # before creating a new one. Never overwrite its pending writer.
        if self._observation_writer is not None:
            try:
                if self._observation_pending:
                    self._observation_writer.retry_pending()
                    self._observation_pending = False
                self._observation_writer.close()
                self._observation_writer = None
            except Exception as exc:
                self._observation_pending = True
                self.last_error = f"G2 previous stream recovery failed: {type(exc).__name__}: {exc}"
                return False
        if serial is None:
            self.last_error = "pyserial is not installed"
            return False
        try:
            self.serial = serial.Serial(self.port, self.baudrate, timeout=0.1)
            if self.transport_observation_store is not None:
                # Opening the writer starts a new stream for this serial-reader
                # lifetime and persists STREAM_OPENED into the existing G2 store.
                self._observation_writer = TransportObservationWriter(
                    self.transport_observation_store
                )
            self.connected = True
            self._observation_pending = False
            self.interrupted = False
            self.last_error = ""
            return True
        except Exception as exc:
            # Constructor failures can carry a writer with an unacknowledged
            # STREAM_OPENED event. Retain it for recovery on the next attempt.
            pending_writer = getattr(exc, "writer", None)
            if pending_writer is not None:
                self._observation_writer = pending_writer
                self._observation_pending = True
            if self.serial:
                try:
                    self.serial.close()
                except Exception:
                    pass
            self.serial = None
            self.connected = False
            self.last_error = f"{type(exc).__name__}: {exc}"
            return False

    def disconnect(self):
        if self._observation_writer is not None:
            try:
                if self._observation_pending:
                    self._observation_writer.retry_pending()
                    self._observation_pending = False
                self._observation_writer.close()
            except Exception as exc:
                # Keep the serial connection and writer alive so the pending
                # event can be retried; do not report a clean disconnect.
                self._observation_pending = True
                self.last_error = f"G2 observation close failed: {type(exc).__name__}: {exc}"
                return False
            self._observation_writer = None
        if self.serial:
            try:
                self.serial.close()
            except Exception as exc:
                # G2 STREAM_CLOSED is already confirmed. Retain the serial
                # handle and retry only physical close on the next attempt.
                self._serial_close_pending = True
                self.connected = True
                self.last_error = (
                    f"Serial port close failed: {type(exc).__name__}: {exc}"
                )
                return False
            self.serial = None

        self._serial_close_pending = False
        self.connected = False
        self.interrupted = False
        self.last_error = ""
        return True
    def send(self, command):
        if not self.connected or not self.serial:
            return False
        self.serial.write((command + "\n").encode("utf-8"))
        return True
    def start(self, channel=None):
        return self.send("STARTALL" if channel is None else f"START{int(channel)}")
    def stop(self, channel=None):
        return self.send("STOPALL" if channel is None else f"STOP{int(channel)}")
    def _mark_interrupted(self, exc):
        """Latch a physical/read-side interruption and record it before shutdown."""
        if self.interrupted:
            return
        self.interrupted = True
        reason = f"{type(exc).__name__}: {exc}"
        self.last_error = f"Battery serial interrupted: {reason}"
        if self._observation_writer is not None:
            try:
                self._observation_writer.record_interruption(reason)
            except Exception as observation_exc:
                # Writer retains the exact INTERRUPTED event for ordered retry.
                self._observation_pending = True
                self.last_error = (
                    f"{self.last_error}; G2 interruption record pending: "
                    f"{type(observation_exc).__name__}: {observation_exc}"
                )

    def read_lines(self, max_lines=None):
        # None preserves the legacy unbounded-drain behavior. Worker callers
        # should pass a finite limit to keep each polling turn bounded.
        if max_lines is not None:
            if isinstance(max_lines, bool) or not isinstance(max_lines, int) or max_lines < 0:
                raise ValueError("max_lines must be a non-negative integer or None")
        if not self.connected or not self.serial:
            return []
        lines = []
        # A failed publication retains the exact event in the writer. Retry it
        # before reading anything else so observation order cannot be skipped.
        if self._observation_writer is not None and self._observation_pending:
            try:
                self._observation_writer.retry_pending()
                self._observation_pending = False
                if not self.interrupted:
                    self.last_error = ""
            except Exception as exc:
                self.last_error = f"G2 observation retry pending: {type(exc).__name__}: {exc}"
                return lines
        # An interrupted reader is latched until explicit operator disconnect.
        # Even after its INTERRUPTED event is retried, never resume reads on the
        # same possibly-dead serial handle.
        if self.interrupted:
            return lines
        read_count = 0
        while max_lines is None or read_count < max_lines:
            try:
                if not self.serial.in_waiting:
                    break
                raw = self.serial.readline()
                # Count every host read, including empty byte observations.
                read_count += 1
            except Exception as exc:
                self._mark_interrupted(exc)
                return lines
            if self._observation_writer is not None:
                try:
                    # Store exact host-read bytes before decoding, filtering, or
                    # parser normalization. Empty reads are valid observations.
                    self._observation_writer.record_bytes(raw)
                except Exception as exc:
                    self._observation_pending = True
                    self.last_error = f"G2 observation write pending: {type(exc).__name__}: {exc}"
                    return lines
            # Preserve the legacy decoded-line interface for the UI and
            # Anonymous RawLog. The original bytes are independently stored.
            text = raw.decode("utf-8", errors="replace")
            if text.strip():
                lines.append(text)
        return lines
    @staticmethod
    def parse_data_with_reason(line):
        """Parse only the exact DATA frame emitted by Battery Discharger V1.

        Returns (sample, None) on success or (None, stable_reason_code) when
        a DATA-prefixed frame is rejected. Non-DATA lines are not parser errors.
        """
        if not isinstance(line, str) or not line.startswith("DATA,"):
            return None, "not_data_frame"

        if "\x00" in line or r"\x00" in line:
            return None, "nul_byte"

        try:
            rows = list(csv.reader(io.StringIO(line), strict=True))
        except (csv.Error, UnicodeError):
            return None, "invalid_csv"

        if len(rows) != 1:
            return None, "multiple_csv_records"
        fields = rows[0]
        if len(fields) != 10:
            return None, "field_count"

        if fields[0] != "DATA" or fields[1] != "BATTERY_DISCHARGER_V1":
            return None, "unsupported_model"
        channel_token = fields[2].strip()
        if channel_token not in ("CH1", "CH2"):
            return None, "invalid_channel"

        # The firmware emits elapsed milliseconds as an unsigned integer.
        elapsed_token = fields[3].strip()
        if not elapsed_token.isdecimal():
            return None, "invalid_elapsed"
        try:
            elapsed_ms = int(elapsed_token)
        except (ValueError, OverflowError):
            return None, "invalid_elapsed"
        # Arduino Uno's unsigned long is 32-bit; larger values cannot be
        # emitted by the supported firmware and are treated as corrupt.
        if elapsed_ms > 0xFFFFFFFF:
            return None, "elapsed_out_of_range"

        import math
        try:
            current = float(fields[4])
            voltage = float(fields[5])
        except (ValueError, OverflowError):
            return None, "invalid_measurement"
        if not math.isfinite(current) or not math.isfinite(voltage):
            return None, "non_finite_measurement"
        if current < 0 or voltage < 0:
            return None, "negative_measurement"

        # Fields 6 and 8 are reserved zero-valued fields in firmware V1.
        if fields[6].strip() != "0" or fields[8].strip() != "0":
            return None, "invalid_reserved_field"

        pwm_token = fields[7].strip()
        if not pwm_token.isdecimal():
            return None, "invalid_pwm"
        try:
            pwm = int(pwm_token)
        except (ValueError, OverflowError):
            return None, "invalid_pwm"
        if not 0 <= pwm <= 255:
            return None, "pwm_out_of_range"

        state = fields[9].strip()
        if state not in ("RUN", "COMPLETE", "TIMEOUT", "STOP"):
            return None, "unknown_state"

        sample = BatterySample(
            channel=1 if channel_token == "CH1" else 2,
            voltage=voltage,
            current=current,
            pwm=pwm,
            elapsed_sec=elapsed_ms / 1000.0,
            state=state,
            raw=line,
        )
        return sample, None

    @staticmethod
    def parse_data(line):
        """Compatibility wrapper; rejected frames return None."""
        sample, _reason = BatterySerial.parse_data_with_reason(line)
        return sample
