"""Tests for luxmodbus.cli (register dump, redaction, diff, and formatting)."""

from __future__ import annotations

import asyncio
import json
import struct
from pathlib import Path

from luxmodbus.cli import (
    REDACTED,
    build_dump_payload,
    build_parser,
    compute_register_diff,
    format_diff_markdown,
    format_markdown,
    read_register_range,
    redact_dump,
    run_cli,
)
from luxmodbus.probe import ProbeResult
from luxmodbus.protocol import DataFrame, DeviceFunction, Frame, TcpFunction, extract_frames
from luxmodbus.transport import ModbusTcpTransport

DONGLE_SERIAL = b"BA12345678"
INVERTER_SERIAL = b"1234567890"


def _pack_ascii_words(text: str) -> list[int]:
    """Pack an ASCII string (padded to even length) into little-endian 16-bit words."""
    raw = text.encode("ascii")
    if len(raw) % 2:
        raw += b"\x00"
    return [struct.unpack_from("<H", raw, i)[0] for i in range(0, len(raw), 2)]


def _sample_banks() -> tuple[dict[int, int], dict[int, int], dict[int, int]]:
    """Build realistic input, hold, and battery register dictionaries for tests."""
    in_regs: dict[int, int] = {0: 0, 1: 3500, 999: 4242}  # 999 is unmapped -> triggers discovery
    for idx, word in enumerate(_pack_ascii_words("1234567890")):
        in_regs[115 + idx] = word

    hold_regs: dict[int, int] = {
        7: struct.unpack("<H", b"EA")[0],
        8: struct.unpack("<H", b"AB")[0],
        9: 0x1000,
        10: 0x0010,
        21: 0x00FF,
    }

    bat_regs: dict[int, int] = {
        5000 + 8: 5300,  # 53.00V
        5000 + 10: (98 << 8) | 85,  # SOH 98%, SOC 85%
    }
    bat_serial_raw = b"BAT001SERIAL".ljust(14, b"\x00")
    for idx in range(7):
        bat_regs[5000 + 19 + idx] = struct.unpack_from("<H", bat_serial_raw, idx * 2)[0]

    return in_regs, hold_regs, bat_regs


# --- Diff computation --------------------------------------------------------


def test_compute_register_diff_formats_dec_hex_bin_and_bits() -> None:
    before = {10: 0x0001, 21: 0x0005, 30: 100}
    after = {10: 0x0001, 21: 0x000D, 30: 100, 40: 0x8000}

    changes = compute_register_diff(before, after)
    assert len(changes) == 2

    reg21 = changes[0]
    assert reg21["address"] == 21
    assert reg21["before"] == 0x0005
    assert reg21["after"] == 0x000D
    assert reg21["before_hex"] == "0x0005"
    assert reg21["after_hex"] == "0x000D"
    assert reg21["before_bin"] == "0b0000000000000101"
    assert reg21["after_bin"] == "0b0000000000001101"
    assert reg21["changed_bits"] == [3]

    reg40 = changes[1]
    assert reg40["address"] == 40
    assert reg40["before"] is None
    assert reg40["after"] == 0x8000
    assert reg40["after_hex"] == "0x8000"
    assert reg40["changed_bits"] == []


# --- Redaction & payload assembly --------------------------------------------


def test_build_dump_payload_redacts_by_default() -> None:
    in_regs, hold_regs, bat_regs = _sample_banks()
    probe = ProbeResult(
        ok=True,
        dongle_serial="BA12345678",
        inverter_serial="1234567890",
        model="LXP-LB-EU 7K",
        firmware_version="EAAB-1010",
        protocol_version=2,
    )
    payload = build_dump_payload(
        mode="client",
        host="192.168.1.50",
        dongle_serial="BA12345678",
        inverter_serial="1234567890",
        input_regs=in_regs,
        hold_regs=hold_regs,
        battery_regs=bat_regs,
        probe=probe,
        redact=True,
    )

    assert payload["host"] == REDACTED
    assert payload["dongle_serial"] == REDACTED
    assert payload["inverter_serial"] == REDACTED
    assert payload["probe"]["dongle_serial"] == REDACTED
    assert payload["probe"]["inverter_serial"] == REDACTED
    assert payload["decoded"]["input"]["serial_number"] == REDACTED
    assert list(payload["decoded"]["battery"].keys()) == [REDACTED]
    assert payload["registers"]["input"]["115"] == REDACTED
    assert payload["registers"]["battery"]["5019"] == REDACTED
    assert payload["inverter_model"] == "LXP-LB-EU 7K"
    assert payload["firmware_version"] == "EAAB-1010"
    assert payload["discovery"]["unknown_count"] >= 1


def test_build_dump_payload_no_redact_preserves_values() -> None:
    in_regs, hold_regs, bat_regs = _sample_banks()
    payload = build_dump_payload(
        mode="modbus-tcp",
        host="192.168.1.50",
        dongle_serial="BA12345678",
        inverter_serial="1234567890",
        input_regs=in_regs,
        hold_regs=hold_regs,
        battery_regs=bat_regs,
        redact=False,
    )
    assert payload["host"] == "192.168.1.50"
    assert payload["dongle_serial"] == "BA12345678"
    assert payload["inverter_serial"] == "1234567890"
    assert payload["decoded"]["input"]["serial_number"] == "1234567890"
    assert "BAT001SERIAL" in payload["decoded"]["battery"]


def test_build_dump_payload_omits_mirrored_input_bank_200_from_decoded() -> None:
    in_regs, hold_regs, bat_regs = _sample_banks()
    mirrored = {addr: 0 for addr in range(200, 240)}
    mirrored.update({220: 50, 221: 90, 222: 500, 223: 540})
    in_regs.update(mirrored)
    hold_regs.update(mirrored)

    payload = build_dump_payload(
        mode="client",
        host="192.168.1.50",
        dongle_serial="BA12345678",
        inverter_serial="1234567890",
        input_regs=in_regs,
        hold_regs=hold_regs,
        battery_regs=bat_regs,
        redact=False,
    )
    # Decoded output drops mirrored hold settings so they don't appear as pv4-pv6.
    assert "pv4_power" not in payload["decoded"]["input"]
    assert "pv5_power" not in payload["decoded"]["input"]
    assert "pv6_power" not in payload["decoded"]["input"]
    # Raw diagnostic dump preserves the raw registers for troubleshooting.
    assert payload["registers"]["input"]["220"] == 50


def test_redact_dump_multiple_batteries_uses_distinct_keys() -> None:
    payload = {
        "host": "10.0.0.5",
        "decoded": {
            "input": {},
            "battery": {"BAT_A": {"soc": 80}, "BAT_B": {"soc": 90}},
        },
        "registers": {"input": {}, "hold": {}, "battery": {}},
    }
    redacted = redact_dump(payload)
    assert list(redacted["decoded"]["battery"].keys()) == [f"{REDACTED} (1)", f"{REDACTED} (2)"]


# --- Markdown formatting -----------------------------------------------------


def test_format_markdown_has_collapsible_details() -> None:
    in_regs, hold_regs, bat_regs = _sample_banks()
    payload = build_dump_payload(
        mode="modbus-tcp",
        host="192.168.1.50",
        dongle_serial=None,
        inverter_serial="1234567890",
        input_regs=in_regs,
        hold_regs=hold_regs,
        battery_regs=bat_regs,
        probe=ProbeResult(ok=True, inverter_serial="1234567890"),
        redact=True,
    )
    md = format_markdown(payload)
    assert "## LuxPower Register Dump" in md
    assert "<details>" in md
    assert "<summary>Decoded Registers</summary>" in md
    assert "<summary>Raw Registers</summary>" in md
    assert "<summary>Probe Result</summary>" in md
    assert "192.168.1.50" not in md
    assert "1234567890" not in md


def test_format_diff_markdown_renders_table() -> None:
    diff_payload = {
        "tool_version": "0.3.1",
        "mode": "modbus-tcp",
        "inverter_model": "LXP-LB-EU 7K",
        "firmware_version": "EAAB-1010",
        "diff": {
            "hold": compute_register_diff({21: 0x0001}, {21: 0x0005}),
            "input": [],
        },
    }
    md = format_diff_markdown(diff_payload)
    assert "## LuxPower Register Diff" in md
    assert "<details open>" in md
    assert "`0x0001`" in md
    assert "`0x0005`" in md
    assert "0b0000000000000101" in md
    assert "| `21` |" in md


# --- Block-size fallback & end-to-end CLI ------------------------------------


async def test_read_register_range_falls_back_to_smaller_blocks() -> None:
    """Server ignores reads > 4 registers so range reader must halve block size."""
    hold_regs = {i: i * 10 for i in range(10)}
    requested_counts: list[int] = []

    async def _handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Respond only when count <= 4; silently drop larger blocks to force timeout fallback."""
        try:
            while True:
                header = await reader.readexactly(6)
                tx_id, proto_id, length = struct.unpack(">HHH", header)
                body = await reader.readexactly(length)
                unit_id = body[0]
                func, start, count = struct.unpack(">BHH", body[1:6])
                requested_counts.append(count)
                if count > 4:
                    continue  # trigger client timeout
                words = [hold_regs.get(start + i, 0) for i in range(count)]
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
    transport = ModbusTcpTransport("127.0.0.1", port, backoff_initial=30)
    try:
        await transport.connect()
        got = await read_register_range(
            transport,
            DeviceFunction.READ_HOLD,
            0,
            10,
            dongle_serial=b"MODBUSTCP0",
            inverter_serial=INVERTER_SERIAL,
            block_size=8,
            timeout=0.1,
        )
        assert got == hold_regs
        assert 8 in requested_counts
        assert 4 in requested_counts
    finally:
        await transport.close()
        server.close()
        await server.wait_closed()


async def test_run_cli_modbus_tcp_json_and_diff(tmp_path: Path) -> None:
    in_regs, hold_regs, bat_regs = _sample_banks()
    hold_regs[500] = 0x0600  # 7-day schedule sample

    async def _handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Serve Modbus TCP reads across input, hold, 7-day, and battery ranges."""
        try:
            while True:
                header = await reader.readexactly(6)
                tx_id, proto_id, length = struct.unpack(">HHH", header)
                body = await reader.readexactly(length)
                unit_id = body[0]
                func, start, count = struct.unpack(">BHH", body[1:6])
                if func == DeviceFunction.READ_INPUT:
                    source = bat_regs if start >= 5000 else in_regs
                else:
                    source = hold_regs
                words = [source.get(start + i, 0) for i in range(count)]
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
        out_json = tmp_path / "dump.json"
        parser = build_parser()
        args = parser.parse_args(
            [
                "--mode",
                "modbus-tcp",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--input-end",
                "120",
                "--hold-end",
                "30",
                "--include-7day",
                "--include-battery",
                "--timeout",
                "1.0",
                "--output",
                str(out_json),
            ]
        )
        rc = await run_cli(args)
        assert rc == 0
        data = json.loads(out_json.read_text(encoding="utf-8"))
        assert data["mode"] == "modbus-tcp"
        assert data["host"] == REDACTED
        assert data["inverter_serial"] == REDACTED
        assert data["inverter_model"] == "LXP-LB-EU 7K"
        assert data["firmware_version"] == "EAAB-1010"
        assert data["registers"]["hold"]["500"] == 0x0600
        assert REDACTED in data["decoded"]["battery"]

        # Interactive --diff mode
        out_diff = tmp_path / "diff.json"
        diff_args = parser.parse_args(
            [
                "--mode",
                "modbus-tcp",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--input-end",
                "10",
                "--hold-end",
                "30",
                "--timeout",
                "1.0",
                "--diff",
                "--output",
                str(out_diff),
            ]
        )

        def _mutate_between_snapshots(_prompt: str) -> str:
            """Flip bit 4 of hold register 21 when prompted."""
            hold_regs[21] ^= 1 << 4
            return ""

        rc_diff = await run_cli(diff_args, input_fn=_mutate_between_snapshots)
        assert rc_diff == 0
        diff_data = json.loads(out_diff.read_text(encoding="utf-8"))
        assert diff_data["diff"]["input"] == []
        assert len(diff_data["diff"]["hold"]) == 1
        assert diff_data["diff"]["hold"][0]["address"] == 21
        assert diff_data["diff"]["hold"][0]["changed_bits"] == [4]
    finally:
        server.close()
        await server.wait_closed()


async def test_run_cli_client_mode_auto_probe_markdown(tmp_path: Path) -> None:
    in_regs, hold_regs, _ = _sample_banks()

    async def _handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Serve LuxPower protocol frames for auto-probe and dump."""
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
        out_md = tmp_path / "dump.md"
        args = build_parser().parse_args(
            [
                "--mode",
                "client",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--input-end",
                "10",
                "--hold-end",
                "15",
                "--timeout",
                "1.0",
                "--format",
                "markdown",
                "--output",
                str(out_md),
            ]
        )
        rc = await run_cli(args)
        assert rc == 0
        md = out_md.read_text(encoding="utf-8")
        assert "## LuxPower Register Dump" in md
        assert "LXP-LB-EU 7K" in md
        assert "EAAB-1010" in md
        assert "BA12345678" not in md
        assert "1234567890" not in md
    finally:
        server.close()
        await server.wait_closed()
