"""Tests for luxmodbus.registers — decode engine and map invariants."""

from __future__ import annotations

import pytest

from luxmodbus.registers import (
    FLAG_REGISTERS,
    HOLD_REGISTERS,
    INPUT_REGISTERS,
    SELECT_REGISTERS,
    TIME_REGISTERS,
    ByteSelect,
    Measurement,
    RegisterBank,
    ValueType,
    decode_firmware_version,
    decode_flags,
    decode_holds,
    decode_inputs,
    decode_model,
    decode_model_code,
    decode_select,
    decode_status,
    decode_time,
    decode_value,
    encode_time,
    encode_value,
    find_hold,
    find_input,
    mapped_hold_addresses,
    mapped_input_addresses,
    set_flag,
    set_select,
)

# --- Scalar decoding ---------------------------------------------------------


def test_voltage_scale():
    pv1 = find_input("pv1_voltage")
    assert decode_value(pv1, {1: 2503}) == 250.3


def test_frequency_scale():
    fac = find_input("grid_frequency")
    assert decode_value(fac, {15: 5001}) == 50.01


def test_unit_scale_returns_int():
    # Power has scale 1.0 -> value stays an int, not 123.0.
    ppv1 = find_input("pv1_power")
    value = decode_value(ppv1, {7: 123})
    assert value == 123
    assert isinstance(value, int)


def test_missing_register_is_none():
    assert decode_value(find_input("pv1_voltage"), {}) is None


# --- Encoding (write path) ---------------------------------------------------


def test_encode_value_applies_inverse_scale():
    cv = find_hold("charge_voltage")
    assert encode_value(cv, 53.0) == 530  # 53.0 V / 0.1


def test_encode_value_unit_scale_is_identity():
    rate = find_hold("system_charge_rate")
    assert encode_value(rate, 75) == 75


def test_encode_value_round_trips_decode():
    cv = find_hold("charge_voltage")
    assert decode_value(cv, {cv.address: encode_value(cv, 53.0)}) == 53.0


def test_encode_value_signed_round_trips():
    # battery_current is s16 @ 0.1 A; -1.0 A -> -10 -> two's-complement word.
    current = find_input("battery_current")
    word = encode_value(current, -1.0)
    assert decode_value(current, {current.address: word}) == -1.0


@pytest.mark.parametrize("value", [49.0, 60.0])
def test_encode_value_rejects_out_of_range(value):
    with pytest.raises(ValueError, match="charge_voltage"):
        encode_value(find_hold("charge_voltage"), value)


@pytest.mark.parametrize("key", ["serial_number", "soc", "power_factor"])
def test_encode_value_rejects_non_numeric(key):
    with pytest.raises(ValueError, match="numeric"):
        encode_value(find_input(key), 1)


def test_encode_value_rejects_32bit():
    with pytest.raises(ValueError, match="32-bit"):
        encode_value(find_input("pv1_energy_total"), 1.0)


# --- Signed values -----------------------------------------------------------


def test_signed_battery_current_negative():
    cur = find_input("battery_current")
    # 0xFFFF as S16 == -1 raw -> -0.1 A
    assert decode_value(cur, {98: 0xFFFF}) == pytest.approx(-0.1)


def test_signed_cell_temperature_negative():
    tmin = find_input("min_cell_temperature")
    # -50 raw (0.1C) -> -5.0 C
    assert decode_value(tmin, {104: 0x10000 - 50}) == -5.0


# --- 32-bit, little-word-first ----------------------------------------------


def test_u32_combines_low_then_high():
    total = find_input("pv1_energy_total")
    assert total.type is ValueType.U32
    assert total.addresses() == (40, 41)
    # low=0x0001 high=0x0002 -> 0x00020001 = 131073, * 0.1 = 13107.3
    assert decode_value(total, {40: 1, 41: 2}) == round(131073 * 0.1, 3)


def test_u32_requires_both_words():
    total = find_input("pv1_energy_total")
    assert decode_value(total, {40: 1}) is None


# --- Byte-packed register 5 (SOC low / SOH high) -----------------------------


def test_soc_and_soh_share_register_5():
    soc = find_input("soc")
    soh = find_input("soh")
    assert soc.address == soh.address == 5
    raw = {5: (95 << 8) | 87}  # high byte 95, low byte 87
    assert decode_value(soc, raw) == 87
    assert decode_value(soh, raw) == 95
    assert soc.byte is ByteSelect.LOW
    assert soh.byte is ByteSelect.HIGH


# --- Power factor transform --------------------------------------------------


def test_power_factor_under_and_over():
    pf = find_input("power_factor")
    assert decode_value(pf, {19: 1000}) == 1.0
    assert decode_value(pf, {19: 950}) == 0.95
    assert decode_value(pf, {19: 1100}) == pytest.approx(-0.1)  # (1000-1100)/1000


# --- decode_inputs -----------------------------------------------------------


def test_decode_inputs_only_present_keys():
    out = decode_inputs({1: 2400, 4: 530, 5: (90 << 8) | 88})
    assert out == {"pv1_voltage": 240.0, "battery_voltage": 53.0, "soc": 88, "soh": 90}


# --- Flag registers ----------------------------------------------------------


def test_decode_flags_func_en():
    func_en = next(f for f in FLAG_REGISTERS if f.address == 21)
    # bit7 AC charge + bit15 feed-in grid set.
    value = (1 << 7) | (1 << 15)
    flags = decode_flags(value, func_en)
    assert flags["ac_charge_enable"] is True
    assert flags["feed_in_grid"] is True
    assert flags["eps_enable"] is False


def test_set_flag_round_trip():
    func_en = next(f for f in FLAG_REGISTERS if f.address == 21)
    ac_charge = next(f for f in func_en.flags if f.key == "ac_charge_enable")
    on = set_flag(0, ac_charge, True)
    assert on == (1 << 7)
    assert set_flag(on, ac_charge, False) == 0


def test_set_flag_stays_16_bit():
    func_en = next(f for f in FLAG_REGISTERS if f.address == 21)
    feed_in = next(f for f in func_en.flags if f.key == "feed_in_grid")
    assert set_flag(0xFFFF, feed_in, False) == 0x7FFF


# --- Map invariants ----------------------------------------------------------


def test_input_keys_unique():
    keys = [d.key for d in INPUT_REGISTERS]
    assert len(keys) == len(set(keys))


def test_hold_keys_unique():
    keys = [d.key for d in HOLD_REGISTERS]
    assert len(keys) == len(set(keys))


def test_banks_are_correct():
    assert all(d.bank is RegisterBank.INPUT for d in INPUT_REGISTERS)
    assert all(d.bank is RegisterBank.HOLD for d in HOLD_REGISTERS)


def test_writable_only_on_hold():
    assert all(not d.writable for d in INPUT_REGISTERS)


def test_scaled_registers_have_units():
    # Anything with a real measurement (not enum/none/count) should carry a unit.
    unitless = {
        Measurement.NONE,
        Measurement.ENUM,
        Measurement.COUNT,
        Measurement.POWER_FACTOR,
    }
    for d in INPUT_REGISTERS:
        if d.measurement not in unitless:
            assert d.unit is not None, f"{d.key} missing unit"


def test_mapped_addresses_include_high_words():
    addrs = mapped_input_addresses()
    assert 40 in addrs and 41 in addrs  # pv1_energy_total U32
    assert 5 in addrs


def test_decode_holds():
    out = decode_holds({64: 80, 99: 530})
    assert out["system_charge_rate"] == 80  # scale 1
    assert out["charge_voltage"] == 53.0  # 530 * 0.1


def test_find_hold_lookup():
    rate = find_hold("system_charge_rate")
    assert rate is not None
    assert rate.address == 64
    assert rate.writable is True
    assert find_hold("nonexistent") is None


def test_value_min_max_ordered():
    for d in HOLD_REGISTERS:
        if d.value_min is not None and d.value_max is not None:
            assert d.value_min <= d.value_max


# --- Time registers ----------------------------------------------------------


def test_decode_time_low_hour_high_minute():
    # register packs hour in the low byte, minute in the high byte.
    assert decode_time((45 << 8) | 9) == (9, 45)  # 09:45


def test_encode_time_round_trip():
    for hour, minute in ((0, 0), (9, 45), (23, 59)):
        assert decode_time(encode_time(hour, minute)) == (hour, minute)


def test_ac_charge_slot_one_enabled_by_default():
    start = next(t for t in TIME_REGISTERS if t.key == "ac_charge_start")
    assert start.address == 68
    assert start.enabled_default is True
    slot2 = next(t for t in TIME_REGISTERS if t.key == "ac_charge_start_2")
    assert slot2.enabled_default is False


def test_time_keys_unique_and_addresses_mapped():
    keys = [t.key for t in TIME_REGISTERS]
    assert len(keys) == len(set(keys))
    mapped = mapped_hold_addresses()
    assert all(t.address in mapped for t in TIME_REGISTERS)


# --- Select registers --------------------------------------------------------


def test_on_grid_working_mode_select_bit11():
    select = next(s for s in SELECT_REGISTERS if s.key == "on_grid_working_mode")
    assert select.address == 110
    assert select.options == ("Self-Consumption", "Charge-First")
    # bit 11 clear -> first option; set -> second.
    assert decode_select(0, select) == "Self-Consumption"
    assert decode_select(1 << 11, select) == "Charge-First"


def test_set_select_preserves_other_bits():
    select = next(s for s in SELECT_REGISTERS if s.key == "on_grid_working_mode")
    # Other bits (e.g. bit 0) must survive a write to the select's field.
    assert set_select(0b1, select, "Charge-First") == (1 << 11) | 0b1
    assert set_select((1 << 11) | 0b1, select, "Self-Consumption") == 0b1


def test_select_address_mapped_for_discovery():
    assert all(s.address in mapped_hold_addresses() for s in SELECT_REGISTERS)


def test_on_grid_working_mode_not_a_switch_flag():
    function_en1 = next(f for f in FLAG_REGISTERS if f.address == 110)
    assert all(flag.key != "on_grid_working_mode" for flag in function_en1.flags)


def test_extended_select_round_trips():
    grid_type = next(s for s in SELECT_REGISTERS if s.key == "grid_type")
    assert decode_select(set_select(0, grid_type, "Single 230V"), grid_type) == "Single 230V"
    output_priority = next(s for s in SELECT_REGISTERS if s.key == "output_priority")
    assert decode_select(set_select(0, output_priority, "PV First"), output_priority) == "PV First"


def test_extended_selects_default_off():
    new = [s for s in SELECT_REGISTERS if s.key != "on_grid_working_mode"]
    assert new and all(not s.enabled_default for s in new)


# --- Extended hold settings (spec Table 8) -----------------------------------


def test_float_charge_voltage_bounds_and_scale():
    fcv = find_hold("float_charge_voltage")
    assert fcv.address == 144
    assert fcv.writable is True
    assert (fcv.value_min, fcv.value_max) == (50.0, 56.0)
    assert encode_value(fcv, 53.0) == 530  # 53.0 V / 0.1
    assert decode_value(fcv, {144: 530}) == 53.0


@pytest.mark.parametrize("value", [49.9, 56.1])
def test_float_charge_voltage_rejects_out_of_range(value):
    with pytest.raises(ValueError, match="float_charge_voltage"):
        encode_value(find_hold("float_charge_voltage"), value)


def test_firmware_code_decodes_ascii():
    fw = find_hold("firmware_code")
    assert fw.address == 7
    assert fw.writable is False
    assert fw.addresses() == (7, 8)
    # "AAAB" -> reg 7 = 'A','A'; reg 8 = 'A','B' (low byte first).
    raw = {7: (ord("A") << 8) | ord("A"), 8: (ord("B") << 8) | ord("A")}
    assert decode_value(fw, raw) == "AAAB"


def test_extended_hold_settings_default_off():
    extended = {
        "firmware_code",
        "float_charge_voltage",
        "battery_nominal_voltage",
        "bat_low_voltage",
        "bat_stop_charge_voltage",
        "max_gen_charge_battery_current",
    }
    for key in extended:
        assert find_hold(key).enabled_default is False, key


@pytest.mark.parametrize(
    ("key", "observed"),
    [
        ("charge_current_limit", 146),  # spec nominal max was 140
        ("discharge_current_limit", 146),
        ("feed_in_grid_power_rate", 120),  # spec nominal max was 100
        ("discharge_cutoff_soc", 5),  # spec nominal min was 10
    ],
)
def test_relaxed_bounds_accept_live_values(key, observed):
    # Bounds were widened so the inverter's own reported values round-trip.
    defn = find_hold(key)
    assert encode_value(defn, observed) == observed


def test_discovered_gen_charge_voltage():
    defn = find_hold("gen_charge_start_voltage")
    assert defn.address == 194
    assert decode_value(defn, {194: 400}) == 40.0  # live value
    assert encode_value(defn, 40.0) == 400


def test_discovered_lead_acid_temp_is_signed():
    defn = find_hold("lead_acid_temp_lower_discharge")
    assert defn.type is ValueType.S16
    assert decode_value(defn, {106: 0xFF38}) == -20.0  # live value, signed


def test_discovered_smart_load_default_off():
    for key in ("smart_load_on_voltage", "ac_couple_end_voltage", "gen_charge_end_soc"):
        assert find_hold(key).enabled_default is False, key


# --- Status decoding + enabled-default parity --------------------------------


@pytest.mark.parametrize(
    ("value", "label"),
    [
        (0, "Standby"),
        (4, "Solar to load, surplus to grid"),  # the live unit reported this
        (32, "AC charging battery"),
        (192, "Off-grid: solar and battery to backup"),
    ],
)
def test_decode_status(value, label):
    assert decode_status(value) == label


def test_decode_status_unknown_is_none():
    assert decode_status(0x99) is None


def test_parity_sensors_enabled_by_default():
    # Sensors the original integration showed; re-enabled for parity.
    for key in (
        "inverter_current",
        "pv3_voltage",
        "pv3_power",
        "pv3_energy_today",
        "pv3_energy_total",
        "eps_energy_today",
        "eps_energy_total",
    ):
        assert find_input(key).enabled_default is True, key


# --- Grid-support / peak-shaving registers (spec Table 8) --------------------


def test_freq_derate_scale_and_bounds():
    defn = find_hold("over_freq_derate_start")
    assert defn.address == 115
    assert decode_value(defn, {115: 5025}) == 50.25  # live value
    assert encode_value(defn, 50.25) == 5025


def test_volt_watt_curve_percentages_unbounded():
    # The Q(V)/P(Q) curve points have no documented range, so no bounds.
    for key in ("q3_qv", "q4_qv", "p1_qp", "p4_qp"):
        defn = find_hold(key)
        assert defn.value_min is None and defn.value_max is None
        assert defn.writable is True


def test_peak_shaving_power_in_kw():
    defn = find_hold("grid_peak_shaving_power")
    assert defn.address == 206
    assert defn.unit == "kW"
    assert decode_value(defn, {206: 100}) == 10.0  # 0.1 kW scale


@pytest.mark.parametrize(
    ("key", "address"),
    [
        ("peak_shaving_start", 209),
        ("peak_shaving_end_2", 212),
        ("gen_start", 256),
        ("gen_end_2", 259),
    ],
)
def test_new_time_registers(key, address):
    reg = next(t for t in TIME_REGISTERS if t.key == key)
    assert reg.address == address
    assert reg.enabled_default is False
    assert reg.address in mapped_hold_addresses()  # polled & diffed for discovery


# --- Extended model-specific input registers (capture-discovered) ------------


def test_extended_input_registers_decode():
    # Values taken from a real capture (input bank).
    assert decode_value(find_input("bat_voltage_sample"), {107: 524}) == 52.4
    assert decode_value(find_input("half_bus_voltage"), {120: 1876}) == 187.6
    assert decode_value(find_input("inverter_current_s"), {190: 50}) == 0.5
    # PV4 total is a 32-bit little-word-first pair at 224/225.
    pv4_total = find_input("pv4_energy_total")
    assert pv4_total.type is ValueType.U32
    assert pv4_total.addresses() == (224, 225)


def test_extended_input_registers_default_off():
    # All capture-discovered extras are model-specific -> disabled by default.
    for key in ("inverter_power_s", "eps_l1_power", "pv4_voltage", "smart_load_power"):
        assert find_input(key).enabled_default is False


def test_extended_input_addresses_now_mapped():
    # These were flagged UNKNOWN by discovery before being added.
    mapped = mapped_input_addresses()
    assert {107, 120, 180, 192, 217, 232}.issubset(mapped)


def test_power_factor_s_and_t_use_transform():
    assert decode_value(find_input("power_factor_s"), {192: 950}) == 0.95
    assert decode_value(find_input("power_factor_t"), {205: 1100}) == pytest.approx(-0.1)


# --- ASCII serial number -----------------------------------------------------


def test_serial_number_decodes_ascii():
    sn = find_input("serial_number")
    assert sn.type is ValueType.ASCII
    assert sn.word_count == 5
    assert sn.addresses() == (115, 116, 117, 118, 119)
    # Real capture: low byte first, two chars per register.
    raw = {115: 0x3033, 116: 0x3233, 117: 0x3533, 118: 0x3130, 119: 0x3730}
    assert decode_value(sn, raw) == "3032350107"


def test_serial_number_partial_is_none():
    sn = find_input("serial_number")
    assert decode_value(sn, {115: 0x3033}) is None  # missing 116-119


def test_serial_number_strips_padding():
    sn = find_input("serial_number")
    raw = {115: 0x4241, 116: 0x0000, 117: 0x0000, 118: 0x0000, 119: 0x0000}  # "AB" + nulls
    assert decode_value(sn, raw) == "AB"


def test_serial_number_in_decoded_inputs():
    raw = {115: 0x3033, 116: 0x3233, 117: 0x3533, 118: 0x3130, 119: 0x3730}
    assert decode_inputs(raw)["serial_number"] == "3032350107"


# --- BMS current-limit scale (model-dependent; deci-amp for the EAAB family) --


def test_bms_limit_uses_deci_amp_scale():
    # Live EAAB unit: reg 82 raw 1000 -> 100.0 A (was wrongly 10.0 at 0.01).
    assert decode_value(find_input("bms_limit_discharge"), {82: 1000}) == 100.0
    assert decode_value(find_input("bms_limit_charge"), {81: 1465}) == 146.5


# --- EPS L1/L2 voltage sourced from registers 127/128 ------------------------


def test_eps_l1_l2_voltage_from_127_128():
    # The user-facing EPS L1/L2 voltages live at 127/128 and ship enabled.
    l1, l2 = find_input("eps_voltage_l1n"), find_input("eps_voltage_l2n")
    assert (l1.address, l1.name, l1.enabled_default) == (127, "EPS L1 Voltage", True)
    assert (l2.address, l2.name, l2.enabled_default) == (128, "EPS L2 Voltage", True)
    # Live capture values.
    assert decode_value(l1, {127: 2668}) == 266.8
    assert decode_value(l2, {128: 1926}) == 192.6


def test_battery_temperature_default_off():
    # Inverter NTC reads an unreliable value vs the BMS cell temps; default-off.
    bt = find_input("battery_temperature")
    assert bt.address == 67
    assert bt.enabled_default is False


def test_eps_phase_registers_are_rst_and_default_off():
    # Registers 20-22 are the R/S/T phases; noise on single-phase, so default-off.
    r, s, t = (find_input(k) for k in ("eps_voltage_l1", "eps_voltage_l2", "eps_voltage_t"))
    assert (r.address, r.name) == (20, "EPS R Voltage")
    assert (s.address, s.name) == (21, "EPS S Voltage")
    assert (t.address, t.name) == (22, "EPS T Voltage")
    assert not any(d.enabled_default for d in (r, s, t))


# --- Model / firmware decoding (hold registers 7-10) -------------------------

# Live EAAB unit: 7=0x4145 ("EA"), 8=0x4241 ("AB"), 9=0x1003, 10=0x0110.
_FW_HOLDS = {7: 0x4145, 8: 0x4241, 9: 0x1003, 10: 0x0110}


def test_decode_model_code():
    assert decode_model_code(_FW_HOLDS) == "EAAB"


def test_decode_model_maps_known_code():
    assert decode_model(_FW_HOLDS) == "LXP-LB-EU 7K"


def test_decode_model_falls_back_to_raw_code():
    # An unrecognised but valid code is returned as-is, never lost.
    assert decode_model({7: (ord("Z") << 8) | ord("Z"), 8: (ord("Z") << 8) | ord("Z")}) == "ZZZZ"


def test_decode_firmware_version():
    assert decode_firmware_version(_FW_HOLDS) == "EAAB-1010"


@pytest.mark.parametrize("decoder", [decode_model_code, decode_model, decode_firmware_version])
def test_decoders_none_when_unpopulated(decoder):
    assert decoder({}) is None
    assert decoder({7: 0, 8: 0, 9: 0, 10: 0}) is None  # zero bytes are not a code


def test_decode_firmware_version_needs_version_words():
    assert decode_firmware_version({7: 0x4145, 8: 0x4241}) is None  # 9/10 absent


def test_is_hold_data_sane_valid():
    from luxmodbus import encode_time, is_hold_data_sane

    assert is_hold_data_sane({}) is True
    assert is_hold_data_sane({68: encode_time(23, 59), 69: encode_time(0, 0), 64: 100}) is True


def test_is_hold_data_sane_rejects_corrupt_time():
    from luxmodbus import is_hold_data_sane

    # Hour 25 (low byte) is invalid for AC Charge Start Time (register 68).
    assert is_hold_data_sane({68: 25 | (30 << 8)}) is False
    # Minute 60 (high byte) is invalid.
    assert is_hold_data_sane({68: 12 | (60 << 8)}) is False
    # Non-time registers with arbitrary values do not fail sanity check.
    assert is_hold_data_sane({64: 0xFFFF}) is True


def test_decode_fault_and_warning_codes():
    from luxmodbus import decode_fault_codes, decode_warning_codes

    assert decode_fault_codes(0) == []
    assert decode_fault_codes((1 << 12) | (1 << 21)) == ["UPS short circuit", "PV overvoltage"]
    assert decode_fault_codes(1 << 5) == ["Unknown fault bit 5"]

    assert decode_warning_codes(0) == []
    assert decode_warning_codes((1 << 0) | (1 << 16)) == ["Battery communication failed", "No grid connection"]
    assert decode_warning_codes(1 << 19) == ["Unknown warning bit 19"]


def test_decode_inverter_time():
    from datetime import datetime

    from luxmodbus import decode_inverter_time

    # 2026-12-07 18:25:30 -> reg12=(26 | 12<<8), reg13=(7 | 18<<8), reg14=(25 | 30<<8)
    raw = {12: 26 | (12 << 8), 13: 7 | (18 << 8), 14: 25 | (30 << 8)}
    assert decode_inverter_time(raw) == datetime(2026, 12, 7, 18, 25, 30)
    assert decode_inverter_time({}) is None
    assert decode_inverter_time({12: 0, 13: 0, 14: 0}) is None  # month 0 is invalid


def test_button_registers_and_encode():
    from luxmodbus import BUTTON_REGISTERS, encode_button_press

    reboot = next(b for b in BUTTON_REGISTERS if b.key == "reboot_inverter")
    assert encode_button_press(0x0001, reboot) == 0x0081

    clear_phases = next(b for b in BUTTON_REGISTERS if b.key == "clear_detected_phases")
    assert encode_button_press(0xFFFF, clear_phases) == 0

    clear_alarm = next(b for b in BUTTON_REGISTERS if b.key == "clear_parallel_alarm")
    assert encode_button_press(0, clear_alarm) == 1


def test_7day_schedule_registers_layout():
    from luxmodbus import SCHEDULE_7DAY_TIME_REGISTERS, is_hold_data_sane

    assert len(SCHEDULE_7DAY_TIME_REGISTERS) == 112
    by_key = {r.key: r for r in SCHEDULE_7DAY_TIME_REGISTERS}
    assert by_key["ac_charge_start_1_mon"].address == 502
    assert by_key["ac_charge_end_1_mon"].address == 503
    assert by_key["peak_shaving_end_2_sun"].address == 723
    # Sanity check also covers 7-day schedule time addresses.
    assert is_hold_data_sane({502: 25 | (0 << 8)}) is False


def test_battery_voltage_class_scaling():
    from luxmodbus import encode_value, find_hold, is_battery_voltage_register, scale_battery_voltage_bounds

    float_v = find_hold("float_charge_voltage")
    assert float_v is not None
    assert is_battery_voltage_register(float_v) is True
    assert scale_battery_voltage_bounds(50.0, 56.0, 48) == (50.0, 56.0)
    assert scale_battery_voltage_bounds(50.0, 56.0, 24) == (25.0, 28.0)
    assert scale_battery_voltage_bounds(50.0, 56.0, 12) == (12.5, 14.0)
    # Encodes 26.5V for a 24V system using scaled bounds.
    assert encode_value(float_v, 26.5, value_min=25.0, value_max=28.0) == 265

    # Grid voltage register (max > 70V) is not a battery voltage register.
    grid_v = find_hold("grid_volt_conn_low")
    assert grid_v is not None
    assert is_battery_voltage_register(grid_v) is False


def test_mapped_hold_addresses_includes_firmware_and_clock():
    mapped = mapped_hold_addresses()
    assert {7, 8, 9, 10, 12, 13, 14}.issubset(mapped)
    assert {90, 91, 119, 120, 125, 149, 150, 151, 152, 157, 161, 177, 178, 179}.issubset(mapped)


def test_encode_inverter_time_round_trip():
    from datetime import datetime

    from luxmodbus import decode_inverter_time, encode_inverter_time

    dt = datetime(2026, 12, 7, 21, 45, 12)
    encoded = encode_inverter_time(dt)
    assert set(encoded) == {12, 13, 14}
    assert decode_inverter_time(encoded) == dt
    with pytest.raises(ValueError):
        encode_inverter_time(datetime(1999, 1, 1, 0, 0, 0))


def test_decode_battery_status():
    from luxmodbus import decode_battery_status

    assert decode_battery_status(0) == "Charge Forbidden, Discharge Forbidden"
    assert decode_battery_status(2) == "Charge Forbidden, Discharge Allowed"
    assert decode_battery_status(3) == "Charge Allowed, Discharge Allowed"
    assert decode_battery_status(17) == "Charge Allowed, Discharge Forbidden (Force Charge Request)"


def test_model_aware_bms_limit_scaling():
    raw = {81: 1000, 82: 1465}
    # Default / deci-amp family (EAAB): 0.1 A
    assert decode_inputs(raw)["bms_limit_charge"] == 100.0
    assert decode_inputs(raw, model_code="EAAB")["bms_limit_discharge"] == 146.5
    # Legacy centi-amp family (AAAA): 0.01 A
    legacy = decode_inputs(raw, model_code="AAAA")
    assert legacy["bms_limit_charge"] == 10.0
    assert legacy["bms_limit_discharge"] == 14.65


def test_new_hold_registers_and_bounds():
    from luxmodbus import (
        BUTTON_REGISTERS,
        FLAG_REGISTERS,
        SELECT_REGISTERS,
        decode_select,
        encode_byte_value,
        encode_value,
        set_select,
    )

    # HOLD 125 enabled by default, 0..100 %
    off_grid = find_hold("off_grid_discharge_cutoff_soc")
    assert off_grid is not None and off_grid.address == 125 and off_grid.enabled_default is True
    assert decode_value(off_grid, {125: 3}) == 3

    # HOLD 119 signed 0.1 W
    ct = find_hold("ct_clamp_offset")
    assert ct is not None and ct.address == 119
    assert decode_value(ct, {119: 0xFFF6}) == -1.0  # -10 * 0.1
    assert encode_value(ct, -1.0) == 0xFFF6

    # HOLD 227-228 allow 0 (disabled/unset)
    assert encode_value(find_hold("bat_stop_charge_soc"), 0) == 0
    assert encode_value(find_hold("bat_stop_charge_voltage"), 0.0) == 0

    # HOLD 198 max 255 A, HOLD 103 max 255 %, HOLD 105 max 100 %
    assert find_hold("max_gen_charge_battery_current").value_max == 255
    assert find_hold("feed_in_grid_power_rate").value_max == 255
    assert find_hold("discharge_cutoff_soc").value_max == 100

    # HOLD 178 fan1/fan2 byte-packed 0.5 %
    fan1 = find_hold("fan1_max_speed")
    fan2 = find_hold("fan2_max_speed")
    assert decode_value(fan1, {178: (100 << 8) | 160}) == 80.0
    assert decode_value(fan2, {178: (100 << 8) | 160}) == 50.0
    assert encode_byte_value(0x64A0, fan1, 90.0) == (0x64 << 8) | 180
    assert encode_byte_value(0x64A0, fan2, 75.0) == (150 << 8) | 0xA0

    # HOLD 179 bit 7 peak shaving switch
    fn2 = next(f for f in FLAG_REGISTERS if f.address == 179)
    assert any(flag.key == "grid_peak_shaving_enable" and flag.bit == 7 for flag in fn2.flags)

    # HOLD 120 discharge control & gen charge type selects
    dc = next(s for s in SELECT_REGISTERS if s.key == "discharge_control_type")
    gc = next(s for s in SELECT_REGISTERS if s.key == "gen_charge_type")
    assert decode_select(0b1001_0000, dc) == "SOC"
    assert decode_select(0b1001_0000, gc) == "SOC"
    assert set_select(0b0000_0010, dc, "SOC") == 0b0001_0010
    assert set_select(0b0000_0010, gc, "SOC") == 0b1000_0010

    # Reboot button disabled by default for safety
    reboot = next(b for b in BUTTON_REGISTERS if b.key == "reboot_inverter")
    assert reboot.enabled_default is False


# --- Mirrored extended input bank (issue #21) --------------------------------


def _mirrored_eaab_bank_200() -> dict[int, int]:
    """Return a 40-register 200-239 bank matching the live EAAB-1010 capture."""
    bank = {addr: 0 for addr in range(200, 240)}
    bank.update({218: 50, 219: 520, 220: 50, 221: 90, 222: 500, 223: 540, 224: 11})
    return bank


def test_is_input_bank_mirrored_detects_exact_nonzero_copy():
    from luxmodbus import is_input_bank_mirrored

    bank = _mirrored_eaab_bank_200()
    assert is_input_bank_mirrored(bank, bank) is True


def test_is_input_bank_mirrored_rejects_all_zero_partial_or_differing():
    from luxmodbus import is_input_bank_mirrored

    # All zeroes in both banks is not proof of mirroring.
    zeros = {addr: 0 for addr in range(200, 240)}
    assert is_input_bank_mirrored(zeros, zeros) is False

    # A single differing register rules out mirroring.
    bank = _mirrored_eaab_bank_200()
    modified = dict(bank)
    modified[220] = 51
    assert is_input_bank_mirrored(modified, bank) is False

    # Missing register in either map rules out mirroring.
    incomplete = {addr: val for addr, val in bank.items() if addr != 239}
    assert is_input_bank_mirrored(incomplete, bank) is False
    assert is_input_bank_mirrored(bank, incomplete) is False

    # Non-positive count is always False.
    assert is_input_bank_mirrored(bank, bank, count=0) is False


def test_decode_inputs_gates_mirrored_bank_200_for_eaab():
    # Live LXP-LB-EU 7K (EAAB-1010) case: pv1=42W, pv2=42W, mirrored hold bank 200-239.
    raw = {7: 42, 8: 42, 28: 17, 29: 13, **_mirrored_eaab_bank_200()}

    # Without model_code or holds, pv4-pv6 are decoded as before.
    unfiltered = decode_inputs(raw)
    assert unfiltered["pv4_power"] == 50
    assert unfiltered["pv5_power"] == 90
    assert unfiltered["pv6_power"] == 500

    # With model_code="EAAB", bank 200-239 is stripped even without holds.
    filtered = decode_inputs(raw, model_code="EAAB")
    assert filtered["pv1_power"] == 42
    assert filtered["pv2_power"] == 42
    assert filtered["pv1_energy_today"] == 1.7
    assert filtered["pv2_energy_today"] == 1.3
    for key in (
        "pv4_voltage",
        "pv5_voltage",
        "pv6_voltage",
        "pv4_power",
        "pv5_power",
        "pv6_power",
        "pv4_energy_today",
        "pv4_energy_total",
        "smart_load_power",
    ):
        assert key not in filtered


def test_decode_inputs_detects_mirrored_bank_via_holds_for_unknown_model():
    bank_200 = _mirrored_eaab_bank_200()
    raw_inputs = {7: 42, 8: 42, **bank_200}
    raw_holds = dict(bank_200)

    # Unknown model code still drops bank 200-239 when it mirrors holds.
    decoded = decode_inputs(raw_inputs, model_code="ZZZZ", holds=raw_holds)
    assert decoded["pv1_power"] == 42
    assert decoded["pv2_power"] == 42
    assert "pv4_power" not in decoded
    assert "pv5_power" not in decoded
    assert "pv6_power" not in decoded
    assert "pv4_energy_today" not in decoded

    # If a real 6-MPPT inverter has differing values in bank 200-239, keep them.
    real_inputs = dict(raw_inputs)
    real_inputs[220] = 350
    kept = decode_inputs(real_inputs, model_code="ZZZZ", holds=raw_holds)
    assert kept["pv4_power"] == 350


def test_strip_mirrored_input_banks_preserves_banks_below_200():
    from luxmodbus import strip_mirrored_input_banks

    bank_160 = {addr: 100 + addr for addr in range(160, 200)}
    bank_200 = _mirrored_eaab_bank_200()
    raw_inputs = {**bank_160, **bank_200}
    raw_holds = {**bank_160, **bank_200}

    cleaned = strip_mirrored_input_banks(raw_inputs, raw_holds)
    assert all(addr in cleaned for addr in range(160, 200))
    assert all(addr not in cleaned for addr in range(200, 240))

    with pytest.raises(ValueError, match="bank_size"):
        strip_mirrored_input_banks(raw_inputs, raw_holds, bank_size=0)
