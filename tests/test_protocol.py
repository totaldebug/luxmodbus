"""Tests for luxmodbus.protocol.

Ground-truth is two-tier: these synthetic tests assert self-consistent
round-trips, a canonical CRC known-answer, and the documented example's length
fields. Real captured packets dropped into ``tests/fixtures/*.bin`` are picked
up automatically by ``test_captured_frames_round_trip``.
"""

from __future__ import annotations

import struct
from pathlib import Path

import pytest

from luxmodbus.protocol import (
    HEADER_LEN,
    PREFIX,
    CrcError,
    DataFrame,
    DeviceFunction,
    Frame,
    PrefixError,
    TcpFunction,
    TruncatedFrameError,
    crc16,
    decode_read_response,
)

DONGLE = b"BA12345678"
INVERTER = b"1234567890"


def make_write_single() -> Frame:
    data = DataFrame(
        action=0,
        device_function=DeviceFunction.WRITE_SINGLE,
        inverter_serial=INVERTER,
        register=21,
        value=struct.pack("<H", 0x00FF),
    ).encode()
    return Frame(
        tcp_function=TcpFunction.TRANSLATED_DATA,
        dongle_serial=DONGLE,
        data=data,
        protocol=2,
    )


# --- CRC ---------------------------------------------------------------------


def test_crc16_known_answer():
    # Canonical Modbus CRC-16 check value for the ASCII string "123456789".
    assert crc16(b"123456789") == 0x4B37


def test_crc16_empty():
    assert crc16(b"") == 0xFFFF


# --- Outer frame round-trip --------------------------------------------------


@pytest.mark.parametrize(
    "data",
    [
        b"\x00\x06" + INVERTER + b"\x15\x00\xff\x00",
        b"",
        bytes(range(40)),
    ],
)
def test_frame_round_trip(data: bytes):
    frame = Frame(
        tcp_function=TcpFunction.TRANSLATED_DATA,
        dongle_serial=DONGLE,
        data=data,
        protocol=2,
    )
    assert Frame.decode(frame.encode()) == frame


def test_frame_byte_layout_matches_spec_example():
    packet = make_write_single().encode()
    # Documented write-single example: frame_length 32, data_length 18, total 38.
    assert len(packet) == 38
    assert packet[0:2] == PREFIX
    assert struct.unpack_from("<H", packet, 2)[0] == 2  # protocol
    assert struct.unpack_from("<H", packet, 4)[0] == 32  # frame_length
    assert packet[6] == 0x01  # reserved
    assert packet[7] == TcpFunction.TRANSLATED_DATA
    assert packet[8:18] == DONGLE
    assert struct.unpack_from("<H", packet, 18)[0] == 18  # data_length
    assert struct.unpack_from("<H", packet, len(packet) - 2)[0] == crc16(packet[HEADER_LEN : len(packet) - 2])


# --- Inner data frame --------------------------------------------------------


def test_data_frame_write_single_layout():
    df = DataFrame(
        action=0,
        device_function=DeviceFunction.WRITE_SINGLE,
        inverter_serial=INVERTER,
        register=21,
        value=struct.pack("<H", 0x00FF),
    )
    encoded = df.encode()
    assert encoded == b"\x00\x06" + INVERTER + b"\x15\x00\xff\x00"
    assert len(encoded) == 16


def test_data_frame_write_single_round_trip():
    frame = make_write_single()
    decoded = Frame.decode(frame.encode()).data_frame()
    assert decoded.device_function == DeviceFunction.WRITE_SINGLE
    assert decoded.register == 21
    assert decoded.value == struct.pack("<H", 0x00FF)
    assert decoded.has_length_byte is False


def test_data_frame_read_response_has_length_byte():
    # protocol 2 + READ_INPUT => value preceded by a length byte.
    values = struct.pack("<HH", 10, 20)
    df = DataFrame(
        action=1,
        device_function=DeviceFunction.READ_INPUT,
        inverter_serial=INVERTER,
        register=0,
        value=values,
        has_length_byte=True,
    )
    encoded = df.encode()
    assert encoded[14] == len(values)
    decoded = DataFrame.decode(encoded, protocol=2)
    assert decoded == df
    assert decoded.value == values


# --- Request builders --------------------------------------------------------


def _wrap(df: DataFrame) -> DataFrame:
    """Round-trip a built request through the envelope and back to a data frame."""
    frame = Frame(tcp_function=TcpFunction.TRANSLATED_DATA, dongle_serial=DONGLE, data=df.encode(), protocol=2)
    return Frame.decode(frame.encode()).data_frame()


@pytest.mark.parametrize(
    ("builder", "function"),
    [
        (DataFrame.read_input, DeviceFunction.READ_INPUT),
        (DataFrame.read_hold, DeviceFunction.READ_HOLD),
    ],
)
def test_read_request_carries_count_not_values(builder, function):
    df = builder(INVERTER, 40, 12)
    assert df.device_function == function
    assert df.register == 40
    assert df.has_length_byte is False
    assert df.value == struct.pack("<H", 12)  # the value field is the register count
    assert len(df.encode()) == 16  # request shape: no value words


def test_read_request_count_defaults_to_one():
    assert DataFrame.read_input(INVERTER, 0).value == struct.pack("<H", 1)


def test_read_request_rejects_non_positive_count():
    with pytest.raises(ValueError, match="count"):
        DataFrame.read_input(INVERTER, 0, 0)


def test_write_single_packs_value_little_endian():
    df = DataFrame.write_single(INVERTER, 21, 0x00FF)
    assert df.device_function == DeviceFunction.WRITE_SINGLE
    assert df.value == struct.pack("<H", 0x00FF)
    assert df.has_length_byte is False
    assert _wrap(df).value == struct.pack("<H", 0x00FF)


def test_write_multi_uses_spec_layout():
    df = DataFrame.write_multi(INVERTER, 68, [0x0102, 0x0304])
    assert df.device_function == DeviceFunction.WRITE_MULTI
    assert df.value == struct.pack("<HH", 0x0102, 0x0304)  # value holds just the words
    # register | count(u16) | byte_count(u8) | words
    expected = b"\x00\x10" + INVERTER + struct.pack("<HHB", 68, 2, 4) + struct.pack("<HH", 0x0102, 0x0304)
    assert df.encode() == expected
    assert _wrap(df) == df  # count + byte-count round-trip through decode
    assert decode_read_response(df) == {68: 0x0102, 69: 0x0304}


def test_write_multi_rejects_empty():
    with pytest.raises(ValueError, match="at least one"):
        DataFrame.write_multi(INVERTER, 68, [])


def test_write_multi_rejects_too_many_registers():
    with pytest.raises(ValueError, match="at most 127"):
        DataFrame.write_multi(INVERTER, 0, [0] * 128)


# --- Read-response decoding --------------------------------------------------


def test_decode_read_response_splits_consecutive_words():
    df = DataFrame(
        action=1,
        device_function=DeviceFunction.READ_INPUT,
        inverter_serial=INVERTER,
        register=40,
        value=struct.pack("<HHH", 10, 20, 30),
        has_length_byte=True,
    )
    assert decode_read_response(df) == {40: 10, 41: 20, 42: 30}


def test_decode_read_response_single_write_echo():
    df = DataFrame.write_single(INVERTER, 21, 0x00FF)
    assert decode_read_response(df) == {21: 0x00FF}


# --- Error handling ----------------------------------------------------------


def test_bad_prefix_raises():
    packet = bytearray(make_write_single().encode())
    packet[0] = 0x00
    with pytest.raises(PrefixError):
        Frame.decode(bytes(packet))


def test_corrupted_crc_raises():
    packet = bytearray(make_write_single().encode())
    packet[-1] ^= 0xFF
    with pytest.raises(CrcError):
        Frame.decode(bytes(packet))


def test_truncated_packet_raises():
    packet = make_write_single().encode()[:10]
    with pytest.raises(TruncatedFrameError):
        Frame.decode(packet)


def test_truncated_by_frame_length_raises():
    packet = make_write_single().encode()[:-5]
    with pytest.raises(TruncatedFrameError):
        Frame.decode(packet)


def test_wrong_serial_length_rejected():
    with pytest.raises(ValueError, match="dongle_serial"):
        Frame(
            tcp_function=TcpFunction.TRANSLATED_DATA,
            dongle_serial=b"short",
            data=b"",
        )


def test_modbus_exception_frame_decodes():
    error_df = DataFrame(
        action=1,
        device_function=DeviceFunction.WRITE_SINGLE | 0x80,
        inverter_serial=INVERTER,
        register=64,
        value=bytes([3]),
        has_length_byte=False,
    )
    frame = Frame(tcp_function=TcpFunction.TRANSLATED_DATA, dongle_serial=DONGLE, data=error_df.encode())
    decoded = Frame.decode(frame.encode()).data_frame()
    assert decoded.is_error is True
    assert decoded.base_function == DeviceFunction.WRITE_SINGLE
    assert decoded.exception_code == 3
    assert decoded.exception_message is not None
    assert "illegal data value" in decoded.exception_message
    assert decoded.register == 64


def test_modbus_exception_unknown_code():
    error_df = DataFrame(
        action=1,
        device_function=DeviceFunction.READ_HOLD | 0x80,
        inverter_serial=INVERTER,
        register=10,
        value=bytes([99]),
        has_length_byte=False,
    )
    assert error_df.exception_code == 99
    assert error_df.exception_message == "unknown exception code 99"


def test_non_error_frame_exception_properties_none():
    df = DataFrame.write_single(INVERTER, 64, 50)
    assert df.is_error is False
    assert df.base_function == DeviceFunction.WRITE_SINGLE
    assert df.exception_code is None
    assert df.exception_message is None


def test_truncated_modbus_exception_frame_raises():
    # Missing the exception code byte (14 bytes instead of >= 15)
    raw = struct.pack("<BB", 1, DeviceFunction.WRITE_SINGLE | 0x80) + INVERTER + struct.pack("<H", 64)
    with pytest.raises(TruncatedFrameError):
        DataFrame.decode(raw, protocol=2)


# --- Real captures (two-tier ground-truth) -----------------------------------

FIXTURES = sorted((Path(__file__).parent / "fixtures").glob("*.bin"))


@pytest.mark.skipif(not FIXTURES, reason="no captured packets in tests/fixtures")
@pytest.mark.parametrize("path", FIXTURES, ids=lambda p: p.name)
def test_captured_frames_round_trip(path: Path):
    raw = path.read_bytes()
    frame = Frame.decode(raw)
    assert frame.encode() == raw
