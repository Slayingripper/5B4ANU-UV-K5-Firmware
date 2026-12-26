#!/usr/bin/env python3
"""Send APRS beacons with a HackRF (proper FM Bell 202 AFSK).

Generates an AX.25 UI position beacon as FM-modulated IQ (1200/2200 Hz
AFSK subcarrier, +/-3 kHz deviation, continuous phase), pads it to the
requested period, and loops it with hackrf_transfer.

Examples:
  python3 hackrf_aprs_beacon.py                      # 5B4ANU-5, 15 s, forever
  python3 hackrf_aprs_beacon.py --duration 180       # 3 minutes then stop
  python3 hackrf_aprs_beacon.py --call TEST --ssid 7 --comment "HELLO"
  python3 hackrf_aprs_beacon.py --gain 20 --amp 0 --period 30

Ctrl-C stops transmission cleanly.
"""
import argparse
import subprocess
import sys
import time

import numpy as np

FS = 2_000_000
BAUD = 1200
FM_DEV = 3000.0
MARK_HZ = 1200.0
SPACE_HZ = 2200.0


def crc16_x25(data: bytes) -> int:
    crc = 0xFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ 0x8408 if crc & 1 else crc >> 1
    return crc


def fcs(data: bytes) -> int:
    return (~crc16_x25(data)) & 0xFFFF


def encode_address(callsign: str, ssid: int = 0, last: bool = False) -> bytes:
    call = callsign.upper()[:6].ljust(6)
    out = bytearray((ord(c) << 1) & 0xFF for c in call)
    out.append(0x60 | ((ssid & 0x0F) << 1) | (1 if last else 0))
    return bytes(out)


def build_ax25_ui(src, info, src_ssid=0, dest="APZUVK",
                  path=(("WIDE1", 1), ("WIDE2", 1))) -> bytes:
    addr = bytearray()
    addr += encode_address(dest, 0, last=False)
    addr += encode_address(src, src_ssid, last=(len(path) == 0))
    for i, (call, ssid) in enumerate(path):
        addr += encode_address(call, ssid, last=(i == len(path) - 1))
    frame = bytes(addr) + bytes([0x03, 0xF0])
    if isinstance(info, str):
        info = info.encode("ascii", "replace")
    frame += info
    frame += fcs(frame).to_bytes(2, "little")
    return frame


def frame_to_levels(frame_with_fcs: bytes, lead_flags=40, tail_flags=4):
    """NRZI line levels (one per bit) for flags + stuffed frame + flags."""
    levels = []
    level = 1
    ones = 0

    def put_bit(bit):
        nonlocal level
        if bit == 0:
            level ^= 1
        levels.append(level)

    def put_byte(value, stuff):
        nonlocal ones
        for i in range(8):
            bit = (value >> i) & 1
            put_bit(bit)
            if stuff and bit:
                ones += 1
                if ones == 5:
                    put_bit(0)
                    ones = 0
            else:
                ones = 0

    for _ in range(lead_flags):
        put_byte(0x7E, False)
    for b in frame_with_fcs:
        put_byte(b, True)
    for _ in range(tail_flags):
        put_byte(0x7E, False)
    return np.array(levels, dtype=np.float64)


def fmt_lat(lat_deg: float) -> str:
    hemi = 'N' if lat_deg >= 0 else 'S'
    v = abs(lat_deg)
    deg = int(v)
    minutes = (v - deg) * 60.0
    return f"{deg:02d}{minutes:05.2f}{hemi}"


def fmt_lon(lon_deg: float) -> str:
    hemi = 'E' if lon_deg >= 0 else 'W'
    v = abs(lon_deg)
    deg = int(v)
    minutes = (v - deg) * 60.0
    return f"{deg:03d}{minutes:05.2f}{hemi}"


def generate_iq(path, frame, period_s):
    levels = frame_to_levels(frame)
    sil = int(0.25 * FS)
    active_len = int(len(levels) * FS / BAUD)
    nsamp = int(period_s * FS)
    if sil + active_len > nsamp:
        raise SystemExit(f"period {period_s}s too short for packet "
                         f"({(sil+active_len)/FS:.2f}s needed)")

    t_idx = np.arange(active_len)
    bit_idx = np.clip((t_idx * BAUD) // FS, 0, len(levels) - 1)
    af_freq = np.where(levels[bit_idx] > 0.5, MARK_HZ, SPACE_HZ)
    af_phase = np.cumsum(2.0 * np.pi * af_freq / FS)
    af_wave = np.sin(af_phase)

    rf_freq = np.zeros(nsamp)
    rf_freq[sil:sil + active_len] = FM_DEV * af_wave
    rf_phase = np.cumsum(2.0 * np.pi * rf_freq / FS)

    amp = np.zeros(nsamp)
    amp[sil:sil + active_len] = 1.0
    ramp = int(0.01 * FS)
    amp[sil:sil + ramp] *= np.linspace(0, 1, ramp)
    amp[sil + active_len - ramp:sil + active_len] *= np.linspace(1, 0, ramp)

    iq = np.empty(nsamp * 2, dtype=np.int8)
    iq[0::2] = np.round(127 * amp * np.cos(rf_phase)).astype(np.int8)
    iq[1::2] = np.round(127 * amp * np.sin(rf_phase)).astype(np.int8)
    iq.tofile(path)
    return path


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--call', default='5B4ANU')
    ap.add_argument('--ssid', type=int, default=5)
    ap.add_argument('--lat', type=float, default=35.16175)
    ap.add_argument('--lon', type=float, default=33.38880)
    ap.add_argument('--comment', default='UV-K5 APRS test')
    ap.add_argument('--dest', default='APZUVK')
    ap.add_argument('--path', default='WIDE1-1,WIDE2-1',
                    help='comma list CALL-SSID, empty for none')
    ap.add_argument('--freq', type=int, default=144800000)
    ap.add_argument('--gain', type=int, default=32, help='HackRF TX VGA 0-47')
    ap.add_argument('--amp', type=int, default=1, choices=(0, 1))
    ap.add_argument('--period', type=float, default=15.0, help='seconds between beacons')
    ap.add_argument('--duration', type=float, default=0.0,
                    help='total TX seconds, 0 = until Ctrl-C')
    ap.add_argument('--iq', default='/tmp/hackrf_beacon.iq')
    args = ap.parse_args()

    path = []
    if args.path.strip():
        for item in args.path.split(','):
            item = item.strip()
            if '-' in item:
                c, s = item.rsplit('-', 1)
                path.append((c, int(s)))
            else:
                path.append((item, 0))

    info = f"!{fmt_lat(args.lat)}/{fmt_lon(args.lon)}>{args.comment}"
    frame = build_ax25_ui(args.call, info, src_ssid=args.ssid,
                          dest=args.dest, path=path)
    print(f"beacon: {args.call}-{args.ssid}>{args.dest} "
          f"via {','.join(f'{c}-{s}' for c, s in path) or '-'}")
    print(f"info:   {info}")
    print(f"frame:  {frame.hex()}")

    generate_iq(args.iq, frame, args.period)

    cmd = ['hackrf_transfer', '-R', '-t', args.iq, '-s', str(FS),
           '-f', str(args.freq), '-x', str(args.gain), '-a', str(args.amp)]
    print(f"TX: {' '.join(cmd)}  (period {args.period}s"
          f"{', duration ' + str(args.duration) + 's' if args.duration else ', Ctrl-C to stop'})")
    start = time.time()
    try:
        subprocess.run(cmd, timeout=args.duration if args.duration > 0 else None)
    except subprocess.TimeoutExpired:
        pass
    except KeyboardInterrupt:
        print("\nstopped by user")
    print(f"done after {time.time()-start:.0f}s "
          f"(~{int((time.time()-start)//args.period)+1} beacons)")


if __name__ == '__main__':
    main()
