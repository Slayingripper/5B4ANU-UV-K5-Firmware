#!/usr/bin/env python3
"""Headless smoke test for the UV-K5 emulator core.

Run with:
    emulator/.venv/bin/python emulator/smoke_test.py
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from uvk5_emu import UVK5Emulator, find_default_firmware  # noqa: E402


def tap(emu: UVK5Emulator, key: str, hold: int = 6, after: int = 8) -> None:
    emu.press_key(key)
    emu.run_ticks(hold)
    emu.release_key(key)
    emu.run_ticks(after)


def main() -> int:
    repo_root = HERE.parent
    firmware = find_default_firmware(repo_root)
    if firmware is None:
        print("FAIL: no firmware .bin found; run emulator/build.sh first", file=sys.stderr)
        return 1
    print(f"Using firmware: {firmware}")

    with tempfile.TemporaryDirectory() as tmp:
        eeprom_path = Path(tmp) / "eeprom.bin"
        emu = UVK5Emulator(firmware, eeprom_path, persist_eeprom=False)

        # 1. Boot past the 2.5s power-on screen (tick 0..260)
        emu.run_ticks(260)
        uart = emu.uart_text()
        assert "UV-K5 Firmware" in uart, f"unexpected UART banner: {uart!r}"
        assert emu.read_symbol("boot_counter_10ms", 1) == 0, "boot wait did not finish"
        assert emu.read_symbol("gScreenToDisplay", 1) == 0, "not on main screen after boot"
        fb = emu.read_ram(emu.symbols["gFrameBuffer"], 7 * 128)
        assert any(fb), "main screen framebuffer is empty"
        assert bytes(emu.lcd.ddram[1][4:132]) == fb[:128], "LCD page 1 != framebuffer line 0"
        print("PASS: boot, UART banner, main screen rendered on LCD")

        with tempfile.TemporaryDirectory() as shots:
            shot = Path(shots) / "main.png"
            emu.save_screenshot(shot, scale=2)
            assert shot.exists() and shot.stat().st_size > 1000, "screenshot failed"
        print("PASS: screenshot export")

        # 2. EEPROM calibration was read correctly through the bit-banged I2C bus
        assert emu.eeprom.data[0x1F40:0x1F4C].hex() == "0505ee065407a007ec07fc08"
        assert emu.read_symbol("gBatteryDisplayLevel", 1) >= 5, "battery level not usable"
        print("PASS: bit-banged I2C EEPROM and ADC battery reading")

        # 3. Menu navigation with debounced key presses
        tap(emu, "MENU")
        assert emu.read_symbol("gScreenToDisplay", 1) == 1, "MENU did not open the menu"
        before = emu.read_ram(emu.symbols["gFrameBuffer"], 7 * 128)
        tap(emu, "DOWN")
        after = emu.read_ram(emu.symbols["gFrameBuffer"], 7 * 128)
        assert before != after, "DOWN did not move the menu selection"
        tap(emu, "UP")
        restored = emu.read_ram(emu.symbols["gFrameBuffer"], 7 * 128)
        assert restored == before, "UP did not return to the first menu item"
        tap(emu, "EXIT")
        assert emu.read_symbol("gScreenToDisplay", 1) == 0, "EXIT did not return to main"
        print("PASS: menu open / cursor up & down / exit")

        # 4. PTT transmit / receive state
        emu.press_key("PTT")
        emu.run_ticks(8)
        assert emu.read_symbol("gPttIsPressed", 1) == 1, "PTT not detected"
        assert emu.read_symbol("gCurrentFunction", 1) == 1, "not in transmit function"
        emu.release_key("PTT")
        emu.run_ticks(10)
        assert emu.read_symbol("gPttIsPressed", 1) == 0, "PTT release not detected"
        assert emu.read_symbol("gCurrentFunction", 1) == 0, "did not return to foreground"
        print("PASS: PTT press/release and TX state")

        # 5. Reload firmware from disk + reset, then key press skips boot screen
        emu.reset(reload_firmware=True)
        emu.run_ticks(80)
        assert emu.read_symbol("boot_counter_10ms", 1) > 0, "boot screen ended too early"
        emu.press_key("UP")
        emu.run_ticks(4)
        assert emu.read_symbol("boot_counter_10ms", 1) == 0, "key did not cancel boot screen"
        emu.release_key("UP")
        emu.run_ticks(30)
        assert emu.read_symbol("gScreenToDisplay", 1) == 0
        assert any(emu.read_ram(emu.symbols["gFrameBuffer"], 7 * 128))
        print("PASS: boot screen skipped by a key press")

    print(f"All smoke tests passed in {emu.run_time:.2f}s total emulation wall time.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
