import sqlite3

import pytest

from database.migrations.battery_session_fk import (
    BatterySessionSchemaError,
    ensure_battery_session_schema,
)


def make_legacy_database():
    db = sqlite3.connect(":memory:")
    db.execute("PRAGMA foreign_keys=ON")
    db.executescript("""
        CREATE TABLE motor_instance(instance_id INTEGER PRIMARY KEY);
        CREATE TABLE battery_instance(instance_id TEXT PRIMARY KEY);
        CREATE TABLE measurement_session (
            session_id INTEGER PRIMARY KEY,
            instance_id INTEGER NOT NULL,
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
            FOREIGN KEY(instance_id) REFERENCES motor_instance(instance_id)
        );
        CREATE TABLE measurement (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL,
            instance_id TEXT,
            FOREIGN KEY(session_id) REFERENCES measurement_session(session_id)
        );
        CREATE TABLE battery_benchmark_result (
            result_id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL,
            instance_id TEXT,
            FOREIGN KEY(session_id) REFERENCES measurement_session(session_id),
            FOREIGN KEY(instance_id) REFERENCES battery_instance(instance_id)
        );
        CREATE INDEX idx_session_result ON measurement_session(result);
        CREATE TRIGGER trg_session_notes AFTER UPDATE OF notes ON measurement_session
        BEGIN
            UPDATE measurement_session SET updated_at=CURRENT_TIMESTAMP
            WHERE session_id=NEW.session_id;
        END;
        INSERT INTO motor_instance VALUES (7);
        INSERT INTO battery_instance VALUES ('NC-001');
        INSERT INTO measurement_session(
            session_id, instance_id, device_type, result, notes
        ) VALUES (101, 7, 'MOTOR', 'COMPLETE', 'legacy motor session');
        INSERT INTO measurement(session_id, instance_id) VALUES ('101', '7');
    """)
    return db


def test_migration_preserves_motor_sessions_and_allows_battery_sessions():
    db = make_legacy_database()

    assert ensure_battery_session_schema(db) is True
    assert db.execute(
        "SELECT session_id, instance_id, device_type, result, notes "
        "FROM measurement_session"
    ).fetchone() == (101, 7, "MOTOR", "COMPLETE", "legacy motor session")

    db.execute("""
        INSERT INTO measurement_session(
            session_id, instance_id, battery_instance_id, device_type, result
        ) VALUES (202, NULL, 'NC-001', 'EVALUATION', 'COMPLETE')
    """)
    db.execute(
        "INSERT INTO measurement(session_id, instance_id) VALUES ('202', 'NC-001')"
    )
    db.execute("""
        INSERT INTO battery_benchmark_result(session_id, instance_id)
        VALUES ('202', 'NC-001')
    """)
    db.commit()

    assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    assert db.execute(
        "SELECT battery_instance_id FROM measurement_session WHERE session_id=202"
    ).fetchone() == ("NC-001",)
    assert db.execute("SELECT COUNT(*) FROM measurement").fetchone() == (2,)
    assert db.execute("SELECT COUNT(*) FROM battery_benchmark_result").fetchone() == (1,)
    assert db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_session_result'"
    ).fetchone() == (1,)
    assert db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='trigger' AND name='trg_session_notes'"
    ).fetchone() == (1,)


def test_migration_is_idempotent():
    db = make_legacy_database()
    assert ensure_battery_session_schema(db) is True
    assert ensure_battery_session_schema(db) is False


def test_unknown_legacy_schema_fails_closed_without_rebuilding():
    db = sqlite3.connect(":memory:")
    db.execute(
        "CREATE TABLE measurement_session(session_id INTEGER PRIMARY KEY, instance_id TEXT)"
    )
    with pytest.raises(BatterySessionSchemaError):
        ensure_battery_session_schema(db)
    assert db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='measurement_session'"
    ).fetchone() == ("measurement_session",)
