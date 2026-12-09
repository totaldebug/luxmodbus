"""Serial auto-detection and connection probing for LuxPower dongles and direct Modbus.

Provides async probe helpers for:

* LuxPower WiFi/Ethernet dongles (:func:`probe_dongle`)
* Direct Modbus TCP gateways (:func:`probe_modbus_tcp`)
* Direct Modbus RTU RS-485 serial adapters (:func:`probe_modbus_rtu`)
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

from luxmodbus.protocol import (
    DataFrame,
    DeviceFunction,
    Frame,
    ProtocolError,
    TcpFunction,
    decode_read_response,
    extract_frames,
)
from luxmodbus.registers import (
    decode_firmware_version,
    decode_model,
    decode_value,
    find_input,
)
from luxmodbus.transport import (
    DEFAULT_MODBUS_TCP_PORT,
    DEFAULT_PORT,
    ModbusRtuTransport,
    ModbusTcpTransport,
    Transport,
    TransportError,
)

__all__ = [
    "ProbeResult",
    "probe_dongle",
    "probe_modbus_rtu",
    "probe_modbus_tcp",
]

_PLACEHOLDER_SERIAL = b"0000000000"
_PLACEHOLDER_STR = "0000000000"
_SERIAL_REG_START = 115
_SERIAL_REG_COUNT = 5
_MODEL_HOLD_START = 7
_MODEL_HOLD_COUNT = 4
_READ_CHUNK = 4096


@dataclass(frozen=True)
class ProbeResult:
    """Result of probing a LuxPower dongle or direct Modbus connection."""

    ok: bool
    dongle_serial: str | None = None
    inverter_serial: str | None = None
    model: str | None = None
    firmware_version: str | None = None
    error: str | None = None
    raw_hex: str | None = None
    protocol_version: int | None = None


def _decode_serial_bytes(raw: bytes) -> str | None:
    """Decode a 10-byte ASCII serial, returning None for empty, non-printable, or placeholder values."""
    cleaned = raw.rstrip(b"\x00").strip()
    if not cleaned:
        return None
    try:
        text = cleaned.decode("ascii")
    except UnicodeDecodeError:
        return None
    if not text.isprintable() or text == _PLACEHOLDER_STR:
        return None
    return text


def _decode_serial_from_inputs(raw_map: dict[int, int]) -> str | None:
    """Decode the inverter serial string from input registers 115-119 if present."""
    defn = find_input("serial_number")
    if defn is None:
        return None
    val = decode_value(defn, raw_map)
    if isinstance(val, str) and val and val != _PLACEHOLDER_STR:
        return val
    return None


async def _close_stream(writer: asyncio.StreamWriter) -> None:
    """Close an asyncio StreamWriter, ignoring teardown errors."""
    if writer.is_closing():
        return
    writer.close()
    try:
        await writer.wait_closed()
    except OSError:
        pass


async def probe_dongle(host: str, port: int = DEFAULT_PORT, *, timeout: float = 5.0) -> ProbeResult:
    """Probe a LuxPower WiFi/Ethernet dongle over TCP to detect serials, model, and protocol.

    Sends a ``READ_INPUT`` request for registers 115-119 (``serial_number``)
    with placeholder serials and listens for ``HEARTBEAT`` or ``TRANSLATED_DATA``
    responses up to ``timeout`` seconds. Captures raw received bytes as hex on
    failure to aid diagnostics against newer or encrypted dongles.
    """
    try:
        reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=timeout)
    except (OSError, TimeoutError) as err:
        return ProbeResult(ok=False, error=f"connection failed to {host}:{port}: {err}")

    raw_received = bytearray()
    buffer = b""
    dongle_serial: str | None = None
    inverter_serial: str | None = None
    model: str | None = None
    firmware_version: str | None = None
    protocol_version: int | None = None
    saw_valid_frame = False
    hold_requested = False
    last_protocol_error: str | None = None

    try:
        serial_req = Frame(
            tcp_function=TcpFunction.TRANSLATED_DATA,
            dongle_serial=_PLACEHOLDER_SERIAL,
            data=DataFrame.read_input(_PLACEHOLDER_SERIAL, _SERIAL_REG_START, _SERIAL_REG_COUNT).encode(),
            protocol=2,
        ).encode()
        writer.write(serial_req)
        await writer.drain()

        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout

        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            try:
                chunk = await asyncio.wait_for(reader.read(_READ_CHUNK), timeout=remaining)
            except TimeoutError:
                break
            except OSError as err:
                if saw_valid_frame:
                    break
                return ProbeResult(
                    ok=False,
                    error=f"connection error while reading from {host}:{port}: {err}",
                    raw_hex=raw_received.hex() if raw_received else None,
                )

            if not chunk:
                if saw_valid_frame:
                    break
                return ProbeResult(
                    ok=False,
                    error=f"connection closed by peer {host}:{port} before a valid LuxPower frame was received",
                    raw_hex=raw_received.hex() if raw_received else None,
                )

            raw_received.extend(chunk)
            frames, buffer = extract_frames(buffer + chunk)

            for raw_frame in frames:
                try:
                    frame = Frame.decode(raw_frame)
                except ProtocolError as err:
                    last_protocol_error = str(err)
                    continue

                saw_valid_frame = True
                protocol_version = frame.protocol
                cand_dongle = _decode_serial_bytes(frame.dongle_serial)
                if cand_dongle is not None:
                    dongle_serial = cand_dongle

                if frame.tcp_function == TcpFunction.TRANSLATED_DATA:
                    try:
                        df = frame.data_frame()
                    except ProtocolError as err:
                        last_protocol_error = str(err)
                        continue

                    cand_inv = _decode_serial_bytes(df.inverter_serial)
                    if cand_inv is not None and inverter_serial is None:
                        inverter_serial = cand_inv

                    if not df.is_error and df.device_function == DeviceFunction.READ_INPUT:
                        raw_map = decode_read_response(df)
                        decoded_sn = _decode_serial_from_inputs(raw_map)
                        if decoded_sn is not None:
                            inverter_serial = decoded_sn
                    elif not df.is_error and df.device_function == DeviceFunction.READ_HOLD:
                        raw_map = decode_read_response(df)
                        cand_model = decode_model(raw_map)
                        cand_fw = decode_firmware_version(raw_map)
                        if cand_model is not None:
                            model = cand_model
                        if cand_fw is not None:
                            firmware_version = cand_fw

                if not hold_requested and (dongle_serial is not None or inverter_serial is not None):
                    hold_requested = True
                    d_bytes = dongle_serial.encode("ascii") if dongle_serial else _PLACEHOLDER_SERIAL
                    i_bytes = inverter_serial.encode("ascii") if inverter_serial else _PLACEHOLDER_SERIAL
                    hold_req = Frame(
                        tcp_function=TcpFunction.TRANSLATED_DATA,
                        dongle_serial=d_bytes,
                        data=DataFrame.read_hold(i_bytes, _MODEL_HOLD_START, _MODEL_HOLD_COUNT).encode(),
                        protocol=protocol_version or 2,
                    ).encode()
                    try:
                        writer.write(hold_req)
                        await writer.drain()
                    except OSError:
                        pass

            if saw_valid_frame and dongle_serial is not None and inverter_serial is not None and model is not None:
                break
    finally:
        await _close_stream(writer)

    if saw_valid_frame:
        return ProbeResult(
            ok=True,
            dongle_serial=dongle_serial,
            inverter_serial=inverter_serial,
            model=model,
            firmware_version=firmware_version,
            protocol_version=protocol_version,
        )

    if raw_received:
        detail = last_protocol_error or "received non-LuxPower bytes (possible encrypted or incompatible dongle)"
        return ProbeResult(
            ok=False,
            error=f"no valid LuxPower frame from {host}:{port}: {detail}",
            raw_hex=raw_received.hex(),
        )
    return ProbeResult(
        ok=False,
        error=f"timed out after {timeout:.1f}s waiting for response from {host}:{port}",
        raw_hex=None,
    )


async def _single_modbus_read(
    transport: Transport,
    function: DeviceFunction,
    start: int,
    count: int,
    *,
    dongle_serial: bytes,
    timeout: float,
) -> tuple[dict[int, int] | None, str | None]:
    """Send one read request over ``transport`` and await the decoded register map."""
    loop = asyncio.get_running_loop()
    fut: asyncio.Future[DataFrame] = loop.create_future()

    def _on_frame(raw: bytes) -> None:
        """Capture the first matching translated DataFrame response."""
        if fut.done():
            return
        try:
            frame = Frame.decode(raw)
            if frame.tcp_function != TcpFunction.TRANSLATED_DATA:
                return
            df = frame.data_frame()
        except ProtocolError:
            return
        if df.base_function == function and df.register == start:
            fut.set_result(df)

    unsub = transport.on_frame(_on_frame)
    try:
        df_req = (
            DataFrame.read_input(_PLACEHOLDER_SERIAL, start, count)
            if function == DeviceFunction.READ_INPUT
            else DataFrame.read_hold(_PLACEHOLDER_SERIAL, start, count)
        )
        req_bytes = Frame(
            tcp_function=TcpFunction.TRANSLATED_DATA,
            dongle_serial=dongle_serial,
            data=df_req.encode(),
            protocol=2,
        ).encode()
        await transport.send(req_bytes)
        df_resp = await asyncio.wait_for(fut, timeout=timeout)
    except TimeoutError:
        return None, f"timed out reading {function.name} registers {start}-{start + count - 1}"
    except TransportError as err:
        return None, str(err)
    finally:
        unsub()

    if df_resp.is_error:
        return None, f"Modbus exception reading {function.name} {start}: {df_resp.exception_message}"
    return decode_read_response(df_resp), None


async def _probe_modbus_transport(
    transport: Transport,
    *,
    dongle_serial: bytes,
    timeout: float,
) -> ProbeResult:
    """Connect ``transport`` and probe inverter serial, model, and firmware registers."""
    try:
        await transport.connect()
    except TransportError as err:
        return ProbeResult(ok=False, error=str(err))

    try:
        in_map, in_err = await _single_modbus_read(
            transport,
            DeviceFunction.READ_INPUT,
            _SERIAL_REG_START,
            _SERIAL_REG_COUNT,
            dongle_serial=dongle_serial,
            timeout=timeout,
        )
        hold_map, hold_err = await _single_modbus_read(
            transport,
            DeviceFunction.READ_HOLD,
            _MODEL_HOLD_START,
            _MODEL_HOLD_COUNT,
            dongle_serial=dongle_serial,
            timeout=timeout,
        )
    finally:
        await transport.close()

    if in_map is None and hold_map is None:
        return ProbeResult(ok=False, error=in_err or hold_err or "probe failed")

    inverter_serial = _decode_serial_from_inputs(in_map) if in_map is not None else None
    model = decode_model(hold_map) if hold_map is not None else None
    firmware_version = decode_firmware_version(hold_map) if hold_map is not None else None

    return ProbeResult(
        ok=True,
        dongle_serial=None,
        inverter_serial=inverter_serial,
        model=model,
        firmware_version=firmware_version,
        protocol_version=2,
    )


async def probe_modbus_tcp(
    host: str,
    port: int = DEFAULT_MODBUS_TCP_PORT,
    *,
    unit_id: int = 1,
    timeout: float = 5.0,
) -> ProbeResult:
    """Probe an inverter over direct Modbus TCP (reading serial, model, and firmware)."""
    transport = ModbusTcpTransport(
        host,
        port,
        unit_id=unit_id,
        connect_timeout=timeout,
        backoff_initial=timeout,
    )
    return await _probe_modbus_transport(transport, dongle_serial=b"MODBUSTCP0", timeout=timeout)


async def probe_modbus_rtu(
    serial_port: str,
    *,
    baudrate: int = 19200,
    unit_id: int = 1,
    timeout: float = 5.0,
) -> ProbeResult:
    """Probe an inverter over direct Modbus RTU RS-485 serial (reading serial, model, and firmware)."""
    transport = ModbusRtuTransport(
        serial_port,
        baudrate=baudrate,
        unit_id=unit_id,
        timeout=timeout,
    )
    return await _probe_modbus_transport(transport, dongle_serial=b"MODBUSRTU0", timeout=timeout)
