from battery_system.serial import BatterySerial


VALID_CH1 = "DATA,BATTERY_DISCHARGER_V1,CH1,1000,2.500,1.200,0,255,0,RUN"
VALID_CH2 = "DATA,BATTERY_DISCHARGER_V1,CH2,2000,3.125,1.100,0,128,0,COMPLETE"


def test_parse_data_accepts_firmware_v1_frame_and_maps_channels_independently():
    ch1 = BatterySerial.parse_data(VALID_CH1)
    ch2 = BatterySerial.parse_data(VALID_CH2)

    assert ch1 is not None and ch2 is not None
    assert (ch1.channel, ch1.elapsed_sec, ch1.current, ch1.voltage, ch1.pwm, ch1.state) == (
        1, 1.0, 2.5, 1.2, 255, "RUN"
    )
    assert (ch2.channel, ch2.elapsed_sec, ch2.current, ch2.voltage, ch2.pwm, ch2.state) == (
        2, 2.0, 3.125, 1.1, 128, "COMPLETE"
    )


def test_parse_data_rejects_legacy_six_field_stop_frame():
    sample, reason = BatterySerial.parse_data_with_reason(
        "DATA,BATTERY_DISCHARGER,0,0,0,STOP"
    )
    assert sample is None
    assert reason == "field_count"


def test_parse_data_rejects_unsupported_model_and_extra_or_missing_fields():
    cases = [
        ("DATA,1,CH1,1000,2.5,1.2,0,255,0,RUN", "unsupported_model"),
        (VALID_CH1 + ",EXTRA", "field_count"),
        (",".join(VALID_CH1.split(",")[:-1]), "field_count"),
    ]
    for line, expected in cases:
        sample, reason = BatterySerial.parse_data_with_reason(line)
        assert sample is None
        assert reason == expected


def test_parse_data_rejects_malformed_csv():
    sample, reason = BatterySerial.parse_data_with_reason(
        'DATA,"BATTERY_DISCHARGER_V1,CH1,1000,2.5,1.2,0,255,0,RUN'
    )
    assert sample is None
    assert reason == "invalid_csv"


def test_parse_data_rejects_actual_and_escaped_nul():
    for line in (VALID_CH1 + "\x00", VALID_CH1 + r"\x00"):
        sample, reason = BatterySerial.parse_data_with_reason(line)
        assert sample is None
        assert reason == "nul_byte"


def test_parse_data_rejects_invalid_channel_elapsed_and_reserved_fields():
    cases = [
        (VALID_CH1.replace(",CH1,", ",CH3,"), "invalid_channel"),
        (VALID_CH1.replace(",1000,", ",1.5,"), "invalid_elapsed"),
        (VALID_CH1.replace(",1000,", ",4294967296,"), "elapsed_out_of_range"),
        (VALID_CH1.replace(",0,255,0,", ",1,255,0,"), "invalid_reserved_field"),
    ]
    for line, expected in cases:
        sample, reason = BatterySerial.parse_data_with_reason(line)
        assert sample is None
        assert reason == expected


def test_parse_data_rejects_non_finite_and_negative_measurements():
    cases = [
        (VALID_CH1.replace(",2.500,", ",NaN,"), "non_finite_measurement"),
        (VALID_CH1.replace(",2.500,", ",Inf,"), "non_finite_measurement"),
        (VALID_CH1.replace(",1.200,", ",-1.2,"), "negative_measurement"),
    ]
    for line, expected in cases:
        sample, reason = BatterySerial.parse_data_with_reason(line)
        assert sample is None
        assert reason == expected


def test_parse_data_rejects_invalid_pwm_and_unknown_state():
    cases = [
        (VALID_CH1.replace(",255,0,RUN", ",256,0,RUN"), "pwm_out_of_range"),
        (VALID_CH1.replace(",255,0,RUN", ",-1,0,RUN"), "invalid_pwm"),
        (VALID_CH1.replace(",255,0,RUN", "," + ("9" * 5000) + ",0,RUN"), "invalid_pwm"),
        (VALID_CH1.replace(",255,0,RUN", ",255,0,PAUSED"), "unknown_state"),
    ]
    for line, expected in cases:
        sample, reason = BatterySerial.parse_data_with_reason(line)
        assert sample is None
        assert reason == expected


def test_non_data_line_is_not_counted_as_parser_rejection():
    sample, reason = BatterySerial.parse_data_with_reason("DEBUG,CH1,SHUNT=0.1")
    assert sample is None
    assert reason == "not_data_frame"
