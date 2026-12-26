#!/usr/bin/env python3
"""Capture screenshots of the APRS mailbox/map UI in the emulator.

Run with:
    emulator/.venv/bin/python emulator/aprs_screenshots.py

Outputs (in ../screenshots/ relative to repository root):
  aprs_decode_overlay.png  main screen with decode overlay box (+mail icon)
  aprs_map_viewer.png      RxMsg viewer: Cyprus map + position marker
  aprs_text_viewer.png     RxMsg viewer: text-only packet layout
"""
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
ROOT = HERE.parent
OUT = ROOT / 'screenshots'
OUT.mkdir(exist_ok=True)

import aprs_codec as ac  # noqa: E402
from uvk5_emu import UVK5Emulator, find_default_firmware  # noqa: E402


def tap(emu, key, hold=5, after=6):
    emu.press_key(key)
    emu.run_ticks(hold)
    emu.release_key(key)
    emu.run_ticks(after)


def inject(emu, frame):
    emu.inject_fsk_capture(ac.frame_to_hdlc_capture(frame, lead_flags=8, tail_flags=3))
    emu.run_ticks(20)


def main():
    firmware = find_default_firmware(ROOT)
    if firmware is None:
        print("FAIL: no firmware .bin found", file=sys.stderr)
        raise SystemExit(1)
    print(f"Using firmware: {firmware}")

    emu = UVK5Emulator(firmware, None, persist_eeprom=False)
    ac.patch_aprs_eeprom(emu.eeprom.data, on=True, call="TEST", ssid=7,
                         lat=40.7128, lon=-74.006, comment="UV-K5 APRS", interval=0)
    emu.run_ticks(330)

    # 1) Position packet at home coordinates (inside Cyprus bounds)
    inject(emu, ac.build_ax25_ui(
        "5B4ANU", "!3509.70N/03323.32E>UV-K5 APRS test", src_ssid=5))
    emu.save_screenshot(OUT / 'aprs_decode_overlay.png', scale=3)
    print("saved aprs_decode_overlay.png")

    # 2) Status packet (newest in mailbox -> text layout)
    inject(emu, ac.build_ax25_ui(
        "TEST", ">STATUS PACKET TEXT", src_ssid=7, dest="APRS"))
    emu.run_ticks(10)

    # Open viewer: MENU -> RxMsg (index 7) -> MENU
    tap(emu, "MENU")
    for _ in range(7):
        tap(emu, "DOWN")
    tap(emu, "MENU")
    emu.run_ticks(20)
    emu.save_screenshot(OUT / 'aprs_text_viewer.png', scale=3)
    print("saved aprs_text_viewer.png")

    # Page UP to the older position packet -> Cyprus map + marker
    tap(emu, "UP")
    emu.run_ticks(15)
    emu.save_screenshot(OUT / 'aprs_map_viewer.png', scale=3)
    print("saved aprs_map_viewer.png")

    tap(emu, "EXIT")
    emu.run_ticks(10)
    print("done")


if __name__ == '__main__':
    main()
