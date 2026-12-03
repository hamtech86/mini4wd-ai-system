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
            finally:
                self.serial = None
        self.connected = False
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
    def read_lines(self):
        if not self.connected or not self.serial:
            return []
        lines = []
        # A failed publication retains the exact event in the writer. Retry it
        # before reading anything else so observation order cannot be skipped.
        if self._observation_writer is not None and self._observation_pending:
            try:
                self._observation_writer.retry_pending()
                self._observation_pending = False
                self.last_error = ""
            except Exception as exc:
                self.last_error = f"G2 observation retry pending: {type(exc).__name__}: {exc}"
                return lines
        while self.serial.in_waiting:
            raw = self.serial.readline()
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
    def parse_data(line):
        if not line.startswith("DATA,"):
            return None
        fields = next(csv.reader(io.StringIO(line)))
        if len(fields) < 10:
            return None
        try:
            channel = int(fields[2].strip().upper().replace("CH", ""))
            elapsed_ms = float(fields[3])
            current = float(fields[4])
            voltage = float(fields[5])
            pwm = int(float(fields[7]))
            state = fields[9].strip() or "--"
        except (ValueError, IndexError):
            return None
        return BatterySample(channel=channel, voltage=voltage, current=current,
                             pwm=pwm, elapsed_sec=elapsed_ms / 1000.0,
                             state=state, raw=line)
