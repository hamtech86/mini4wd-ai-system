"""Migrate Battery Benchmark v2 and backfill derived fields from raw Measurement.

This migration is additive. It never deletes or rewrites raw Measurement rows.
It adds the analysis-critical fields, installs the automatic derivation trigger,
and backfills existing Benchmark Result rows from their linked Measurement
session when possible.
"""
import argparse
import sqlite3

from database.path_resolver import connect_database, resolve_database_path

TRIGGER_SQL = """
CREATE TRIGGER IF NOT EXISTS trg_battery_benchmark_derive_measurement_fields
AFTER INSERT ON battery_benchmark_result
FOR EACH ROW
BEGIN
    UPDATE battery_benchmark_result
       SET start_voltage = (
               SELECT CASE s.scope_key WHEN 'BATTERY:CH1' THEN m.voltage1 WHEN 'BATTERY:CH2' THEN m.voltage2 END FROM measurement m JOIN measurement_session s ON s.session_id=m.session_id
                WHERE m.session_id = NEW.session_id
                  AND CASE s.scope_key WHEN 'BATTERY:CH1' THEN m.voltage1 WHEN 'BATTERY:CH2' THEN m.voltage2 END IS NOT NULL
                ORDER BY elapsed_time ASC
                LIMIT 1
           ),
           end_voltage = (
               SELECT COALESCE(voltage1, voltage2) FROM measurement
                WHERE session_id = NEW.session_id
                  AND COALESCE(voltage1, voltage2) IS NOT NULL
                ORDER BY elapsed_time DESC
                LIMIT 1
           ),
           voltage_drop = (
               SELECT COALESCE(voltage1, voltage2) FROM measurement
                WHERE session_id = NEW.session_id
                  AND COALESCE(voltage1, voltage2) IS NOT NULL
                ORDER BY elapsed_time ASC
                LIMIT 1
           ) - (
               SELECT COALESCE(voltage1, voltage2) FROM measurement
                WHERE session_id = NEW.session_id
                  AND COALESCE(voltage1, voltage2) IS NOT NULL
                ORDER BY elapsed_time DESC
                LIMIT 1
           )
     WHERE result_id = NEW.result_id;
END;
"""


def main(db_path=None):
    path = resolve_database_path(db_path)
    with connect_database(path) as db:
        cols = {row[1] for row in db.execute("PRAGMA table_info(battery_benchmark_result)")}
        for name in ("start_voltage", "end_voltage", "voltage_drop"):
            if name not in cols:
                db.execute(f"ALTER TABLE battery_benchmark_result ADD COLUMN {name} REAL")

        measurement_cols = {row[1] for row in db.execute("PRAGMA table_info(measurement)")}
        required = {"session_id", "elapsed_time", "voltage1", "voltage2"}
        missing = required - measurement_cols
        if missing:
            raise RuntimeError("measurement schema is missing required columns: " + ", ".join(sorted(missing)))

        db.executescript(TRIGGER_SQL)
        rows = db.execute("SELECT result_id, session_id FROM battery_benchmark_result").fetchall()
        updated = 0
        for result_id, session_id in rows:
            first = db.execute(
                """SELECT CASE s.scope_key WHEN 'BATTERY:CH1' THEN m.voltage1 WHEN 'BATTERY:CH2' THEN m.voltage2 END FROM measurement m JOIN measurement_session s ON s.session_id=m.session_id
                   WHERE m.session_id=? AND CASE s.scope_key WHEN 'BATTERY:CH1' THEN m.voltage1 WHEN 'BATTERY:CH2' THEN m.voltage2 END IS NOT NULL
                   ORDER BY m.elapsed_time ASC, m.id ASC LIMIT 1""", (session_id,)
            ).fetchone()
            last = db.execute(
                """SELECT CASE s.scope_key WHEN 'BATTERY:CH1' THEN m.voltage1 WHEN 'BATTERY:CH2' THEN m.voltage2 END FROM measurement m JOIN measurement_session s ON s.session_id=m.session_id
                   WHERE m.session_id=? AND CASE s.scope_key WHEN 'BATTERY:CH1' THEN m.voltage1 WHEN 'BATTERY:CH2' THEN m.voltage2 END IS NOT NULL
                   ORDER BY m.elapsed_time DESC, m.id DESC LIMIT 1""", (session_id,)
            ).fetchone()
            if first is None or last is None:
                continue
            start_voltage = float(first[0]); end_voltage = float(last[0])
            db.execute(
                "UPDATE battery_benchmark_result SET start_voltage=?, end_voltage=?, voltage_drop=? WHERE result_id=?",
                (start_voltage, end_voltage, start_voltage - end_voltage, result_id),
            )
            updated += 1
        db.commit()
        print(f"Battery Benchmark v2 ready. Existing results backfilled: {updated}/{len(rows)}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Explicitly migrate an existing Mini4WD database.")
    parser.add_argument("--db", help="Absolute path to an existing database (or set MINI4WD_DB_PATH).")
    args = parser.parse_args()
    main(args.db)
