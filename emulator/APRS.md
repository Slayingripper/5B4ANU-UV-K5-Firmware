# Native APRS (encode / decode)

The firmware now includes an on-radio APRS implementation behind
`ENABLE_APRS` (enabled by default in the Makefile).  Everything is done on the
DP32G030 + BK4819 — no external TNC, phone, or sound card.

## What works

- **Encode / TX**: builds an AX.25 UI frame with a CRC-16/X.25 FCS, HDLC bit
  stuffing and NRZI encoding, then sends **standard Bell 202 AFSK** (1200 Hz
  mark / 2200 Hz space) by switching the BK4819 tone-1 generator every bit at
  1200 baud, timed from SysTick->VAL (40000 cycles per bit at 48 MHz).
  - Typical position beacon info field:
    `!DDMM.mmN/DDDMM.mmE>comment`
  - Destination `APZUVK`, source = configured callsign + SSID, path
    `WIDE1-1,WIDE2-1`.
  - Callsign `N0CALL` (or empty) is rejected and the radio will not key up.
  - Manual `BEACON` menu item and optional automatic beacon timer (`Intv`).
- **Decode / RX**: while `APRS` is ON the BK4819 FSK receiver is armed for
  standard Bell 202 APRS traffic.  The firmware performs NRZI decoding, HDLC
  flag detection, bit unstuffing, FCS checking and APRS parsing:
  - uncompressed positions (`!`, `=`, `@`, `/` with optional timestamp),
  - base-91 compressed positions,
  - Mic-E positions,
  - status / other packets are shown as raw printable text.
  - Decoded output appears in a framed box over the main screen for 30 s,
    is logged on UART1 TX as `APRS:<text>\r\n`, and plays a short beep.
  - There is no APRS messaging/messenger handling (removed to save flash and
    simplify the decoder); `:` message packets are not interpreted.
- **Menu settings** (first items in the radio menu):

| Item | Meaning |
|------|---------|
| `APRS` | ON/OFF: enable RX listening and the auto-beacon timer |
| `Intv` | auto-beacon interval in minutes (`0` = OFF, first beacon after ~15 s) |
| `Call` | callsign, 1–6 uppercase letters/digits |
| `SSID` | 0–15 |
| `Loc`  | 15-digit latitude/longitude code (see below) |
| `Cmnt` | beacon comment, up to 21 characters (saved in EEPROM) |
| `BEACON` | one-shot manual position beacon (press `MENU` on this item) |

Settings live in EEPROM at `0x0E28..0x0E3F` and `0x0F20..0x0F2F` (unused gaps
between existing settings blocks), so they survive a reboot.

## Entering text and location

Text fields (`Call`, `Cmnt`) use two-digit character codes on the keypad:

```
00-09 = digits 0-9
10-35 = A-Z
36    = space
37-45 = - . / ? ! @ : , '
```

Example: `TEST` = `29 14 28 29`.

Editing behaviour:

- `MENU` (when editing a field) saves it immediately.
- `EXIT` backspaces; at position 0 it cancels the field.
- `STAR` moves the cursor right without changing the character.
- `UP` / `DOWN` cycles the character at the cursor.
- `F` inserts a space and advances the cursor (text fields).
- In the `Loc` editor digits go directly into the 15-digit code (pre-filled
  from the current position), and `UP`/`DOWN` change the current digit.

`Loc` code formula (same as the reference UV-K5 APRS tools):

```
la = round((latitude  +  90) * 10000)   // 7 digits
lo = round((longitude + 180) * 10000)   // 7 digits
checksum = sum((i+1) * digit[i], i=0..13) % 10
code = f"{la:07d}{lo:07d}{checksum}"
```

Example: 40.7128°N, 74.0060°W → `130712810599405`.  You can generate it with:

```bash
emulator/.venv/bin/python -c "import sys; sys.path.insert(0,'emulator'); \
import aprs_codec as a; print(a.encode_loc_code(40.7128, -74.006))"
```

## Testing in the emulator

The emulator now models the BK4819 FSK engine: it captures TX FIFO bytes
written by the firmware and can inject RX captures, including an optional
loopback mode.

### Quick GUI loopback test

Start the emulator with APRS preconfigured (this patches `emulator/eeprom.bin`):

```bash
./emulator/run.sh --aprs-on --aprs-call TEST --aprs-ssid 7 \
  --aprs-lat 40.7128 --aprs-lon -74.006 --aprs-comment "UV-K5 APRS" \
  --aprs-loopback
```

Then on the radio: press `MENU`, move down to `BEACON` (6th item), press
`MENU`.  The firmware transmits the Bell 202 beacon; the emulator captures the
1200/2200 Hz tone sequence, converts it to line-level bits and feeds it back
into the receiver once it re-arms.  The LCD then shows the decoded packet
(`TEST-7 40.71N 74.00W`) and the sidebar UART log shows
`APRS:TEST-7 40.71N 74.00W`.

### Automated tests

```bash
emulator/.venv/bin/python emulator/aprs_test.py
```

The test suite checks:

- AX.25/HDLC reference codec round-trip
- configuring APRS through the radio menu and EEPROM persistence
- Bell 202 tone TX: only 1200 Hz (REG_71 = 12389) and 2200 Hz (REG_71 = 22714)
  tone words, bitstream decoded by an independent decoder (addresses, path,
  control, PID, FCS, position info field)
- RX decoding of uncompressed, compressed and status packets
- TX → RX loopback through the emulated BK4819
- refusal to transmit with the default `N0CALL` callsign

### Injecting a packet from Python

```python
import sys
sys.path.insert(0, "emulator")
import aprs_codec as ac
from uvk5_emu import UVK5Emulator

emu = UVK5Emulator("f4hwn.bin", None, persist_eeprom=False)
ac.patch_aprs_eeprom(emu.eeprom.data, on=True, call="TEST", ssid=7,
                     lat=40.7128, lon=-74.006)
emu.run_ticks(330)                      # boot + first APRS_Task() arm
frame = ac.build_ax25_ui("K1ABC",
                         "!3746.50N/12225.20W>Hello from APRS test",
                         src_ssid=9, dest="APRS")
emu.inject_fsk_capture(ac.frame_to_hdlc_capture(frame))
emu.run_ticks(15)
print(emu.uart_text())                  # contains APRS:K1ABC-9 37.77N 122.42W
```

## On-air notes and limitations

- **TX is standard Bell 202 AFSK** (1200 Hz mark / 2200 Hz space, 1200 baud),
  generated by rewriting REG_71 between 1200 Hz and 2200 Hz at each bit edge.
  Each register write takes roughly 100–150 µs of the 833 µs bit period on the
  bit-banged UV-K5 bus; on-air verification on real hardware is still
  recommended.  The tone is held at gain 66 (same as the stock 1750 Hz tone
  path) with no twist adjustment.
- **RX is standard Bell 202** (BK4819 FSK receiver) and receives traffic from
  any APRS station.
- `APRS=ON` disables dual-watch VFO toggling and prevents automatic power-save
  so the FSK receiver configuration is not clobbered while listening.
- No messaging/messenger/acks, no fill-in digipeater, no iGate/KISS TNC, no GPS
  input (position is entered manually via `Loc`), and received history is not
  stored beyond the last packet shown for 30 s.
- APRS transmits on amateur frequencies.  You must have a valid amateur radio
  licence and set your own callsign; check the APRS frequency for your region
  (e.g. 144.800 MHz in Europe, 144.390 MHz in North America) and make sure the
  VFO is on an FM channel before sending a beacon.
- TX timing/register approach derived from the open-source UV-K5 APRS projects
  (nsnw/uv-k5-aprs, armel/uv-k5-firmware-custom, gvJaime/uv-k5-firmware-aprs,
  bcanata/uv-k5-firmware-ta1js); RX FSK setup and position parsers follow
  bcanata/uv-k5-firmware-ta1js (Apache-2.0) and APRS 1.01.
