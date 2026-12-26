#!/usr/bin/env python3
"""Entry point: launch the UV-K5 emulator GUI or run headless."""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

from uvk5_emu import (
    UVK5Emulator,
    find_default_firmware,
    make_default_eeprom,
)
from aprs_codec import patch_aprs_eeprom

EMU_DIR = Path(__file__).resolve().parent
REPO_ROOT = EMU_DIR.parent


def build_firmware() -> bool:
    script = EMU_DIR / "build.sh"
    if not script.exists():
        print(f"build script not found: {script}", file=sys.stderr)
        return False
    result = subprocess.run(["bash", str(script)])
    return result.returncode == 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="GUI emulator for Quansheng UV-K5 firmware")
    parser.add_argument("--firmware", help="firmware .bin (default: auto-detect f4hwn.bin / firmware.bin)")
    parser.add_argument("--eeprom", help="EEPROM image to load/save (default: emulator/eeprom.bin)")
    parser.add_argument("--battery", type=float, default=8.2, help="battery voltage shown to firmware (default 8.2 V)")
    parser.add_argument("--build", action="store_true", help="build the firmware before starting")
    parser.add_argument("--fresh-eeprom", action="store_true",
                        help="start with a generated default EEPROM, ignoring an existing file")
    parser.add_argument("--headless", action="store_true", help="run without GUI")
    parser.add_argument("--ticks", type=int, default=350,
                        help="number of 10ms ticks to run in headless mode (default 350 = 3.5s)")
    parser.add_argument("--screenshot", help="save LCD screenshot after headless run")
    parser.add_argument("--aprs-loopback", action="store_true",
                        help="feed the radio's own APRS transmission back into its FSK receiver")
    parser.add_argument("--aprs-on", action="store_true",
                        help="enable APRS RX/auto-beacon in the EEPROM configuration")
    parser.add_argument("--aprs-call", help="set APRS callsign (1-6 letters/digits)")
    parser.add_argument("--aprs-ssid", type=int, help="set APRS SSID (0-15)")
    parser.add_argument("--aprs-interval", type=int, help="set APRS beacon interval in minutes (0=off)")
    parser.add_argument("--aprs-lat", type=float, help="set APRS beacon latitude in decimal degrees")
    parser.add_argument("--aprs-lon", type=float, help="set APRS beacon longitude in decimal degrees")
    parser.add_argument("--aprs-comment", help="set APRS beacon comment (up to 21 chars)")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    if args.build:
        if not build_firmware():
            print("Firmware build failed.", file=sys.stderr)
            return 1

    if args.firmware:
        firmware = Path(args.firmware).expanduser().resolve()
    else:
        firmware = find_default_firmware(REPO_ROOT)
        if firmware is None:
            print("No firmware .bin found in repo root. Building it first...")
            if not build_firmware():
                print("Could not build firmware; run emulator/build.sh first.", file=sys.stderr)
                return 1
            firmware = find_default_firmware(REPO_ROOT)
        if firmware is None:
            print("Firmware build finished but no f4hwn.bin/firmware.bin was produced.",
                  file=sys.stderr)
            return 1

    if not firmware.exists():
        print(f"Firmware not found: {firmware}", file=sys.stderr)
        return 1

    eeprom = Path(args.eeprom).expanduser().resolve() if args.eeprom else (EMU_DIR / "eeprom.bin")
    if args.fresh_eeprom:
        eeprom.parent.mkdir(parents=True, exist_ok=True)
        eeprom.write_bytes(make_default_eeprom())

    emu = UVK5Emulator(firmware, eeprom, battery_voltage=args.battery,
                       aprs_loopback=args.aprs_loopback)

    if patch_aprs_eeprom(
        emu.eeprom.data,
        on=True if args.aprs_on else None,
        call=args.aprs_call,
        ssid=args.aprs_ssid,
        interval=args.aprs_interval,
        lat=args.aprs_lat,
        lon=args.aprs_lon,
        comment=args.aprs_comment,
    ):
        emu.eeprom.dirty = True

    if args.headless:
        try:
            emu.run_ticks(args.ticks)
            print(f"Ran {emu.tick_count} ticks ({emu.emulated_seconds:.2f}s emulated, "
                  f"{emu.run_time:.2f}s wall)")
            print(f"Firmware: {firmware}")
            print(f"EEPROM: {eeprom}")
            uart = emu.uart_text()
            if uart:
                print("UART output:")
                print(uart, end="" if uart.endswith("\n") else "\n")
            if args.screenshot:
                out = Path(args.screenshot).expanduser()
                out.parent.mkdir(parents=True, exist_ok=True)
                emu.save_screenshot(out, scale=4)
                print(f"Screenshot saved: {out}")
        finally:
            emu.close()
        return 0

    # GUI mode
    try:
        import pygame  # noqa: F401
    except ImportError:
        print("pygame is not installed. Run emulator/run.sh or install requirements.txt.",
              file=sys.stderr)
        return 1

    from gui import run_gui

    try:
        run_gui(emu)
    finally:
        emu.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
