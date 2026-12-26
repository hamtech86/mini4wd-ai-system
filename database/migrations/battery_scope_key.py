"""Explicit additive migration for authoritative Battery Scope Key columns.

Run only after operator backup and dry-run review. Never infers or backfills
legacy Scope Keys, and never updates existing Benchmark Result rows.
"""
import argparse
import sqlite3
from database.path_resolver import connect_database, resolve_database_path

CHANNEL_SQL = """CASE s.scope_key
    WHEN 'BATTERY:CH1' THEN m.voltage1
    WHEN 'BATTERY:CH2' THEN m.voltage2
END"""

VALIDATION_TRIGGER_SQL = """
CREATE TRIGGER trg_battery_benchmark_require_scope_key
BEFORE INSERT ON battery_benchmark_result
FOR EACH ROW
WHEN NOT EXISTS (
    SELECT 1 FROM measurement_session s
     WHERE s.session_id=NEW.session_id
       AND s.scope_key IN ('BATTERY:CH1','BATTERY:CH2')
       AND EXISTS (SELECT 1 FROM measurement m WHERE m.session_id=NEW.session_id)
       AND NOT EXISTS (
           SELECT 1 FROM measurement m
            WHERE m.session_id=NEW.session_id
              AND (m.scope_key IS NULL OR m.scope_key != s.scope_key)
       )
)
BEGIN
    SELECT RAISE(ABORT, 'Battery Scope Key missing, invalid, or inconsistent');
END;
"""

TRIGGER_SQL = f"""
CREATE TRIGGER trg_battery_benchmark_derive_measurement_fields
AFTER INSERT ON battery_benchmark_result
FOR EACH ROW
BEGIN
    UPDATE battery_benchmark_result
       SET start_voltage = (
           SELECT {CHANNEL_SQL} FROM measurement m
           JOIN measurement_session s ON s.session_id=m.session_id
           WHERE m.session_id=NEW.session_id AND {CHANNEL_SQL} IS NOT NULL
           ORDER BY m.elapsed_time ASC, m.id ASC LIMIT 1
       ),
       end_voltage = (
           SELECT {CHANNEL_SQL} FROM measurement m
           JOIN measurement_session s ON s.session_id=m.session_id
           WHERE m.session_id=NEW.session_id AND {CHANNEL_SQL} IS NOT NULL
           ORDER BY m.elapsed_time DESC, m.id DESC LIMIT 1
       ),
       voltage_drop = (
           SELECT {CHANNEL_SQL} FROM measurement m
           JOIN measurement_session s ON s.session_id=m.session_id
           WHERE m.session_id=NEW.session_id AND {CHANNEL_SQL} IS NOT NULL
           ORDER BY m.elapsed_time ASC, m.id ASC LIMIT 1
       ) - (
           SELECT {CHANNEL_SQL} FROM measurement m
           JOIN measurement_session s ON s.session_id=m.session_id
           WHERE m.session_id=NEW.session_id AND {CHANNEL_SQL} IS NOT NULL
           ORDER BY m.elapsed_time DESC, m.id DESC LIMIT 1
       )
     WHERE result_id=NEW.result_id;
END;
"""

def migrate(db, dry_run=False):
    session_cols={r[1] for r in db.execute("PRAGMA table_info(measurement_session)")}
    measurement_cols={r[1] for r in db.execute("PRAGMA table_info(measurement)")}
    if not session_cols or not measurement_cols:
        raise RuntimeError("required tables missing; refusing migration")
    before=db.execute("SELECT result_id,session_id,analysis_version,measurement_count,start_voltage,end_voltage,voltage_drop FROM battery_benchmark_result ORDER BY result_id").fetchall()
    needs_session="scope_key" not in session_cols
    needs_measurement="scope_key" not in measurement_cols
    print(f"PLAN measurement_session.scope_key ADD={needs_session}")
    print(f"PLAN measurement.scope_key ADD={needs_measurement}")
    print("PLAN legacy Scope Keys: remain NULL; no inference/backfill")
    print(f"PLAN existing Benchmark Result rows: preserved count={len(before)}")
    print("PLAN benchmark derivation trigger: replace with Session Scope Key selection")
    if dry_run:
        print("SCOPE_KEY_MIGRATION_DRY_RUN_PASS")
        return
    script = ["BEGIN IMMEDIATE;"]
    if needs_session:
        script.append("ALTER TABLE measurement_session ADD COLUMN scope_key TEXT;")
    if needs_measurement:
        script.append("ALTER TABLE measurement ADD COLUMN scope_key TEXT;")
    script.append("DROP TRIGGER IF EXISTS trg_battery_benchmark_derive_measurement_fields;")
    script.append("DROP TRIGGER IF EXISTS trg_battery_benchmark_require_scope_key;")
    script.append(VALIDATION_TRIGGER_SQL)
    script.append(TRIGGER_SQL)
    try:
        db.executescript("\\n".join(script))
        after=db.execute("SELECT result_id,session_id,analysis_version,measurement_count,start_voltage,end_voltage,voltage_drop FROM battery_benchmark_result ORDER BY result_id").fetchall()
        if before != after:
            raise RuntimeError("existing Benchmark Result rows changed; rollback")
        violations=list(db.execute("PRAGMA foreign_key_check"))
        if violations:
            raise RuntimeError(f"foreign_key_check failed: {violations[:5]}")
        db.commit()
    except Exception:
        db.rollback()
        raise
    print("SCOPE_KEY_MIGRATION_PASS; no legacy Scope Key inferred; Benchmark rows unchanged")

def main(db_path=None, dry_run=False):
    path=resolve_database_path(db_path)
    with connect_database(path) as db:
        migrate(db,dry_run=dry_run)

if __name__=="__main__":
    parser=argparse.ArgumentParser(description="Explicit additive Battery Scope Key migration")
    parser.add_argument("--db",help="Absolute existing DB path or MINI4WD_DB_PATH")
    parser.add_argument("--dry-run",action="store_true",help="Print preconditions/plan without schema writes")
    args=parser.parse_args()
    main(args.db,args.dry_run)
