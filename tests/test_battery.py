"""Tests for per-battery BMS 5000+ register decoding."""

from __future__ import annotations

from luxmodbus import (
    BATTERY_BLOCK_SIZE,
    BATTERY_INFO_START_REGISTER,
    decode_battery_blocks,
    extract_battery_raw_blocks,
)


def _encode_serial_words(serial: str) -> list[int]:
    raw = serial.encode("ascii").ljust(14, b"\x00")[:14]
    return [int.from_bytes(raw[i : i + 2], "little") for i in range(0, 14, 2)]


def _build_battery_block(block_index: int, serial: str) -> dict[int, int]:
    base = BATTERY_INFO_START_REGISTER + block_index * BATTERY_BLOCK_SIZE
    block: dict[int, int] = {base + offset: 0 for offset in range(BATTERY_BLOCK_SIZE)}
    block[base + 3] = 100  # capacity 100 Ah
    block[base + 5] = 500  # max_charge_current 50.0 A
    block[base + 6] = 800  # max_discharge_current 80.0 A
    block[base + 8] = 5320  # voltage 53.20 V
    block[base + 9] = 0xFFCE  # -50 -> -5.0 A (signed)
    block[base + 10] = (98 << 8) | 75  # SOH=98%, SOC=75%
    block[base + 11] = 123  # cycle_count
    block[base + 12] = 265  # max_cell_temperature 26.5 C
    block[base + 13] = 240  # min_cell_temperature 24.0 C
    block[base + 14] = 3350  # max_cell_voltage 3.350 V
    block[base + 15] = 3310  # min_cell_voltage 3.310 V
    block[base + 16] = (2 << 8) | 5  # min_temp_cell=2, max_temp_cell=5
    block[base + 17] = (3 << 8) | 7  # min_voltage_cell=3, max_voltage_cell=7
    block[base + 18] = (2 << 8) | 5  # firmware 2.05
    for idx, word in enumerate(_encode_serial_words(serial)):
        block[base + 19 + idx] = word
    return block


def test_decode_battery_blocks_multiple_packs() -> None:
    raw = {}
    raw.update(_build_battery_block(0, "BAT0000001"))
    raw.update(_build_battery_block(1, "BAT0000002"))

    decoded = decode_battery_blocks(raw)
    assert sorted(decoded.keys()) == ["BAT0000001", "BAT0000002"]

    pack = decoded["BAT0000001"]
    assert pack["capacity"] == 100
    assert pack["max_charge_current"] == 50.0
    assert pack["max_discharge_current"] == 80.0
    assert pack["voltage"] == 53.2
    assert pack["current"] == -5.0
    assert pack["soc"] == 75
    assert pack["soh"] == 98
    assert pack["cycle_count"] == 123
    assert pack["max_cell_temperature"] == 26.5
    assert pack["min_cell_temperature"] == 24.0
    assert pack["max_cell_voltage"] == 3.35
    assert pack["min_cell_voltage"] == 3.31
    assert pack["cell_voltage_difference"] == 0.04
    assert pack["min_temp_cell"] == 2
    assert pack["max_temp_cell"] == 5
    assert pack["min_voltage_cell"] == 3
    assert pack["max_voltage_cell"] == 7
    assert pack["firmware_version"] == "2.05"


def test_empty_or_non_ascii_battery_blocks_skipped() -> None:
    raw = {BATTERY_INFO_START_REGISTER + offset: 0 for offset in range(BATTERY_BLOCK_SIZE)}
    assert decode_battery_blocks(raw) == {}
    assert extract_battery_raw_blocks(raw) == {}

    # Non-ASCII garbage serial is ignored.
    bad = dict(raw)
    bad[BATTERY_INFO_START_REGISTER + 19] = 0xFFFF
    assert decode_battery_blocks(bad) == {}
