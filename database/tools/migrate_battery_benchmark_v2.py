"""Explicitly migrate Battery Benchmark derived fields using persisted Scope Key only.

Legacy rows with NULL/invalid Scope Key are not guessed or backfilled.
Raw Measurement and existing benchmark identity fields remain untouched.
"""
import argparse
from database.path_resolver import connect_database, resolve_database_path

TRIGGER_SQL = """
CREATE TRIGGER trg_battery_benchmark_derive_measurement_fields
AFTER INSERT ON battery_benchmark_result
FOR EACH ROW
BEGIN
    UPDATE battery_benchmark_result
       SET start_voltage = (
           SELECT CASE s.scope_key WHEN 'BATTERY:CH1' THEN m.voltage1
                                  WHEN 'BATTERY:CH2' THEN m.voltage2 END
             FROM measurement m JOIN measurement_session s ON s.session_id=m.session_id
            WHERE m.session_id=NEW.session_id
              AND CASE s.scope_key WHEN 'BATTERY:CH1' THEN m.voltage1
                                   WHEN 'BATTERY:CH2' THEN m.voltage2 END IS NOT NULL
            ORDER BY m.elapsed_time ASC, m.id ASC LIMIT 1
       ),
       end_voltage = (
           SELECT CASE s.scope_key WHEN 'BATTERY:CH1' THEN m.voltage1
                                  WHEN 'BATTERY:CH2' THEN m.voltage2 END
             FROM measurement m JOIN measurement_session s ON s.session_id=m.session_id
            WHERE m.session_id=NEW.session_id
              AND CASE s.scope_key WHEN 'BATTERY:CH1' THEN m.voltage1
                                   WHEN 'BATTERY:CH2' THEN m.voltage2 END IS NOT NULL
            ORDER BY m.elapsed_time DESC, m.id DESC LIMIT 1
       ),
       voltage_drop = (
           SELECT CASE s.scope_key WHEN 'BATTERY:CH1' THEN m.voltage1
                                  WHEN 'BATTERY:CH2' THEN m.voltage2 END
             FROM measurement m JOIN measurement_session s ON s.session_id=m.session_id
            WHERE m.session_id=NEW.session_id
              AND CASE s.scope_key WHEN 'BATTERY:CH1' THEN m.voltage1
                                   WHEN 'BATTERY:CH2' THEN m.voltage2 END IS NOT NULL
            ORDER BY m.elapsed_time ASC, m.id ASC LIMIT 1
       ) - (
           SELECT CASE s.scope_key WHEN 'BATTERY:CH1' THEN m.voltage1
                                  WHEN 'BATTERY:CH2' THEN m.voltage2 END
             FROM measurement m JOIN measurement_session s ON s.session_id=m.session_id
            WHERE m.session_id=NEW.session_id
              AND CASE s.scope_key WHEN 'BATTERY:CH1' THEN m.voltage1
                                   WHEN 'BATTERY:CH2' THEN m.voltage2 END IS NOT NULL
            ORDER BY m.elapsed_time DESC, m.id DESC LIMIT 1
       )
     WHERE result_id=NEW.result_id;
END;
"""


def main(db_path=None):
    path = resolve_database_path(db_path)
    with connect_database(path) as db:
        session_cols = {r[1] for r in db.execute("PRAGMA table_info(measurement_session)")}
        measurement_cols = {r[1] for r in db.execute("PRAGMA table_info(measurement)")}
        benchmark_cols = {r[1] for r in db.execute("PRAGMA table_info(battery_benchmark_result)")}
        if not {"scope_key"}.issubset(session_cols) or not {"scope_key", "session_id", "elapsed_time", "voltage1", "voltage2", "id"}.issubset(measurement_cols):
            raise RuntimeError("Scope Key migration must run first; required persisted Scope Key columns are missing")
        if not {"result_id", "session_id", "start_voltage", "end_voltage", "voltage_drop"}.issubset(benchmark_cols):
            raise RuntimeError("Benchmark schema missing required derived fields")

        db.execute("DROP TRIGGER IF EXISTS trg_battery_benchmark_derive_measurement_fields")
        db.executescript(TRIGGER_SQL)
        rows = db.execute("SELECT result_id, session_id FROM battery_benchmark_result").fetchall()
        updated = 0
        unknown = 0
        for result_id, session_id in rows:
            first = db.execute(
                """SELECT CASE s.scope_key WHEN 'BATTERY:CH1' THEN m.voltage1 WHEN 'BATTERY:CH2' THEN m.voltage2 END
                   FROM measurement m JOIN measurement_session s ON s.session_id=m.session_id
                  WHERE m.session_id=? AND s.scope_key IN ('BATTERY:CH1','BATTERY:CH2')
                    AND CASE s.scope_key WHEN 'BATTERY:CH1' THEN m.voltage1 WHEN 'BATTERY:CH2' THEN m.voltage2 END IS NOT NULL
                  ORDER BY m.elapsed_time ASC,m.id ASC LIMIT 1""", (session_id,)
            ).fetchone()
            last = db.execute(
                """SELECT CASE s.scope_key WHEN 'BATTERY:CH1' THEN m.voltage1 WHEN 'BATTERY:CH2' THEN m.voltage2 END
                   FROM measurement m JOIN measurement_session s ON s.session_id=m.session_id
                  WHERE m.session_id=? AND s.scope_key IN ('BATTERY:CH1','BATTERY:CH2')
                    AND CASE s.scope_key WHEN 'BATTERY:CH1' THEN m.voltage1 WHEN 'BATTERY:CH2' THEN m.voltage2 END IS NOT NULL
                  ORDER BY m.elapsed_time DESC,m.id DESC LIMIT 1""", (session_id,)
            ).fetchone()
            if first is None or last is None:
                unknown += 1
                continue
            start_voltage, end_voltage = float(first[0]), float(last[0])
            db.execute(
                "UPDATE battery_benchmark_result SET start_voltage=?,end_voltage=?,voltage_drop=? WHERE result_id=?",
                (start_voltage,end_voltage,start_voltage-end_voltage,result_id),
            )
            updated += 1
        db.commit()
        print(f"BATTERY_BENCHMARK_V2_PASS updated={updated}/{len(rows)} unknown_scope_skipped={unknown}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Explicitly migrate Battery Benchmark derived fields.")
    parser.add_argument("--db", help="Absolute existing DB path or MINI4WD_DB_PATH")
    args = parser.parse_args()
    main(args.db)
