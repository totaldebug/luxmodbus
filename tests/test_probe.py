"""Tests for luxmodbus.probe (dongle, Modbus TCP, and Modbus RTU probing)."""

from __future__ import annotations

import asyncio
import struct
import sys
import types
from typing import Any

import pytest

from luxmodbus.probe import probe_dongle, probe_modbus_rtu, probe_modbus_tcp
from luxmodbus.protocol import DataFrame, DeviceFunction, Frame, TcpFunction, crc16, extract_frames

DONGLE_SERIAL = b"BA12345678"
INVERTER_SERIAL = b"1234567890"


def _pack_ascii_words(text: str) -> list[int]:
    """Pack an even-length ASCII string into little-endian 16-bit register words."""
    raw = text.encode("ascii")
    return [struct.unpack_from("<H", raw, i)[0] for i in range(0, len(raw), 2)]


def _serial_input_regs() -> dict[int, int]:
    """Build input registers 115-119 holding INVERTER_SERIAL."""
    words = _pack_ascii_words(INVERTER_SERIAL.decode("ascii"))
    return {115 + i: w for i, w in enumerate(words)}


def _model_hold_regs() -> dict[int, int]:
    """Build hold registers 7-10 for EAAB-1010 (LXP-LB-EU 7K)."""
    return {
        7: struct.unpack("<H", b"EA")[0],
        8: struct.unpack("<H", b"AB")[0],
        9: 0x1000,  # high byte 0x10
        10: 0x0010,  # low byte 0x10
    }


async def _free_port() -> int:
    """Bind to an ephemeral TCP port and release it."""
    server = await asyncio.start_server(lambda r, w: None, "127.0.0.1", 0)
    port = int(server.sockets[0].getsockname()[1])
    server.close()
    await server.wait_closed()
    return port


# --- probe_dongle ------------------------------------------------------------


async def test_probe_dongle_full_success() -> None:
    in_regs = _serial_input_regs()
    hold_regs = _model_hold_regs()

    async def _handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Respond to READ_INPUT(115, 5) and READ_HOLD(7, 4) with LuxPower frames."""
        buf = b""
        try:
            while True:
                chunk = await reader.read(4096)
                if not chunk:
                    break
                frames, buf = extract_frames(buf + chunk)
                for raw in frames:
                    req = Frame.decode(raw)
                    df = req.data_frame()
                    count = struct.unpack("<H", df.value[:2])[0]
                    bank = in_regs if df.device_function == DeviceFunction.READ_INPUT else hold_regs
                    payload = b"".join(struct.pack("<H", bank.get(df.register + i, 0)) for i in range(count))
                    resp_df = DataFrame(
                        action=1,
                        device_function=df.device_function,
                        inverter_serial=INVERTER_SERIAL,
                        register=df.register,
                        value=payload,
                        has_length_byte=True,
                    )
                    resp = Frame(
                        tcp_function=TcpFunction.TRANSLATED_DATA,
                        dongle_serial=DONGLE_SERIAL,
                        data=resp_df.encode(),
                        protocol=2,
                    ).encode()
                    writer.write(resp)
                    await writer.drain()
        except OSError:
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(_handle, "127.0.0.1", 0)
    port = int(server.sockets[0].getsockname()[1])
    try:
        result = await probe_dongle("127.0.0.1", port, timeout=2.0)
        assert result.ok is True
        assert result.dongle_serial == "BA12345678"
        assert result.inverter_serial == "1234567890"
        assert result.model == "LXP-LB-EU 7K"
        assert result.firmware_version == "EAAB-1010"
        assert result.protocol_version == 2
        assert result.error is None
    finally:
        server.close()
        await server.wait_closed()


async def test_probe_dongle_heartbeat_only() -> None:
    async def _handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Send only a HEARTBEAT frame then close."""
        await reader.read(1024)
        hb = Frame(
            tcp_function=TcpFunction.HEARTBEAT,
            dongle_serial=DONGLE_SERIAL,
            data=b"\x00",
            protocol=2,
        ).encode()
        writer.write(hb)
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(_handle, "127.0.0.1", 0)
    port = int(server.sockets[0].getsockname()[1])
    try:
        result = await probe_dongle("127.0.0.1", port, timeout=1.0)
        assert result.ok is True
        assert result.dongle_serial == "BA12345678"
        assert result.protocol_version == 2
    finally:
        server.close()
        await server.wait_closed()


async def test_probe_dongle_captures_raw_hex_for_non_luxpower_bytes() -> None:
    garbage = b"\xde\xad\xbe\xef\x01\x02\x03\x04"

    async def _handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Reply with non-LuxPower bytes and close."""
        await reader.read(1024)
        writer.write(garbage)
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(_handle, "127.0.0.1", 0)
    port = int(server.sockets[0].getsockname()[1])
    try:
        result = await probe_dongle("127.0.0.1", port, timeout=1.0)
        assert result.ok is False
        assert result.error is not None
        assert result.raw_hex == garbage.hex()
    finally:
        server.close()
        await server.wait_closed()


async def test_probe_dongle_connection_refused() -> None:
    port = await _free_port()
    result = await probe_dongle("127.0.0.1", port, timeout=0.5)
    assert result.ok is False
    assert result.error is not None
    assert "connection failed" in result.error


async def test_probe_dongle_timeout() -> None:
    done = asyncio.Event()

    async def _silent(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Accept the connection and never send anything until the test finishes."""
        try:
            await done.wait()
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(_silent, "127.0.0.1", 0)
    port = int(server.sockets[0].getsockname()[1])
    try:
        result = await probe_dongle("127.0.0.1", port, timeout=0.15)
        assert result.ok is False
        assert result.error is not None
        assert "timed out" in result.error
        assert result.raw_hex is None
    finally:
        done.set()
        server.close()
        await server.wait_closed()


# --- probe_modbus_tcp --------------------------------------------------------


async def test_probe_modbus_tcp_success() -> None:
    in_regs = _serial_input_regs()
    hold_regs = _model_hold_regs()

    async def _handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Serve Modbus TCP reads for serial and model/firmware registers."""
        try:
            while True:
                header = await reader.readexactly(6)
                tx_id, proto_id, length = struct.unpack(">HHH", header)
                body = await reader.readexactly(length)
                unit_id = body[0]
                func, start, count = struct.unpack(">BHH", body[1:6])
                bank = in_regs if func == DeviceFunction.READ_INPUT else hold_regs
                words = [bank.get(start + i, 0) for i in range(count)]
                payload = struct.pack(f">{count}H", *words)
                pdu = struct.pack(">BB", func, len(payload)) + payload
                writer.write(struct.pack(">HHHB", tx_id, proto_id, len(pdu) + 1, unit_id) + pdu)
                await writer.drain()
        except (asyncio.IncompleteReadError, OSError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(_handle, "127.0.0.1", 0)
    port = int(server.sockets[0].getsockname()[1])
    try:
        result = await probe_modbus_tcp("127.0.0.1", port, unit_id=1, timeout=2.0)
        assert result.ok is True
        assert result.inverter_serial == "1234567890"
        assert result.model == "LXP-LB-EU 7K"
        assert result.firmware_version == "EAAB-1010"
        assert result.error is None
    finally:
        server.close()
        await server.wait_closed()


async def test_probe_modbus_tcp_connect_failure() -> None:
    port = await _free_port()
    result = await probe_modbus_tcp("127.0.0.1", port, timeout=0.5)
    assert result.ok is False
    assert result.error is not None


# --- probe_modbus_rtu --------------------------------------------------------


async def test_probe_modbus_rtu_success(monkeypatch: pytest.MonkeyPatch) -> None:
    in_regs = _serial_input_regs()
    hold_regs = _model_hold_regs()

    class _FakeSerial:
        """Minimal fake serial port serving RTU read responses."""

        def __init__(self, **kwargs: Any) -> None:
            self.is_open = True
            self._buf = bytearray()

        def reset_input_buffer(self) -> None:
            """Clear receive buffer."""
            self._buf.clear()

        def write(self, data: bytes) -> int:
            """Handle an RTU read request and stage response bytes."""
            unit_id = data[0]
            func, start, count = struct.unpack(">BHH", data[1:6])
            bank = in_regs if func == DeviceFunction.READ_INPUT else hold_regs
            words = [bank.get(start + i, 0) for i in range(count)]
            payload = struct.pack(f">{count}H", *words)
            body = bytes([unit_id, func, len(payload)]) + payload
            self._buf.extend(body + struct.pack("<H", crc16(body)))
            return len(data)

        def flush(self) -> None:
            """No-op flush."""

        def read(self, count: int) -> bytes:
            """Read up to count bytes."""
            chunk = bytes(self._buf[:count])
            del self._buf[:count]
            return chunk

        def close(self) -> None:
            """Close the fake port."""
            self.is_open = False

    fake_mod = types.ModuleType("serial")
    fake_mod.Serial = _FakeSerial  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "serial", fake_mod)

    result = await probe_modbus_rtu("/dev/ttyUSB0", baudrate=19200, unit_id=1, timeout=2.0)
    assert result.ok is True
    assert result.inverter_serial == "1234567890"
    assert result.model == "LXP-LB-EU 7K"
    assert result.firmware_version == "EAAB-1010"


async def test_probe_modbus_rtu_missing_pyserial(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "serial", None)
    result = await probe_modbus_rtu("/dev/ttyUSB0", timeout=1.0)
    assert result.ok is False
    assert result.error is not None
    assert "pyserial" in result.error
