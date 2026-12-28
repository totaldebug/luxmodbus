"""Declarative register map for LuxPower inverters — the single source of truth.

This module is *data*: each register is described once (address, type, scale,
unit, a neutral measurement kind) and that description drives both decoding and,
in the Home Assistant integration, entity generation. There are no Home
Assistant imports here — ``measurement`` is a hardware-neutral enum the
integration maps onto HA device/state classes.

All facts (addresses, scales, units, bit assignments) are taken from the
official Lux Power "Modbus RTU Protocol" specification and written fresh as a
table; no code is copied from other implementations.

Two banks:

* **input** registers (Modbus fn 0x04) — read-only telemetry → sensors.
* **hold** registers (fn 0x03/0x06/0x10) — settings → numbers / switches /
  selects.

Scales follow the spec's unit column: ``0.1V`` means raw * 0.1 volts,
``0.01Hz`` means raw * 0.01 Hz, ``0.1kWh`` means raw * 0.1 kWh, and so on.
32-bit quantities are stored little-word-first across two consecutive registers
(the spec's ``*_all L`` / ``*_all H`` pairs).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum

__all__ = [
    "BATTERY_VOLTAGE_CLASSES",
    "BUTTON_REGISTERS",
    "DECI_AMP_BMS_MODELS",
    "EXTENDED_INPUT_BANK_START",
    "FAULT_CODES",
    "FLAG_REGISTERS",
    "HOLD_REGISTERS",
    "INPUT_BANK_SIZE",
    "INPUT_REGISTERS",
    "MIRRORED_INPUT_BANK_200_MODELS",
    "MODEL_NAMES",
    "REFERENCE_BATTERY_VOLTAGE_CLASS",
    "SCHEDULE_7DAY_HOLD_END",
    "SCHEDULE_7DAY_HOLD_START",
    "SCHEDULE_7DAY_TIME_REGISTERS",
    "SELECT_REGISTERS",
    "STATUS_CODES",
    "TIME_REGISTERS",
    "WARNING_CODES",
    "ButtonRegister",
    "ByteSelect",
    "FlagDef",
    "FlagRegister",
    "Measurement",
    "RegisterBank",
    "RegisterDef",
    "SelectRegister",
    "TimeRegister",
    "ValueType",
    "decode_battery_status",
    "decode_fault_codes",
    "decode_firmware_version",
    "decode_flags",
    "decode_holds",
    "decode_inputs",
    "decode_inverter_time",
    "decode_model",
    "decode_model_code",
    "decode_select",
    "decode_status",
    "decode_time",
    "decode_value",
    "decode_warning_codes",
    "encode_button_press",
    "encode_byte_value",
    "encode_inverter_time",
    "encode_time",
    "encode_value",
    "find_hold",
    "find_input",
    "is_battery_voltage_register",
    "is_hold_data_sane",
    "is_input_bank_mirrored",
    "mapped_hold_addresses",
    "mapped_input_addresses",
    "scale_battery_voltage_bounds",
    "set_flag",
    "set_select",
    "strip_mirrored_input_banks",
]


class RegisterBank(Enum):
    """Which Modbus register bank a definition belongs to."""

    INPUT = "input"
    HOLD = "hold"


class ValueType(Enum):
    """How the raw register word(s) are interpreted."""

    U16 = "u16"
    S16 = "s16"
    U32 = "u32"  # little-word-first across address, address+1
    S32 = "s32"
    ASCII = "ascii"  # text spanning RegisterDef.length registers, two chars each

    @property
    def words(self) -> int:
        """Number of 16-bit registers this value spans (ASCII is variable; see RegisterDef.length)."""
        return 2 if self in (ValueType.U32, ValueType.S32) else 1

    @property
    def signed(self) -> bool:
        """Whether the value is two's-complement signed."""
        return self in (ValueType.S16, ValueType.S32)


class ByteSelect(Enum):
    """Select one byte of a 16-bit word (e.g. register 5 packs SOC and SOH)."""

    LOW = "low"
    HIGH = "high"


class Measurement(Enum):
    """Hardware-neutral measurement kind. The integration maps this to HA."""

    NONE = "none"
    POWER = "power"
    APPARENT_POWER = "apparent_power"
    REACTIVE_POWER = "reactive_power"
    ENERGY = "energy"
    VOLTAGE = "voltage"
    CURRENT = "current"
    FREQUENCY = "frequency"
    TEMPERATURE = "temperature"
    PERCENT = "percent"
    POWER_FACTOR = "power_factor"
    DURATION = "duration"
    COUNT = "count"
    ENUM = "enum"


# --- Value transforms --------------------------------------------------------


def _power_factor(raw: int) -> float:
    """Fold the packed power-factor encoding to a signed ratio in [-1, 1].

    Spec: x in (0, 1000] -> x / 1000; x in (1000, 2000) -> (1000 - x) / 1000.
    """
    if raw > 1000:
        return round((1000 - raw) / 1000, 3)
    return round(raw / 1000, 3)


TRANSFORMS = {"power_factor": _power_factor}


# --- Register definition -----------------------------------------------------


@dataclass(frozen=True)
class RegisterDef:
    """One register's meaning. ``key`` is the stable identifier for entities."""

    key: str
    address: int
    name: str
    bank: RegisterBank
    measurement: Measurement = Measurement.NONE
    type: ValueType = ValueType.U16
    scale: float = 1.0
    unit: str | None = None
    byte: ByteSelect | None = None
    transform: str | None = None
    writable: bool = False
    value_min: float | None = None
    value_max: float | None = None
    enabled_default: bool = True
    length: int = 0  # number of registers for ASCII strings; ignored otherwise

    @property
    def word_count(self) -> int:
        """Number of registers this definition spans (``length`` for ASCII, else by type)."""
        return self.length if self.type is ValueType.ASCII else self.type.words

    def addresses(self) -> tuple[int, ...]:
        """Every raw register address this definition consumes."""
        return tuple(self.address + i for i in range(self.word_count))


@dataclass(frozen=True)
class FlagDef:
    """A single bit within a bit-packed register."""

    bit: int
    key: str
    name: str
    enabled_default: bool = True


@dataclass(frozen=True)
class FlagRegister:
    """A bit-packed hold register whose bits are individual on/off flags."""

    key: str
    address: int
    name: str
    flags: tuple[FlagDef, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class TimeRegister:
    """A hold register encoding a time of day as HH:MM.

    The spec stores each schedule edge's ``*Hour`` and ``*Minute`` fields in one
    register: the low byte is the hour (0-23), the high byte the minute (0-59).
    """

    key: str
    address: int
    name: str
    enabled_default: bool = True


@dataclass(frozen=True)
class SelectRegister:
    """A hold register field whose value picks one of several named options.

    ``options[i]`` is the label for raw field value ``i``. The field occupies the
    bits set in ``mask`` (a whole-register enum uses ``mask=0xFFFF``); the value is
    shifted down by ``mask``'s lowest set bit before indexing.
    """

    key: str
    address: int
    name: str
    options: tuple[str, ...]
    mask: int = 0xFFFF
    enabled_default: bool = True


@dataclass(frozen=True)
class ButtonRegister:
    """A momentary action triggered by writing a hold register or setting a bit."""

    key: str
    address: int
    name: str
    bit: int | None = None
    write_value: int = 0
    needs_current: bool = True
    enabled_default: bool = True


# --- Decoding ----------------------------------------------------------------


def _raw_int(defn: RegisterDef, raw: Mapping[int, int]) -> int | None:
    """Assemble the raw integer for ``defn`` from word values, or None if absent."""
    if defn.type.words == 2:
        lo = raw.get(defn.address)
        hi = raw.get(defn.address + 1)
        if lo is None or hi is None:
            return None
        combined = (lo & 0xFFFF) | ((hi & 0xFFFF) << 16)
        if defn.type.signed and combined >= 0x8000_0000:
            combined -= 0x1_0000_0000
        return combined

    word = raw.get(defn.address)
    if word is None:
        return None
    word &= 0xFFFF
    if defn.byte is ByteSelect.LOW:
        return word & 0xFF
    if defn.byte is ByteSelect.HIGH:
        return (word >> 8) & 0xFF
    if defn.type.signed and word >= 0x8000:
        word -= 0x1_0000
    return word


def _decode_ascii(defn: RegisterDef, raw: Mapping[int, int]) -> str | None:
    """Decode an ASCII string register (two chars per word, low byte first), or None if absent."""
    chars: list[str] = []
    for offset in range(defn.word_count):
        word = raw.get(defn.address + offset)
        if word is None:
            return None
        chars.append(chr(word & 0xFF))
        chars.append(chr((word >> 8) & 0xFF))
    text = "".join(chars).rstrip("\x00 ").strip()
    return text or None


def decode_value(defn: RegisterDef, raw: Mapping[int, int]) -> float | int | str | None:
    """Decode one register definition to its scaled value, or None if not present."""
    if defn.type is ValueType.ASCII:
        return _decode_ascii(defn, raw)
    base = _raw_int(defn, raw)
    if base is None:
        return None
    if defn.transform is not None:
        return TRANSFORMS[defn.transform](base)
    if defn.scale == 1.0:
        return base
    return round(base * defn.scale, 3)


def encode_value(
    defn: RegisterDef,
    value: float,
    *,
    value_min: float | None = None,
    value_max: float | None = None,
) -> int:
    """Encode a scaled value into a raw register word for writing.

    The inverse of :func:`decode_value` for plain numeric registers: it enforces
    the declared ``value_min`` / ``value_max`` bounds (or caller-supplied
    overrides, e.g. scaled for 12V/24V battery systems) and divides out
    ``scale`` to recover the raw word. The result is a 0–65535 word
    (two's-complement for signed types) ready to hand to
    :meth:`luxmodbus.protocol.DataFrame.write_single`.

    Raises ``ValueError`` for register kinds with no plain numeric round-trip
    (ASCII, byte-select, ``transform``), for 32-bit registers, or for a value
    outside the declared range.
    """
    if defn.type is ValueType.ASCII or defn.byte is not None or defn.transform is not None:
        raise ValueError(f"{defn.key!r} has no plain numeric encoding")
    if defn.type.words != 1:
        raise ValueError(f"{defn.key!r} is a 32-bit register; multi-word writes are not supported")
    effective_min = defn.value_min if value_min is None else value_min
    effective_max = defn.value_max if value_max is None else value_max
    if effective_min is not None and value < effective_min:
        raise ValueError(f"{value} below minimum {effective_min} for {defn.key!r}")
    if effective_max is not None and value > effective_max:
        raise ValueError(f"{value} above maximum {effective_max} for {defn.key!r}")
    raw = round(value / defn.scale)
    if defn.type.signed:
        if not -0x8000 <= raw <= 0x7FFF:
            raise ValueError(f"encoded value {raw} out of s16 range for {defn.key!r}")
        return raw & 0xFFFF
    if not 0 <= raw <= 0xFFFF:
        raise ValueError(f"encoded value {raw} out of u16 range for {defn.key!r}")
    return raw


def encode_byte_value(
    current: int,
    defn: RegisterDef,
    value: float,
    *,
    value_min: float | None = None,
    value_max: float | None = None,
) -> int:
    """Encode a scaled value into one byte of ``current`` for a byte-packed hold register."""
    if defn.byte is None:
        raise ValueError(f"{defn.key!r} is not a byte-packed register")
    effective_min = defn.value_min if value_min is None else value_min
    effective_max = defn.value_max if value_max is None else value_max
    if effective_min is not None and value < effective_min:
        raise ValueError(f"{value} below minimum {effective_min} for {defn.key!r}")
    if effective_max is not None and value > effective_max:
        raise ValueError(f"{value} above maximum {effective_max} for {defn.key!r}")
    raw = round(value / defn.scale)
    if not 0 <= raw <= 0xFF:
        raise ValueError(f"encoded byte value {raw} out of u8 range for {defn.key!r}")
    word = current & 0xFFFF
    if defn.byte is ByteSelect.LOW:
        return (word & 0xFF00) | raw
    return (word & 0x00FF) | (raw << 8)


# Models whose BMS current limits (input registers 81-82) report deci-amps (0.1 A).
# Older model families (AAAA/AAAB/BAAA/BAAB/CBAA/HAAA) report centi-amps (0.01 A).
DECI_AMP_BMS_MODELS: frozenset[str] = frozenset({"FAAB", "EAAB", "ACAB", "CFAA", "CCAA", "CEAA"})
_BMS_LIMIT_KEYS: frozenset[str] = frozenset({"bms_limit_charge", "bms_limit_discharge"})

# Input register bank size and start address for extended telemetry (200-239).
INPUT_BANK_SIZE = 40
EXTENDED_INPUT_BANK_START = 200

# Models where reading input bank 200-239 returns a copy of hold bank 200-239
# instead of extended PV4-PV6 telemetry (confirmed on LXP-LB-EU 7K / EAAB-1010).
MIRRORED_INPUT_BANK_200_MODELS: frozenset[str] = frozenset({"EAAB"})


def is_input_bank_mirrored(
    inputs: Mapping[int, int],
    holds: Mapping[int, int],
    *,
    start: int = EXTENDED_INPUT_BANK_START,
    count: int = INPUT_BANK_SIZE,
) -> bool:
    """Return True if ``inputs[start : start + count]`` mirrors ``holds`` with non-zero data.

    Some inverter firmwares (e.g. LXP-LB-EU 7K / EAAB-1010) respond to reads of
    unimplemented extended input banks (such as 200-239) by returning an exact
    copy of the corresponding hold bank. Requiring all ``count`` addresses to
    be present in both maps, to match exactly, and to contain at least one
    non-zero register avoids false positives on all-zero or partially read banks.
    """
    if count <= 0:
        return False
    has_nonzero = False
    for addr in range(start, start + count):
        in_val = inputs.get(addr)
        if in_val is None:
            return False
        hold_val = holds.get(addr)
        if hold_val is None or in_val != hold_val:
            return False
        if in_val != 0:
            has_nonzero = True
    return has_nonzero


def strip_mirrored_input_banks(
    inputs: Mapping[int, int],
    holds: Mapping[int, int] | None = None,
    *,
    model_code: str | None = None,
    min_start: int = EXTENDED_INPUT_BANK_START,
    bank_size: int = INPUT_BANK_SIZE,
) -> dict[int, int]:
    """Return a copy of ``inputs`` with mirrored extended input banks removed.

    Drops input bank 200-239 whenever ``model_code`` is in
    :data:`MIRRORED_INPUT_BANK_200_MODELS`, and when ``holds`` is provided,
    drops any ``bank_size``-aligned bank at or above ``min_start`` that fails
    :func:`is_input_bank_mirrored`.
    """
    if bank_size <= 0:
        raise ValueError("bank_size must be positive")

    mirrored_starts: set[int] = set()
    if model_code is not None and model_code in MIRRORED_INPUT_BANK_200_MODELS:
        mirrored_starts.add(EXTENDED_INPUT_BANK_START)

    if holds:
        candidate_starts = {(addr // bank_size) * bank_size for addr in inputs if addr >= min_start}
        for start in candidate_starts:
            if start not in mirrored_starts and is_input_bank_mirrored(inputs, holds, start=start, count=bank_size):
                mirrored_starts.add(start)

    if not mirrored_starts:
        return dict(inputs)

    return {addr: val for addr, val in inputs.items() if (addr // bank_size) * bank_size not in mirrored_starts}


def decode_inputs(
    raw: Mapping[int, int],
    *,
    model_code: str | None = None,
    holds: Mapping[int, int] | None = None,
) -> dict[str, float | int | str]:
    """Decode every input register present in ``raw`` to a ``{key: value}`` map.

    When ``model_code`` is provided and is not in :data:`DECI_AMP_BMS_MODELS`,
    ``bms_limit_charge`` (input 81) and ``bms_limit_discharge`` (input 82) are
    scaled by ``0.01`` A instead of ``0.1`` A.

    Extended input banks that mirror hold registers (either by known
    ``model_code`` in :data:`MIRRORED_INPUT_BANK_200_MODELS` or detected
    against ``holds`` via :func:`is_input_bank_mirrored`) are omitted so hold
    settings are not decoded as live telemetry.
    """
    if (model_code is not None and model_code in MIRRORED_INPUT_BANK_200_MODELS) or holds is not None:
        raw = strip_mirrored_input_banks(raw, holds, model_code=model_code)
    out = _decode_bank(INPUT_REGISTERS, raw)
    if model_code is not None and model_code not in DECI_AMP_BMS_MODELS:
        for key in _BMS_LIMIT_KEYS:
            defn = _INPUT_BY_KEY[key]
            base = _raw_int(defn, raw)
            if base is not None:
                out[key] = round(base * 0.01, 3)
    return out


def decode_holds(raw: Mapping[int, int]) -> dict[str, float | int | str]:
    """Decode every hold register present in ``raw`` to a ``{key: value}`` map."""
    return _decode_bank(HOLD_REGISTERS, raw)


def _decode_bank(registers: tuple[RegisterDef, ...], raw: Mapping[int, int]) -> dict[str, float | int | str]:
    """Decode each register in ``registers`` that has values present in ``raw``."""
    out: dict[str, float | int | str] = {}
    for defn in registers:
        value = decode_value(defn, raw)
        if value is not None:
            out[defn.key] = value
    return out


def decode_flags(register_value: int, flags: FlagRegister) -> dict[str, bool]:
    """Decode a bit-packed register value into ``{flag_key: bool}``."""
    return {f.key: bool(register_value & (1 << f.bit)) for f in flags.flags}


def set_flag(register_value: int, flag: FlagDef, on: bool) -> int:
    """Return ``register_value`` with ``flag``'s bit set or cleared."""
    mask = 1 << flag.bit
    return (register_value | mask) if on else (register_value & ~mask & 0xFFFF)


def decode_time(register_value: int) -> tuple[int, int]:
    """Split a packed time register into ``(hour, minute)`` (low byte / high byte)."""
    return register_value & 0xFF, (register_value >> 8) & 0xFF


def encode_time(hour: int, minute: int) -> int:
    """Pack ``hour`` (low byte) and ``minute`` (high byte) into one register word."""
    return ((minute & 0xFF) << 8) | (hour & 0xFF)


def _mask_shift(mask: int) -> int:
    """Bit offset of the lowest set bit in ``mask``."""
    return (mask & -mask).bit_length() - 1


def decode_select(register_value: int, select: SelectRegister) -> str | None:
    """Decode a select register's masked field to its option label, or None if out of range."""
    index = (register_value & select.mask) >> _mask_shift(select.mask)
    return select.options[index] if index < len(select.options) else None


def set_select(register_value: int, select: SelectRegister, option: str) -> int:
    """Return ``register_value`` with ``select``'s field set to ``option``'s index."""
    index = select.options.index(option)
    shifted = (index << _mask_shift(select.mask)) & select.mask
    return (register_value & ~select.mask & 0xFFFF) | shifted


# Operating-state codes reported in input register 0. The codes and their
# meanings are the states observed on live LuxPower hardware (a superset of the
# spec's Table 9); the human-readable descriptions are written fresh here. A
# code outside this set decodes to None ("unknown").
STATUS_CODES: dict[int, str] = {
    0: "Standby",
    1: "Fault",
    2: "Inverting",
    4: "Solar to load, surplus to grid",
    5: "Float charge",
    7: "Charger off",
    8: "Supporting load",
    9: "Exporting to grid",
    10: "Pass-through",
    11: "Offsetting",
    12: "Solar charging battery",
    16: "Battery to load, surplus to grid",
    17: "AC bypass (battery discharged)",
    20: "Solar and battery to load, surplus to grid",
    32: "AC charging battery",
    40: "Solar and grid charging battery",
    64: "Off-grid: battery to backup",
    136: "Off-grid: solar to backup, surplus charging battery",
    192: "Off-grid: solar and battery to backup",
}


def decode_status(value: int) -> str | None:
    """Return the operating-state label for a status register value, or None if unknown."""
    return STATUS_CODES.get(value)


def decode_battery_status(raw: int) -> str:
    """Decode input register 95 (``bms_bat_status_inv``) bitfield into a readable status.

    Bit 0 indicates charge allowed, bit 1 indicates discharge allowed, and
    bit 4 indicates a BMS force-charge request.
    """
    charge = "Allowed" if raw & 0x01 else "Forbidden"
    discharge = "Allowed" if raw & 0x02 else "Forbidden"
    label = f"Charge {charge}, Discharge {discharge}"
    if raw & 0x10:
        label += " (Force Charge Request)"
    return label


# Inverter model identifiers. The four-character code lives in hold registers
# 7-8 (two ASCII chars each, low byte first); this table maps the codes to their
# marketing names, compiled as product facts (not copied from any implementation)
# so the integration can show a friendly model. Unknown codes fall through to
# the raw code, so the value is never lost.
MODEL_NAMES: dict[str, str] = {
    "AAAA": "LXP 3-6K Hybrid",
    "AAAB": "LXP 3-6K Hybrid (Parallel)",
    "BAAA": "LXP-3600 ACS",
    "BAAB": "LXP-3600 ACS (Parallel)",
    "ACAB": "GEN-LB-EU 3-6K",
    "CBAA": "SNA 3000-6000",
    "CCAA": "SNA-US 6000",
    "CEAA": "SNA12K-US",
    "CFAA": "SNA 12K",
    "EAAB": "LXP-LB-EU 7K",
    "FAAB": "LXP-LB 8-12K",
    "HAAA": "GEB-LB-EU 7-10K",
}


def _ascii_pair(word: int) -> str:
    """Decode the two ASCII characters packed into one register, low byte first."""
    return chr(word & 0xFF) + chr((word >> 8) & 0xFF)


def decode_model_code(holds: Mapping[int, int]) -> str | None:
    """Return the four-character model/firmware code from hold registers 7-8, or None.

    Each register packs two ASCII characters low byte first, so e.g. registers
    ``0x4145`` and ``0x4241`` decode to ``"EAAB"``. Returns None when either
    register is absent or the result is not alphanumeric ASCII (an unpopulated
    code reads as zero bytes).
    """
    reg7, reg8 = holds.get(7), holds.get(8)
    if reg7 is None or reg8 is None:
        return None
    code = _ascii_pair(reg7) + _ascii_pair(reg8)
    return code if code.isascii() and code.isalnum() else None


def decode_model(holds: Mapping[int, int]) -> str | None:
    """Return the inverter's marketing model name, falling back to the raw code.

    Looks the four-character code (see :func:`decode_model_code`) up in
    :data:`MODEL_NAMES`; an unrecognised code is returned as-is. Returns None
    only when the code cannot be read.
    """
    code = decode_model_code(holds)
    if code is None:
        return None
    return MODEL_NAMES.get(code, code)


def decode_firmware_version(holds: Mapping[int, int]) -> str | None:
    """Return the firmware version string (e.g. ``"EAAB-1010"``) from hold registers 7-10.

    Registers 7-8 supply the four-character code; the version suffix is the high
    byte of register 9 and the low byte of register 10, each rendered as two hex
    digits. Returns None if the code or either version register is absent.
    """
    code = decode_model_code(holds)
    reg9, reg10 = holds.get(9), holds.get(10)
    if code is None or reg9 is None or reg10 is None:
        return None
    return f"{code}-{(reg9 >> 8) & 0xFF:02x}{reg10 & 0xFF:02x}"


# --- Input registers (telemetry → sensors) -----------------------------------
#
# Single-phase hybrid is the validated target. Three-phase (S/T phase), US
# split-phase (L1N/L2N), generator and extra-PV registers are mapped but
# default-disabled until confirmed on that hardware.

V = "V"
A = "A"
W = "W"
HZ = "Hz"
KWH = "kWh"
PCT = "%"
C = "°C"
VA = "VA"

INPUT_REGISTERS: tuple[RegisterDef, ...] = (
    RegisterDef("status", 0, "Status", RegisterBank.INPUT, Measurement.ENUM),
    RegisterDef(
        "pv1_voltage",
        1,
        "Solar Voltage Array 1",
        RegisterBank.INPUT,
        Measurement.VOLTAGE,
        scale=0.1,
        unit=V,
    ),
    RegisterDef(
        "pv2_voltage",
        2,
        "Solar Voltage Array 2",
        RegisterBank.INPUT,
        Measurement.VOLTAGE,
        scale=0.1,
        unit=V,
    ),
    RegisterDef(
        "pv3_voltage",
        3,
        "Solar Voltage Array 3",
        RegisterBank.INPUT,
        Measurement.VOLTAGE,
        scale=0.1,
        unit=V,
    ),
    RegisterDef(
        "battery_voltage",
        4,
        "Battery Voltage",
        RegisterBank.INPUT,
        Measurement.VOLTAGE,
        scale=0.1,
        unit=V,
    ),
    RegisterDef(
        "soc",
        5,
        "Battery",
        RegisterBank.INPUT,
        Measurement.PERCENT,
        unit=PCT,
        byte=ByteSelect.LOW,
    ),
    RegisterDef(
        "soh",
        5,
        "State of Health",
        RegisterBank.INPUT,
        Measurement.PERCENT,
        unit=PCT,
        byte=ByteSelect.HIGH,
        enabled_default=False,
    ),
    RegisterDef("internal_fault", 6, "Internal Fault", RegisterBank.INPUT, enabled_default=False),
    RegisterDef(
        "pv1_power",
        7,
        "Solar Output Array 1",
        RegisterBank.INPUT,
        Measurement.POWER,
        unit=W,
    ),
    RegisterDef(
        "pv2_power",
        8,
        "Solar Output Array 2",
        RegisterBank.INPUT,
        Measurement.POWER,
        unit=W,
    ),
    RegisterDef(
        "pv3_power",
        9,
        "Solar Output Array 3",
        RegisterBank.INPUT,
        Measurement.POWER,
        unit=W,
    ),
    RegisterDef(
        "battery_charge_power",
        10,
        "Battery Charge",
        RegisterBank.INPUT,
        Measurement.POWER,
        unit=W,
    ),
    RegisterDef(
        "battery_discharge_power",
        11,
        "Battery Discharge",
        RegisterBank.INPUT,
        Measurement.POWER,
        unit=W,
    ),
    RegisterDef(
        "grid_voltage",
        12,
        "Grid Voltage",
        RegisterBank.INPUT,
        Measurement.VOLTAGE,
        scale=0.1,
        unit=V,
    ),
    RegisterDef(
        "grid_voltage_s",
        13,
        "Grid Voltage S",
        RegisterBank.INPUT,
        Measurement.VOLTAGE,
        scale=0.1,
        unit=V,
        enabled_default=False,
    ),
    RegisterDef(
        "grid_voltage_t",
        14,
        "Grid Voltage T",
        RegisterBank.INPUT,
        Measurement.VOLTAGE,
        scale=0.1,
        unit=V,
        enabled_default=False,
    ),
    RegisterDef(
        "grid_frequency",
        15,
        "Grid Frequency",
        RegisterBank.INPUT,
        Measurement.FREQUENCY,
        scale=0.01,
        unit=HZ,
    ),
    RegisterDef(
        "power_from_inverter",
        16,
        "Power From Inverter",
        RegisterBank.INPUT,
        Measurement.POWER,
        unit=W,
    ),
    RegisterDef(
        "power_to_inverter",
        17,
        "Power To Inverter",
        RegisterBank.INPUT,
        Measurement.POWER,
        unit=W,
    ),
    RegisterDef(
        "inverter_current",
        18,
        "Inverter Current",
        RegisterBank.INPUT,
        Measurement.CURRENT,
        scale=0.01,
        unit=A,
    ),
    RegisterDef(
        "power_factor",
        19,
        "Power Factor",
        RegisterBank.INPUT,
        Measurement.POWER_FACTOR,
        transform="power_factor",
    ),
    # Registers 20-22 are the EPS R/S/T phase voltages. On a single-phase unit
    # only R carries a real value; S/T read noise (confirmed live: reg 21 read
    # 4423 V, reg 22 read 1547 V). The user-facing "EPS L1/L2 Voltage" come from
    # registers 127/128 instead (see eps_voltage_l1n / eps_voltage_l2n below), so
    # these per-phase registers ship default-off. Keys keep their historical
    # ``_l1``/``_l2`` suffixes to preserve existing entity unique IDs.
    RegisterDef(
        "eps_voltage_l1",
        20,
        "EPS R Voltage",
        RegisterBank.INPUT,
        Measurement.VOLTAGE,
        scale=0.1,
        unit=V,
        enabled_default=False,
    ),
    RegisterDef(
        "eps_voltage_l2",
        21,
        "EPS S Voltage",
        RegisterBank.INPUT,
        Measurement.VOLTAGE,
        scale=0.1,
        unit=V,
        enabled_default=False,
    ),
    RegisterDef(
        "eps_voltage_t",
        22,
        "EPS T Voltage",
        RegisterBank.INPUT,
        Measurement.VOLTAGE,
        scale=0.1,
        unit=V,
        enabled_default=False,
    ),
    RegisterDef(
        "eps_frequency",
        23,
        "EPS Frequency",
        RegisterBank.INPUT,
        Measurement.FREQUENCY,
        scale=0.01,
        unit=HZ,
        enabled_default=False,
    ),
    RegisterDef("power_to_eps", 24, "Power To EPS", RegisterBank.INPUT, Measurement.POWER, unit=W),
    RegisterDef(
        "eps_apparent_power",
        25,
        "EPS Apparent Power",
        RegisterBank.INPUT,
        Measurement.APPARENT_POWER,
        unit=VA,
        enabled_default=False,
    ),
    RegisterDef("power_to_grid", 26, "Power To Grid", RegisterBank.INPUT, Measurement.POWER, unit=W),
    RegisterDef(
        "power_from_grid",
        27,
        "Power From Grid",
        RegisterBank.INPUT,
        Measurement.POWER,
        unit=W,
    ),
    RegisterDef(
        "pv1_energy_today",
        28,
        "Solar Array 1 Daily",
        RegisterBank.INPUT,
        Measurement.ENERGY,
        scale=0.1,
        unit=KWH,
    ),
    RegisterDef(
        "pv2_energy_today",
        29,
        "Solar Array 2 Daily",
        RegisterBank.INPUT,
        Measurement.ENERGY,
        scale=0.1,
        unit=KWH,
    ),
    RegisterDef(
        "pv3_energy_today",
        30,
        "Solar Array 3 Daily",
        RegisterBank.INPUT,
        Measurement.ENERGY,
        scale=0.1,
        unit=KWH,
    ),
    RegisterDef(
        "inverter_energy_today",
        31,
        "Inverter to Home Daily",
        RegisterBank.INPUT,
        Measurement.ENERGY,
        scale=0.1,
        unit=KWH,
    ),
    RegisterDef(
        "ac_charge_energy_today",
        32,
        "To Inverter Daily",
        RegisterBank.INPUT,
        Measurement.ENERGY,
        scale=0.1,
        unit=KWH,
    ),
    RegisterDef(
        "battery_charge_energy_today",
        33,
        "Battery Charge Daily",
        RegisterBank.INPUT,
        Measurement.ENERGY,
        scale=0.1,
        unit=KWH,
    ),
    RegisterDef(
        "battery_discharge_energy_today",
        34,
        "Battery Discharge Daily",
        RegisterBank.INPUT,
        Measurement.ENERGY,
        scale=0.1,
        unit=KWH,
    ),
    RegisterDef(
        "eps_energy_today",
        35,
        "Power To EPS Daily",
        RegisterBank.INPUT,
        Measurement.ENERGY,
        scale=0.1,
        unit=KWH,
    ),
    RegisterDef(
        "energy_to_grid_today",
        36,
        "Power To Grid Daily",
        RegisterBank.INPUT,
        Measurement.ENERGY,
        scale=0.1,
        unit=KWH,
    ),
    RegisterDef(
        "energy_from_grid_today",
        37,
        "Power From Grid Daily",
        RegisterBank.INPUT,
        Measurement.ENERGY,
        scale=0.1,
        unit=KWH,
    ),
    RegisterDef(
        "bus1_voltage",
        38,
        "Bus 1 Voltage",
        RegisterBank.INPUT,
        Measurement.VOLTAGE,
        scale=0.1,
        unit=V,
        enabled_default=False,
    ),
    RegisterDef(
        "bus2_voltage",
        39,
        "Bus 2 Voltage",
        RegisterBank.INPUT,
        Measurement.VOLTAGE,
        scale=0.1,
        unit=V,
        enabled_default=False,
    ),
    RegisterDef(
        "pv1_energy_total",
        40,
        "Solar Array 1 Total",
        RegisterBank.INPUT,
        Measurement.ENERGY,
        type=ValueType.U32,
        scale=0.1,
        unit=KWH,
    ),
    RegisterDef(
        "pv2_energy_total",
        42,
        "Solar Array 2 Total",
        RegisterBank.INPUT,
        Measurement.ENERGY,
        type=ValueType.U32,
        scale=0.1,
        unit=KWH,
    ),
    RegisterDef(
        "pv3_energy_total",
        44,
        "Solar Array 3 Total",
        RegisterBank.INPUT,
        Measurement.ENERGY,
        type=ValueType.U32,
        scale=0.1,
        unit=KWH,
    ),
    RegisterDef(
        "inverter_energy_total",
        46,
        "Inverter to Home Total",
        RegisterBank.INPUT,
        Measurement.ENERGY,
        type=ValueType.U32,
        scale=0.1,
        unit=KWH,
    ),
    RegisterDef(
        "ac_charge_energy_total",
        48,
        "To Inverter Total",
        RegisterBank.INPUT,
        Measurement.ENERGY,
        type=ValueType.U32,
        scale=0.1,
        unit=KWH,
    ),
    RegisterDef(
        "battery_charge_energy_total",
        50,
        "Battery Charge Total",
        RegisterBank.INPUT,
        Measurement.ENERGY,
        type=ValueType.U32,
        scale=0.1,
        unit=KWH,
    ),
    RegisterDef(
        "battery_discharge_energy_total",
        52,
        "Battery Discharge Total",
        RegisterBank.INPUT,
        Measurement.ENERGY,
        type=ValueType.U32,
        scale=0.1,
        unit=KWH,
    ),
    RegisterDef(
        "eps_energy_total",
        54,
        "Power To EPS Total",
        RegisterBank.INPUT,
        Measurement.ENERGY,
        type=ValueType.U32,
        scale=0.1,
        unit=KWH,
    ),
    RegisterDef(
        "energy_to_grid_total",
        56,
        "Power To Grid Total",
        RegisterBank.INPUT,
        Measurement.ENERGY,
        type=ValueType.U32,
        scale=0.1,
        unit=KWH,
    ),
    RegisterDef(
        "energy_from_grid_total",
        58,
        "Power From Grid Total",
        RegisterBank.INPUT,
        Measurement.ENERGY,
        type=ValueType.U32,
        scale=0.1,
        unit=KWH,
    ),
    RegisterDef(
        "fault_code",
        60,
        "Fault Code",
        RegisterBank.INPUT,
        type=ValueType.U32,
        enabled_default=False,
    ),
    RegisterDef(
        "warning_code",
        62,
        "Warning Code",
        RegisterBank.INPUT,
        type=ValueType.U32,
        enabled_default=False,
    ),
    RegisterDef(
        "internal_temperature",
        64,
        "Internal Temperature",
        RegisterBank.INPUT,
        Measurement.TEMPERATURE,
        unit=C,
    ),
    RegisterDef(
        "radiator1_temperature",
        65,
        "Radiator 1 Temperature",
        RegisterBank.INPUT,
        Measurement.TEMPERATURE,
        unit=C,
    ),
    RegisterDef(
        "radiator2_temperature",
        66,
        "Radiator 2 Temperature",
        RegisterBank.INPUT,
        Measurement.TEMPERATURE,
        unit=C,
    ),
    # The inverter's own battery NTC input. It is uncalibrated/often unconnected
    # (a live unit read 6 °C while the BMS cell temps read 22-23 °C), so it ships
    # default-off; the trustworthy battery temperature is max/min cell temperature.
    RegisterDef(
        "battery_temperature",
        67,
        "Battery Temperature",
        RegisterBank.INPUT,
        Measurement.TEMPERATURE,
        unit=C,
        enabled_default=False,
    ),
    RegisterDef(
        "runtime",
        69,
        "Runtime",
        RegisterBank.INPUT,
        Measurement.DURATION,
        type=ValueType.U32,
        unit="s",
        enabled_default=False,
    ),
    # The BMS current-limit raw unit is model-dependent: the FAAB/EAAB/ACAB/
    # CFAA/CCAA/CEAA families report deci-amps (raw * 0.1 A); other models report
    # centi-amps (raw * 0.01 A). The validated target hardware is EAAB
    # (LXP-LB-EU 7K), confirmed on a live unit: reg 82 raw 1000 -> 100.0 A. A
    # static map can carry only one factor, so it uses the deci-amp scale.
    RegisterDef(
        "bms_limit_charge",
        81,
        "BMS Limit Charge",
        RegisterBank.INPUT,
        Measurement.CURRENT,
        scale=0.1,
        unit=A,
    ),
    RegisterDef(
        "bms_limit_discharge",
        82,
        "BMS Limit Discharge",
        RegisterBank.INPUT,
        Measurement.CURRENT,
        scale=0.1,
        unit=A,
    ),
    RegisterDef(
        "bms_charge_voltage_ref",
        83,
        "BMS Charge Voltage",
        RegisterBank.INPUT,
        Measurement.VOLTAGE,
        scale=0.1,
        unit=V,
        enabled_default=False,
    ),
    RegisterDef(
        "bms_discharge_cutoff_voltage",
        84,
        "BMS Discharge Cutoff Voltage",
        RegisterBank.INPUT,
        Measurement.VOLTAGE,
        scale=0.1,
        unit=V,
        enabled_default=False,
    ),
    RegisterDef("bms_bat_status_inv", 95, "BMS Battery Status", RegisterBank.INPUT, enabled_default=False),
    RegisterDef("battery_count", 96, "Battery Count", RegisterBank.INPUT, Measurement.COUNT),
    RegisterDef("battery_capacity", 97, "Battery Capacity", RegisterBank.INPUT, unit="Ah"),
    RegisterDef(
        "battery_current",
        98,
        "Battery Current",
        RegisterBank.INPUT,
        Measurement.CURRENT,
        type=ValueType.S16,
        # Deci-amp: raw -265 -> -26.5 A (reference divides reg 98 by 10, not 100).
        scale=0.1,
        unit=A,
    ),
    RegisterDef(
        "max_cell_voltage",
        101,
        "Max Cell Voltage",
        RegisterBank.INPUT,
        Measurement.VOLTAGE,
        scale=0.001,
        unit=V,
    ),
    RegisterDef(
        "min_cell_voltage",
        102,
        "Min Cell Voltage",
        RegisterBank.INPUT,
        Measurement.VOLTAGE,
        scale=0.001,
        unit=V,
    ),
    RegisterDef(
        "max_cell_temperature",
        103,
        "Max Cell Temperature",
        RegisterBank.INPUT,
        Measurement.TEMPERATURE,
        type=ValueType.S16,
        scale=0.1,
        unit=C,
    ),
    RegisterDef(
        "min_cell_temperature",
        104,
        "Min Cell Temperature",
        RegisterBank.INPUT,
        Measurement.TEMPERATURE,
        type=ValueType.S16,
        scale=0.1,
        unit=C,
    ),
    RegisterDef(
        "battery_cycle_count",
        106,
        "Battery Cycle Count",
        RegisterBank.INPUT,
        Measurement.COUNT,
    ),
    RegisterDef(
        "home_consumption",
        170,
        "Home Consumption",
        RegisterBank.INPUT,
        Measurement.POWER,
        unit=W,
    ),
    RegisterDef(
        "home_consumption_today",
        171,
        "Home Consumption Daily",
        RegisterBank.INPUT,
        Measurement.ENERGY,
        scale=0.1,
        unit=KWH,
    ),
    RegisterDef(
        "home_consumption_total",
        172,
        "Home Consumption Total",
        RegisterBank.INPUT,
        Measurement.ENERGY,
        type=ValueType.U32,
        scale=0.1,
        unit=KWH,
    ),
    # Generator (model-specific, default off)
    RegisterDef(
        "generator_voltage",
        121,
        "Generator Voltage",
        RegisterBank.INPUT,
        Measurement.VOLTAGE,
        scale=0.1,
        unit=V,
        enabled_default=False,
    ),
    RegisterDef(
        "generator_frequency",
        122,
        "Generator Frequency",
        RegisterBank.INPUT,
        Measurement.FREQUENCY,
        scale=0.01,
        unit=HZ,
        enabled_default=False,
    ),
    RegisterDef(
        "generator_power",
        123,
        "Generator Power",
        RegisterBank.INPUT,
        Measurement.POWER,
        unit=W,
        enabled_default=False,
    ),
    RegisterDef(
        "generator_energy_today",
        124,
        "Generator Daily",
        RegisterBank.INPUT,
        Measurement.ENERGY,
        scale=0.1,
        unit=KWH,
        enabled_default=False,
    ),
    RegisterDef(
        "generator_energy_total",
        125,
        "Generator Total",
        RegisterBank.INPUT,
        Measurement.ENERGY,
        type=ValueType.U32,
        scale=0.1,
        unit=KWH,
        enabled_default=False,
    ),
    # EPS split-phase power (model-specific, default off)
    RegisterDef(
        "eps_l1_power",
        129,
        "EPS L1 Watts",
        RegisterBank.INPUT,
        Measurement.POWER,
        unit=W,
        enabled_default=False,
    ),
    RegisterDef(
        "eps_l2_power",
        130,
        "EPS L2 Watts",
        RegisterBank.INPUT,
        Measurement.POWER,
        unit=W,
        enabled_default=False,
    ),
    # Per-phase grid (US split-phase, default off)
    RegisterDef(
        "grid_voltage_l1n",
        193,
        "Grid L1 Voltage",
        RegisterBank.INPUT,
        Measurement.VOLTAGE,
        scale=0.1,
        unit=V,
        enabled_default=False,
    ),
    RegisterDef(
        "grid_voltage_l2n",
        194,
        "Grid L2 Voltage",
        RegisterBank.INPUT,
        Measurement.VOLTAGE,
        scale=0.1,
        unit=V,
        enabled_default=False,
    ),
    # --- Extended / model-specific input registers ---------------------------
    #
    # Confirmed against the spec's input table (Table 7) and surfaced by
    # capture-based discovery on real hardware: 3-phase (S/T), US split-phase
    # (L1N/L2N), generator, AC-couple, EPS split, extra PV (4-6) and a few
    # diagnostics. Single-phase units report noise here, so all ship
    # default-off until confirmed on the relevant hardware.
    RegisterDef(
        "bat_voltage_sample",
        107,
        "Battery Voltage (Inverter Sample)",
        RegisterBank.INPUT,
        Measurement.VOLTAGE,
        scale=0.1,
        unit=V,
        enabled_default=False,
    ),
    RegisterDef(
        "temperature_t1",
        108,
        "Temperature T1",
        RegisterBank.INPUT,
        Measurement.TEMPERATURE,
        scale=0.1,
        unit=C,
        enabled_default=False,
    ),
    RegisterDef(
        "on_grid_load_power",
        114,
        "On-Grid Load Power",
        RegisterBank.INPUT,
        Measurement.POWER,
        unit=W,
        enabled_default=False,
    ),
    # Ten-character ASCII serial across 115-119 (SN[0..9], low byte first).
    RegisterDef("serial_number", 115, "Serial Number", RegisterBank.INPUT, type=ValueType.ASCII, length=5),
    RegisterDef(
        "half_bus_voltage",
        120,
        "Half Bus Voltage",
        RegisterBank.INPUT,
        Measurement.VOLTAGE,
        scale=0.1,
        unit=V,
        enabled_default=False,
    ),
    # The inverter's primary EPS output voltages. Confirmed against a live unit
    # (reg 127 read 266.8 V, reg 128 read 192.6 V) and the per-phase R/S/T
    # registers at 20-22, which read noise on single-phase hardware. These carry
    # the user-facing "EPS L1/L2 Voltage" and ship enabled by default.
    RegisterDef(
        "eps_voltage_l1n",
        127,
        "EPS L1 Voltage",
        RegisterBank.INPUT,
        Measurement.VOLTAGE,
        scale=0.1,
        unit=V,
    ),
    RegisterDef(
        "eps_voltage_l2n",
        128,
        "EPS L2 Voltage",
        RegisterBank.INPUT,
        Measurement.VOLTAGE,
        scale=0.1,
        unit=V,
    ),
    RegisterDef(
        "inverter_power_s",
        180,
        "Inverter Power S",
        RegisterBank.INPUT,
        Measurement.POWER,
        unit=W,
        enabled_default=False,
    ),
    RegisterDef(
        "inverter_power_t",
        181,
        "Inverter Power T",
        RegisterBank.INPUT,
        Measurement.POWER,
        unit=W,
        enabled_default=False,
    ),
    RegisterDef(
        "rectify_power_s", 182, "Rectify Power S", RegisterBank.INPUT, Measurement.POWER, unit=W, enabled_default=False
    ),
    RegisterDef(
        "rectify_power_t", 183, "Rectify Power T", RegisterBank.INPUT, Measurement.POWER, unit=W, enabled_default=False
    ),
    RegisterDef(
        "power_to_grid_s", 184, "Power To Grid S", RegisterBank.INPUT, Measurement.POWER, unit=W, enabled_default=False
    ),
    RegisterDef(
        "power_to_grid_t", 185, "Power To Grid T", RegisterBank.INPUT, Measurement.POWER, unit=W, enabled_default=False
    ),
    RegisterDef(
        "power_from_grid_s",
        186,
        "Power From Grid S",
        RegisterBank.INPUT,
        Measurement.POWER,
        unit=W,
        enabled_default=False,
    ),
    RegisterDef(
        "power_from_grid_t",
        187,
        "Power From Grid T",
        RegisterBank.INPUT,
        Measurement.POWER,
        unit=W,
        enabled_default=False,
    ),
    RegisterDef(
        "generator_power_s",
        188,
        "Generator Power S",
        RegisterBank.INPUT,
        Measurement.POWER,
        unit=W,
        enabled_default=False,
    ),
    RegisterDef(
        "generator_power_t",
        189,
        "Generator Power T",
        RegisterBank.INPUT,
        Measurement.POWER,
        unit=W,
        enabled_default=False,
    ),
    RegisterDef(
        "inverter_current_s",
        190,
        "Inverter Current S",
        RegisterBank.INPUT,
        Measurement.CURRENT,
        scale=0.01,
        unit=A,
        enabled_default=False,
    ),
    RegisterDef(
        "inverter_current_t",
        191,
        "Inverter Current T",
        RegisterBank.INPUT,
        Measurement.CURRENT,
        scale=0.01,
        unit=A,
        enabled_default=False,
    ),
    RegisterDef(
        "power_factor_s",
        192,
        "Power Factor S",
        RegisterBank.INPUT,
        Measurement.POWER_FACTOR,
        transform="power_factor",
        enabled_default=False,
    ),
    RegisterDef(
        "generator_voltage_l1n",
        195,
        "Generator L1N Voltage",
        RegisterBank.INPUT,
        Measurement.VOLTAGE,
        scale=0.1,
        unit=V,
        enabled_default=False,
    ),
    RegisterDef(
        "generator_voltage_l2n",
        196,
        "Generator L2N Voltage",
        RegisterBank.INPUT,
        Measurement.VOLTAGE,
        scale=0.1,
        unit=V,
        enabled_default=False,
    ),
    RegisterDef(
        "inverter_power_l1n",
        197,
        "Inverter Power L1N",
        RegisterBank.INPUT,
        Measurement.POWER,
        unit=W,
        enabled_default=False,
    ),
    RegisterDef(
        "inverter_power_l2n",
        198,
        "Inverter Power L2N",
        RegisterBank.INPUT,
        Measurement.POWER,
        unit=W,
        enabled_default=False,
    ),
    RegisterDef(
        "rectify_power_l1n",
        199,
        "Rectify Power L1N",
        RegisterBank.INPUT,
        Measurement.POWER,
        unit=W,
        enabled_default=False,
    ),
    RegisterDef(
        "rectify_power_l2n",
        200,
        "Rectify Power L2N",
        RegisterBank.INPUT,
        Measurement.POWER,
        unit=W,
        enabled_default=False,
    ),
    RegisterDef(
        "power_to_grid_l1n",
        201,
        "Power To Grid L1N",
        RegisterBank.INPUT,
        Measurement.POWER,
        unit=W,
        enabled_default=False,
    ),
    RegisterDef(
        "power_to_grid_l2n",
        202,
        "Power To Grid L2N",
        RegisterBank.INPUT,
        Measurement.POWER,
        unit=W,
        enabled_default=False,
    ),
    RegisterDef(
        "power_from_grid_l1n",
        203,
        "Power From Grid L1N",
        RegisterBank.INPUT,
        Measurement.POWER,
        unit=W,
        enabled_default=False,
    ),
    RegisterDef(
        "power_from_grid_l2n",
        204,
        "Power From Grid L2N",
        RegisterBank.INPUT,
        Measurement.POWER,
        unit=W,
        enabled_default=False,
    ),
    RegisterDef(
        "power_factor_t",
        205,
        "Power Factor T",
        RegisterBank.INPUT,
        Measurement.POWER_FACTOR,
        transform="power_factor",
        enabled_default=False,
    ),
    RegisterDef(
        "ac_couple_power_s",
        206,
        "AC Couple Power S",
        RegisterBank.INPUT,
        Measurement.POWER,
        unit=W,
        enabled_default=False,
    ),
    RegisterDef(
        "ac_couple_power_t",
        207,
        "AC Couple Power T",
        RegisterBank.INPUT,
        Measurement.POWER,
        unit=W,
        enabled_default=False,
    ),
    RegisterDef(
        "on_grid_load_power_s",
        208,
        "On-Grid Load Power S",
        RegisterBank.INPUT,
        Measurement.POWER,
        unit=W,
        enabled_default=False,
    ),
    RegisterDef(
        "on_grid_load_power_t",
        209,
        "On-Grid Load Power T",
        RegisterBank.INPUT,
        Measurement.POWER,
        unit=W,
        enabled_default=False,
    ),
    RegisterDef(
        "pv4_voltage",
        217,
        "Solar Voltage Array 4",
        RegisterBank.INPUT,
        Measurement.VOLTAGE,
        scale=0.1,
        unit=V,
        enabled_default=False,
    ),
    RegisterDef(
        "pv5_voltage",
        218,
        "Solar Voltage Array 5",
        RegisterBank.INPUT,
        Measurement.VOLTAGE,
        scale=0.1,
        unit=V,
        enabled_default=False,
    ),
    RegisterDef(
        "pv6_voltage",
        219,
        "Solar Voltage Array 6",
        RegisterBank.INPUT,
        Measurement.VOLTAGE,
        scale=0.1,
        unit=V,
        enabled_default=False,
    ),
    RegisterDef(
        "pv4_power", 220, "Solar Output Array 4", RegisterBank.INPUT, Measurement.POWER, unit=W, enabled_default=False
    ),
    RegisterDef(
        "pv5_power", 221, "Solar Output Array 5", RegisterBank.INPUT, Measurement.POWER, unit=W, enabled_default=False
    ),
    RegisterDef(
        "pv6_power", 222, "Solar Output Array 6", RegisterBank.INPUT, Measurement.POWER, unit=W, enabled_default=False
    ),
    RegisterDef(
        "pv4_energy_today",
        223,
        "Solar Array 4 Daily",
        RegisterBank.INPUT,
        Measurement.ENERGY,
        scale=0.1,
        unit=KWH,
        enabled_default=False,
    ),
    RegisterDef(
        "pv4_energy_total",
        224,
        "Solar Array 4 Total",
        RegisterBank.INPUT,
        Measurement.ENERGY,
        type=ValueType.U32,
        scale=0.1,
        unit=KWH,
        enabled_default=False,
    ),
    RegisterDef(
        "pv5_energy_today",
        226,
        "Solar Array 5 Daily",
        RegisterBank.INPUT,
        Measurement.ENERGY,
        scale=0.1,
        unit=KWH,
        enabled_default=False,
    ),
    RegisterDef(
        "pv5_energy_total",
        227,
        "Solar Array 5 Total",
        RegisterBank.INPUT,
        Measurement.ENERGY,
        type=ValueType.U32,
        scale=0.1,
        unit=KWH,
        enabled_default=False,
    ),
    RegisterDef(
        "pv6_energy_today",
        229,
        "Solar Array 6 Daily",
        RegisterBank.INPUT,
        Measurement.ENERGY,
        scale=0.1,
        unit=KWH,
        enabled_default=False,
    ),
    RegisterDef(
        "pv6_energy_total",
        230,
        "Solar Array 6 Total",
        RegisterBank.INPUT,
        Measurement.ENERGY,
        type=ValueType.U32,
        scale=0.1,
        unit=KWH,
        enabled_default=False,
    ),
    RegisterDef(
        "smart_load_power",
        232,
        "Smart Load Power",
        RegisterBank.INPUT,
        Measurement.POWER,
        unit=W,
        enabled_default=False,
    ),
)


# --- Hold registers (settings → numbers) -------------------------------------

HOLD_REGISTERS: tuple[RegisterDef, ...] = (
    RegisterDef(
        "start_pv_voltage",
        22,
        "Start PV Voltage",
        RegisterBank.HOLD,
        Measurement.VOLTAGE,
        scale=0.1,
        unit=V,
        writable=True,
        value_min=90.0,
        value_max=500.0,
        enabled_default=False,
    ),
    RegisterDef(
        "grid_volt_conn_low",
        25,
        "Grid Volt Connect Low",
        RegisterBank.HOLD,
        Measurement.VOLTAGE,
        scale=0.1,
        unit=V,
        writable=True,
        enabled_default=False,
    ),
    RegisterDef(
        "grid_volt_conn_high",
        26,
        "Grid Volt Connect High",
        RegisterBank.HOLD,
        Measurement.VOLTAGE,
        scale=0.1,
        unit=V,
        writable=True,
        enabled_default=False,
    ),
    RegisterDef(
        "grid_freq_conn_low",
        27,
        "Grid Freq Connect Low",
        RegisterBank.HOLD,
        Measurement.FREQUENCY,
        scale=0.01,
        unit=HZ,
        writable=True,
        enabled_default=False,
    ),
    RegisterDef(
        "grid_freq_conn_high",
        28,
        "Grid Freq Connect High",
        RegisterBank.HOLD,
        Measurement.FREQUENCY,
        scale=0.01,
        unit=HZ,
        writable=True,
        enabled_default=False,
    ),
    RegisterDef(
        "system_charge_rate",
        64,
        "System Charge Power Rate",
        RegisterBank.HOLD,
        Measurement.PERCENT,
        unit=PCT,
        writable=True,
        value_min=0,
        value_max=100,
    ),
    RegisterDef(
        "system_discharge_rate",
        65,
        "System Discharge Power Rate",
        RegisterBank.HOLD,
        Measurement.PERCENT,
        unit=PCT,
        writable=True,
        value_min=0,
        value_max=100,
    ),
    RegisterDef(
        "ac_charge_rate",
        66,
        "AC Charge Power Rate",
        RegisterBank.HOLD,
        Measurement.PERCENT,
        unit=PCT,
        writable=True,
        value_min=0,
        value_max=100,
    ),
    RegisterDef(
        "ac_charge_soc_limit",
        67,
        "AC Battery Charge Level",
        RegisterBank.HOLD,
        Measurement.PERCENT,
        unit=PCT,
        writable=True,
        value_min=0,
        value_max=100,
    ),
    RegisterDef(
        "charge_priority_rate",
        74,
        "Charge Priority Rate",
        RegisterBank.HOLD,
        Measurement.PERCENT,
        unit=PCT,
        writable=True,
        value_min=0,
        value_max=100,
    ),
    RegisterDef(
        "charge_priority_soc_limit",
        75,
        "Charge Priority Level",
        RegisterBank.HOLD,
        Measurement.PERCENT,
        unit=PCT,
        writable=True,
        value_min=0,
        value_max=100,
    ),
    RegisterDef(
        "forced_discharge_rate",
        82,
        "Forced Discharge Power Rate",
        RegisterBank.HOLD,
        Measurement.PERCENT,
        unit=PCT,
        writable=True,
        value_min=0,
        value_max=100,
    ),
    RegisterDef(
        "forced_discharge_soc_limit",
        83,
        "Forced Discharge Battery Level",
        RegisterBank.HOLD,
        Measurement.PERCENT,
        unit=PCT,
        writable=True,
        value_min=0,
        value_max=100,
    ),
    RegisterDef(
        "eps_voltage_target",
        90,
        "EPS Voltage Target",
        RegisterBank.HOLD,
        Measurement.VOLTAGE,
        unit=V,
        writable=True,
        value_min=0,
        value_max=277,
        enabled_default=False,
    ),
    RegisterDef(
        "eps_frequency_target",
        91,
        "EPS Frequency Target",
        RegisterBank.HOLD,
        Measurement.FREQUENCY,
        unit=HZ,
        writable=True,
        value_min=50,
        value_max=60,
        enabled_default=False,
    ),
    RegisterDef(
        "charge_voltage",
        99,
        "Charge Voltage",
        RegisterBank.HOLD,
        Measurement.VOLTAGE,
        scale=0.1,
        unit=V,
        writable=True,
        value_min=50.0,
        value_max=59.0,
        enabled_default=False,
    ),
    RegisterDef(
        "discharge_cutoff_voltage",
        100,
        "Discharge Cut-off Voltage",
        RegisterBank.HOLD,
        Measurement.VOLTAGE,
        scale=0.1,
        unit=V,
        writable=True,
        value_min=40.0,
        value_max=52.0,
        enabled_default=False,
    ),
    RegisterDef(
        "charge_current_limit",
        101,
        "Charge Current Limit",
        RegisterBank.HOLD,
        Measurement.CURRENT,
        unit=A,
        writable=True,
        value_min=0,
        value_max=200,  # spec nominal is 140, but live hardware reports 146
    ),
    RegisterDef(
        "discharge_current_limit",
        102,
        "Discharge Current Limit",
        RegisterBank.HOLD,
        Measurement.CURRENT,
        unit=A,
        writable=True,
        value_min=0,
        value_max=200,  # spec nominal is 140, widened to match live hardware (see charge_current_limit)
    ),
    RegisterDef(
        "feed_in_grid_power_rate",
        103,
        "Feed-in Grid Power",
        RegisterBank.HOLD,
        Measurement.PERCENT,
        unit=PCT,
        writable=True,
        value_min=0,
        value_max=255,  # spec nominal is 100, live hardware reports up to 255
    ),
    RegisterDef(
        "discharge_cutoff_soc",
        105,
        "On-grid Discharge Cut-off SOC",
        RegisterBank.HOLD,
        Measurement.PERCENT,
        unit=PCT,
        writable=True,
        value_min=0,  # spec nominal min is 10, but live hardware reports 5
        value_max=100,
    ),
    RegisterDef(
        "ct_clamp_offset",
        119,
        "CT Clamp Offset Amount",
        RegisterBank.HOLD,
        Measurement.POWER,
        type=ValueType.S16,
        scale=0.1,
        unit=W,
        writable=True,
        value_min=-199.0,
        value_max=199.0,
    ),
    RegisterDef(
        "off_grid_discharge_cutoff_soc",
        125,
        "Off-grid Discharge Cut-off SOC",
        RegisterBank.HOLD,
        Measurement.PERCENT,
        unit=PCT,
        writable=True,
        value_min=0,
        value_max=100,
    ),
    # --- Extended hold registers (spec Table 8) ------------------------------
    #
    # Battery / charge / discharge settings beyond the validated core, plus the
    # read-only firmware code. All ship default-off and bounded to the spec's
    # range; the regulatory grid-protection block (29-63), the 48-slot
    # OptimalChg bit schedule (126-131) and LCD/meter/bootloader diagnostics are
    # deliberately not mapped (see docs/discovered-registers.md).
    #
    # Firmware/model code: FWCode0..3, two ASCII chars per register (7-8).
    RegisterDef(
        "firmware_code",
        7,
        "Firmware Code",
        RegisterBank.HOLD,
        type=ValueType.ASCII,
        length=2,
        enabled_default=False,
    ),
    RegisterDef(
        "bat_cell_voltage_low",
        132,
        "Battery Cell Voltage Lower Limit",
        RegisterBank.HOLD,
        Measurement.VOLTAGE,
        scale=0.1,
        unit=V,
        writable=True,
        value_min=0.0,
        value_max=20.0,
        enabled_default=False,
    ),
    RegisterDef(
        "bat_cell_voltage_high",
        133,
        "Battery Cell Voltage Upper Limit",
        RegisterBank.HOLD,
        Measurement.VOLTAGE,
        scale=0.1,
        unit=V,
        writable=True,
        value_min=0.0,
        value_max=20.0,
        enabled_default=False,
    ),
    RegisterDef(
        "float_charge_voltage",
        144,
        "Float Charge Voltage",
        RegisterBank.HOLD,
        Measurement.VOLTAGE,
        scale=0.1,
        unit=V,
        writable=True,
        value_min=50.0,
        value_max=56.0,
        enabled_default=False,
    ),
    RegisterDef(
        "battery_nominal_voltage",
        148,
        "Battery Nominal Voltage",
        RegisterBank.HOLD,
        Measurement.VOLTAGE,
        scale=0.1,
        unit=V,
        writable=True,
        value_min=0.0,  # 0.0 = unset/BMS-managed on lithium setups
        value_max=59.0,
        enabled_default=False,
    ),
    RegisterDef(
        "equalization_voltage",
        149,
        "Equalization Voltage",
        RegisterBank.HOLD,
        Measurement.VOLTAGE,
        scale=0.1,
        unit=V,
        writable=True,
        value_min=0.0,  # 0.0 = disabled on lithium setups
        value_max=59.0,
        enabled_default=False,
    ),
    RegisterDef(
        "equalization_period",
        150,
        "Equalization Period",
        RegisterBank.HOLD,
        Measurement.DURATION,
        unit="d",
        writable=True,
        value_min=0,
        value_max=365,
        enabled_default=False,
    ),
    RegisterDef(
        "equalization_time",
        151,
        "Equalization Time",
        RegisterBank.HOLD,
        Measurement.DURATION,
        unit="h",
        writable=True,
        value_min=0,
        value_max=24,
        enabled_default=False,
    ),
    RegisterDef(
        "ac_charge_start_voltage",
        158,
        "AC Charge Start Voltage",
        RegisterBank.HOLD,
        Measurement.VOLTAGE,
        scale=0.1,
        unit=V,
        writable=True,
        value_min=38.5,
        value_max=52.0,
        enabled_default=False,
    ),
    RegisterDef(
        "ac_charge_end_voltage",
        159,
        "AC Charge End Voltage",
        RegisterBank.HOLD,
        Measurement.VOLTAGE,
        scale=0.1,
        unit=V,
        writable=True,
        value_min=48.0,
        value_max=59.0,
        enabled_default=False,
    ),
    RegisterDef(
        "ac_charge_start_soc",
        160,
        "AC Charge Start SOC",
        RegisterBank.HOLD,
        Measurement.PERCENT,
        unit=PCT,
        writable=True,
        value_min=0,
        value_max=90,
        enabled_default=False,
    ),
    RegisterDef(
        "ac_charge_end_soc",
        161,
        "AC Charge End SOC",
        RegisterBank.HOLD,
        Measurement.PERCENT,
        unit=PCT,
        writable=True,
        value_min=0,
        value_max=100,
        enabled_default=False,
    ),
    RegisterDef(
        "bat_low_voltage",
        162,
        "Battery Low Voltage",
        RegisterBank.HOLD,
        Measurement.VOLTAGE,
        scale=0.1,
        unit=V,
        writable=True,
        value_min=0.0,  # 0.0 = unset on lithium setups
        value_max=50.0,
        enabled_default=False,
    ),
    RegisterDef(
        "bat_low_back_voltage",
        163,
        "Battery Low Recovery Voltage",
        RegisterBank.HOLD,
        Measurement.VOLTAGE,
        scale=0.1,
        unit=V,
        writable=True,
        value_min=0.0,  # 0.0 = unset on lithium setups
        value_max=52.0,
        enabled_default=False,
    ),
    RegisterDef(
        "bat_low_soc",
        164,
        "Battery Low SOC",
        RegisterBank.HOLD,
        Measurement.PERCENT,
        unit=PCT,
        writable=True,
        value_min=0,
        value_max=90,
        enabled_default=False,
    ),
    RegisterDef(
        "bat_low_back_soc",
        165,
        "Battery Low Recovery SOC",
        RegisterBank.HOLD,
        Measurement.PERCENT,
        unit=PCT,
        writable=True,
        value_min=0,  # 0 = unset on lithium setups
        value_max=100,
        enabled_default=False,
    ),
    RegisterDef(
        "bat_low_to_utility_voltage",
        166,
        "Battery Low to Grid Voltage",
        RegisterBank.HOLD,
        Measurement.VOLTAGE,
        scale=0.1,
        unit=V,
        writable=True,
        value_min=0.0,  # 0.0 = unset on lithium setups
        value_max=51.4,
        enabled_default=False,
    ),
    RegisterDef(
        "bat_low_to_utility_soc",
        167,
        "Battery Low to Grid SOC",
        RegisterBank.HOLD,
        Measurement.PERCENT,
        unit=PCT,
        writable=True,
        value_min=0,
        value_max=100,
        enabled_default=False,
    ),
    RegisterDef(
        "ac_charge_battery_current",
        168,
        "AC Charge Battery Current",
        RegisterBank.HOLD,
        Measurement.CURRENT,
        unit=A,
        writable=True,
        value_min=0,
        value_max=140,
        enabled_default=False,
    ),
    RegisterDef(
        "ongrid_eod_voltage",
        169,
        "On-grid End of Discharge Voltage",
        RegisterBank.HOLD,
        Measurement.VOLTAGE,
        scale=0.1,
        unit=V,
        writable=True,
        value_min=40.0,
        value_max=56.0,
        enabled_default=False,
    ),
    RegisterDef(
        "max_gen_input_power",
        177,
        "Max Generator Input Power",
        RegisterBank.HOLD,
        Measurement.POWER,
        unit=W,
        writable=True,
        value_min=0,
        value_max=65535,
        enabled_default=False,
    ),
    RegisterDef(
        "fan1_max_speed",
        178,
        "Fan 1 Max Speed",
        RegisterBank.HOLD,
        Measurement.PERCENT,
        scale=0.5,
        unit=PCT,
        byte=ByteSelect.LOW,
        writable=True,
        value_min=0.0,
        value_max=100.0,
        enabled_default=False,
    ),
    RegisterDef(
        "fan2_max_speed",
        178,
        "Fan 2 Max Speed",
        RegisterBank.HOLD,
        Measurement.PERCENT,
        scale=0.5,
        unit=PCT,
        byte=ByteSelect.HIGH,
        writable=True,
        value_min=0.0,
        value_max=100.0,
        enabled_default=False,
    ),
    RegisterDef(
        "max_gen_charge_battery_current",
        198,
        "Max Generator Charge Current",
        RegisterBank.HOLD,
        Measurement.CURRENT,
        unit=A,
        writable=True,
        value_min=0,
        value_max=255,
        enabled_default=False,
    ),
    RegisterDef(
        "charge_priority_voltage",
        201,
        "Charge Priority Voltage",
        RegisterBank.HOLD,
        Measurement.VOLTAGE,
        scale=0.1,
        unit=V,
        writable=True,
        value_min=48.0,
        value_max=59.0,
        enabled_default=False,
    ),
    RegisterDef(
        "forced_discharge_voltage",
        202,
        "Forced Discharge Voltage",
        RegisterBank.HOLD,
        Measurement.VOLTAGE,
        scale=0.1,
        unit=V,
        writable=True,
        value_min=40.0,
        value_max=56.0,
        enabled_default=False,
    ),
    RegisterDef(
        "bat_stop_charge_soc",
        227,
        "Battery Stop Charge SOC",
        RegisterBank.HOLD,
        Measurement.PERCENT,
        unit=PCT,
        writable=True,
        value_min=0,  # 0 = disabled/unset on live firmware
        value_max=101,
        enabled_default=False,
    ),
    RegisterDef(
        "bat_stop_charge_voltage",
        228,
        "Battery Stop Charge Voltage",
        RegisterBank.HOLD,
        Measurement.VOLTAGE,
        scale=0.1,
        unit=V,
        writable=True,
        value_min=0.0,  # 0.0 = disabled/unset on live firmware
        value_max=59.5,
        enabled_default=False,
    ),
    # --- Discovered on live hardware, confirmed against spec Table 8 ----------
    #
    # Scales validated against the values these returned on a real inverter.
    # Lead-acid temperature limits (106-109) are signed (the discharge lower
    # limit read -20.0 °C); 106/107 are the discharge pair, 108/109 the charge
    # pair (109 is the spec's "limit for charging").
    RegisterDef(
        "lead_acid_temp_lower_discharge",
        106,
        "Lead-acid Temp Lower (Discharge)",
        RegisterBank.HOLD,
        Measurement.TEMPERATURE,
        type=ValueType.S16,
        scale=0.1,
        unit=C,
        writable=True,
        value_min=-50.0,
        value_max=100.0,
        enabled_default=False,
    ),
    RegisterDef(
        "lead_acid_temp_upper_discharge",
        107,
        "Lead-acid Temp Upper (Discharge)",
        RegisterBank.HOLD,
        Measurement.TEMPERATURE,
        type=ValueType.S16,
        scale=0.1,
        unit=C,
        writable=True,
        value_min=-50.0,
        value_max=100.0,
        enabled_default=False,
    ),
    RegisterDef(
        "lead_acid_temp_lower_charge",
        108,
        "Lead-acid Temp Lower (Charge)",
        RegisterBank.HOLD,
        Measurement.TEMPERATURE,
        type=ValueType.S16,
        scale=0.1,
        unit=C,
        writable=True,
        value_min=-50.0,
        value_max=100.0,
        enabled_default=False,
    ),
    RegisterDef(
        "lead_acid_temp_upper_charge",
        109,
        "Lead-acid Temp Upper (Charge)",
        RegisterBank.HOLD,
        Measurement.TEMPERATURE,
        type=ValueType.S16,
        scale=0.1,
        unit=C,
        writable=True,
        value_min=-50.0,
        value_max=100.0,
        enabled_default=False,
    ),
    RegisterDef(
        "gen_charge_start_voltage",
        194,
        "Generator Charge Start Voltage",
        RegisterBank.HOLD,
        Measurement.VOLTAGE,
        scale=0.1,
        unit=V,
        writable=True,
        value_min=38.4,
        value_max=52.0,
        enabled_default=False,
    ),
    RegisterDef(
        "gen_charge_end_voltage",
        195,
        "Generator Charge End Voltage",
        RegisterBank.HOLD,
        Measurement.VOLTAGE,
        scale=0.1,
        unit=V,
        writable=True,
        value_min=48.0,
        value_max=59.0,
        enabled_default=False,
    ),
    RegisterDef(
        "gen_charge_start_soc",
        196,
        "Generator Charge Start SOC",
        RegisterBank.HOLD,
        Measurement.PERCENT,
        unit=PCT,
        writable=True,
        value_min=0,
        value_max=90,
        enabled_default=False,
    ),
    RegisterDef(
        "gen_charge_end_soc",
        197,
        "Generator Charge End SOC",
        RegisterBank.HOLD,
        Measurement.PERCENT,
        unit=PCT,
        writable=True,
        value_min=20,
        value_max=100,
        enabled_default=False,
    ),
    RegisterDef(
        "smart_load_on_voltage",
        213,
        "Smart Load On Voltage",
        RegisterBank.HOLD,
        Measurement.VOLTAGE,
        scale=0.1,
        unit=V,
        writable=True,
        value_min=48.0,
        value_max=59.0,
        enabled_default=False,
    ),
    RegisterDef(
        "smart_load_off_voltage",
        214,
        "Smart Load Off Voltage",
        RegisterBank.HOLD,
        Measurement.VOLTAGE,
        scale=0.1,
        unit=V,
        writable=True,
        value_min=40.0,
        value_max=52.0,
        enabled_default=False,
    ),
    RegisterDef(
        "smart_load_on_soc",
        215,
        "Smart Load On SOC",
        RegisterBank.HOLD,
        Measurement.PERCENT,
        unit=PCT,
        writable=True,
        value_min=0,
        value_max=100,
        enabled_default=False,
    ),
    RegisterDef(
        "smart_load_off_soc",
        216,
        "Smart Load Off SOC",
        RegisterBank.HOLD,
        Measurement.PERCENT,
        unit=PCT,
        writable=True,
        value_min=0,
        value_max=100,
        enabled_default=False,
    ),
    RegisterDef(
        "ac_couple_start_soc",
        220,
        "AC Couple Start SOC",
        RegisterBank.HOLD,
        Measurement.PERCENT,
        unit=PCT,
        writable=True,
        value_min=0,
        value_max=100,
        enabled_default=False,
    ),
    RegisterDef(
        "ac_couple_end_soc",
        221,
        "AC Couple End SOC",
        RegisterBank.HOLD,
        Measurement.PERCENT,
        unit=PCT,
        writable=True,
        value_min=0,
        value_max=100,
        enabled_default=False,
    ),
    RegisterDef(
        "ac_couple_start_voltage",
        222,
        "AC Couple Start Voltage",
        RegisterBank.HOLD,
        Measurement.VOLTAGE,
        scale=0.1,
        unit=V,
        writable=True,
        value_min=40.0,
        value_max=59.5,
        enabled_default=False,
    ),
    RegisterDef(
        "ac_couple_end_voltage",
        223,
        "AC Couple End Voltage",
        RegisterBank.HOLD,
        Measurement.VOLTAGE,
        scale=0.1,
        unit=V,
        writable=True,
        value_min=42.0,
        value_max=80.0,
        enabled_default=False,
    ),
    # --- Grid-support: frequency derate (spec Table 8) -----------------------
    #
    # All default-off. Frequency points use wide Hz bounds — the spec's nominal
    # ranges (50-52 / 45-50 Hz) did not match the live hardware.
    RegisterDef(
        "over_freq_derate_delay",
        97,
        "Over-Freq Derate Delay",
        RegisterBank.HOLD,
        writable=True,
        value_min=0,
        value_max=1000,
        enabled_default=False,
    ),
    RegisterDef(
        "over_freq_derate_start",
        115,
        "Over-Freq Derate Start",
        RegisterBank.HOLD,
        Measurement.FREQUENCY,
        scale=0.01,
        unit=HZ,
        writable=True,
        value_min=40.0,
        value_max=65.0,
        enabled_default=False,
    ),
    RegisterDef(
        "over_freq_derate_end",
        124,
        "Over-Freq Derate End",
        RegisterBank.HOLD,
        Measurement.FREQUENCY,
        scale=0.01,
        unit=HZ,
        writable=True,
        value_min=40.0,
        value_max=65.0,
        enabled_default=False,
    ),
    RegisterDef(
        "under_freq_derate_start",
        134,
        "Under-Freq Derate Start",
        RegisterBank.HOLD,
        Measurement.FREQUENCY,
        scale=0.01,
        unit=HZ,
        writable=True,
        value_min=40.0,
        value_max=65.0,
        enabled_default=False,
    ),
    RegisterDef(
        "under_freq_derate_end",
        135,
        "Under-Freq Derate End",
        RegisterBank.HOLD,
        Measurement.FREQUENCY,
        scale=0.01,
        unit=HZ,
        writable=True,
        value_min=40.0,
        value_max=65.0,
        enabled_default=False,
    ),
    RegisterDef(
        "over_freq_derate_ratio",
        136,
        "Over-Freq Derate Ratio",
        RegisterBank.HOLD,
        unit="%/Hz",
        writable=True,
        value_min=1,
        value_max=100,
        enabled_default=False,
    ),
    RegisterDef(
        "under_freq_increase_ratio",
        193,
        "Under-Freq Increase Ratio",
        RegisterBank.HOLD,
        unit="%/Hz",
        writable=True,
        value_min=1,
        value_max=100,
        enabled_default=False,
    ),
    # --- Grid-support: Volt-Watt / Vref Q(V) curve (spec Table 8) -------------
    #
    # Reactive-power / volt-watt curve points. The curve percentages (187-192)
    # have no documented range in the spec, so they ship unbounded.
    RegisterDef(
        "volt_watt_v1",
        181,
        "Volt-Watt V1",
        RegisterBank.HOLD,
        Measurement.VOLTAGE,
        scale=0.1,
        unit=V,
        writable=True,
        value_min=200.0,
        value_max=300.0,
        enabled_default=False,
    ),
    RegisterDef(
        "volt_watt_v2",
        182,
        "Volt-Watt V2",
        RegisterBank.HOLD,
        Measurement.VOLTAGE,
        scale=0.1,
        unit=V,
        writable=True,
        value_min=200.0,
        value_max=300.0,
        enabled_default=False,
    ),
    RegisterDef(
        "volt_watt_delay",
        183,
        "Volt-Watt Delay",
        RegisterBank.HOLD,
        unit="ms",
        writable=True,
        value_min=500,
        value_max=60000,
        enabled_default=False,
    ),
    RegisterDef(
        "volt_watt_p2",
        184,
        "Volt-Watt P2",
        RegisterBank.HOLD,
        Measurement.PERCENT,
        unit=PCT,
        writable=True,
        value_min=0,
        value_max=200,
        enabled_default=False,
    ),
    RegisterDef(
        "vref_qv",
        185,
        "Vref Q(V)",
        RegisterBank.HOLD,
        Measurement.VOLTAGE,
        scale=0.1,
        unit=V,
        writable=True,
        value_min=200.0,
        value_max=300.0,
        enabled_default=False,
    ),
    RegisterDef(
        "vref_filter_time",
        186,
        "Vref Filter Time",
        RegisterBank.HOLD,
        unit="s",
        writable=True,
        value_min=300,
        value_max=5000,
        enabled_default=False,
    ),
    RegisterDef(
        "q3_qv", 187, "Q3 Q(V)", RegisterBank.HOLD, Measurement.PERCENT, unit=PCT, writable=True, enabled_default=False
    ),
    RegisterDef(
        "q4_qv", 188, "Q4 Q(V)", RegisterBank.HOLD, Measurement.PERCENT, unit=PCT, writable=True, enabled_default=False
    ),
    RegisterDef(
        "p1_qp", 189, "P1 Q(P)", RegisterBank.HOLD, Measurement.PERCENT, unit=PCT, writable=True, enabled_default=False
    ),
    RegisterDef(
        "p2_qp", 190, "P2 Q(P)", RegisterBank.HOLD, Measurement.PERCENT, unit=PCT, writable=True, enabled_default=False
    ),
    RegisterDef(
        "p3_qp", 191, "P3 Q(P)", RegisterBank.HOLD, Measurement.PERCENT, unit=PCT, writable=True, enabled_default=False
    ),
    RegisterDef(
        "p4_qp", 192, "P4 Q(P)", RegisterBank.HOLD, Measurement.PERCENT, unit=PCT, writable=True, enabled_default=False
    ),
    # --- Peak-shaving (spec Table 8) -----------------------------------------
    RegisterDef(
        "grid_peak_shaving_power",
        206,
        "Grid Peak Shaving Power",
        RegisterBank.HOLD,
        Measurement.POWER,
        scale=0.1,
        unit="kW",
        writable=True,
        value_min=0.0,
        value_max=25.5,
        enabled_default=False,
    ),
    RegisterDef(
        "grid_peak_shaving_soc",
        207,
        "Grid Peak Shaving SOC",
        RegisterBank.HOLD,
        Measurement.PERCENT,
        unit=PCT,
        writable=True,
        value_min=0,
        value_max=100,
        enabled_default=False,
    ),
    RegisterDef(
        "grid_peak_shaving_voltage",
        208,
        "Grid Peak Shaving Voltage",
        RegisterBank.HOLD,
        Measurement.VOLTAGE,
        scale=0.1,
        unit=V,
        writable=True,
        value_min=48.0,
        value_max=59.0,
        enabled_default=False,
    ),
    RegisterDef(
        "grid_peak_shaving_soc_2",
        218,
        "Grid Peak Shaving SOC 2",
        RegisterBank.HOLD,
        Measurement.PERCENT,
        unit=PCT,
        writable=True,
        value_min=0,
        value_max=100,
        enabled_default=False,
    ),
    RegisterDef(
        "grid_peak_shaving_voltage_2",
        219,
        "Grid Peak Shaving Voltage 2",
        RegisterBank.HOLD,
        Measurement.VOLTAGE,
        scale=0.1,
        unit=V,
        writable=True,
        value_min=48.0,
        value_max=59.0,
        enabled_default=False,
    ),
    RegisterDef(
        "grid_peak_shaving_power_2",
        232,
        "Grid Peak Shaving Power 2",
        RegisterBank.HOLD,
        Measurement.POWER,
        scale=0.1,
        unit="kW",
        writable=True,
        value_min=0.0,
        value_max=25.5,
        enabled_default=False,
    ),
)


# --- Flag (bit-packed) hold registers (switches) -----------------------------
#
# Register 21 (FuncEn) and 110 (FunctionEn1) bit assignments are taken verbatim
# from the spec's hold-register table.

FLAG_REGISTERS: tuple[FlagRegister, ...] = (
    FlagRegister(
        "func_en",
        21,
        "Function Enable",
        (
            FlagDef(0, "eps_enable", "Off-grid (EPS) Enable"),
            FlagDef(1, "ovf_load_derate_enable", "OVF Load Derate Enable"),
            FlagDef(2, "drms_enable", "DRMS Enable"),
            FlagDef(3, "lvrt_enable", "Low Voltage Ride Through"),
            FlagDef(4, "anti_island_enable", "Anti Island Enable"),
            FlagDef(5, "neutral_detect_enable", "Neutral Detect Enable"),
            FlagDef(6, "grid_on_power_ss_enable", "Grid On Power Soft Start"),
            FlagDef(7, "ac_charge_enable", "AC Charge Enable"),
            FlagDef(8, "seamless_eps_switching", "Seamless EPS Switching"),
            FlagDef(9, "set_to_standby", "Normal / Standby"),
            FlagDef(10, "forced_discharge_enable", "Force Discharge Enable"),
            FlagDef(11, "forced_charge_enable", "Charge Priority Enable"),
            FlagDef(12, "iso_enable", "ISO Enable"),
            FlagDef(13, "gfci_enable", "GFCI Enable"),
            FlagDef(14, "dci_enable", "DCI Enable"),
            FlagDef(15, "feed_in_grid", "Feed-In Grid"),
        ),
    ),
    FlagRegister(
        "function_en1",
        110,
        "Function Enable 1",
        (
            FlagDef(0, "pv_grid_off_enable", "PV Grid Off Enable"),
            FlagDef(1, "fast_zero_export", "Fast Zero Export"),
            FlagDef(2, "micro_grid_enable", "Micro Grid Enable"),
            FlagDef(3, "battery_shared", "Battery Shared"),
            FlagDef(4, "charge_last", "Charge Last"),
            FlagDef(7, "buzzer_enable", "Buzzer Enable"),
            FlagDef(10, "take_load_together", "Take Load Together"),
            # Bit 11 (on-grid working mode) is exposed as a select, not a switch.
            FlagDef(14, "green_mode_enable", "Green Mode Enable"),
            FlagDef(15, "eco_mode_enable", "Eco Mode Enable"),
        ),
    ),
    FlagRegister(
        "function_en2",
        179,
        "Function Enable 2",
        (FlagDef(7, "grid_peak_shaving_enable", "Grid Peak-Shaving Enable", enabled_default=False),),
    ),
)


# --- Time (HH:MM) hold registers (schedule slots → time entities) ------------
#
# Each charge/discharge schedule edge is one register packing hour (low byte)
# and minute (high byte). Slot 1 of the three single-phase families ships
# enabled; the extra slots stay off until a user needs multiple windows.

TIME_REGISTERS: tuple[TimeRegister, ...] = (
    TimeRegister("ac_charge_start", 68, "AC Charge Start"),
    TimeRegister("ac_charge_end", 69, "AC Charge End"),
    TimeRegister("ac_charge_start_2", 70, "AC Charge Start 2", enabled_default=False),
    TimeRegister("ac_charge_end_2", 71, "AC Charge End 2", enabled_default=False),
    TimeRegister("ac_charge_start_3", 72, "AC Charge Start 3", enabled_default=False),
    TimeRegister("ac_charge_end_3", 73, "AC Charge End 3", enabled_default=False),
    TimeRegister("charge_priority_start", 76, "Charge Priority Start"),
    TimeRegister("charge_priority_end", 77, "Charge Priority End"),
    TimeRegister("charge_priority_start_2", 78, "Charge Priority Start 2", enabled_default=False),
    TimeRegister("charge_priority_end_2", 79, "Charge Priority End 2", enabled_default=False),
    TimeRegister("charge_priority_start_3", 80, "Charge Priority Start 3", enabled_default=False),
    TimeRegister("charge_priority_end_3", 81, "Charge Priority End 3", enabled_default=False),
    TimeRegister("forced_discharge_start", 84, "Forced Discharge Start"),
    TimeRegister("forced_discharge_end", 85, "Forced Discharge End"),
    TimeRegister("forced_discharge_start_2", 86, "Forced Discharge Start 2", enabled_default=False),
    TimeRegister("forced_discharge_end_2", 87, "Forced Discharge End 2", enabled_default=False),
    TimeRegister("forced_discharge_start_3", 88, "Forced Discharge Start 3", enabled_default=False),
    TimeRegister("forced_discharge_end_3", 89, "Forced Discharge End 3", enabled_default=False),
    # AC First schedule windows (spec Table 8, default-off).
    TimeRegister("ac_first_start", 152, "AC First Start", enabled_default=False),
    TimeRegister("ac_first_end", 153, "AC First End", enabled_default=False),
    TimeRegister("ac_first_start_2", 154, "AC First Start 2", enabled_default=False),
    TimeRegister("ac_first_end_2", 155, "AC First End 2", enabled_default=False),
    TimeRegister("ac_first_start_3", 156, "AC First Start 3", enabled_default=False),
    TimeRegister("ac_first_end_3", 157, "AC First End 3", enabled_default=False),
    # Peak-shaving and generator schedule windows (spec Table 8, default-off).
    TimeRegister("peak_shaving_start", 209, "Peak Shaving Start", enabled_default=False),
    TimeRegister("peak_shaving_end", 210, "Peak Shaving End", enabled_default=False),
    TimeRegister("peak_shaving_start_2", 211, "Peak Shaving Start 2", enabled_default=False),
    TimeRegister("peak_shaving_end_2", 212, "Peak Shaving End 2", enabled_default=False),
    TimeRegister("gen_start", 256, "Generator Start", enabled_default=False),
    TimeRegister("gen_end", 257, "Generator End", enabled_default=False),
    TimeRegister("gen_start_2", 258, "Generator Start 2", enabled_default=False),
    TimeRegister("gen_end_2", 259, "Generator End 2", enabled_default=False),
)


# --- Select (enumerated) hold registers (→ select entities) ------------------
#
# On-grid working mode is FunctionEn1 (register 110) bit 11: 0 = self
# consumption, 1 = charge first.

SELECT_REGISTERS: tuple[SelectRegister, ...] = (
    SelectRegister(
        "on_grid_working_mode",
        110,
        "On Grid Working Mode",
        ("Self-Consumption", "Charge-First"),
        mask=1 << 11,
    ),
    SelectRegister(
        "ac_charge_type",
        120,
        "AC Charge Type",
        (
            "Disable",
            "According to Time",
            "According to Voltage",
            "According to SOC",
            "According to Voltage and Time",
            "According to SOC and Time",
        ),
        mask=0b1110,
        enabled_default=False,
    ),
    SelectRegister(
        "discharge_control_type",
        120,
        "Discharge Control",
        ("Voltage", "SOC"),
        mask=1 << 4,
        enabled_default=False,
    ),
    SelectRegister(
        "gen_charge_type",
        120,
        "Generator Charge Type",
        ("Voltage", "SOC"),
        mask=1 << 7,
        enabled_default=False,
    ),
    # Whole-register enums from spec Table 8 (default-off until confirmed per model).
    SelectRegister(
        "output_priority",
        145,
        "Output Priority",
        ("Battery First", "PV First", "AC First"),
        enabled_default=False,
    ),
    SelectRegister(
        "line_mode",
        146,
        "Line Mode",
        ("APL", "UPS", "GEN"),
        enabled_default=False,
    ),
    SelectRegister(
        "grid_type",
        205,
        "Grid Type",
        ("Split 240V/120V", "3-Phase 208V/120V", "Single 240V", "Single 230V", "Split 200V/100V"),
        enabled_default=False,
    ),
)


# --- Lookups -----------------------------------------------------------------

_INPUT_BY_KEY = {d.key: d for d in INPUT_REGISTERS}
_HOLD_BY_KEY = {d.key: d for d in HOLD_REGISTERS}


def find_input(key: str) -> RegisterDef | None:
    """Return the input register definition with ``key``, or None."""
    return _INPUT_BY_KEY.get(key)


def find_hold(key: str) -> RegisterDef | None:
    """Return the hold register definition with ``key``, or None."""
    return _HOLD_BY_KEY.get(key)


def mapped_input_addresses() -> frozenset[int]:
    """All input addresses consumed by the map (incl. high words of 32-bit values).

    Discovery diffs observed input addresses against this set.
    """
    return frozenset(a for d in INPUT_REGISTERS for a in d.addresses())


def mapped_hold_addresses() -> frozenset[int]:
    """All hold addresses consumed by the map (scalar settings, flags, firmware, and clock).

    Discovery diffs observed hold addresses against this set.
    """
    scalar = {a for d in HOLD_REGISTERS for a in d.addresses()}
    flags = {f.address for f in FLAG_REGISTERS}
    times = {t.address for t in TIME_REGISTERS} | {t.address for t in SCHEDULE_7DAY_TIME_REGISTERS}
    selects = {s.address for s in SELECT_REGISTERS}
    buttons = {b.address for b in BUTTON_REGISTERS}
    # Firmware version bytes (9-10) and inverter wall-clock registers (12-14).
    special = {9, 10, 12, 13, 14}
    return frozenset(scalar | flags | times | selects | buttons | special)


# --- Fault / warning bitmasks, inverter clock, and button actions ------------

FAULT_CODES: dict[int, str] = {
    0: "Internal communication failure 1",
    1: "Model fault",
    8: "Parallel CAN communication failure",
    9: "The host is missing",
    10: "Inconsistent rated power",
    11: "Inconsistent AC or safety settings",
    12: "UPS short circuit",
    13: "UPS reverse current",
    14: "BUS short circuit",
    15: "Abnormal phase in three-phase system",
    16: "Relay failure",
    17: "Internal communication failure 2",
    18: "Internal communication failure 3",
    19: "BUS overvoltage",
    20: "EPS connection fault",
    21: "PV overvoltage",
    22: "Overcurrent protection",
    23: "Neutral fault",
    24: "PV short circuit",
    25: "Heatsink temperature out of range",
    26: "Internal failure",
    27: "Consistency failure",
    28: "Inconsistent generator connection",
    29: "Parallel sync signal loss",
    31: "Internal communication failure 4",
}

WARNING_CODES: dict[int, str] = {
    0: "Battery communication failed",
    1: "AFCI communication failure",
    2: "Battery low temperature",
    3: "Meter communication failed",
    4: "Battery cannot be charged/discharged",
    5: "Automated test failed",
    6: "RSD Active",
    7: "LCD communication failure",
    8: "Software version mismatch",
    9: "Fan is stuck",
    10: "Grid overload",
    11: "Number of parallel secondaries exceeds limit",
    12: "Battery reverse MOS abnormal",
    13: "Radiator temperature out of range",
    14: "Multiple primary units set in parallel system",
    15: "Battery reverse",
    16: "No grid connection",
    17: "Grid voltage out of range",
    18: "Grid frequency out of range",
    20: "Insulation resistance low",
    21: "Leakage current too high",
    22: "DCI exceeded standard",
    23: "PV short circuit",
    25: "Battery overvoltage",
    26: "Battery undervoltage",
    27: "Battery open circuit",
    28: "EPS overload",
    29: "EPS voltage high",
    30: "Meter reversed",
    31: "DCV exceeded standard",
}


def decode_fault_codes(mask: int) -> list[str]:
    """Decode a 32-bit fault bitmask into a list of active fault descriptions."""
    return [FAULT_CODES.get(bit, f"Unknown fault bit {bit}") for bit in range(32) if mask & (1 << bit)]


def decode_warning_codes(mask: int) -> list[str]:
    """Decode a 32-bit warning bitmask into a list of active warning descriptions."""
    return [WARNING_CODES.get(bit, f"Unknown warning bit {bit}") for bit in range(32) if mask & (1 << bit)]


def decode_inverter_time(raw: Mapping[int, int]) -> datetime | None:
    """Decode the inverter's wall-clock time from hold registers 12-14, or None if invalid/absent."""
    ym = raw.get(12)
    dh = raw.get(13)
    ms = raw.get(14)
    if ym is None or dh is None or ms is None:
        return None
    try:
        return datetime(
            2000 + (ym & 0xFF),
            (ym >> 8) & 0xFF,
            dh & 0xFF,
            (dh >> 8) & 0xFF,
            ms & 0xFF,
            (ms >> 8) & 0xFF,
        )
    except ValueError:
        return None


def encode_inverter_time(dt: datetime) -> dict[int, int]:
    """Encode ``dt`` into hold registers 12-14 (year/month, day/hour, minute/second)."""
    year_offset = dt.year - 2000
    if not 0 <= year_offset <= 0xFF:
        raise ValueError(f"year {dt.year} out of supported range 2000..2255")
    return {
        12: ((dt.month & 0xFF) << 8) | (year_offset & 0xFF),
        13: ((dt.hour & 0xFF) << 8) | (dt.day & 0xFF),
        14: ((dt.second & 0xFF) << 8) | (dt.minute & 0xFF),
    }


BUTTON_REGISTERS: tuple[ButtonRegister, ...] = (
    ButtonRegister("reboot_inverter", 11, "Reboot Inverter", bit=7, needs_current=True, enabled_default=False),
    ButtonRegister("clear_detected_phases", 113, "Clear Detected Phases", write_value=0, needs_current=False),
    ButtonRegister("clear_parallel_alarm", 114, "Clear Parallel Alarm", write_value=1, needs_current=False),
    ButtonRegister("reset_g100_lockout", 231, "Reset G100 Lockout", bit=0, needs_current=True),
)


def encode_button_press(current: int, button: ButtonRegister) -> int:
    """Compute the 16-bit hold register value to write when ``button`` is pressed."""
    if button.bit is not None:
        return (current | (1 << button.bit)) & 0xFFFF
    return button.write_value & 0xFFFF


# --- 7-day scheduling time registers (hold 500-723) --------------------------

SCHEDULE_7DAY_HOLD_START = 500
SCHEDULE_7DAY_HOLD_END = 724

_SCHEDULE_7DAY_MODES: tuple[tuple[str, str, int], ...] = (
    ("ac_charge", "AC Charge", 500),
    ("forced_charge", "Forced Charge", 556),
    ("forced_discharge", "Forced Discharge", 612),
    ("peak_shaving", "Peak Shaving", 668),
)
_SCHEDULE_7DAY_DAYS: tuple[tuple[str, str], ...] = (
    ("mon", "Mon"),
    ("tue", "Tue"),
    ("wed", "Wed"),
    ("thu", "Thu"),
    ("fri", "Fri"),
    ("sat", "Sat"),
    ("sun", "Sun"),
)


def _build_7day_time_registers() -> tuple[TimeRegister, ...]:
    """Generate the 112 packed HH:MM schedule edge registers across hold 500-723."""
    regs: list[TimeRegister] = []
    for mode_key, mode_name, mode_base in _SCHEDULE_7DAY_MODES:
        for day_idx, (day_key, day_name) in enumerate(_SCHEDULE_7DAY_DAYS):
            day_base = mode_base + day_idx * 8
            for slot in (1, 2):
                slot_base = day_base + (slot - 1) * 4
                regs.append(
                    TimeRegister(
                        f"{mode_key}_start_{slot}_{day_key}",
                        slot_base + 2,
                        f"{mode_name} Start Time {slot} {day_name}",
                    )
                )
                regs.append(
                    TimeRegister(
                        f"{mode_key}_end_{slot}_{day_key}",
                        slot_base + 3,
                        f"{mode_name} End Time {slot} {day_name}",
                    )
                )
    return tuple(regs)


SCHEDULE_7DAY_TIME_REGISTERS: tuple[TimeRegister, ...] = _build_7day_time_registers()


# --- Battery voltage class scaling (12V / 24V / 48V) -------------------------

BATTERY_VOLTAGE_CLASSES: tuple[int, ...] = (12, 24, 48)
REFERENCE_BATTERY_VOLTAGE_CLASS = 48


def is_battery_voltage_register(defn: RegisterDef) -> bool:
    """Return True if ``defn`` is a writable 48V-referenced battery voltage hold register."""
    if defn.bank is not RegisterBank.HOLD or not defn.writable or defn.measurement is not Measurement.VOLTAGE:
        return False
    # Exclude grid/PV/EPS AC voltages (which have bounds >= 80V).
    if defn.value_max is not None and defn.value_max <= 70.0:
        return True
    return False


def scale_battery_voltage_bounds(
    value_min: float | None,
    value_max: float | None,
    voltage_class: int,
) -> tuple[float | None, float | None]:
    """Scale 48V-referenced battery voltage bounds to ``voltage_class`` (12, 24, or 48)."""
    if voltage_class == REFERENCE_BATTERY_VOLTAGE_CLASS or voltage_class <= 0:
        return value_min, value_max
    factor = voltage_class / REFERENCE_BATTERY_VOLTAGE_CLASS
    scaled_min = round(value_min * factor, 1) if value_min is not None else None
    scaled_max = round(value_max * factor, 1) if value_max is not None else None
    return scaled_min, scaled_max


_HOLD_TIME_ADDRESSES: frozenset[int] = frozenset(t.address for t in (*TIME_REGISTERS, *SCHEDULE_7DAY_TIME_REGISTERS))


def is_hold_data_sane(raw: Mapping[int, int]) -> bool:
    """Return True if all packed HH:MM time registers in ``raw`` are within valid bounds.

    Corrupted or shifted dongle frames often produce impossible hours (> 23) or
    minutes (> 59) in schedule time registers; checking them before caching
    prevents bad frames from overwriting known-good settings.
    """
    for address, value in raw.items():
        if address in _HOLD_TIME_ADDRESSES:
            hour, minute = decode_time(value)
            if not (0 <= hour <= 23 and 0 <= minute <= 59):
                return False
    return True
