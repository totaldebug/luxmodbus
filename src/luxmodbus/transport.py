"""Async transports for talking to a LuxPower dongle.

Two interchangeable transports sit behind one interface so the layers above
never know which is active:

* :class:`ClientTransport` — Home Assistant dials the dongle
  (``asyncio.open_connection``). The default; it owns the connection and
  reconnects with exponential backoff when it drops.
* :class:`ServerTransport` — the dongle dials us (``asyncio.start_server``); we
  send on whichever connection the dongle most recently opened.

Both deliver complete frames (reassembled from the TCP stream via
:func:`luxmodbus.protocol.extract_frames`) to registered callbacks, and expose
``send`` / ``connect`` / ``close``. There is no Home Assistant dependency.
"""

from __future__ import annotations

import asyncio
import importlib
import logging
import struct
from abc import ABC, abstractmethod
from collections.abc import Callable
from typing import Any

from luxmodbus.protocol import (
    DataFrame,
    DeviceFunction,
    Frame,
    TcpFunction,
    crc16,
    extract_frames,
)

__all__ = [
    "DEFAULT_MODBUS_TCP_PORT",
    "DEFAULT_PORT",
    "ClientTransport",
    "ModbusRtuTransport",
    "ModbusTcpTransport",
    "ServerTransport",
    "Transport",
    "TransportConnectError",
    "TransportError",
    "TransportNotConnectedError",
]

_LOGGER = logging.getLogger(__name__)

DEFAULT_PORT = 8000
DEFAULT_MODBUS_TCP_PORT = 502
_READ_SIZE = 4096
_MODBUS_EXCEPTION_FLAG = 0x80

FrameCallback = Callable[[bytes], None]
StateCallback = Callable[[bool], None]


class TransportError(Exception):
    """Base class for transport errors."""


class TransportConnectError(TransportError):
    """Raised when an initial connection cannot be established."""


class TransportNotConnectedError(TransportError):
    """Raised when sending while no connection is available."""


class Transport(ABC):
    """Common callback handling and interface for the two transports."""

    def __init__(self) -> None:
        self._frame_callbacks: list[FrameCallback] = []
        self._state_callbacks: list[StateCallback] = []

    def on_frame(self, callback: FrameCallback) -> Callable[[], None]:
        """Register a callback for each complete frame; returns an unsubscribe."""
        self._frame_callbacks.append(callback)
        return lambda: _safe_remove(self._frame_callbacks, callback)

    def on_state(self, callback: StateCallback) -> Callable[[], None]:
        """Register a callback for connection-state changes; returns an unsubscribe."""
        self._state_callbacks.append(callback)
        return lambda: _safe_remove(self._state_callbacks, callback)

    def _emit_frame(self, frame: bytes) -> None:
        """Deliver a frame to every frame callback."""
        for callback in list(self._frame_callbacks):
            callback(frame)

    def _emit_state(self, connected: bool) -> None:
        """Deliver a connection-state change to every state callback."""
        for callback in list(self._state_callbacks):
            callback(connected)

    @abstractmethod
    async def connect(self) -> None:
        """Establish the transport (raising :class:`TransportConnectError` on failure)."""

    @abstractmethod
    async def send(self, frame: bytes) -> None:
        """Send one already-encoded frame."""

    @abstractmethod
    async def close(self) -> None:
        """Tear down the transport and stop reconnecting."""

    @property
    @abstractmethod
    def is_connected(self) -> bool:
        """Whether a connection is currently established."""


class ClientTransport(Transport):
    """Connects out to the dongle and keeps the connection alive."""

    def __init__(
        self,
        host: str,
        port: int = DEFAULT_PORT,
        *,
        connect_timeout: float = 10.0,
        backoff_initial: float = 1.0,
        backoff_max: float = 60.0,
        backoff_reset_after: float = 30.0,
    ) -> None:
        super().__init__()
        self._host = host
        self._port = port
        self._connect_timeout = connect_timeout
        self._backoff_initial = backoff_initial
        self._backoff_max = backoff_max
        self._backoff_reset_after = backoff_reset_after
        self._writer: asyncio.StreamWriter | None = None
        self._task: asyncio.Task[None] | None = None
        self._closing = False

    @property
    def is_connected(self) -> bool:
        """Whether the outbound connection is currently open."""
        return self._writer is not None and not self._writer.is_closing()

    async def connect(self) -> None:
        """Open the first connection, then maintain it in the background."""
        self._closing = False
        reader, writer = await self._open()
        self._writer = writer
        self._emit_state(True)
        self._task = asyncio.create_task(self._maintain(reader))

    async def _open(self) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        """Make a single connection attempt, raising on failure."""
        try:
            return await asyncio.wait_for(
                asyncio.open_connection(self._host, self._port),
                timeout=self._connect_timeout,
            )
        except (OSError, TimeoutError) as err:
            raise TransportConnectError(f"cannot connect to {self._host}:{self._port}") from err

    async def _maintain(self, reader: asyncio.StreamReader) -> None:
        """Read frames; on disconnect, reconnect with exponential backoff."""
        loop = asyncio.get_running_loop()
        backoff = self._backoff_initial
        while not self._closing:
            started = loop.time()
            try:
                await self._read_loop(reader)
            except (OSError, asyncio.IncompleteReadError) as err:
                _LOGGER.debug("read loop ended: %s", err)
            if self._writer is not None:
                self._writer = None
                self._emit_state(False)
            if self._closing:
                return
            # A connection that stayed up a while is treated as healthy, so the
            # next blip reconnects promptly rather than at a grown backoff.
            if loop.time() - started >= self._backoff_reset_after:
                backoff = self._backoff_initial
            reader = await self._reconnect(backoff)
            backoff = min(backoff * 2, self._backoff_max)

    async def _reconnect(self, backoff: float) -> asyncio.StreamReader:
        """Sleep, then keep retrying the connection until it succeeds or we close."""
        while not self._closing:
            await asyncio.sleep(backoff)
            try:
                reader, writer = await self._open()
            except TransportConnectError:
                backoff = min(backoff * 2, self._backoff_max)
                continue
            self._writer = writer
            self._emit_state(True)
            return reader
        return asyncio.StreamReader()  # unreachable once closing; keeps typing happy

    async def _read_loop(self, reader: asyncio.StreamReader) -> None:
        """Read from the stream and emit complete frames until EOF."""
        buffer = b""
        while not self._closing:
            data = await reader.read(_READ_SIZE)
            if not data:
                return  # EOF
            frames, buffer = extract_frames(buffer + data)
            for frame in frames:
                self._emit_frame(frame)

    async def send(self, frame: bytes) -> None:
        """Write an encoded frame to the dongle."""
        if not self.is_connected or self._writer is None:
            raise TransportNotConnectedError("client transport is not connected")
        self._writer.write(frame)
        await self._writer.drain()

    async def close(self) -> None:
        """Stop reconnecting and close the connection."""
        self._closing = True
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        await _close_writer(self._writer)
        self._writer = None


class ServerTransport(Transport):
    """Listens for the dongle to connect and serves whichever connection is newest."""

    def __init__(self, host: str = "0.0.0.0", port: int = DEFAULT_PORT) -> None:
        super().__init__()
        self._host = host
        self._port = port
        self._server: asyncio.Server | None = None
        self._writer: asyncio.StreamWriter | None = None

    @property
    def is_connected(self) -> bool:
        """Whether a dongle connection is currently open."""
        return self._writer is not None and not self._writer.is_closing()

    async def connect(self) -> None:
        """Start listening for the dongle to connect."""
        try:
            self._server = await asyncio.start_server(self._handle_client, self._host, self._port)
        except OSError as err:
            raise TransportConnectError(f"cannot listen on {self._host}:{self._port}") from err

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Track the connection and emit frames read from it."""
        await _close_writer(self._writer)
        self._writer = writer
        self._emit_state(True)
        buffer = b""
        try:
            while True:
                data = await reader.read(_READ_SIZE)
                if not data:
                    break
                frames, buffer = extract_frames(buffer + data)
                for frame in frames:
                    self._emit_frame(frame)
        except OSError as err:
            _LOGGER.debug("server read loop ended: %s", err)
        finally:
            if self._writer is writer:
                self._writer = None
                self._emit_state(False)
            await _close_writer(writer)

    async def send(self, frame: bytes) -> None:
        """Write an encoded frame to the connected dongle."""
        if not self.is_connected or self._writer is None:
            raise TransportNotConnectedError("no dongle connection")
        self._writer.write(frame)
        await self._writer.drain()

    async def close(self) -> None:
        """Stop listening and drop any active connection."""
        await _close_writer(self._writer)
        self._writer = None
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None


def _lux_frame_to_modbus_pdu(frame_bytes: bytes) -> tuple[bytes, int, int, bytes, bytes]:
    """Translate an encoded LuxPower Frame into a standard Modbus PDU.

    Returns ``(pdu, device_function, start_register, dongle_serial, inverter_serial)``.
    """
    frame = Frame.decode(frame_bytes)
    df = frame.data_frame()
    func = df.device_function
    start_register = df.register
    if func in (DeviceFunction.READ_HOLD, DeviceFunction.READ_INPUT):
        if len(df.value) < 2:
            raise TransportError(f"read request value too short: {len(df.value)} bytes")
        count = struct.unpack("<H", df.value[:2])[0]
        pdu = struct.pack(">BHH", func, start_register, count)
    elif func == DeviceFunction.WRITE_SINGLE:
        if len(df.value) < 2:
            raise TransportError(f"write-single request value too short: {len(df.value)} bytes")
        val = struct.unpack("<H", df.value[:2])[0]
        pdu = struct.pack(">BHH", func, start_register, val)
    elif func == DeviceFunction.WRITE_MULTI:
        if len(df.value) < 2 or len(df.value) % 2 != 0:
            raise TransportError(f"write-multi request value has invalid length: {len(df.value)} bytes")
        count = len(df.value) // 2
        words = struct.unpack(f"<{count}H", df.value)
        be_words = struct.pack(f">{count}H", *words)
        pdu = struct.pack(">BHHB", func, start_register, count, len(be_words)) + be_words
    else:
        raise TransportError(f"unsupported Modbus function: {func}")
    return pdu, func, start_register, frame.dongle_serial, df.inverter_serial


def _modbus_pdu_to_lux_frame(
    pdu: bytes,
    start_register: int,
    dongle_serial: bytes,
    inverter_serial: bytes,
) -> bytes:
    """Translate a standard Modbus response PDU into an encoded LuxPower Frame."""
    if not pdu:
        raise TransportError("empty Modbus response PDU")
    resp_func = pdu[0]
    if resp_func & _MODBUS_EXCEPTION_FLAG:
        exc_code = pdu[1] if len(pdu) >= 2 else 0
        df = DataFrame(
            action=1,
            device_function=resp_func,
            inverter_serial=inverter_serial,
            register=start_register,
            value=bytes([exc_code]),
            has_length_byte=False,
        )
    elif resp_func in (DeviceFunction.READ_HOLD, DeviceFunction.READ_INPUT):
        if len(pdu) < 2:
            raise TransportError("truncated Modbus read response PDU")
        byte_count = pdu[1]
        be_data = pdu[2 : 2 + byte_count]
        word_count = len(be_data) // 2
        words = struct.unpack(f">{word_count}H", be_data[: word_count * 2])
        le_bytes = struct.pack(f"<{word_count}H", *words)
        df = DataFrame(
            action=1,
            device_function=resp_func,
            inverter_serial=inverter_serial,
            register=start_register,
            value=le_bytes,
            has_length_byte=True,
        )
    elif resp_func == DeviceFunction.WRITE_SINGLE:
        if len(pdu) < 5:
            raise TransportError("truncated Modbus write-single response PDU")
        reg, val = struct.unpack(">HH", pdu[1:5])
        df = DataFrame(
            action=1,
            device_function=DeviceFunction.WRITE_SINGLE,
            inverter_serial=inverter_serial,
            register=reg,
            value=struct.pack("<H", val),
            has_length_byte=False,
        )
    elif resp_func == DeviceFunction.WRITE_MULTI:
        if len(pdu) < 5:
            raise TransportError("truncated Modbus write-multi response PDU")
        reg, count = struct.unpack(">HH", pdu[1:5])
        df = DataFrame(
            action=1,
            device_function=DeviceFunction.WRITE_MULTI,
            inverter_serial=inverter_serial,
            register=reg,
            value=struct.pack("<H", count),
            has_length_byte=False,
        )
    else:
        raise TransportError(f"unsupported Modbus response function: {resp_func}")
    return Frame(
        tcp_function=TcpFunction.TRANSLATED_DATA,
        dongle_serial=dongle_serial,
        data=df.encode(),
        protocol=2,
    ).encode()


class ModbusTcpTransport(Transport):
    """Direct Modbus TCP transport that translates LuxPower Frames on the fly."""

    def __init__(
        self,
        host: str,
        port: int = DEFAULT_MODBUS_TCP_PORT,
        *,
        unit_id: int = 1,
        connect_timeout: float = 10.0,
        backoff_initial: float = 1.0,
        backoff_max: float = 60.0,
        backoff_reset_after: float = 30.0,
        dongle_serial: bytes = b"MODBUSTCP0",
        inverter_serial: bytes = b"0000000000",
    ) -> None:
        super().__init__()
        self._host = host
        self._port = port
        self._unit_id = unit_id
        self._connect_timeout = connect_timeout
        self._backoff_initial = backoff_initial
        self._backoff_max = backoff_max
        self._backoff_reset_after = backoff_reset_after
        self._dongle_serial = dongle_serial
        self._inverter_serial = inverter_serial
        self._writer: asyncio.StreamWriter | None = None
        self._task: asyncio.Task[None] | None = None
        self._closing = False
        self._tx_id = 0
        self._pending: dict[int, tuple[int, int, bytes, bytes]] = {}

    @property
    def is_connected(self) -> bool:
        """Whether the Modbus TCP connection is currently open."""
        return self._writer is not None and not self._writer.is_closing()

    async def connect(self) -> None:
        """Open the Modbus TCP connection and maintain it in the background."""
        self._closing = False
        reader, writer = await self._open()
        self._writer = writer
        self._emit_state(True)
        self._task = asyncio.create_task(self._maintain(reader))

    async def _open(self) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        """Make a single Modbus TCP connection attempt, raising on failure."""
        try:
            return await asyncio.wait_for(
                asyncio.open_connection(self._host, self._port),
                timeout=self._connect_timeout,
            )
        except (OSError, TimeoutError) as err:
            raise TransportConnectError(f"cannot connect to Modbus TCP {self._host}:{self._port}") from err

    async def _maintain(self, reader: asyncio.StreamReader) -> None:
        """Read Modbus TCP responses; on disconnect, reconnect with exponential backoff."""
        loop = asyncio.get_running_loop()
        backoff = self._backoff_initial
        while not self._closing:
            started = loop.time()
            try:
                await self._read_loop(reader)
            except (OSError, asyncio.IncompleteReadError) as err:
                _LOGGER.debug("Modbus TCP read loop ended: %s", err)
            self._pending.clear()
            if self._writer is not None:
                self._writer = None
                self._emit_state(False)
            if self._closing:
                return
            if loop.time() - started >= self._backoff_reset_after:
                backoff = self._backoff_initial
            reader = await self._reconnect(backoff)
            backoff = min(backoff * 2, self._backoff_max)

    async def _reconnect(self, backoff: float) -> asyncio.StreamReader:
        """Sleep, then keep retrying the Modbus TCP connection until it succeeds or we close."""
        while not self._closing:
            await asyncio.sleep(backoff)
            try:
                reader, writer = await self._open()
            except TransportConnectError:
                backoff = min(backoff * 2, self._backoff_max)
                continue
            self._writer = writer
            self._emit_state(True)
            return reader
        return asyncio.StreamReader()

    async def _read_loop(self, reader: asyncio.StreamReader) -> None:
        """Read complete Modbus TCP frames and emit translated LuxPower Frames."""
        while not self._closing:
            header = await reader.readexactly(6)
            tx_id, _proto, length = struct.unpack(">HHH", header)
            if length < 2:
                if length > 0:
                    await reader.readexactly(length)
                continue
            body = await reader.readexactly(length)
            pdu = body[1:]
            pending = self._pending.pop(tx_id, None)
            if pending is None:
                _LOGGER.debug("ignoring unsolicited Modbus TCP tx_id=%d", tx_id)
                continue
            _req_func, start_register, dongle_serial, inverter_serial = pending
            try:
                lux_frame = _modbus_pdu_to_lux_frame(pdu, start_register, dongle_serial, inverter_serial)
            except TransportError as err:
                _LOGGER.debug("failed to translate Modbus TCP response: %s", err)
                continue
            self._emit_frame(lux_frame)

    async def send(self, frame: bytes) -> None:
        """Translate a LuxPower Frame to a Modbus TCP request and transmit it."""
        if not self.is_connected or self._writer is None:
            raise TransportNotConnectedError("Modbus TCP transport is not connected")
        pdu, func, start_register, dongle_serial, inverter_serial = _lux_frame_to_modbus_pdu(frame)
        self._tx_id = (self._tx_id + 1) & 0xFFFF
        tx_id = self._tx_id
        self._pending[tx_id] = (func, start_register, dongle_serial, inverter_serial)
        mbap = struct.pack(">HHHB", tx_id, 0, len(pdu) + 1, self._unit_id)
        self._writer.write(mbap + pdu)
        await self._writer.drain()

    async def close(self) -> None:
        """Stop reconnecting and close the Modbus TCP connection."""
        self._closing = True
        self._pending.clear()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        await _close_writer(self._writer)
        self._writer = None


class ModbusRtuTransport(Transport):
    """Direct Modbus RTU (RS-485 serial) transport with transparent LuxPower Frame translation."""

    def __init__(
        self,
        port: str,
        *,
        baudrate: int = 19200,
        unit_id: int = 1,
        timeout: float = 2.0,
        dongle_serial: bytes = b"MODBUSRTU0",
        inverter_serial: bytes = b"0000000000",
    ) -> None:
        super().__init__()
        self._port = port
        self._baudrate = baudrate
        self._unit_id = unit_id
        self._timeout = timeout
        self._dongle_serial = dongle_serial
        self._inverter_serial = inverter_serial
        self._serial: Any = None
        self._lock = asyncio.Lock()

    @property
    def is_connected(self) -> bool:
        """Whether the serial port is currently open."""
        return self._serial is not None and bool(getattr(self._serial, "is_open", True))

    async def connect(self) -> None:
        """Open the RS-485 serial port via pyserial (imported lazily)."""
        try:
            serial_mod = importlib.import_module("serial")
        except ImportError as err:
            raise TransportConnectError(
                "pyserial is required for ModbusRtuTransport; install with 'pip install luxmodbus[serial]'"
            ) from err
        try:
            self._serial = await asyncio.to_thread(
                serial_mod.Serial,
                port=self._port,
                baudrate=self._baudrate,
                bytesize=8,
                parity="N",
                stopbits=1,
                timeout=self._timeout,
            )
        except Exception as err:
            raise TransportConnectError(f"cannot open serial port {self._port}: {err}") from err
        self._emit_state(True)

    def _read_exact_sync(self, handle: Any, count: int) -> bytes:
        """Read up to ``count`` bytes from the blocking serial handle."""
        data = bytes(handle.read(count))
        return data

    def _exchange_sync(self, adu: bytes) -> bytes | None:
        """Send one Modbus RTU request ADU and read/verify the response PDU synchronously."""
        handle = self._serial
        if handle is None:
            return None
        if hasattr(handle, "reset_input_buffer"):
            handle.reset_input_buffer()
        handle.write(adu)
        if hasattr(handle, "flush"):
            handle.flush()

        head = self._read_exact_sync(handle, 2)
        if len(head) < 2:
            return None
        resp_unit, resp_func = head[0], head[1]
        if resp_func & _MODBUS_EXCEPTION_FLAG:
            tail = self._read_exact_sync(handle, 3)
            if len(tail) < 3:
                return None
            raw = head + tail
        elif resp_func in (DeviceFunction.READ_HOLD, DeviceFunction.READ_INPUT):
            count_byte = self._read_exact_sync(handle, 1)
            if len(count_byte) < 1:
                return None
            byte_count = count_byte[0]
            tail = self._read_exact_sync(handle, byte_count + 2)
            if len(tail) < byte_count + 2:
                return None
            raw = head + count_byte + tail
        elif resp_func in (DeviceFunction.WRITE_SINGLE, DeviceFunction.WRITE_MULTI):
            tail = self._read_exact_sync(handle, 6)
            if len(tail) < 6:
                return None
            raw = head + tail
        else:
            _LOGGER.debug("unsupported Modbus RTU response function: %d", resp_func)
            return None

        received_crc = struct.unpack("<H", raw[-2:])[0]
        computed_crc = crc16(raw[:-2])
        if received_crc != computed_crc:
            _LOGGER.warning(
                "Modbus RTU CRC mismatch: received 0x%04x != computed 0x%04x",
                received_crc,
                computed_crc,
            )
            return None
        if resp_unit != self._unit_id:
            _LOGGER.debug("Modbus RTU unit_id mismatch: got %d, expected %d", resp_unit, self._unit_id)
            return None
        return raw[1:-2]

    async def send(self, frame: bytes) -> None:
        """Translate a LuxPower Frame to a Modbus RTU ADU, exchange it, and emit the response."""
        if not self.is_connected or self._serial is None:
            raise TransportNotConnectedError("Modbus RTU transport is not connected")
        pdu, _func, start_register, dongle_serial, inverter_serial = _lux_frame_to_modbus_pdu(frame)
        adu_body = bytes([self._unit_id]) + pdu
        adu = adu_body + struct.pack("<H", crc16(adu_body))
        async with self._lock:
            resp_pdu = await asyncio.to_thread(self._exchange_sync, adu)
        if resp_pdu is None:
            return
        try:
            lux_frame = _modbus_pdu_to_lux_frame(resp_pdu, start_register, dongle_serial, inverter_serial)
        except TransportError as err:
            _LOGGER.debug("failed to translate Modbus RTU response: %s", err)
            return
        self._emit_frame(lux_frame)

    async def close(self) -> None:
        """Close the serial port if open."""
        handle = self._serial
        self._serial = None
        if handle is not None:
            try:
                await asyncio.to_thread(handle.close)
            except Exception as err:
                _LOGGER.debug("error closing serial port %s: %s", self._port, err)
            self._emit_state(False)


def _safe_remove(items: list, item: object) -> None:
    """Remove ``item`` from ``items`` if present (idempotent unsubscribe)."""
    if item in items:
        items.remove(item)


async def _close_writer(writer: asyncio.StreamWriter | None) -> None:
    """Close a stream writer, ignoring errors raised during teardown."""
    if writer is None or writer.is_closing():
        return
    writer.close()
    try:
        await writer.wait_closed()
    except OSError:
        pass
