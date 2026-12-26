# UV-K5 Firmware Emulator

A GUI-based emulator for running the **real compiled UV-K5 firmware** on a
Linux/macOS/Windows PC.  It emulates the DP32G030 Cortex-M0 MCU and the
peripherals the firmware uses (LCD, keypad, EEPROM, BK4819, ADC, backlight,
SysTick), so you can click through the menus, enter frequencies, key up PTT,
test native APRS encode/decode and take screenshots before flashing a radio.

See [APRS.md](APRS.md) for the native APRS feature, menu reference, and
emulator loopback / packet-injection testing.

Tested with the repository's default `ENABLE_FEAT_F4HWN=1` build (`f4hwn.bin`).

## Quick start

```bash
# Build the firmware (uses an installed arm-none-eabi-gcc, or xPack/PlatformIO)
./emulator/build.sh

# Launch the GUI
./emulator/run.sh

# Or build + launch in one go
./emulator/run.sh --build
```

`run.sh` creates `emulator/.venv` and installs `requirements.txt`
(`unicorn`, `pygame`, `pillow`) the first time it runs.  If you prefer to set up
manually:

```bash
python3 -m venv emulator/.venv
emulator/.venv/bin/pip install -r emulator/requirements.txt
emulator/.venv/bin/python emulator/main.py
```

The firmware is auto-detected as `f4hwn.bin` or `firmware.bin` in the repo root.
Use `--firmware PATH` for another `.bin`.

## GUI controls

| Radio key | On-screen | Keyboard |
|-----------|-----------|----------|
| MENU      | MENU      | `M`      |
| UP / DOWN | UP / DOWN | Arrow keys |
| EXIT      | EXIT      | `E`, `Esc`, `Backspace` |
| STAR      | `*`       | `*` (Shift+8) or keypad `*` |
| 0-9       | 0-9       | `0`-`9`  |
| F         | F         | `F`      |
| SIDE1     | SIDE1     | `Q`      |
| SIDE2     | SIDE2     | `W`      |
| PTT       | PTT       | `P` or `Space` |

Other shortcuts:

- `F5` – reload the firmware `.bin`/ELF from disk and reset the radio (keeps EEPROM)
- `F12` – save the current LCD as PNG in `emulator/screenshots/`
- `Ctrl+Q` or the window close button – quit (EEPROM writes are saved)
- `emulator/run.sh --fresh-eeprom` – start from the generated default EEPROM

Holding a button long enough triggers the firmware's own long-press / key-repeat
logic.  Short clicks are stretched to the firmware debounce window automatically.

## Headless / scripting

```bash
# Run 3.5 emulated seconds (350 x 10ms SysTick ticks), save the LCD
./emulator/run.sh --headless --ticks 350 --screenshot screen.png
```

Useful options:

```text
--firmware PATH    firmware .bin (default: f4hwn.bin, then firmware.bin)
--eeprom PATH      EEPROM image to load/save (default: emulator/eeprom.bin)
--fresh-eeprom     regenerate the default EEPROM image first
--battery VOLTS    battery voltage shown to firmware (default 8.2)
--headless         run without a GUI
--ticks N          ticks to run in headless mode (10ms each)
--screenshot PATH  save the LCD after the headless run
--build            build the firmware before starting
--aprs-loopback    feed the radio's own APRS Bell 202 TX back into its RX
--aprs-on          enable APRS in the EEPROM configuration
--aprs-call CALL   set APRS callsign (1-6 alphanumeric)
--aprs-ssid N      set APRS SSID (0-15)
--aprs-interval N  set APRS auto-beacon interval in minutes (0=off)
--aprs-lat DEG     set APRS beacon latitude in decimal degrees
--aprs-lon DEG     set APRS beacon longitude in decimal degrees
--aprs-comment TXT set APRS beacon comment (up to 21 chars)
```

Python API example:

```python
from uvk5_emu import UVK5Emulator

emu = UVK5Emulator("../f4hwn.bin", persist_eeprom=False)
emu.run_ticks(260)             # past the power-on voltage screen
emu.press_key("MENU")
emu.run_ticks(6)
emu.release_key("MENU")
emu.run_ticks(8)               # debounce + menu draw
emu.save_screenshot("menu.png")
print(emu.uart_text())         # UART1 TX log (version banner, printf, ...)
```

Run the built-in regression checks with:

```bash
emulator/.venv/bin/python emulator/smoke_test.py
emulator/.venv/bin/python emulator/aprs_test.py    # native APRS encode/decode tests
```

## Iterating on firmware

1. Edit firmware sources as usual.
2. Rebuild with `./emulator/build.sh` (pass make variables if needed, e.g.
   `./emulator/build.sh ENABLE_FEAT_F4HWN=0`).
3. Press `F5` in the emulator to reload the new `.bin`/ELF from disk and
   reset the CPU (the EEPROM is kept), or restart `run.sh`.

Keep the `.elf` file (`f4hwn` / `firmware`) next to the `.bin`.  The emulator
reads its symbol table to detect when the firmware is in its boot wait loop and
to keep 10ms ticks synchronized; it falls back to a slower heuristic when only
the `.bin` is present.

## EEPROM

The real radio keeps settings and calibration in an 8 KiB 24C64 I2C EEPROM.
On first run the emulator generates `emulator/eeprom.bin` with sane defaults
(including realistic battery calibration, normal non-inverted display, and
power-on voltage screen).  Changes made in the radio menus are written back
through the emulated bit-banged I2C bus and saved when the emulator exits.

To test with your own radio dump:

```bash
./emulator/run.sh --eeprom /path/to/my-radio-eeprom.bin
```

`--fresh-eeprom` replaces the target EEPROM file with the generated default.

## What is emulated

- **CPU / memory**: Cortex-M0 via Unicorn Engine, 60 KiB flash + 16 KiB RAM,
  firmware `SysTickHandler` injected every 10ms, halt-on-fault reporting.
- **GPIO / input**: GPIOA/B/C latches and directions, 4x4 keypad matrix,
  SIDE1/SIDE2, PTT, key debounce in the firmware itself.
- **Display**: ST7565 controller over SPI0 (page/column addressing, inverse
  mode, all-on, display on/off, 128x64 DDRAM) and PWM backlight brightness.
- **EEPROM**: 24C64 8 KiB I2C slave on bit-banged GPIOA A10/A11 (reads, writes,
  random reads, repeated START, ACK/NACK).
- **BK4819**: register file on the bit-banged 3-wire bus (GPIOC C0/C1/C2),
  tone-generator AFSK capture (1200/2200 Hz REG_71 stream), FSK TX FIFO
  capture, interrupt status (REG_02/REG_0C) and FSK RX FIFO injection for APRS
  (loopback optional).  RSSI/squelch RX status reads as zero (squelch stays
  closed, no fake RF signal).
- **ADC**: SARADC battery voltage/current channels, derived from
  `--battery` and the EEPROM calibration.
- **UART1 TX**: captured into the GUI "UART output" pane / `uart_text()`.
- **Other**: SYSCON/PMU/DMA/CRC/PORTCON/SPI registers as backing storage; AES
  status stubbed as complete.

## Known limitations

- No RF/DSP/audio: the speaker, beeps, DTMF/CTCSS decoding and real signal
  strength are not modelled.  Transmitting (PTT or APRS) changes state, runs
  the BK4819 register/FSK FIFO path and redraws the UI, but no audio is played.
- FSK RX is fed by captured bitstreams (`inject_fsk_capture`) or APRS loopback,
  not demodulated from a simulated RF signal; see `APRS.md`.
- UART RX / programming protocol (DMA-fed commands) is not implemented; only
  UART TX logs are captured.
- Flash self-programming / SRAM overlay builds (`ENABLE_OVERLAY=1`) are not
  supported.
- LCD contrast value and exact ST7565 command timings are not visualised; the
  panel is rendered as a clean 1-bit monochrome display with the backlight PWM
  brightness applied.
- BK4819 register reads return the last written value for all registers; status
  bits (interrupt request, RSSI, noise, glitch) are zero.

## Files

- `uvk5_emu.py` – emulator core (Unicorn, peripherals, EEPROM, LCD, CLI smoke)
- `gui.py` – pygame GUI (radio body, LCD, keypad, UART pane)
- `main.py` – entry point and command-line options
- `smoke_test.py` – headless regression test (boot, LCD, EEPROM, menu, PTT)
- `aprs_codec.py` – reference AX.25/HDLC encoder/decoder + APRS test helpers
- `aprs_test.py` – headless APRS encode/decode/loopback regression test
- `APRS.md` – native APRS menu, location code, on-air notes, testing guide
- `build.sh` – auto-detecting firmware build wrapper
- `run.sh` – venv setup + launcher
