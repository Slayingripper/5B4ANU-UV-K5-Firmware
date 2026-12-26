#!/usr/bin/env python3
"""Reference AX.25/APRS + HDLC helpers used by the emulator APRS tests.

This is intentionally independent from the firmware implementation so tests
can generate on-air captures and verify the firmware's transmitted bitstream.
"""

from __future__ import annotations

from typing import Iterable


def crc16_x25(data: bytes) -> int:
    crc = 0xFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            if crc & 1:
                crc = (crc >> 1) ^ 0x8408
            else:
                crc >>= 1
    return crc


def fcs(data: bytes) -> int:
    return (~crc16_x25(data)) & 0xFFFF


def encode_address(callsign: str, ssid: int = 0, last: bool = False) -> bytes:
    call = callsign.upper()[:6].ljust(6)
    out = bytearray((ord(c) << 1) & 0xFF for c in call)
    out.append(0x60 | ((ssid & 0x0F) << 1) | (1 if last else 0))
    return bytes(out)


def build_ax25_ui(
    src: str,
    info: str | bytes,
    *,
    src_ssid: int = 0,
    dest: str = "APZUVK",
    path: Iterable[tuple[str, int]] = (("WIDE1", 1), ("WIDE2", 1)),
) -> bytes:
    """Return a complete AX.25 UI frame including the two FCS bytes."""
    path_list = list(path)
    addr = bytearray()
    addr += encode_address(dest, 0, last=False)
    addr += encode_address(src, src_ssid, last=(len(path_list) == 0))
    for i, (call, ssid) in enumerate(path_list):
        addr += encode_address(call, ssid, last=(i == len(path_list) - 1))
    frame = bytes(addr) + bytes([0x03, 0xF0])
    if isinstance(info, str):
        info = info.encode("ascii", "replace")
    frame += info
    frame += fcs(frame).to_bytes(2, "little")
    return frame


class _BitWriter:
    def __init__(self) -> None:
        self.out = bytearray()
        self.nbits = 0

    def put_level(self, level: int) -> None:
        if self.nbits % 8 == 0:
            self.out.append(0)
        if level & 1:
            self.out[-1] |= 0x80 >> (self.nbits % 8)
        self.nbits += 1

    def bytes(self) -> bytes:
        return bytes(self.out)


def frame_to_hdlc_capture(frame_with_fcs: bytes, lead_flags: int = 4,
                          tail_flags: int = 2) -> bytes:
    """Convert an AX.25 frame (with FCS) to raw NRZI line-level capture bytes.

    The byte layout matches what the BK4819 FIFO hands to the firmware:
    MSB-first line-level bits per byte, as produced by the chip's FSK engine.
    """
    w = _BitWriter()
    level = 1

    def put_bit(bit: int) -> None:
        nonlocal level
        if bit == 0:
            level ^= 1
        w.put_level(level)

    def put_byte(value: int, stuff: bool, ones: list[int]) -> None:
        for i in range(8):  # AX.25 sends bits LSB first
            bit = (value >> i) & 1
            put_bit(bit)
            if stuff and bit:
                ones[0] += 1
                if ones[0] == 5:
                    put_bit(0)
                    ones[0] = 0
            else:
                ones[0] = 0

    ones = [0]
    for _ in range(lead_flags):
        put_byte(0x7E, False, ones)
    for b in frame_with_fcs:
        put_byte(b, True, ones)
    for _ in range(tail_flags):
        put_byte(0x7E, False, ones)
    data = w.bytes()
    if len(data) & 1:
        data += b"\x00"
    return data


MARK_TONE_WORD = 12389   # 1200 Hz Bell 202 mark
SPACE_TONE_WORD = 22714  # 2200 Hz Bell 202 space


def tone_words_to_capture(words: Iterable[int]) -> bytes:
    """Convert per-bit BK4819 REG_71 tone words (1200/2200 Hz) to RX capture bytes."""
    out = bytearray()
    for i, word in enumerate(words):
        if i % 8 == 0:
            out.append(0)
        level = 1 if word == MARK_TONE_WORD else 0
        if word not in (MARK_TONE_WORD, SPACE_TONE_WORD):
            raise ValueError(f"unexpected tone word {word}")
        if level:
            out[-1] |= 0x80 >> (i % 8)
    if len(out) & 1:
        out.append(0)
    return bytes(out)


def decode_hdlc_capture(capture: bytes) -> bytes | None:
    """Reference decoder: raw line-level capture bytes -> AX.25 frame (with FCS)."""
    bits: list[int] = []
    synced = False
    prev = 0
    ones = 0

    for byte in capture:
        for bit_index in range(8):
            level = (byte >> (7 - bit_index)) & 1
            bit = 1 if level == prev else 0
            prev = level

            if bit:
                ones += 1
                if ones >= 7:
                    synced = False
                    bits = []
                    continue
                if synced:
                    bits.append(1)
                continue

            if ones == 5:  # stuffed zero
                ones = 0
                continue
            if ones == 6:  # closing flag completed
                if synced and len(bits) >= 7:
                    payload = bits[:-7]
                    if len(payload) % 8 == 0:
                        nbytes = len(payload) // 8
                        data = bytearray(nbytes)
                        for idx, b in enumerate(payload):
                            if b:
                                data[idx // 8] |= 1 << (idx & 7)
                        if nbytes >= 18 and fcs(bytes(data[:-2])) == int.from_bytes(data[-2:], "little"):
                            return bytes(data)
                bits = []
                synced = True
                ones = 0
                continue
            if synced:
                bits.append(0)
            ones = 0
    return None


def decode_hdlc_capture_all(capture: bytes) -> list[bytes]:
    """Decode the first valid frame from an HDLC line-level capture."""
    out = decode_hdlc_capture(capture)
    return [out] if out is not None else []


def parse_ax25(frame_with_fcs: bytes) -> dict:
    """Parse addresses/control/PID/info from an AX.25 UI frame with FCS."""
    if len(frame_with_fcs) < 18:
        raise ValueError("frame too short")
    if fcs(frame_with_fcs[:-2]) != int.from_bytes(frame_with_fcs[-2:], "little"):
        raise ValueError("bad FCS")
    addrs = []
    idx = 0
    while idx + 7 <= len(frame_with_fcs) - 4:
        raw = frame_with_fcs[idx:idx + 7]
        call = "".join(chr(b >> 1) for b in raw[:6]).strip()
        ssid = (raw[6] >> 1) & 0x0F
        addrs.append((call, ssid, bool(raw[6] & 0x80)))
        idx += 7
        if raw[6] & 1:
            break
    if len(addrs) < 2 or idx + 4 > len(frame_with_fcs):
        raise ValueError("bad address fields")
    ctrl = frame_with_fcs[idx]
    pid = frame_with_fcs[idx + 1]
    info = frame_with_fcs[idx + 2:-2]
    return {
        "dest": addrs[0],
        "src": addrs[1],
        "path": addrs[2:],
        "control": ctrl,
        "pid": pid,
        "info": info,
        "frame": frame_with_fcs,
    }


def encode_loc_code(lat_deg: float, lon_deg: float) -> str:
    """15-digit menu Loc code for a latitude/longitude in decimal degrees."""
    la = int(round((lat_deg + 90.0) * 10000.0))
    lo = int(round((lon_deg + 180.0) * 10000.0))
    la = max(0, min(1800000, la))
    lo = max(0, min(3600000, lo))
    digits = f"{la:07d}{lo:07d}"
    checksum = sum((i + 1) * int(d) for i, d in enumerate(digits)) % 10
    return digits + str(checksum)


# Firmware EEPROM layout for APRS settings (settings.c SETTINGS_SaveAPRS)
APRS_EE_A = 0x0E28
APRS_EE_B = 0x0F20


def patch_aprs_eeprom(
    eeprom: bytearray,
    *,
    on: bool | None = None,
    call: str | None = None,
    ssid: int | None = None,
    lat: float | None = None,
    lon: float | None = None,
    comment: str | None = None,
    interval: int | None = None,
) -> bool:
    """Patch the APRS settings block in an 8 KiB EEPROM image.

    Returns True if any override was supplied.  Values not supplied keep their
    current/default value.  Coordinates are decimal degrees.
    """
    if not any(v is not None for v in (on, call, ssid, lat, lon, comment, interval)):
        return False
    import struct as _struct

    state = bytearray(40)
    raw_a = bytes(eeprom[APRS_EE_A:APRS_EE_A + 24])
    raw_b = bytes(eeprom[APRS_EE_B:APRS_EE_B + 16])
    if len(raw_a) == 24 and len(raw_b) == 16 and raw_a[0] == 0xA5:
        state[:24] = raw_a
        state[24:] = raw_b
    else:
        state[0] = 0xA5
        state[1] = 0
        state[2] = 10
        state[3] = 0
        state[4:10] = b"N0CALL"
        _struct.pack_into("<i", state, 10, 0)
        _struct.pack_into("<i", state, 14, 0)
        state[18:39] = b"UV-K5 APRS".ljust(21, b" ")
        state[39] = 0

    if on is not None:
        state[1] = 1 if on else 0
    if interval is not None:
        state[2] = max(0, min(60, int(interval)))
    if ssid is not None:
        state[3] = int(ssid) & 0x0F
    if call is not None:
        call_clean = "".join(c for c in call.upper() if c.isalnum())[:6].ljust(6)
        state[4:10] = call_clean.encode("ascii")
    if lat is not None:
        lat_udeg = max(-90000000, min(90000000, int(round(lat * 1_000_000))))
        _struct.pack_into("<i", state, 10, lat_udeg)
    if lon is not None:
        lon_udeg = max(-180000000, min(180000000, int(round(lon * 1_000_000))))
        _struct.pack_into("<i", state, 14, lon_udeg)
    if comment is not None:
        text = "".join(c if 32 <= ord(c) <= 126 else " " for c in comment)[:21]
        state[18:39] = text.ljust(21, " ").encode("ascii")
    state[39] = 0

    eeprom[APRS_EE_A:APRS_EE_A + 24] = state[:24]
    eeprom[APRS_EE_B:APRS_EE_B + 16] = state[24:]
    return True


if __name__ == "__main__":
    # Quick self-test
    f = build_ax25_ui("TEST", "!4071.28N/07400.36W>hello", src_ssid=7)
    cap = frame_to_hdlc_capture(f)
    dec = decode_hdlc_capture(cap)
    assert dec == f
    parsed = parse_ax25(dec)
    print(parsed["src"], parsed["dest"], parsed["path"], parsed["info"])
    print("loc code:", encode_loc_code(40.7128, -74.006))
