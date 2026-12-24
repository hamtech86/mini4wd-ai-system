"""Explicit, loss-preserving migration for Battery session ownership.

The legacy integrated database makes measurement_session.instance_id a NOT NULL
foreign key to motor_instance. Battery Instance IDs are text keys in
battery_instance, so they must never be written into that motor-only column.
"""
from __future__ import annotations

import sqlite3


_LEGACY_COLUMNS = (
    "session_id", "instance_id", "device_type", "device_model",
    "firmware_version", "analysis_version", "calibration_profile",
    "start_datetime", "end_datetime", "operator", "result", "notes",
    "created_at", "updated_at",
)

_CREATE_SQL = """
CREATE TABLE measurement_session_new (
    session_id INTEGER PRIMARY KEY,
    instance_id INTEGER,
    battery_instance_id TEXT,
    device_type TEXT NOT NULL,
    device_model TEXT,
    firmware_version TEXT,
    analysis_version TEXT,
    calibration_profile TEXT,
    start_datetime DATETIME,
    end_datetime DATETIME,
    operator TEXT,
    result TEXT,
    notes TEXT,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME,
    FOREIGN KEY(instance_id) REFERENCES motor_instance(instance_id),
    FOREIGN KEY(battery_instance_id) REFERENCES battery_instance(instance_id)
)
"""


class BatterySessionSchemaError(sqlite3.DatabaseError):
    """Raised when the existing DB cannot be migrated without guessing."""


def ensure_battery_session_schema(db: sqlite3.Connection) -> bool:
    """Migrate the known legacy session table; return True only when changed.

    This function is intentionally explicit: callers should invoke it only
    after the operator confirms Battery result registration. Existing session
    rows, their IDs, motor ownership, child Measurement rows, indexes and
    triggers are preserved. Unknown schema variants fail closed.
    """
    columns = {
        row[1]: row for row in db.execute("PRAGMA table_info(measurement_session)")
    }
    if not columns:
        raise BatterySessionSchemaError("measurement_session table is missing")

    foreign_keys = list(db.execute("PRAGMA foreign_key_list(measurement_session)"))
    battery_column = columns.get("battery_instance_id")
    instance_column = columns.get("instance_id")
    if battery_column and instance_column and not instance_column[3]:
        if any(
            fk[3] == "battery_instance_id"
            and fk[2] == "battery_instance"
            and fk[4] == "instance_id"
            for fk in foreign_keys
        ):
            return False

    if set(_LEGACY_COLUMNS) - set(columns):
        missing = sorted(set(_LEGACY_COLUMNS) - set(columns))
        raise BatterySessionSchemaError(
            "Unsupported measurement_session schema; missing columns: "
            + ", ".join(missing)
        )
    if instance_column is None or not instance_column[3]:
        raise BatterySessionSchemaError(
            "Unsupported measurement_session.instance_id constraint"
        )
    if not any(
        fk[3] == "instance_id"
        and fk[2] == "motor_instance"
        and fk[4] == "instance_id"
        for fk in foreign_keys
    ):
        raise BatterySessionSchemaError(
            "Legacy motor_instance foreign key was not found; refusing rebuild"
        )

    saved_objects = [
        row[0]
        for row in db.execute(
            """SELECT sql FROM sqlite_master
               WHERE tbl_name='measurement_session'
                 AND type IN ('index','trigger') AND sql IS NOT NULL
               ORDER BY type, name"""
        )
    ]
    original_foreign_keys = db.execute("PRAGMA foreign_keys").fetchone()[0]
    if original_foreign_keys:
        db.execute("PRAGMA foreign_keys=OFF")

    try:
        db.execute("BEGIN IMMEDIATE")
        db.execute(_CREATE_SQL)
        names = ",".join(_LEGACY_COLUMNS)
        db.execute(
            f"INSERT INTO measurement_session_new ({names}) "
            f"SELECT {names} FROM measurement_session"
        )
        db.execute("DROP TABLE measurement_session")
        db.execute(
            "ALTER TABLE measurement_session_new RENAME TO measurement_session"
        )
        for statement in saved_objects:
            db.execute(statement)

        violations = list(db.execute("PRAGMA foreign_key_check"))
        if violations:
            raise BatterySessionSchemaError(
                f"Foreign-key violations after migration: {violations[:5]!r}"
            )
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        if original_foreign_keys:
            db.execute("PRAGMA foreign_keys=ON")

    return True
