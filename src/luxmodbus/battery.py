"""Per-battery BMS telemetry definitions and decoder (Modbus registers 5000+).

LuxPower inverters expose up to 4 connected LuxPower BMS packs in a 120-register
input block starting at address 5000. Each pack occupies 30 consecutive
registers, with its null-terminated serial number embedded at offsets 19-25.
"""

from __future__ import annotations

from collections.abc import Mapping

from luxmodbus.registers import (
    ByteSelect,
    Measurement,
    RegisterBank,
    RegisterDef,
    ValueType,
    decode_value,
)

__all__ = [
    "BATTERY_BLOCK_SIZE",
    "BATTERY_INFO_REGISTER_COUNT",
    "BATTERY_INFO_START_REGISTER",
    "BATTERY_MAX_BLOCKS",
    "BATTERY_REGISTERS",
    "decode_battery_blocks",
    "extract_battery_raw_blocks",
]

BATTERY_INFO_START_REGISTER = 5000
BATTERY_BLOCK_SIZE = 30
BATTERY_MAX_BLOCKS = 4
BATTERY_INFO_REGISTER_COUNT = BATTERY_BLOCK_SIZE * BATTERY_MAX_BLOCKS

_SERIAL_OFFSET = 19
_SERIAL_WORDS = 7  # 14 bytes max
_FIRMWARE_OFFSET = 18

# Declarative definitions for a single 30-register battery block (addresses are
# offsets relative to the block start: 0..29).
BATTERY_REGISTERS: tuple[RegisterDef, ...] = (
    RegisterDef("capacity", 3, "Capacity", RegisterBank.INPUT, Measurement.NONE, unit="Ah"),
    RegisterDef(
        "max_charge_current", 5, "Max Charge Current", RegisterBank.INPUT, Measurement.CURRENT, scale=0.1, unit="A"
    ),
    RegisterDef(
        "max_discharge_current",
        6,
        "Max Discharge Current",
        RegisterBank.INPUT,
        Measurement.CURRENT,
        scale=0.1,
        unit="A",
    ),
    RegisterDef("voltage", 8, "Voltage", RegisterBank.INPUT, Measurement.VOLTAGE, scale=0.01, unit="V"),
    RegisterDef("current", 9, "Current", RegisterBank.INPUT, Measurement.CURRENT, ValueType.S16, scale=0.1, unit="A"),
    RegisterDef("soc", 10, "SOC", RegisterBank.INPUT, Measurement.PERCENT, byte=ByteSelect.LOW, unit="%"),
    RegisterDef("soh", 10, "SOH", RegisterBank.INPUT, Measurement.PERCENT, byte=ByteSelect.HIGH, unit="%"),
    RegisterDef("cycle_count", 11, "Cycle Count", RegisterBank.INPUT, Measurement.COUNT, unit="cycles"),
    RegisterDef(
        "max_cell_temperature",
        12,
        "Max Cell Temperature",
        RegisterBank.INPUT,
        Measurement.TEMPERATURE,
        ValueType.S16,
        scale=0.1,
        unit="°C",
    ),
    RegisterDef(
        "min_cell_temperature",
        13,
        "Min Cell Temperature",
        RegisterBank.INPUT,
        Measurement.TEMPERATURE,
        ValueType.S16,
        scale=0.1,
        unit="°C",
    ),
    RegisterDef(
        "max_cell_voltage", 14, "Max Cell Voltage", RegisterBank.INPUT, Measurement.VOLTAGE, scale=0.001, unit="V"
    ),
    RegisterDef(
        "min_cell_voltage", 15, "Min Cell Voltage", RegisterBank.INPUT, Measurement.VOLTAGE, scale=0.001, unit="V"
    ),
    RegisterDef("max_temp_cell", 16, "Cell with Max Temp", RegisterBank.INPUT, Measurement.COUNT, byte=ByteSelect.LOW),
    RegisterDef("min_temp_cell", 16, "Cell with Min Temp", RegisterBank.INPUT, Measurement.COUNT, byte=ByteSelect.HIGH),
    RegisterDef(
        "max_voltage_cell", 17, "Cell with Max Voltage", RegisterBank.INPUT, Measurement.COUNT, byte=ByteSelect.LOW
    ),
    RegisterDef(
        "min_voltage_cell", 17, "Cell with Min Voltage", RegisterBank.INPUT, Measurement.COUNT, byte=ByteSelect.HIGH
    ),
)


def _decode_battery_serial(block_raw: Mapping[int, int]) -> str:
    """Extract the null-terminated ASCII serial number from offsets 19-25 of a block."""
    raw_bytes = bytearray()
    for offset in range(_SERIAL_OFFSET, _SERIAL_OFFSET + _SERIAL_WORDS):
        word = block_raw.get(offset)
        if word is None:
            return ""
        raw_bytes.extend((word & 0xFFFF).to_bytes(2, "little"))
    zero = raw_bytes.find(b"\x00")
    trimmed = bytes(raw_bytes if zero == -1 else raw_bytes[:zero])
    try:
        serial = trimmed.decode("ascii").strip()
    except UnicodeDecodeError:
        return ""
    return serial if serial and serial.isprintable() else ""


def extract_battery_raw_blocks(raw: Mapping[int, int]) -> dict[str, dict[int, int]]:
    """Split raw input registers starting at 5000 into ``{serial: {offset: word}}``."""
    result: dict[str, dict[int, int]] = {}
    for block_index in range(BATTERY_MAX_BLOCKS):
        start = BATTERY_INFO_START_REGISTER + block_index * BATTERY_BLOCK_SIZE
        block_raw = {offset: raw[start + offset] for offset in range(BATTERY_BLOCK_SIZE) if (start + offset) in raw}
        if not block_raw:
            continue
        serial = _decode_battery_serial(block_raw)
        if not serial:
            continue
        # Exclude the ASCII serial words from the numeric offset map.
        for offset in range(_SERIAL_OFFSET, _SERIAL_OFFSET + _SERIAL_WORDS + 1):
            block_raw.pop(offset, None)
        result[serial] = block_raw
    return result


def decode_battery_blocks(raw: Mapping[int, int]) -> dict[str, dict[str, float | int | str]]:
    """Decode all populated BMS battery blocks in ``raw`` keyed by battery serial."""
    decoded_all: dict[str, dict[str, float | int | str]] = {}
    for serial, block_raw in extract_battery_raw_blocks(raw).items():
        metrics: dict[str, float | int | str] = {}
        for defn in BATTERY_REGISTERS:
            value = decode_value(defn, block_raw)
            if value is not None:
                metrics[defn.key] = value
        if _FIRMWARE_OFFSET in block_raw:
            fw_word = block_raw[_FIRMWARE_OFFSET] & 0xFFFF
            metrics["firmware_version"] = f"{fw_word >> 8}.{fw_word & 0xFF:02d}"
        max_v = metrics.get("max_cell_voltage")
        min_v = metrics.get("min_cell_voltage")
        if isinstance(max_v, int | float) and isinstance(min_v, int | float):
            metrics["cell_voltage_difference"] = round(float(max_v) - float(min_v), 3)
        decoded_all[serial] = metrics
    return decoded_all
