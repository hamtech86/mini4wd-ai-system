-- Battery Database + Benchmark Analysis
-- Additive, idempotent schema. Does not modify shared measurement tables.

CREATE TABLE IF NOT EXISTS battery_model (
    battery_model_id INTEGER PRIMARY KEY AUTOINCREMENT,
    model_code TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    chemistry TEXT,
    nominal_voltage REAL,
    capacity_nominal_mah REAL,
    manufacturer TEXT,
    data_confidence REAL,
    notes TEXT,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
    is_deleted INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS battery_instance (
    instance_id TEXT PRIMARY KEY,
    battery_model_id INTEGER NOT NULL,
    serial_number TEXT,
    nickname TEXT,
    notes TEXT,
    lifecycle_status TEXT NOT NULL DEFAULT 'ACTIVE',
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
    is_deleted INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY (battery_model_id) REFERENCES battery_model(battery_model_id)
);

CREATE TABLE IF NOT EXISTS battery_benchmark_result (
    result_id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    instance_id TEXT,
    analysis_version TEXT NOT NULL,
    measurement_count INTEGER NOT NULL DEFAULT 0,
    start_voltage REAL,
    end_voltage REAL,
    avg_voltage REAL,
    avg_current REAL,
    avg_power REAL,
    max_current REAL,
    max_power REAL,
    discharge_time_s REAL,
    voltage_drop REAL,
    capacity_ah REAL,
    capacity_mah REAL,
    energy_wh REAL,
    voltage_stddev REAL,
    current_stddev REAL,
    power_stddev REAL,
    voltage_hold_score REAL,
    stability_score REAL,
    capacity_score REAL,
    power_score REAL,
    overall_score REAL,
    internal_resistance_mohm REAL,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(session_id, analysis_version),
    FOREIGN KEY (session_id) REFERENCES measurement_session(session_id),
    FOREIGN KEY (instance_id) REFERENCES battery_instance(instance_id)
);

CREATE INDEX IF NOT EXISTS idx_battery_instance_model ON battery_instance(battery_model_id);
CREATE INDEX IF NOT EXISTS idx_benchmark_session ON battery_benchmark_result(session_id);
CREATE INDEX IF NOT EXISTS idx_benchmark_instance ON battery_benchmark_result(instance_id);

-- Derive voltage fields from the channel explicitly recorded by Session Scope Key.
-- NULL/unknown Scope Key leaves derived values NULL; it never guesses a channel.
CREATE TRIGGER IF NOT EXISTS trg_battery_benchmark_derive_measurement_fields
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
     WHERE result_id = NEW.result_id;
END;

-- Reject new Battery Benchmark rows unless Session and every Measurement carry one valid Scope Key.
CREATE TRIGGER IF NOT EXISTS trg_battery_benchmark_require_scope_key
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

-- Tamiya Neo Champ preset.
INSERT OR IGNORE INTO battery_model
    (model_code, name, chemistry, nominal_voltage, capacity_nominal_mah, manufacturer, data_confidence, notes)
VALUES
    ('NEO_CHAMP', 'Neo Champ', 'NiMH', 1.2, 950.0, 'Tamiya', 1.0,
     'Tamiya Neo Champ preset. Nominal voltage 1.2V; nominal capacity 950mAh.');
