from battery_system.serial import BatterySerial


def test_parse_data_rejects_actual_nul_byte_without_exception():
    line = "DATA,1,CH1,1000,2.5,1.2,0,255,0,RUN\x00"
    assert BatterySerial.parse_data(line) is None


def test_parse_data_rejects_escaped_nul_marker_without_exception():
    line = r"DATA,1,CH1,1000,2.5,1.2,0,255,0,RUN\x00"
    assert BatterySerial.parse_data(line) is None


def test_parse_data_accepts_normal_data_line():
    line = "DATA,1,CH1,1000,2.5,1.2,0,255,0,RUN"
    sample = BatterySerial.parse_data(line)
    assert sample is not None
    assert sample.channel == 1
    assert sample.current == 2.5
    assert sample.voltage == 1.2
