"""Standalone register-dump and interactive diff CLI for LuxPower inverters.

Usage examples::

    luxmodbus-dump --host 192.168.1.50
    luxmodbus-dump --mode modbus-tcp --host 192.168.1.50 --port 502 --format markdown
    luxmodbus-dump --mode modbus-rtu --serial-port /dev/ttyUSB0 --diff
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import json
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any

from luxmodbus.battery import (
    BATTERY_BLOCK_SIZE,
    BATTERY_INFO_REGISTER_COUNT,
    BATTERY_INFO_START_REGISTER,
    BATTERY_MAX_BLOCKS,
    decode_battery_blocks,
)
from luxmodbus.discovery import DiscoveryStore
from luxmodbus.probe import ProbeResult, probe_dongle, probe_modbus_rtu, probe_modbus_tcp
from luxmodbus.protocol import (
    SERIAL_LEN,
    DataFrame,
    DeviceFunction,
    Frame,
    ProtocolError,
    TcpFunction,
    decode_read_response,
)
from luxmodbus.registers import (
    SCHEDULE_7DAY_HOLD_END,
    SCHEDULE_7DAY_HOLD_START,
    RegisterBank,
    decode_firmware_version,
    decode_holds,
    decode_inputs,
    decode_model,
    decode_model_code,
)
from luxmodbus.transport import (
    DEFAULT_MODBUS_TCP_PORT,
    DEFAULT_PORT,
    ClientTransport,
    ModbusRtuTransport,
    ModbusTcpTransport,
    ServerTransport,
    Transport,
    TransportError,
)

__all__ = [
    "REDACTED",
    "build_dump_payload",
    "build_parser",
    "compute_register_diff",
    "format_diff_markdown",
    "format_markdown",
    "main",
    "read_register_range",
    "redact_dump",
    "run_cli",
]

REDACTED = "**REDACTED**"
_PLACEHOLDER_SERIAL = b"0000000000"
_INVERTER_SERIAL_REGISTERS = range(115, 120)
_BATTERY_SERIAL_OFFSET_START = 19
_BATTERY_SERIAL_OFFSET_END = 26


def _tool_version() -> str:
    """Return the installed luxmodbus package version string."""
    try:
        return version("luxmodbus")
    except PackageNotFoundError:
        return "0.0.0"


def _serial_to_bytes(serial: str | None, fallback: bytes = _PLACEHOLDER_SERIAL) -> bytes:
    """Normalise an ASCII serial string into a 10-byte wire value."""
    if not serial:
        return fallback
    encoded = serial.encode("ascii", errors="ignore")[:SERIAL_LEN]
    return encoded.ljust(SERIAL_LEN, b"0")


def build_parser() -> argparse.ArgumentParser:
    """Build the argument parser for ``luxmodbus-dump``."""
    parser = argparse.ArgumentParser(
        prog="luxmodbus-dump",
        description="Dump or diff LuxPower inverter Modbus registers for diagnostics and discovery.",
    )
    parser.add_argument(
        "--mode",
        choices=("client", "server", "modbus-tcp", "modbus-rtu"),
        default="client",
        help="Transport mode (default: client).",
    )
    parser.add_argument("--host", default=None, help="Dongle or Modbus TCP gateway IP/hostname.")
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="TCP port (default: 8000 for client/server, 502 for modbus-tcp).",
    )
    parser.add_argument("--unit-id", type=int, default=1, help="Modbus unit/slave ID (default: 1).")
    parser.add_argument("--serial-port", default=None, help="Serial device path for modbus-rtu (e.g. /dev/ttyUSB0).")
    parser.add_argument("--baudrate", type=int, default=19200, help="RS-485 baudrate for modbus-rtu (default: 19200).")
    parser.add_argument("--dongle-serial", default=None, help="10-char dongle serial (auto-probed if omitted).")
    parser.add_argument("--inverter-serial", default=None, help="10-char inverter serial (auto-probed if omitted).")
    parser.add_argument(
        "--input-end",
        type=int,
        default=240,
        help="Exclusive end of input register range (default: 240).",
    )
    parser.add_argument(
        "--hold-end",
        type=int,
        default=280,
        help="Exclusive end of hold register range (default: 280).",
    )
    parser.add_argument(
        "--include-7day",
        action="store_true",
        help="Also read 7-day schedule hold registers (500-723).",
    )
    parser.add_argument(
        "--include-battery",
        action="store_true",
        help="Also read BMS battery input registers (5000-5119).",
    )
    parser.add_argument(
        "--block-size",
        type=int,
        default=40,
        help="Registers per read request; automatically halves on timeout (default: 40).",
    )
    parser.add_argument("--timeout", type=float, default=3.0, help="Per-request timeout in seconds (default: 3.0).")
    parser.add_argument(
        "--format",
        dest="output_format",
        choices=("json", "markdown"),
        default="json",
        help="Output format (default: json).",
    )
    parser.add_argument("--output", type=Path, default=None, help="Write output to PATH instead of stdout.")
    parser.add_argument(
        "--no-redact",
        action="store_true",
        help="Disable redaction of host IP, dongle serial, inverter serial, and battery serials.",
    )
    parser.add_argument(
        "--diff",
        action="store_true",
        help="Interactive diff mode: snapshot before/after a setting change and print only changed registers.",
    )
    return parser


async def _read_block(
    transport: Transport,
    function: DeviceFunction,
    start: int,
    count: int,
    *,
    dongle_serial: bytes,
    inverter_serial: bytes,
    timeout: float,
) -> dict[int, int] | None:
    """Read a single contiguous block of registers, returning None on timeout or error."""
    loop = asyncio.get_running_loop()
    fut: asyncio.Future[DataFrame] = loop.create_future()

    def _on_frame(raw: bytes) -> None:
        """Resolve the pending future when the matching read response arrives."""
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
            DataFrame.read_input(inverter_serial, start, count)
            if function == DeviceFunction.READ_INPUT
            else DataFrame.read_hold(inverter_serial, start, count)
        )
        req_bytes = Frame(
            tcp_function=TcpFunction.TRANSLATED_DATA,
            dongle_serial=dongle_serial,
            data=df_req.encode(),
            protocol=2,
        ).encode()
        await transport.send(req_bytes)
        df_resp = await asyncio.wait_for(fut, timeout=timeout)
    except (TimeoutError, TransportError):
        return None
    finally:
        unsub()

    if df_resp.is_error:
        return None
    return decode_read_response(df_resp)


async def read_register_range(
    transport: Transport,
    function: DeviceFunction,
    start: int,
    end: int,
    *,
    dongle_serial: bytes,
    inverter_serial: bytes,
    block_size: int = 40,
    timeout: float = 3.0,
) -> dict[int, int]:
    """Read ``[start, end)`` in blocks, automatically falling back to smaller blocks on timeout."""
    result: dict[int, int] = {}
    current_block = max(1, block_size)
    addr = start
    while addr < end:
        count = min(current_block, end - addr)
        block = await _read_block(
            transport,
            function,
            addr,
            count,
            dongle_serial=dongle_serial,
            inverter_serial=inverter_serial,
            timeout=timeout,
        )
        if block is not None:
            result.update(block)
            addr += count
        elif count > 1:
            current_block = max(1, count // 2)
        else:
            addr += 1
    return result


def compute_register_diff(
    before: Mapping[int, int],
    after: Mapping[int, int],
) -> list[dict[str, Any]]:
    """Compute changed registers between two snapshots with decimal, hex, binary, and bit diffs."""
    changes: list[dict[str, Any]] = []
    all_addresses = sorted(set(before.keys()) | set(after.keys()))
    for addr in all_addresses:
        b_val = before.get(addr)
        a_val = after.get(addr)
        if b_val == a_val:
            continue
        changed_bits: list[int] = []
        if b_val is not None and a_val is not None:
            xor = (b_val ^ a_val) & 0xFFFF
            changed_bits = [bit for bit in range(16) if xor & (1 << bit)]
        changes.append(
            {
                "address": addr,
                "before": b_val,
                "after": a_val,
                "before_hex": f"0x{b_val:04X}" if b_val is not None else None,
                "after_hex": f"0x{a_val:04X}" if a_val is not None else None,
                "before_bin": f"0b{b_val:016b}" if b_val is not None else None,
                "after_bin": f"0b{a_val:016b}" if a_val is not None else None,
                "changed_bits": changed_bits,
            }
        )
    return changes


def redact_dump(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Return a deep copy of ``payload`` with host IP and serial numbers redacted."""
    data: dict[str, Any] = copy.deepcopy(dict(payload))

    for key in ("host", "dongle_serial", "inverter_serial"):
        if data.get(key) is not None:
            data[key] = REDACTED

    probe = data.get("probe")
    if isinstance(probe, dict):
        for key in ("dongle_serial", "inverter_serial"):
            if probe.get(key) is not None:
                probe[key] = REDACTED

    decoded = data.get("decoded")
    if isinstance(decoded, dict):
        dec_input = decoded.get("input")
        if isinstance(dec_input, dict) and "serial_number" in dec_input:
            dec_input["serial_number"] = REDACTED
        dec_battery = decoded.get("battery")
        if isinstance(dec_battery, dict) and dec_battery:
            redacted_batteries: dict[str, Any] = {}
            multiple = len(dec_battery) > 1
            for idx, (_serial, metrics) in enumerate(dec_battery.items(), start=1):
                label = f"{REDACTED} ({idx})" if multiple else REDACTED
                redacted_batteries[label] = metrics
            decoded["battery"] = redacted_batteries

    registers = data.get("registers")
    if isinstance(registers, dict):
        raw_input = registers.get("input")
        if isinstance(raw_input, dict):
            for addr in _INVERTER_SERIAL_REGISTERS:
                key_str = str(addr)
                if key_str in raw_input:
                    raw_input[key_str] = REDACTED
        raw_battery = registers.get("battery")
        if isinstance(raw_battery, dict):
            for block_idx in range(BATTERY_MAX_BLOCKS):
                base = BATTERY_INFO_START_REGISTER + block_idx * BATTERY_BLOCK_SIZE
                for offset in range(_BATTERY_SERIAL_OFFSET_START, _BATTERY_SERIAL_OFFSET_END):
                    key_str = str(base + offset)
                    if key_str in raw_battery:
                        raw_battery[key_str] = REDACTED

    return data


def build_dump_payload(
    *,
    mode: str,
    host: str | None,
    dongle_serial: str | None,
    inverter_serial: str | None,
    input_regs: Mapping[int, int],
    hold_regs: Mapping[int, int],
    battery_regs: Mapping[int, int],
    probe: ProbeResult | None = None,
    redact: bool = True,
) -> dict[str, Any]:
    """Assemble the structured JSON dump dictionary from captured register banks."""
    model_code = decode_model_code(hold_regs)
    store = DiscoveryStore.from_registers()
    store.observe_many(RegisterBank.INPUT, input_regs)
    store.observe_many(RegisterBank.HOLD, hold_regs)

    unknown_records = sorted(store.unknown.values(), key=lambda r: (r.bank.value, r.address))

    payload: dict[str, Any] = {
        "tool_version": _tool_version(),
        "mode": mode,
        "host": host,
        "dongle_serial": dongle_serial,
        "inverter_serial": inverter_serial,
        "inverter_model": decode_model(hold_regs),
        "firmware_version": decode_firmware_version(hold_regs),
        "registers": {
            "input": {str(k): v for k, v in sorted(input_regs.items())},
            "hold": {str(k): v for k, v in sorted(hold_regs.items())},
            "battery": {str(k): v for k, v in sorted(battery_regs.items())},
        },
        "decoded": {
            "input": decode_inputs(input_regs, model_code=model_code),
            "hold": decode_holds(hold_regs),
            "battery": decode_battery_blocks(battery_regs),
        },
        "discovery": {
            "unknown_count": store.count(),
            "unknown": [rec.to_dict() for rec in unknown_records],
        },
        "probe": asdict(probe) if probe is not None else None,
    }
    return redact_dump(payload) if redact else payload


def format_markdown(payload: Mapping[str, Any]) -> str:
    """Format a register dump payload as GitHub-issue-ready Markdown with collapsible sections."""
    lines: list[str] = [
        "## LuxPower Register Dump",
        "",
        f"- **Tool Version:** `{payload.get('tool_version', 'unknown')}`",
        f"- **Mode:** `{payload.get('mode', 'unknown')}`",
        f"- **Inverter Model:** `{payload.get('inverter_model') or 'unknown'}`",
        f"- **Firmware Version:** `{payload.get('firmware_version') or 'unknown'}`",
    ]
    discovery = payload.get("discovery") or {}
    unknown_count = discovery.get("unknown_count", 0)
    lines.append(f"- **Unknown Registers Discovered:** `{unknown_count}`")
    lines.append("")

    if payload.get("probe") is not None:
        lines.extend(
            [
                "<details>",
                "<summary>Probe Result</summary>",
                "",
                "```json",
                json.dumps(payload["probe"], indent=2),
                "```",
                "</details>",
                "",
            ]
        )

    lines.extend(
        [
            "<details>",
            "<summary>Decoded Registers</summary>",
            "",
            "```json",
            json.dumps(payload.get("decoded", {}), indent=2),
            "```",
            "</details>",
            "",
            "<details>",
            "<summary>Unknown / Discovery Registers</summary>",
            "",
            "```json",
            json.dumps(discovery, indent=2),
            "```",
            "</details>",
            "",
            "<details>",
            "<summary>Raw Registers</summary>",
            "",
            "```json",
            json.dumps(payload.get("registers", {}), indent=2),
            "```",
            "</details>",
            "",
        ]
    )
    return "\n".join(lines)


def format_diff_markdown(diff_payload: Mapping[str, Any]) -> str:
    """Format a register diff payload as GitHub-issue-ready Markdown with collapsible tables."""
    lines: list[str] = [
        "## LuxPower Register Diff",
        "",
        f"- **Tool Version:** `{diff_payload.get('tool_version', 'unknown')}`",
        f"- **Mode:** `{diff_payload.get('mode', 'unknown')}`",
        f"- **Inverter Model:** `{diff_payload.get('inverter_model') or 'unknown'}`",
        f"- **Firmware Version:** `{diff_payload.get('firmware_version') or 'unknown'}`",
        "",
    ]

    for bank_name in ("hold", "input"):
        changes = diff_payload.get("diff", {}).get(bank_name, [])
        lines.append("<details open>")
        lines.append(f"<summary>{bank_name.title()} Register Changes ({len(changes)})</summary>")
        lines.append("")
        if not changes:
            lines.append("_No changes detected._")
        else:
            lines.append("| Register | Before (Dec / Hex / Bin) | After (Dec / Hex / Bin) | Changed Bits |")
            lines.append("| --- | --- | --- | --- |")
            for item in changes:
                before_str = f"{item['before']} / `{item['before_hex']}` / `{item['before_bin']}`"
                after_str = f"{item['after']} / `{item['after_hex']}` / `{item['after_bin']}`"
                bits_str = ", ".join(str(b) for b in item["changed_bits"]) or "-"
                lines.append(f"| `{item['address']}` | {before_str} | {after_str} | {bits_str} |")
        lines.append("")
        lines.append("</details>")
        lines.append("")

    return "\n".join(lines)


def _create_transport(args: argparse.Namespace) -> tuple[Transport, str | None]:
    """Instantiate the configured Transport and return ``(transport, host_label)``."""
    mode: str = args.mode
    if mode == "client":
        host = args.host or "127.0.0.1"
        port = args.port if args.port is not None else DEFAULT_PORT
        return ClientTransport(host, port, connect_timeout=args.timeout, backoff_initial=args.timeout), host
    if mode == "server":
        host = args.host or "0.0.0.0"
        port = args.port if args.port is not None else DEFAULT_PORT
        return ServerTransport(host, port), host
    if mode == "modbus-tcp":
        host = args.host or "127.0.0.1"
        port = args.port if args.port is not None else DEFAULT_MODBUS_TCP_PORT
        return (
            ModbusTcpTransport(
                host,
                port,
                unit_id=args.unit_id,
                connect_timeout=args.timeout,
                backoff_initial=args.timeout,
            ),
            host,
        )
    if mode == "modbus-rtu":
        if not args.serial_port:
            raise ValueError("--serial-port is required when --mode is modbus-rtu")
        return (
            ModbusRtuTransport(
                args.serial_port,
                baudrate=args.baudrate,
                unit_id=args.unit_id,
                timeout=args.timeout,
            ),
            args.serial_port,
        )
    raise ValueError(f"unsupported mode: {mode}")


async def _auto_probe(args: argparse.Namespace) -> ProbeResult | None:
    """Run the appropriate connection probe when serials are not supplied."""
    mode: str = args.mode
    if mode == "client":
        host = args.host or "127.0.0.1"
        port = args.port if args.port is not None else DEFAULT_PORT
        return await probe_dongle(host, port, timeout=args.timeout)
    if mode == "modbus-tcp":
        host = args.host or "127.0.0.1"
        port = args.port if args.port is not None else DEFAULT_MODBUS_TCP_PORT
        return await probe_modbus_tcp(host, port, unit_id=args.unit_id, timeout=args.timeout)
    if mode == "modbus-rtu":
        if not args.serial_port:
            return None
        return await probe_modbus_rtu(
            args.serial_port,
            baudrate=args.baudrate,
            unit_id=args.unit_id,
            timeout=args.timeout,
        )
    return None


async def _wait_for_server_client(transport: ServerTransport, timeout: float) -> None:
    """Wait until a dongle connects to ``ServerTransport`` or ``timeout`` elapses."""
    if transport.is_connected:
        return
    connected = asyncio.Event()

    def _on_state(is_up: bool) -> None:
        """Signal when the inbound dongle connection becomes active."""
        if is_up:
            connected.set()

    unsub = transport.on_state(_on_state)
    try:
        if not transport.is_connected:
            await asyncio.wait_for(connected.wait(), timeout=timeout)
    finally:
        unsub()


async def _snapshot(
    transport: Transport,
    args: argparse.Namespace,
    *,
    dongle_bytes: bytes,
    inverter_bytes: bytes,
) -> tuple[dict[int, int], dict[int, int], dict[int, int]]:
    """Read input, hold (plus optional 7-day), and optional battery register banks."""
    input_regs = await read_register_range(
        transport,
        DeviceFunction.READ_INPUT,
        0,
        args.input_end,
        dongle_serial=dongle_bytes,
        inverter_serial=inverter_bytes,
        block_size=args.block_size,
        timeout=args.timeout,
    )
    hold_regs = await read_register_range(
        transport,
        DeviceFunction.READ_HOLD,
        0,
        args.hold_end,
        dongle_serial=dongle_bytes,
        inverter_serial=inverter_bytes,
        block_size=args.block_size,
        timeout=args.timeout,
    )
    if args.include_7day:
        hold_7day = await read_register_range(
            transport,
            DeviceFunction.READ_HOLD,
            SCHEDULE_7DAY_HOLD_START,
            SCHEDULE_7DAY_HOLD_END,
            dongle_serial=dongle_bytes,
            inverter_serial=inverter_bytes,
            block_size=args.block_size,
            timeout=args.timeout,
        )
        hold_regs.update(hold_7day)

    battery_regs: dict[int, int] = {}
    if args.include_battery:
        battery_regs = await read_register_range(
            transport,
            DeviceFunction.READ_INPUT,
            BATTERY_INFO_START_REGISTER,
            BATTERY_INFO_START_REGISTER + BATTERY_INFO_REGISTER_COUNT,
            dongle_serial=dongle_bytes,
            inverter_serial=inverter_bytes,
            block_size=args.block_size,
            timeout=args.timeout,
        )
    return input_regs, hold_regs, battery_regs


async def run_cli(
    args: argparse.Namespace,
    *,
    input_fn: Callable[[str], str] = input,
) -> int:
    """Execute the register dump or interactive diff workflow and write formatted output."""
    probe_result: ProbeResult | None = None
    dongle_serial: str | None = args.dongle_serial
    inverter_serial: str | None = args.inverter_serial

    if dongle_serial is None or inverter_serial is None:
        probe_result = await _auto_probe(args)
        if probe_result is not None and probe_result.ok:
            if dongle_serial is None:
                dongle_serial = probe_result.dongle_serial
            if inverter_serial is None:
                inverter_serial = probe_result.inverter_serial

    try:
        transport, host_label = _create_transport(args)
    except ValueError as err:
        print(f"Error: {err}", file=sys.stderr)
        return 2

    dongle_fallback = (
        b"MODBUSTCP0"
        if args.mode == "modbus-tcp"
        else b"MODBUSRTU0"
        if args.mode == "modbus-rtu"
        else _PLACEHOLDER_SERIAL
    )
    dongle_bytes = _serial_to_bytes(dongle_serial, fallback=dongle_fallback)
    inverter_bytes = _serial_to_bytes(inverter_serial, fallback=_PLACEHOLDER_SERIAL)

    try:
        await transport.connect()
    except TransportError as err:
        print(f"Connection error: {err}", file=sys.stderr)
        return 1

    try:
        if isinstance(transport, ServerTransport):
            await _wait_for_server_client(transport, timeout=args.timeout)

        redact = not args.no_redact
        if args.diff:
            before_in, before_hold, _ = await _snapshot(
                transport,
                args,
                dongle_bytes=dongle_bytes,
                inverter_bytes=inverter_bytes,
            )
            await asyncio.to_thread(
                input_fn,
                "Before snapshot captured. Change one setting on the inverter/app, then press Enter...",
            )
            after_in, after_hold, _ = await _snapshot(
                transport,
                args,
                dongle_bytes=dongle_bytes,
                inverter_bytes=inverter_bytes,
            )
            diff_payload: dict[str, Any] = {
                "tool_version": _tool_version(),
                "mode": args.mode,
                "host": host_label,
                "dongle_serial": dongle_serial,
                "inverter_serial": inverter_serial,
                "inverter_model": decode_model(after_hold or before_hold),
                "firmware_version": decode_firmware_version(after_hold or before_hold),
                "diff": {
                    "input": compute_register_diff(before_in, after_in),
                    "hold": compute_register_diff(before_hold, after_hold),
                },
                "probe": asdict(probe_result) if probe_result is not None else None,
            }
            if redact:
                diff_payload = redact_dump(diff_payload)
            output_text = (
                format_diff_markdown(diff_payload)
                if args.output_format == "markdown"
                else json.dumps(diff_payload, indent=2)
            )
        else:
            input_regs, hold_regs, battery_regs = await _snapshot(
                transport,
                args,
                dongle_bytes=dongle_bytes,
                inverter_bytes=inverter_bytes,
            )
            payload = build_dump_payload(
                mode=args.mode,
                host=host_label,
                dongle_serial=dongle_serial,
                inverter_serial=inverter_serial,
                input_regs=input_regs,
                hold_regs=hold_regs,
                battery_regs=battery_regs,
                probe=probe_result,
                redact=redact,
            )
            output_text = (
                format_markdown(payload)
                if args.output_format == "markdown"
                else json.dumps(payload, indent=2)
            )
    finally:
        await transport.close()

    if args.output is not None:
        args.output.write_text(output_text + "\n", encoding="utf-8")
    else:
        print(output_text)
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point for the ``luxmodbus-dump`` console script."""
    parser = build_parser()
    args = parser.parse_args(argv)
    return asyncio.run(run_cli(args))
