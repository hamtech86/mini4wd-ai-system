import sqlite3
import pytest
from database.migrations.battery_scope_key import migrate

def make_db():
    db=sqlite3.connect(":memory:")
    db.execute("CREATE TABLE measurement_session(session_id TEXT PRIMARY KEY)")
    db.execute("""CREATE TABLE measurement(id INTEGER PRIMARY KEY,session_id TEXT,
        voltage1 REAL,voltage2 REAL,elapsed_time REAL)""")
    db.execute("""CREATE TABLE battery_benchmark_result(result_id INTEGER PRIMARY KEY,
        session_id TEXT,analysis_version TEXT,measurement_count INTEGER,
        start_voltage REAL,end_voltage REAL,voltage_drop REAL)""")
    db.execute("INSERT INTO measurement_session VALUES('S')")
    db.execute("INSERT INTO measurement VALUES(1,'S',1.41,1.22,0)")
    db.execute("INSERT INTO measurement VALUES(2,'S',1.31,1.12,1)")
    db.execute("INSERT INTO battery_benchmark_result VALUES(1,'S','legacy',2,1.4,1.3,0.1)")
    return db

def test_scope_key_migration_dry_run_and_existing_results_unchanged():
    db=make_db()
    before=db.execute("SELECT * FROM battery_benchmark_result").fetchall()
    migrate(db,dry_run=True)
    assert db.execute("SELECT * FROM battery_benchmark_result").fetchall()==before
    assert "scope_key" not in {r[1] for r in db.execute("PRAGMA table_info(measurement_session)")}

def test_trigger_uses_session_scope_key_when_both_channels_populated():
    db=make_db()
    migrate(db)
    db.execute("UPDATE measurement_session SET scope_key='BATTERY:CH2'")
    db.execute("UPDATE measurement SET scope_key='BATTERY:CH2'")
    db.execute("""INSERT INTO battery_benchmark_result
        (result_id,session_id,analysis_version,measurement_count) VALUES(2,'S','v2',2)""")
    row=db.execute("SELECT start_voltage,end_voltage,voltage_drop FROM battery_benchmark_result WHERE result_id=2").fetchone()
    assert row[:2] == (1.22, 1.12)
    assert row[2] == pytest.approx(0.1)
    assert db.execute("SELECT * FROM battery_benchmark_result WHERE result_id=1").fetchone()[-3:]==(1.4,1.3,0.1)

def test_invalid_scope_key_rejects_new_benchmark_insert():
    db=make_db()
    migrate(db)
    db.execute("UPDATE measurement_session SET scope_key=NULL")
    db.execute("UPDATE measurement SET scope_key=NULL")
    try:
        db.execute("""INSERT INTO battery_benchmark_result
            (result_id,session_id,analysis_version,measurement_count) VALUES(4,'S','bad',2)""")
        assert False, "invalid Scope Key must be rejected"
    except sqlite3.IntegrityError as exc:
        assert "Scope Key" in str(exc)

def test_unknown_scope_key_does_not_guess_or_backfill():
    db=make_db()
    migrate(db)
    assert db.execute("SELECT scope_key FROM measurement_session WHERE session_id='S'").fetchone() == (None,)
    assert db.execute("SELECT scope_key FROM measurement WHERE session_id='S'").fetchall() == [(None,), (None,)]
    with pytest.raises(sqlite3.IntegrityError, match="Scope Key"):
        db.execute("""INSERT INTO battery_benchmark_result
            (result_id,session_id,analysis_version,measurement_count) VALUES(3,'S','v3',2)""")
