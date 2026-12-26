#!/usr/bin/env python3
"""Headless APRS encode/decode regression tests for the emulator + firmware.

Run with:
    emulator/.venv/bin/python emulator/aprs_test.py
"""

from __future__ import annotations

import struct
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import aprs_codec as ac  # noqa: E402
from uvk5_emu import UVK5Emulator, find_default_firmware  # noqa: E402


def tap(emu: UVK5Emulator, key: str, hold: int = 5, after: int = 6) -> None:
    emu.press_key(key)
    emu.run_ticks(hold)
    emu.release_key(key)
    emu.run_ticks(after)


def read_display(emu: UVK5Emulator) -> str:
    data = emu.read_ram(emu.symbols["gAPRS_RxDisplay"], 44)
    return data.split(b"\0", 1)[0].decode("ascii", "replace")


def boot_with_settings(settings: dict, *, loopback: bool = False) -> UVK5Emulator:
    emu = UVK5Emulator(firmware, None, persist_eeprom=False, aprs_loopback=loopback)
    ac.patch_aprs_eeprom(emu.eeprom.data, **settings)
    emu.run_ticks(330)  # power-on screen + at least one 500ms slice to arm RX
    return emu


def inject_ax25(emu: UVK5Emulator, info: str, src: str = "K1ABC", ssid: int = 9,
                dest: str = "APRS") -> None:
    frame = ac.build_ax25_ui(src, info, src_ssid=ssid, dest=dest)
    capture = ac.frame_to_hdlc_capture(frame, lead_flags=8, tail_flags=3)
    emu.inject_fsk_capture(capture)
    emu.run_ticks(15)


firmware = find_default_firmware(HERE.parent)
if firmware is None:
    print("FAIL: no firmware .bin found; run emulator/build.sh first", file=sys.stderr)
    raise SystemExit(1)
print(f"Using firmware: {firmware}")

# ---------------------------------------------------------------------------
# 0. Codec self-test
# ---------------------------------------------------------------------------
frame = ac.build_ax25_ui("TEST", "!4042.76N/07400.36W>UV-K5 APRS", src_ssid=7)
cap = ac.frame_to_hdlc_capture(frame)
dec = ac.decode_hdlc_capture(cap)
assert dec == frame
parsed = ac.parse_ax25(dec)
assert parsed["src"][0] == "TEST" and parsed["src"][1] == 7
assert parsed["dest"][0] == "APZUVK"
assert parsed["info"] == b"!4042.76N/07400.36W>UV-K5 APRS"
print("PASS: reference AX.25/HDLC codec round-trip")

# ---------------------------------------------------------------------------
# 1. Configure APRS entirely through the firmware menu, then transmit a beacon
# ---------------------------------------------------------------------------
with tempfile.TemporaryDirectory() as td:
    ee = Path(td) / "ee.bin"
    emu = UVK5Emulator(firmware, ee, persist_eeprom=False)
    emu.run_ticks(260)
    assert emu.read_symbol("gScreenToDisplay", 1) == 0

    tap(emu, "MENU")                      # open menu (item 0 = APRS)
    assert emu.read_symbol("gMenuCursor", 1) == 0
    tap(emu, "MENU")                      # enter APRS submenu
    tap(emu, "UP")                        # OFF -> ON
    tap(emu, "MENU")                      # accept setting
    assert emu.eeprom.data[0x0E28 + 1] == 1

    for _ in range(2):
        tap(emu, "DOWN")                  # -> Call
    assert emu.read_symbol("gMenuCursor", 1) == 2
    tap(emu, "MENU"); tap(emu, "MENU")    # enter submenu, start edit
    for k in "29142829":                  # T E S T (two-digit codes)
        tap(emu, k)
    tap(emu, "MENU")                      # save
    assert bytes(emu.eeprom.data[0x0E28 + 4:0x0E28 + 10]) == b"TEST  "

    tap(emu, "DOWN")                      # -> SSID
    tap(emu, "MENU")
    for _ in range(7):
        tap(emu, "UP")
    tap(emu, "MENU")
    assert emu.eeprom.data[0x0E28 + 3] == 7

    tap(emu, "DOWN")                      # -> Loc
    tap(emu, "MENU"); tap(emu, "MENU")
    for k in ac.encode_loc_code(40.7128, -74.006):
        tap(emu, k)
    tap(emu, "MENU")
    lat_stored = struct.unpack_from("<i", emu.eeprom.data, 0x0E28 + 10)[0]
    lon_stored = struct.unpack_from("<i", emu.eeprom.data, 0x0E28 + 14)[0]
    assert lat_stored == 40712800 and lon_stored == -74006000, (lat_stored, lon_stored)

    tap(emu, "DOWN")                      # -> Cmnt
    tap(emu, "MENU"); tap(emu, "MENU")
    # "TEST APRS" -> 29 14 28 29 36 10 25 27 28
    for k in "291428293610252728":
        tap(emu, k)
    tap(emu, "MENU")
    comment_stored = (bytes(emu.eeprom.data[0x0E28 + 18:0x0E28 + 24]) +
                      bytes(emu.eeprom.data[0x0F20:0x0F20 + 15]))
    assert comment_stored == b"TEST APRS".ljust(21), comment_stored

    tap(emu, "DOWN")                      # -> BEACON
    assert emu.read_symbol("gMenuCursor", 1) == 6
    tap(emu, "MENU", hold=8, after=150)   # one-shot beacon (blocks while transmitting)
    emu.release_key("MENU")
    emu.run_ticks(4)
    words = emu.bk4819.last_tone_words
    assert words, "beacon did not drive the BK4819 tone generator"
    assert set(words) <= {ac.MARK_TONE_WORD, ac.SPACE_TONE_WORD}, \
        f"TX used non-Bell-202 tones: {sorted(set(words))}"
    assert ac.MARK_TONE_WORD in words and ac.SPACE_TONE_WORD in words
    # Verify the register words really are 1200 Hz and 2200 Hz
    assert ((1200 * 1353245 + (1 << 16)) >> 17) == ac.MARK_TONE_WORD
    assert ((2200 * 1353245 + (1 << 16)) >> 17) == ac.SPACE_TONE_WORD
    decoded = ac.decode_hdlc_capture(ac.tone_words_to_capture(words))
    assert decoded is not None, "emulator-captured Bell 202 bitstream has bad HDLC/FCS"
    pkt = ac.parse_ax25(decoded)
    assert pkt["dest"] == ("APZUVK", 0, False), pkt["dest"]
    assert pkt["src"] == ("TEST", 7, False), pkt["src"]
    assert pkt["path"] == [("WIDE1", 1, False), ("WIDE2", 1, False)], pkt["path"]
    assert pkt["control"] == 0x03 and pkt["pid"] == 0xF0
    assert pkt["info"] == b"!4042.76N/07400.36W>TEST APRS", pkt["info"]
    assert emu.read_symbol("gCurrentFunction", 1) == 0
    print("PASS: menu configuration, EEPROM save, Bell 202 tone TX frame + FCS")

# ---------------------------------------------------------------------------
# 2. Receive / decode standard Bell 202 APRS positions, status and compressed
#    positions through the emulated BK4819 FSK receiver
# ---------------------------------------------------------------------------
settings = dict(on=True, call="TEST", ssid=7, lat=40.7128, lon=-74.006,
                comment="UV-K5 APRS", interval=0)
emu = boot_with_settings(settings)
assert emu.bk4819.regs[0x58] & 1 and emu.bk4819.regs[0x59] & 0x1000
assert emu.bk4819.regs[0x70] == 0x80E0
assert emu.bk4819.regs[0x3F] & 0x3002 == 0x3002

inject_ax25(emu, "!3746.50N/12225.20W>Hello from APRS test")
assert read_display(emu) == "K1ABC-9 37.77N 122.42W", read_display(emu)
assert "APRS:K1ABC-9 37.77N 122.42W" in emu.uart_text()
assert emu.bk4819.regs[0x59] & 0x1000 and emu.bk4819.regs[0x70] == 0x80E0

inject_ax25(emu, ">Net control station")
assert read_display(emu) == "K1ABC-9:>Net control station", read_display(emu)

lat, lon = 40.7128, -74.006
y = int((90.0 - lat) * 380926.0)
x = int((lon + 180.0) * 190463.0)
def b91(v: int) -> str:
    out = []
    for _ in range(4):
        out.append(chr(33 + v % 91))
        v //= 91
    return "".join(reversed(out))
inject_ax25(emu, "!" + "/" + b91(y) + b91(x) + ">compressed test", src="N0CMP", ssid=0)
assert read_display(emu) == "N0CMP 40.71N 74.00W", read_display(emu)
print("PASS: RX decode of uncompressed, compressed and status packets")

# ---------------------------------------------------------------------------
# 2b. Regression: a capture must survive the squelch-close REG_70 clobber and
#     decode via the stall fallback (no RX_FINISHED interrupt), as on hardware.
# ---------------------------------------------------------------------------
emu = boot_with_settings(settings)
frame = ac.build_ax25_ui("K1ABC", "!3746.50N/12225.20W>Stall path test", src_ssid=9)
capture = ac.frame_to_hdlc_capture(frame, lead_flags=8, tail_flags=3)
emu.inject_fsk_capture(capture, finish=False)
emu.run_ticks(2)  # let SYNC + FIFO_ALMOST_FULL drain the capture into gHdlcBuf
# Squelch close -> RADIO_SetupRegisters() -> BK4819_SetupSquelch() zeroes REG_70.
emu.bk4819.regs[0x70] = 0
emu.run_ticks(200)  # >= 3 x 500 ms APRS_Task ticks for the stall fallback
assert read_display(emu) == "K1ABC-9 37.77N 122.42W", read_display(emu)
assert "APRS:K1ABC-9 37.77N 122.42W" in emu.uart_text()
assert emu.bk4819.regs[0x59] & 0x1000 and emu.bk4819.regs[0x70] == 0x80E0
print("PASS: RX capture survives squelch-close REG_70 clobber (stall decode)")

# ---------------------------------------------------------------------------
# 3. End-to-end loopback: firmware TX -> emulated receiver -> firmware decode
# ---------------------------------------------------------------------------
emu = boot_with_settings(
    dict(on=True, call="TEST", ssid=7, lat=40.7128, lon=-74.006,
         comment="LOOPBACK", interval=0),
    loopback=True,
)
tap(emu, "MENU")
for _ in range(6):
    tap(emu, "DOWN")
assert emu.read_symbol("gMenuCursor", 1) == 6
emu.press_key("MENU")
emu.run_ticks(20)
emu.release_key("MENU")
emu.run_ticks(220)
words = emu.bk4819.last_tone_words
assert words and set(words) <= {ac.MARK_TONE_WORD, ac.SPACE_TONE_WORD}
decoded = ac.decode_hdlc_capture(ac.tone_words_to_capture(words))
assert decoded is not None
pkt = ac.parse_ax25(decoded)
assert pkt["info"] == b"!4042.76N/07400.36W>LOOPBACK", pkt["info"]
assert read_display(emu) == "TEST-7 40.71N 74.00W", read_display(emu)
assert "APRS:TEST-7 40.71N 74.00W" in emu.uart_text()
print("PASS: TX -> RX loopback end-to-end decode")

# ---------------------------------------------------------------------------
# 4. Safety: an unconfigured callsign (N0CALL) must refuse to transmit
# ---------------------------------------------------------------------------
emu = boot_with_settings(dict(on=True, call="N0CALL", ssid=0, lat=0.0, lon=0.0,
                              comment="UNCONFIGURED", interval=0))
tap(emu, "MENU")
for _ in range(6):
    tap(emu, "DOWN")
emu.press_key("MENU")
emu.run_ticks(15)
emu.release_key("MENU")
emu.run_ticks(30)
assert not emu.bk4819.last_tone_words, "N0CALL should not transmit"
print("PASS: N0CALL callsign blocks beacon transmission")

print("All APRS tests passed.")
