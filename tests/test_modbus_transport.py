"""Tests for ModbusTcpTransport and ModbusRtuTransport."""

from __future__ import annotations

import asyncio
import struct
import sys
import types
from collections.abc import Callable
from typing import Any

import pytest

from luxmodbus.protocol import (
    DataFrame,
    DeviceFunction,
    Frame,
    TcpFunction,
    crc16,
    decode_read_response,
)
from luxmodbus.transport import (
    ModbusRtuTransport,
    ModbusTcpTransport,
    TransportConnectError,
    TransportNotConnectedError,
)

DONGLE = b"BA12345678"
INVERTER = b"9876543210"


async def _free_port() -> int:
    """Bind to an ephemeral TCP port and release it."""
    server = await asyncio.start_server(lambda r, w: None, "127.0.0.1", 0)
    port = int(server.sockets[0].getsockname()[1])
    server.close()
    await server.wait_closed()
    return port


async def _wait_for(predicate: Callable[[], object], timeout: float = 2.0) -> None:
    """Poll until predicate() is truthy or timeout elapses."""
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.01)


def _wrap_lux(df: DataFrame, dongle: bytes = DONGLE) -> bytes:
    """Wrap a DataFrame in a LuxPower Frame."""
    return Frame(
        tcp_function=TcpFunction.TRANSLATED_DATA,
        dongle_serial=dongle,
        data=df.encode(),
        protocol=2,
    ).encode()


class MockModbusBackend:
    """In-memory Modbus register bank for TCP and RTU transport tests."""

    def __init__(self) -> None:
        self.input_regs: dict[int, int] = {0: 0x1234, 1: 0x5678, 2: 0x9ABC}
        self.hold_regs: dict[int, int] = {10: 100, 11: 200, 21: 0x00FF}
        self.exception_addrs: set[int] = {99}
        self.requests: list[tuple[int, bytes]] = []

    def handle_pdu(self, unit_id: int, pdu: bytes) -> bytes:
        """Process one standard Modbus PDU and return the response PDU."""
        self.requests.append((unit_id, pdu))
        func = pdu[0]
        if func in (DeviceFunction.READ_HOLD, DeviceFunction.READ_INPUT):
            start, count = struct.unpack(">HH", pdu[1:5])
            if start in self.exception_addrs:
                return bytes([func | 0x80, 2])  # illegal data address
            bank = self.hold_regs if func == DeviceFunction.READ_HOLD else self.input_regs
            words = [bank.get(start + i, 0) for i in range(count)]
            payload = struct.pack(f">{count}H", *words)
            return struct.pack(">BB", func, len(payload)) + payload
        if func == DeviceFunction.WRITE_SINGLE:
            reg, val = struct.unpack(">HH", pdu[1:5])
            if reg in self.exception_addrs:
                return bytes([func | 0x80, 3])
            self.hold_regs[reg] = val
            return struct.pack(">BHH", func, reg, val)
        if func == DeviceFunction.WRITE_MULTI:
            reg, count, byte_count = struct.unpack(">HHB", pdu[1:6])
            write_words = struct.unpack(f">{count}H", pdu[6 : 6 + byte_count])
            for idx, word in enumerate(write_words):
                self.hold_regs[reg + idx] = word
            return struct.pack(">BHH", func, reg, count)
        return bytes([func | 0x80, 1])


async def _start_modbus_tcp_server(backend: MockModbusBackend) -> tuple[asyncio.Server, int]:
    """Start a loopback asyncio Modbus TCP server backed by ``backend``."""

    async def _handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Serve Modbus TCP frames until EOF."""
        try:
            while True:
                header = await reader.readexactly(6)
                tx_id, proto_id, length = struct.unpack(">HHH", header)
                body = await reader.readexactly(length)
                unit_id = body[0]
                resp_pdu = backend.handle_pdu(unit_id, body[1:])
                resp_mbap = struct.pack(">HHHB", tx_id, proto_id, len(resp_pdu) + 1, unit_id)
                writer.write(resp_mbap + resp_pdu)
                await writer.drain()
        except (asyncio.IncompleteReadError, OSError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(_handle, "127.0.0.1", 0)
    port = int(server.sockets[0].getsockname()[1])
    return server, port


# --- ModbusTcpTransport ------------------------------------------------------


async def test_modbus_tcp_read_input_and_hold() -> None:
    backend = MockModbusBackend()
    server, port = await _start_modbus_tcp_server(backend)
    received: list[bytes] = []
    transport = ModbusTcpTransport("127.0.0.1", port, unit_id=2, backoff_initial=30)
    transport.on_frame(received.append)
    try:
        await transport.connect()
        assert transport.is_connected

        await transport.send(_wrap_lux(DataFrame.read_input(INVERTER, 0, 3)))
        await _wait_for(lambda: len(received) == 1)

        frame = Frame.decode(received[0])
        assert frame.dongle_serial == DONGLE
        df = frame.data_frame()
        assert df.action == 1
        assert df.device_function == DeviceFunction.READ_INPUT
        assert df.inverter_serial == INVERTER
        assert decode_read_response(df) == {0: 0x1234, 1: 0x5678, 2: 0x9ABC}
        assert backend.requests[0][0] == 2

        await transport.send(_wrap_lux(DataFrame.read_hold(INVERTER, 10, 2)))
        await _wait_for(lambda: len(received) == 2)
        df_hold = Frame.decode(received[1]).data_frame()
        assert df_hold.device_function == DeviceFunction.READ_HOLD
        assert decode_read_response(df_hold) == {10: 100, 11: 200}
    finally:
        await transport.close()
        server.close()
        await server.wait_closed()


async def test_modbus_tcp_write_single_and_write_multi() -> None:
    backend = MockModbusBackend()
    server, port = await _start_modbus_tcp_server(backend)
    received: list[bytes] = []
    transport = ModbusTcpTransport("127.0.0.1", port, backoff_initial=30)
    transport.on_frame(received.append)
    try:
        await transport.connect()

        await transport.send(_wrap_lux(DataFrame.write_single(INVERTER, 21, 0x0A0B)))
        await _wait_for(lambda: len(received) == 1)
        assert backend.hold_regs[21] == 0x0A0B
        df_single = Frame.decode(received[0]).data_frame()
        assert df_single.device_function == DeviceFunction.WRITE_SINGLE
        assert df_single.register == 21
        assert struct.unpack("<H", df_single.value)[0] == 0x0A0B

        await transport.send(_wrap_lux(DataFrame.write_multi(INVERTER, 30, [0x1122, 0x3344])))
        await _wait_for(lambda: len(received) == 2)
        assert backend.hold_regs[30] == 0x1122
        assert backend.hold_regs[31] == 0x3344
        df_multi = Frame.decode(received[1]).data_frame()
        assert df_multi.device_function == DeviceFunction.WRITE_MULTI
        assert df_multi.register == 30
        assert struct.unpack("<H", df_multi.value)[0] == 2
    finally:
        await transport.close()
        server.close()
        await server.wait_closed()


async def test_modbus_tcp_exception_response() -> None:
    backend = MockModbusBackend()
    server, port = await _start_modbus_tcp_server(backend)
    received: list[bytes] = []
    transport = ModbusTcpTransport("127.0.0.1", port, backoff_initial=30)
    transport.on_frame(received.append)
    try:
        await transport.connect()
        await transport.send(_wrap_lux(DataFrame.read_hold(INVERTER, 99, 1)))
        await _wait_for(lambda: len(received) == 1)
        df = Frame.decode(received[0]).data_frame()
        assert df.is_error is True
        assert df.base_function == DeviceFunction.READ_HOLD
        assert df.exception_code == 2
        assert df.register == 99
    finally:
        await transport.close()
        server.close()
        await server.wait_closed()


async def test_modbus_tcp_connect_failure_and_send_disconnected() -> None:
    port = await _free_port()
    transport = ModbusTcpTransport("127.0.0.1", port, connect_timeout=0.5)
    with pytest.raises(TransportNotConnectedError):
        await transport.send(_wrap_lux(DataFrame.read_input(INVERTER, 0, 1)))
    with pytest.raises(TransportConnectError):
        await transport.connect()


async def test_modbus_tcp_reconnects_after_drop() -> None:
    states: list[bool] = []
    port = await _free_port()

    async def _drop(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Immediately close the accepted client connection."""
        writer.close()

    server = await asyncio.start_server(_drop, "127.0.0.1", port)
    transport = ModbusTcpTransport("127.0.0.1", port, backoff_initial=0.05, backoff_max=0.1)
    transport.on_state(states.append)
    try:
        await transport.connect()
        await _wait_for(lambda: states.count(False) >= 1 and states.count(True) >= 2)
    finally:
        await transport.close()
        server.close()
        await server.wait_closed()


# --- ModbusRtuTransport ------------------------------------------------------


class FakeSerialPort:
    """In-memory pyserial-compatible fake for Modbus RTU unit tests."""

    def __init__(
        self,
        backend: MockModbusBackend,
        *,
        corrupt_crc: bool = False,
        **kwargs: Any,
    ) -> None:
        self.backend = backend
        self.corrupt_crc = corrupt_crc
        self.kwargs = kwargs
        self.is_open = True
        self._rx_buf = bytearray()

    def reset_input_buffer(self) -> None:
        """Clear pending receive bytes."""
        self._rx_buf.clear()

    def write(self, data: bytes) -> int:
        """Validate incoming RTU CRC, invoke backend, and stage RTU response bytes."""
        assert len(data) >= 4
        received_crc = struct.unpack("<H", data[-2:])[0]
        assert received_crc == crc16(data[:-2])
        unit_id = data[0]
        resp_pdu = self.backend.handle_pdu(unit_id, data[1:-2])
        resp_body = bytes([unit_id]) + resp_pdu
        resp_crc = crc16(resp_body)
        if self.corrupt_crc:
            resp_crc ^= 0xFFFF
        self._rx_buf.extend(resp_body + struct.pack("<H", resp_crc))
        return len(data)

    def flush(self) -> None:
        """No-op flush."""

    def read(self, count: int) -> bytes:
        """Return up to ``count`` bytes from the staged response buffer."""
        chunk = bytes(self._rx_buf[:count])
        del self._rx_buf[:count]
        return chunk

    def close(self) -> None:
        """Mark the fake serial port closed."""
        self.is_open = False


async def test_modbus_rtu_missing_pyserial_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "serial", None)
    transport = ModbusRtuTransport("/dev/ttyUSB0")
    with pytest.raises(TransportConnectError, match="pyserial is required"):
        await transport.connect()


async def test_modbus_rtu_read_write_and_exception(monkeypatch: pytest.MonkeyPatch) -> None:
    backend = MockModbusBackend()
    fake_mod = types.ModuleType("serial")
    fake_mod.Serial = lambda **kwargs: FakeSerialPort(backend, **kwargs)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "serial", fake_mod)

    received: list[bytes] = []
    states: list[bool] = []
    transport = ModbusRtuTransport("/dev/ttyUSB0", baudrate=19200, unit_id=1)
    transport.on_frame(received.append)
    transport.on_state(states.append)

    with pytest.raises(TransportNotConnectedError):
        await transport.send(_wrap_lux(DataFrame.read_input(INVERTER, 0, 1)))

    await transport.connect()
    assert transport.is_connected
    assert states == [True]

    try:
        await transport.send(_wrap_lux(DataFrame.read_input(INVERTER, 0, 2)))
        assert len(received) == 1
        df_in = Frame.decode(received[0]).data_frame()
        assert decode_read_response(df_in) == {0: 0x1234, 1: 0x5678}

        await transport.send(_wrap_lux(DataFrame.write_single(INVERTER, 21, 0xBEEF)))
        assert len(received) == 2
        assert backend.hold_regs[21] == 0xBEEF

        await transport.send(_wrap_lux(DataFrame.write_multi(INVERTER, 40, [1, 2, 3])))
        assert len(received) == 3
        assert backend.hold_regs[40] == 1
        assert backend.hold_regs[42] == 3

        await transport.send(_wrap_lux(DataFrame.read_hold(INVERTER, 99, 1)))
        assert len(received) == 4
        df_err = Frame.decode(received[3]).data_frame()
        assert df_err.is_error is True
        assert df_err.exception_code == 2
    finally:
        await transport.close()

    assert not transport.is_connected
    assert states == [True, False]


async def test_modbus_rtu_rejects_bad_crc(monkeypatch: pytest.MonkeyPatch) -> None:
    backend = MockModbusBackend()
    fake_mod = types.ModuleType("serial")
    fake_mod.Serial = lambda **kwargs: FakeSerialPort(backend, corrupt_crc=True, **kwargs)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "serial", fake_mod)

    received: list[bytes] = []
    transport = ModbusRtuTransport("/dev/ttyUSB0")
    transport.on_frame(received.append)
    await transport.connect()
    try:
        await transport.send(_wrap_lux(DataFrame.read_input(INVERTER, 0, 2)))
        assert received == []
    finally:
        await transport.close()
