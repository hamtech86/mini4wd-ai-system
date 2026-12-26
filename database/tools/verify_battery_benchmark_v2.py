"""Verify Battery Benchmark v2 against raw Measurement data."""
import argparse
import sqlite3

from database.path_resolver import connect_database, resolve_database_path


def main(db_path=None):
    path = resolve_database_path(db_path)
    with connect_database(path, readonly=True) as db:
        rows = db.execute("SELECT result_id, session_id, start_voltage, end_voltage, voltage_drop FROM battery_benchmark_result ORDER BY result_id DESC").fetchall()
        if not rows:
            print("NO_BENCHMARK_RESULT")
            return 2
        checked = 0
        for result_id, session_id, stored_start, stored_end, stored_drop in rows:
            first = db.execute("SELECT CASE s.scope_key WHEN 'BATTERY:CH1' THEN m.voltage1 WHEN 'BATTERY:CH2' THEN m.voltage2 END FROM measurement m JOIN measurement_session s ON s.session_id=m.session_id WHERE m.session_id=? AND CASE s.scope_key WHEN 'BATTERY:CH1' THEN m.voltage1 WHEN 'BATTERY:CH2' THEN m.voltage2 END IS NOT NULL ORDER BY m.elapsed_time ASC, m.id ASC LIMIT 1", (session_id,)).fetchone()
            last = db.execute("SELECT CASE s.scope_key WHEN 'BATTERY:CH1' THEN m.voltage1 WHEN 'BATTERY:CH2' THEN m.voltage2 END FROM measurement m JOIN measurement_session s ON s.session_id=m.session_id WHERE m.session_id=? AND CASE s.scope_key WHEN 'BATTERY:CH1' THEN m.voltage1 WHEN 'BATTERY:CH2' THEN m.voltage2 END IS NOT NULL ORDER BY elapsed_time DESC, m.id DESC LIMIT 1", (session_id,)).fetchone()
            if first is None or last is None:
                print(f"result_id={result_id} session_id={session_id}: NO_RAW_MEASUREMENT")
                continue
            expected_start = float(first[0]); expected_end = float(last[0]); expected_drop = expected_start - expected_end
            ok = (stored_start is not None and stored_end is not None and stored_drop is not None and abs(float(stored_start)-expected_start) < 1e-9 and abs(float(stored_end)-expected_end) < 1e-9 and abs(float(stored_drop)-expected_drop) < 1e-9)
            print(f"result_id={result_id} session_id={session_id} start={stored_start} expected={expected_start} end={stored_end} expected={expected_end} drop={stored_drop} expected={expected_drop} => {'PASS' if ok else 'FAIL'}")
            checked += 1
            if not ok:
                return 1
        if checked == 0:
            print("NO_RESULT_WITH_RAW_MEASUREMENT")
            return 2
        print(f"BATTERY_BENCHMARK_V2_E2E_PASS checked={checked}")
        return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Verify an existing Mini4WD database.")
    parser.add_argument("--db", help="Absolute path to an existing database (or set MINI4WD_DB_PATH).")
    args = parser.parse_args()
    raise SystemExit(main(args.db))
