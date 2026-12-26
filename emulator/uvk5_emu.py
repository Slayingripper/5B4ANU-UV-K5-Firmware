#!/usr/bin/env python3
"""Unicorn-based emulator core for the Quansheng UV-K5 (DP32G030 / BK4819).

This module emulates the parts of the radio that the custom firmware touches:

  * Cortex-M0 CPU + flash/RAM via Unicorn Engine
  * SysTick (both delay-loop reads and 10ms firmware ticks)
  * GPIOA/B/C with the 16-key keypad, side keys, PTT and bit-banged buses
  * 24C64 EEPROM on the bit-banged I2C bus (GPIOA A10/A11)
  * ST7565 128x64 LCD on SPI0 (GPIOB B9 = A0, B11 = reset)
  * BK4819 register file on the bit-banged 3-wire bus (GPIOC C0/C1/C2)
  * SARADC battery voltage/current channels
  * UART1 TX (so firmware logs and the version banner are captured)
  * PWM backlight duty cycle

It intentionally has no GUI/third-party dependencies beyond `unicorn` so it
can be used headlessly for automated tests.
"""

from __future__ import annotations

import struct
import time
from collections import deque
from pathlib import Path

from unicorn import (
    Uc,
    UcError,
    UC_ARCH_ARM,
    UC_HOOK_CODE,
    UC_HOOK_MEM_INVALID,
    UC_MODE_THUMB,
    UC_PROT_ALL,
    UC_PROT_EXEC,
    UC_PROT_READ,
)
from unicorn.arm_const import (
    UC_ARM_REG_LR,
    UC_ARM_REG_PC,
    UC_ARM_REG_SP,
)

# --------------------------------------------------------------------------
# Memory map
# --------------------------------------------------------------------------

FLASH_BASE = 0x00000000
FLASH_SIZE = 0x10000          # 64 KiB (firmware uses 60 KiB)
RAM_BASE = 0x20000000
RAM_SIZE = 0x4000             # 16 KiB
MMIO_BASE = 0x40000000
MMIO_SIZE = 0x100000          # all DP32G030 peripherals live here
SCS_BASE = 0xE000E000         # Cortex-M System Control Space (SysTick/NVIC)
SCS_SIZE = 0x1000

# Free slot at the very top of RAM used as a "return to emulator" sentinel.
SENTINEL = RAM_BASE + RAM_SIZE - 0x10

# Register offsets inside the 1 MiB peripheral window
SYSCON_OFF = 0x00000
PMU_OFF = 0x00800
DMA_OFF = 0x01000
CRC_OFF = 0x03000

GPIOA_OFF = 0x60000
GPIOB_OFF = 0x60800
GPIOC_OFF = 0x61000

UART1_OFF = 0x6B800
UART2_OFF = 0x6C000
FLASH_CTRL_OFF = 0x6F000

PORTCON_OFF = 0xB0000
PWM_PLUS0_OFF = 0xB4000
SPI0_OFF = 0xB8000
SPI1_OFF = 0xB8800
SARADC_OFF = 0xBA000
AES_OFF = 0xBD000

# PWM_PLUS0 register offsets (see bsp/dp32g030/pwmplus.h)
PWM_PERIOD = 0x1C
PWM_CH0_COMP = 0x20

# SARADC
SARADC_CH0_OFF = 0x10
SARADC_CH_STAT = 0
SARADC_CH_DATA = 4

# System Control Space offsets
SCS_SYST_CSR = 0x010
SCS_SYST_RVR = 0x014
SCS_SYST_CVR = 0x018
SCS_SYST_CALIB = 0x01C

# --------------------------------------------------------------------------
# Hardware pin map (from driver/gpio.h and driver/keyboard.c)
# --------------------------------------------------------------------------

# Matrix keys: name -> (row line pin, column input pin)
# Rows are GPIOA A10..A13, columns are GPIOA A3..A6.
KEYPAD = {
    "MENU": (10, 3), "1": (10, 4), "4": (10, 5), "7": (10, 6),
    "UP":   (11, 3), "2": (11, 4), "5": (11, 5), "8": (11, 6),
    "DOWN": (12, 3), "3": (12, 4), "6": (12, 5), "9": (12, 6),
    "EXIT": (13, 3), "STAR": (13, 4), "0": (13, 5), "F": (13, 6),
}
# Keys that pull a column low directly (side buttons)
SIDE_KEYS = {"SIDE1": 3, "SIDE2": 4}
ALL_KEYS = tuple(KEYPAD) + tuple(SIDE_KEYS) + ("PTT",)

# SPI0 FIFOST: TFF == NOT_FULL (0), SPI0 IF: bit 0x20 clear
SPI_FIFOST_READY = 0
SPI_IF_READY = 0

# UART1 register offsets
UART_CTRL = 0x00
UART_BAUD = 0x04
UART_TDR = 0x08
UART_RDR = 0x0C
UART_IE = 0x10
UART_IF = 0x14
UART_FIFO = 0x18
UART_FC = 0x1C
UART_RXTO = 0x20

# --------------------------------------------------------------------------
# Default EEPROM image
# --------------------------------------------------------------------------

DEFAULT_BATTERY_CALIBRATION = (1285, 1774, 1876, 1952, 2028, 2300)


def make_default_eeprom() -> bytes:
    """Create a sane 8 KiB EEPROM image for a freshly-assembled radio.

    Most bytes are left erased (0xFF); the firmware already has fallbacks for
    that.  We only fill in the blocks that must contain real calibration or
    where we want a clean default (normal display, sane backlight, etc.).
    """
    ee = bytearray([0xFF] * 0x2000)

    # 0x0E70: squelch, TX timeout, key lock, VOX, mic sensitivity
    ee[0x0E70:0x0E78] = bytes([0x00, 0x04, 0x0B, 0x00, 0x00, 0x00, 0x01, 0x02])

    # 0x0E78: backlight, display options, dual watch, VFO_OPEN, resume state.
    # BACKLIGHT_MAX=10, MIN=0, display mode=frequency, backlight time=5 (25s)
    ee[0x0E78:0x0E80] = bytes([0x0A, 0x00, 0x00, 0x04, 0x00, 0x05, 0x01, 0x00])

    # 0x0EA8: roger off, tail elimination off, TX VFO 0, 1600mAh battery type
    ee[0x0EA8:0x0EB0] = bytes([0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00])

    # 0x0E90: beep on, default key actions, power-on display = voltage screen
    ee[0x0E90:0x0E98] = bytes([0x01, 0x00, 0x00, 0x00, 0x00, 0x0E, 0x00, 0x03])

    # 0x0F40: F-lock / TX enable flags
    ee[0x0F40:0x0F48] = bytes([0x00, 0x00, 0x00, 0x00, 0x00, 0x01, 0x00, 0x00])

    # 0x1F40: battery calibration (identical layout to real radios)
    for i, value in enumerate(DEFAULT_BATTERY_CALIBRATION):
        struct.pack_into("<H", ee, 0x1F40 + i * 2, value)

    # 0x1F88: BK4819 XTAL trim, volume/DAC gain
    ee[0x1F88:0x1F90] = bytes([0x07, 0x00, 0x46, 0x00, 0x50, 0x00, 0x2C, 0x0E])

    # 0x1FF0: F4HWN UI settings (0 => normal display, contrast default, etc.)
    ee[0x1FF0:0x1FF8] = bytes(8)

    return bytes(ee)


# --------------------------------------------------------------------------
# Small helper: ELF32 symbol table reader (optional, for tick sync/debug)
# --------------------------------------------------------------------------

def read_elf_symbols(path: Path) -> dict[str, int]:
    try:
        data = path.read_bytes()
    except OSError:
        return {}
    if len(data) < 0x34 or data[:4] != b"\x7fELF" or data[4] != 1:
        return {}
    try:
        e_shoff = struct.unpack_from("<I", data, 0x20)[0]
        e_shentsize, e_shnum, e_shstrndx = struct.unpack_from("<HHH", data, 0x2E)
        if e_shoff == 0 or e_shnum == 0:
            return {}
        sections = []
        for i in range(e_shnum):
            off = e_shoff + i * e_shentsize
            (sh_name, sh_type, sh_flags, sh_addr, sh_offset, sh_size,
             sh_link, sh_info, sh_addralign, sh_entsize) = struct.unpack_from("<IIIIIIIIII", data, off)
            sections.append((sh_type, sh_offset, sh_size, sh_link, sh_entsize))
        symbols: dict[str, int] = {}
        for sh_type, sh_offset, sh_size, sh_link, sh_entsize in sections:
            if sh_type != 2 or not sh_entsize:  # SHT_SYMTAB
                continue
            _, str_off, str_size, _, _ = sections[sh_link]
            strtab = data[str_off:str_off + str_size]
            for off in range(sh_offset, sh_offset + sh_size, sh_entsize):
                st_name, st_value, st_size, st_info, st_other, st_shndx = struct.unpack_from("<IIIBBH", data, off)
                if st_name >= len(strtab):
                    continue
                end = strtab.find(b"\0", st_name)
                if end < 0:
                    continue
                name = strtab[st_name:end].decode("ascii", "replace")
                if name and st_value:
                    symbols[name] = st_value
        return symbols
    except Exception:
        return {}


# --------------------------------------------------------------------------
# ST7565 LCD controller
# --------------------------------------------------------------------------

class ST7565:
    PAGES = 8
    COLS = 132          # controller has 132 columns; panel uses columns 4..131
    X_OFFSET = 4

    def __init__(self) -> None:
        self.ddram = [bytearray(self.COLS) for _ in range(self.PAGES)]
        self.version = 0
        self.page = 0
        self.col = 0
        self.expect_contrast = False
        self.inverted = False
        self.display_on = False
        self.all_on = False
        self.start_line = 0
        self.com_reversed = False
        self.seg_reversed = False
        self.contrast = 31

    def reset(self) -> None:
        self.version += 1
        self.page = 0
        self.col = 0
        self.expect_contrast = False
        self.inverted = False
        self.display_on = False
        self.all_on = False
        self.start_line = 0
        self.com_reversed = False
        self.seg_reversed = False
        self.contrast = 31

    def write_command(self, value: int) -> None:
        value &= 0xFF
        self.version += 1
        if self.expect_contrast:
            self.contrast = value & 0x3F
            self.expect_contrast = False
            return
        if value == 0xE2:          # software reset
            # The F4HWN firmware uses a software reset to apply contrast and
            # inversion changes without re-sending the DISPLAY ON command, so
            # the panel keeps its display-on state across 0xE2.
            was_on = self.display_on
            self.reset()
            self.display_on = was_on
        elif value == 0x81:        # electronic volume (double command)
            self.expect_contrast = True
        elif (value & 0xF8) == 0x20:  # regulation ratio
            pass
        elif value in (0xA0, 0xA1):
            self.seg_reversed = bool(value & 1)
        elif value in (0xA2, 0xA3):
            pass
        elif value in (0xA4, 0xA5):
            self.all_on = bool(value & 1)
        elif value in (0xA6, 0xA7):
            self.inverted = bool(value & 1)
        elif (value & 0xF0) == 0xB0:
            self.page = value & 0x07
        elif (value & 0xF0) == 0x10:
            self.col = (self.col & 0x0F) | ((value & 0x0F) << 4)
        elif (value & 0xF0) == 0x00:
            self.col = (self.col & 0xF0) | (value & 0x0F)
        elif (value & 0xC0) == 0x40:
            self.start_line = value & 0x3F
        elif value in (0xAE, 0xAF):
            self.display_on = bool(value & 1)
        elif (value & 0xF0) == 0xC0:
            self.com_reversed = bool(value & 0x08)
        elif (value & 0xF0) == 0xE0:
            pass
        elif (value & 0xF8) == 0x28:
            pass

    def write_data(self, value: int) -> None:
        self.ddram[self.page & 7][self.col % self.COLS] = value & 0xFF
        self.col = (self.col + 1) % self.COLS
        self.version += 1

    def render_rgb(self, backlight: float = 1.0) -> bytearray:
        """Render the visible 128x64 pixels as packed RGB bytes."""
        width, height = 128, 64
        out = bytearray(width * height * 3)
        b = max(0.0, min(1.0, backlight))
        # LCD colours: lit background + dark "ink" pixels.  When the backlight
        # is off the panel still reflects some ambient light so it stays legible.
        lum = 0.30 + 0.70 * b
        bg = (int(170 * lum), int(188 * lum), int(160 * lum))
        fg = (int(18 * (0.55 + 0.45 * b)), int(32 * (0.55 + 0.45 * b)),
              int(24 * (0.55 + 0.45 * b)))

        if not self.display_on:
            # Display blanked: show only the (possibly lit) background
            bg_bytes = bytes(bg) * width
            for y in range(height):
                out[y * width * 3:(y + 1) * width * 3] = bg_bytes
            return out

        for page in range(self.PAGES):
            row = self.ddram[page]
            for bit in range(8):
                y = page * 8 + bit
                if self.start_line:
                    y = (y + self.start_line) % height
                line_off = y * width * 3
                for x in range(width):
                    byte = row[x + self.X_OFFSET]
                    pixel_on = (byte >> bit) & 1
                    if self.all_on:
                        dark = True
                    else:
                        dark = bool(pixel_on) ^ self.inverted
                    color = fg if dark else bg
                    off = line_off + x * 3
                    out[off] = color[0]
                    out[off + 1] = color[1]
                    out[off + 2] = color[2]
        return out


# --------------------------------------------------------------------------
# 24C64 EEPROM (I2C slave on GPIOA A10=SCL, A11=SDA)
# --------------------------------------------------------------------------

class I2CEEPROM:
    ADDR_WRITE = 0xA0
    ADDR_READ = 0xA1

    def __init__(self, data: bytearray) -> None:
        self.data = data
        self.dirty = False
        self._reset_bus()

    def _reset_bus(self) -> None:
        self.sda_out = 1            # 0 = drive SDA low, 1 = release
        self.state = "IDLE"         # IDLE, RECEIVE, ACK_WAIT, ACK, SEND, SEND_ACK, WAIT
        self.rx_byte = 0
        self.rx_bits = 0
        self.first_byte = True
        self.rw = 0
        self.byte_index = 0
        self.address = 0
        self.tx_byte = 0
        self.tx_bit = 0
        self.master_ack = 1
        self.after_ack = "IDLE"
        self.ack_to_send = 1

    @property
    def sda_input(self) -> int:
        return 1 if self.sda_out else 0

    def update(self, old_scl: int, old_sda: int, scl: int, sda: int) -> None:
        # START / STOP conditions happen while SCL is high
        if old_scl == 1 and scl == 1:
            if old_sda == 1 and sda == 0:
                self._start()
                return
            if old_sda == 0 and sda == 1:
                self._stop()
                return

        # SCL rising edge
        if old_scl == 0 and scl == 1:
            self._scl_rise(sda)
        # SCL falling edge
        elif old_scl == 1 and scl == 0:
            self._scl_fall()

    def _start(self) -> None:
        self.state = "RECEIVE"
        self.rx_byte = 0
        self.rx_bits = 0
        self.first_byte = True
        self.sda_out = 1

    def _stop(self) -> None:
        self.state = "IDLE"
        self.sda_out = 1

    def _scl_rise(self, sda: int) -> None:
        st = self.state
        if st == "RECEIVE":
            self.rx_byte = ((self.rx_byte << 1) | (sda & 1)) & 0xFF
            self.rx_bits += 1
            if self.rx_bits == 8:
                self._handle_rx_byte(self.rx_byte)
        elif st == "ACK":
            # 9th clock high: the master is sampling our ACK
            pass
        elif st == "SEND_ACK":
            # Master acknowledges (0) or NACKs (1) the byte just sent
            self.master_ack = sda & 1

    def _scl_fall(self) -> None:
        st = self.state
        if st == "ACK_WAIT":
            # 8th data bit just fell: drive ACK/NACK for the 9th clock
            self.sda_out = self.ack_to_send
            self.state = "ACK"
        elif st == "ACK":
            # 9th clock just fell: release the bus and continue
            self.sda_out = 1
            action = self.after_ack
            if action == "READ":
                self._load_tx_byte()
            elif action == "WAIT":
                self.state = "WAIT"
            else:
                self.state = "RECEIVE"
                self.rx_byte = 0
                self.rx_bits = 0
        elif st == "SEND":
            self.tx_bit += 1
            if self.tx_bit >= 8:
                self.sda_out = 1
                self.state = "SEND_ACK"
            else:
                self.sda_out = (self.tx_byte >> (7 - self.tx_bit)) & 1
        elif st == "SEND_ACK":
            if self.master_ack == 0:
                self.address = (self.address + 1) & 0x1FFF
                self._load_tx_byte()
            else:
                self.state = "WAIT"

    def _handle_rx_byte(self, value: int) -> None:
        if self.first_byte:
            self.first_byte = False
            if value not in (self.ADDR_WRITE, self.ADDR_READ):
                self.ack_to_send = 1
                self.state = "ACK_WAIT"
                self.after_ack = "WAIT"
                return
            self.rw = value & 1
            self.byte_index = 0
            self.ack_to_send = 0
            self.state = "ACK_WAIT"
            self.after_ack = "READ" if self.rw else "RECEIVE"
            return

        if self.rw == 0:
            if self.byte_index == 0:
                self.address = ((value << 8) | (self.address & 0xFF)) & 0x1FFF
                self.byte_index = 1
            elif self.byte_index == 1:
                self.address = ((self.address & 0x1F00) | value) & 0x1FFF
                self.byte_index = 2
            else:
                self.data[self.address] = value
                self.dirty = True
                self.address = (self.address + 1) & 0x1FFF
            self.ack_to_send = 0
            self.state = "ACK_WAIT"
            self.after_ack = "RECEIVE"
        else:
            # Should not receive data in read mode; just NACK
            self.ack_to_send = 1
            self.state = "ACK_WAIT"
            self.after_ack = "WAIT"

    def _load_tx_byte(self) -> None:
        self.tx_byte = self.data[self.address & 0x1FFF]
        self.tx_bit = 0
        self.sda_out = (self.tx_byte >> 7) & 1
        self.state = "SEND"


# --------------------------------------------------------------------------
# BK4819 register file (3-wire bit-banged bus on GPIOC C0/C1/C2)
# --------------------------------------------------------------------------

class BK4819:
    # Interrupt status bits (REG_02 / REG_3F)
    IRQ_FSK_FIFO_ALMOST_EMPTY = 1 << 14
    IRQ_FSK_RX_FINISHED = 1 << 13
    IRQ_FSK_FIFO_ALMOST_FULL = 1 << 12
    IRQ_FSK_RX_SYNC = 1 << 1

    REG_02 = 0x02
    REG_0C = 0x0C
    REG_3F = 0x3F
    REG_58 = 0x58
    REG_59 = 0x59
    REG_5E = 0x5E
    REG_5F = 0x5F

    def __init__(self) -> None:
        self.regs = [0] * 128
        self.sda_out = 1
        self.loopback = False
        self.tx_frames: list[bytes] = []
        self.last_tx_bytes: bytes | None = None
        self.reset()

    def reset(self) -> None:
        self.sda_out = 1
        self.mode = "ADDR"
        self.bit_count = 0
        self.shift = 0
        self.reg = 0
        self.data = 0
        self.read_word = 0
        self.read_bit = 0
        self.frame_bits = 0
        self.tx_fifo_words: list[int] = []
        self.rx_fifo_words: deque[int] = deque()
        self.pending_irq = 0
        self.reported_irq = 0
        self._rx_event_queue: deque[tuple[int, bytes]] = deque()
        self._loopback_capture: bytes | None = None
        # Tone-generator AFSK capture (REG_71 writes while tone-1 is active and
        # TX is unmuted).  Used to test standard Bell 202 modulation.
        self.tone_active = False
        self.tone_words: list[int] = []
        self.last_tone_words: list[int] | None = None

    def update(self, old_latch: int, new_latch: int) -> None:
        old_scn = (old_latch >> 0) & 1
        old_scl = (old_latch >> 1) & 1
        new_scn = (new_latch >> 0) & 1
        new_scl = (new_latch >> 1) & 1
        sda = (new_latch >> 2) & 1

        # Chip select edges
        if old_scn == 1 and new_scn == 0:
            self._begin_frame()
        elif old_scn == 0 and new_scn == 1:
            self._end_frame()
            return

        if new_scn != 0:
            return

        # SCL rising edge while selected
        if old_scl == 0 and new_scl == 1:
            self._scl_rise(sda)

    def _begin_frame(self) -> None:
        self.mode = "ADDR"
        self.bit_count = 0
        self.shift = 0
        self.reg = 0
        self.data = 0
        self.sda_out = 1
        self.frame_bits = 0

    def _end_frame(self) -> None:
        if self.mode == "WRITE" and self.bit_count >= 16:
            self._write_reg(self.reg & 0x7F, self.data & 0xFFFF)
        self.mode = "IDLE"
        self.bit_count = 0
        self.sda_out = 1

    def _scl_rise(self, sda: int) -> None:
        if self.mode == "ADDR":
            self.shift = ((self.shift << 1) | (sda & 1)) & 0xFF
            self.bit_count += 1
            if self.bit_count == 8:
                byte = self.shift
                self.reg = byte & 0x7F
                if byte & 0x80:
                    # Read: present MSB before the CPU samples SDA and clocks SCL
                    self.mode = "READ"
                    self.read_word = self._read_reg(self.reg)
                    self.read_bit = 15
                    self.sda_out = (self.read_word >> 15) & 1
                else:
                    self.mode = "WRITE"
                    self.bit_count = 0
                    self.data = 0
        elif self.mode == "WRITE":
            self.data = ((self.data << 1) | (sda & 1)) & 0xFFFF
            self.bit_count += 1
            if self.bit_count == 16:
                self._write_reg(self.reg, self.data & 0xFFFF)
                # still selected; further clocks are ignored until SCN rises
                self.mode = "WRITE_DONE"
        elif self.mode == "READ":
            # The CPU samples SDA *before* pulsing SCL, so advance for the
            # next bit here.
            if self.read_bit > 0:
                self.read_bit -= 1
                self.sda_out = (self.read_word >> self.read_bit) & 1
            else:
                self.sda_out = 1

    # ---------------- FSK engine / FIFO / interrupt model ----------------

    def _read_reg(self, reg: int) -> int:
        if reg == self.REG_02:
            return self.reported_irq & 0xFFFF
        if reg == self.REG_0C:
            return (self.regs[reg] & ~1) | (1 if self.pending_irq else 0)
        if reg == self.REG_5F:
            return self.rx_fifo_words.popleft() if self.rx_fifo_words else 0
        return self.regs[reg]

    def _write_reg(self, reg: int, value: int) -> None:
        value &= 0xFFFF
        old = self.regs[reg]

        if reg == self.REG_02:
            # Reading REG_02 after writing 0 returns the latched pending bits.
            self.reported_irq = self.pending_irq
            self.pending_irq = 0
            self._activate_next_rx_event()
            return

        if reg == self.REG_5F:
            self.tx_fifo_words.append(value)
            self.regs[reg] = value
            return

        if reg == 0x71 and self.tone_active and not (self.regs[0x50] & 0x8000):
            self.tone_words.append(value)

        self.regs[reg] = value

        if reg == 0x70:
            # Tone-1 with gain and tone-2 off = APRS AFSK tone-generator mode
            tone1_gain = (value >> 8) & 0x7F
            tone2_on = bool(value & 0x80)
            active = bool(tone1_gain) and not tone2_on
            if active and not self.tone_active:
                self.tone_words = []
            elif not active and self.tone_active:
                if self.tone_words:
                    self.last_tone_words = list(self.tone_words)
                    if self.loopback:
                        levels = [1 if w == 12389 else 0 for w in self.last_tone_words]
                        self._loopback_capture = self._levels_to_capture(levels)
            self.tone_active = active

        if reg == self.REG_59:
            if value & 0x8000:      # clear TX FIFO
                self.tx_fifo_words.clear()
            if value & 0x4000:      # clear RX FIFO
                self.rx_fifo_words.clear()
            if (value & 0x0800) and not (old & 0x0800) and self.tx_fifo_words:
                raw = bytearray()
                for w in self.tx_fifo_words:
                    raw.append(w & 0xFF)
                    raw.append((w >> 8) & 0xFF)
                self.last_tx_bytes = bytes(raw)
                self.tx_frames.append(self.last_tx_bytes)
                if self.loopback:
                    self._loopback_capture = self.last_tx_bytes
            if (value & 0x1000):
                if self._loopback_capture is not None:
                    cap = self._loopback_capture
                    self._loopback_capture = None
                    self.inject_rx_capture(cap)
                elif self.pending_irq == 0:
                    self._activate_next_rx_event()

    @staticmethod
    def _levels_to_capture(levels: list[int]) -> bytes:
        out = bytearray()
        for i, bit in enumerate(levels):
            if i % 8 == 0:
                out.append(0)
            if bit:
                out[-1] |= 0x80 >> (i % 8)
        if len(out) & 1:
            out.append(0)
        return bytes(out)

    def _activate_next_rx_event(self) -> None:
        if self.pending_irq or not self._rx_event_queue:
            return
        status, chunk = self._rx_event_queue.popleft()
        for i in range(0, len(chunk) - 1, 2):
            self.rx_fifo_words.append(chunk[i] | (chunk[i + 1] << 8))
        if len(chunk) & 1:
            self.rx_fifo_words.append(chunk[-1])
        self.pending_irq = status

    def inject_rx_capture(self, capture: bytes, *, finish: bool = True) -> None:
        """Feed a raw line-level bit capture into the FSK receiver.

        The capture is split into FIFO_ALMOST_FULL (4-word) chunks and a final
        RX_FINISHED chunk, matching the firmware's APRS_HandleRxInterrupts().
        With finish=False the tail is left in the FIFO without raising
        RX_FINISHED, as happens on hardware when the carrier drops and the
        engine's byte counter stalls.
        """
        raw = bytes(capture)
        events: list[tuple[int, bytes]] = [(self.IRQ_FSK_RX_SYNC, b"")]
        pos = 0
        while len(raw) - pos > 16:
            events.append((self.IRQ_FSK_FIFO_ALMOST_FULL, raw[pos:pos + 8]))
            pos += 8
        if finish:
            events.append((self.IRQ_FSK_RX_FINISHED, raw[pos:]))
        else:
            events.append((0, raw[pos:]))
        # Clear any unfinished previous capture and queue the new one
        self._rx_event_queue.clear()
        self._rx_event_queue.extend(events)
        self.pending_irq = 0
        if self.regs[self.REG_59] & 0x1000:
            self._activate_next_rx_event()


# --------------------------------------------------------------------------
# Emulator core
# --------------------------------------------------------------------------

class UVK5Emulator:
    TICK_HZ = 100              # SysTick fires every 10ms
    SYSTICK_STEP = 4800        # virtual ticks advanced per SYSTICK->VAL read (100us)
    MIN_KEY_TICKS = 4          # keep taps pressed for 4 x 10ms so debounce sees them
    BOOT_TICK_INSTRUCTIONS = 20_000  # small slice while firmware spins on the boot screen

    def __init__(
        self,
        firmware_path: str | Path,
        eeprom_path: str | Path | None = None,
        *,
        battery_voltage: float = 8.2,
        instructions_per_tick: int = 100_000,
        persist_eeprom: bool = True,
        aprs_loopback: bool = False,
    ) -> None:
        self.firmware_path = Path(firmware_path)
        self.eeprom_path = Path(eeprom_path) if eeprom_path else None
        self.persist_eeprom = persist_eeprom
        self.aprs_loopback = aprs_loopback
        self.battery_voltage_10mv = int(round(battery_voltage * 100))
        self.current_raw = 100     # ADC CH9 raw; <501 means "not charging"
        self.instructions_per_tick = instructions_per_tick

        self.firmware = b""
        self.symbols: dict[str, int] = {}
        self._next_timeslice_addr = None
        self._boot_counter_addr = None
        self.initial_sp = 0
        self.reset_addr = 0
        self.systick_handler = 0
        self._load_firmware_file(self.firmware_path)

        # Load / create EEPROM
        self._eeprom_dirty_at = 0.0
        if self.eeprom_path and self.eeprom_path.exists():
            data = bytearray(self.eeprom_path.read_bytes())
            if len(data) < 0x2000:
                data.extend(b"\xFF" * (0x2000 - len(data)))
            elif len(data) > 0x2000:
                data = data[:0x2000]
        else:
            data = bytearray(make_default_eeprom())
        self.eeprom = I2CEEPROM(data)
        if self.eeprom_path and not self.eeprom_path.exists():
            self.eeprom.dirty = True

        # Peripherals / state
        self.lcd = ST7565()
        self.bk4819 = BK4819()
        self.bk4819.loopback = self.aprs_loopback
        self.mmio = bytearray(MMIO_SIZE)
        self.scs = bytearray(SCS_SIZE)
        self.uart_output = bytearray()

        self.gpio_latch = [0, 0, 0]
        self.gpio_dir = [0, 0, 0]

        self.pressed_keys: set[str] = set()
        self._key_press_tick: dict[str, int] = {}
        self._key_release_tick: dict[str, int] = {}

        self.systick_csr = 0
        self.systick_rvr = 0
        self.systick_val = 0

        self.tick_count = 0
        self.emulated_seconds = 0.0
        self.run_time = 0.0
        self._pending_streak = 0
        self.uc: Uc | None = None

        self._create_cpu()

    # ---------------- setup ----------------

    def _load_firmware_file(self, path: Path) -> None:
        """Load a firmware .bin (and optional sibling ELF symbols)."""
        data = path.read_bytes()
        if len(data) < 16:
            raise ValueError(f"firmware image is too small: {len(data)} bytes")
        if len(data) > FLASH_SIZE:
            raise ValueError(f"firmware is too large: {len(data)} > {FLASH_SIZE}")

        # Optional ELF next to the .bin for symbol lookups (used for tick sync)
        elf_path = path.with_suffix("")
        if not elf_path.exists():
            elf_path = path.with_suffix(".elf")
        symbols = read_elf_symbols(elf_path) if elf_path.exists() else {}

        # Vector table: SP at 0, Reset handler at 4, SysTick handler at 15*4
        initial_sp, reset_vec = struct.unpack_from("<II", data, 0)
        reset_addr = reset_vec & ~1
        systick_vec = struct.unpack_from("<I", data, 15 * 4)[0]

        # Commit only after everything validated
        self.firmware_path = path
        self.firmware = data
        self.symbols = symbols
        self._next_timeslice_addr = symbols.get("gNextTimeslice")
        self._boot_counter_addr = symbols.get("boot_counter_10ms")
        self.initial_sp = initial_sp
        self.reset_addr = reset_addr
        self.systick_handler = systick_vec & ~1

    def _create_cpu(self) -> None:
        uc = Uc(UC_ARCH_ARM, UC_MODE_THUMB)
        self.uc = uc

        uc.mem_map(FLASH_BASE, FLASH_SIZE, UC_PROT_READ | UC_PROT_EXEC)
        image = bytearray(b"\xFF" * FLASH_SIZE)
        image[:len(self.firmware)] = self.firmware
        uc.mem_write(FLASH_BASE, bytes(image))

        uc.mem_map(RAM_BASE, RAM_SIZE, UC_PROT_ALL)

        # All DP32G030 peripherals in one MMIO window
        def rd_mmio(uc_, off, size, ud):
            return self._mmio_read(off, size)

        def wr_mmio(uc_, off, size, val, ud):
            self._mmio_write(off, size, val)

        uc.mmio_map(MMIO_BASE, MMIO_SIZE, rd_mmio, None, wr_mmio, None)

        # System control space (SysTick + NVIC/SCB)
        def rd_scs(uc_, off, size, ud):
            return self._scs_read(off, size)

        def wr_scs(uc_, off, size, val, ud):
            self._scs_write(off, size, val)

        uc.mmio_map(SCS_BASE, SCS_SIZE, rd_scs, None, wr_scs, None)

        # Stop execution when a handler returns to the sentinel
        def on_sentinel(uc_, address, size, ud):
            uc_.emu_stop()

        uc.hook_add(UC_HOOK_CODE, on_sentinel, begin=SENTINEL, end=SENTINEL)
        uc.hook_add(UC_HOOK_MEM_INVALID, self._invalid_mem)

        # Registers
        uc.reg_write(UC_ARM_REG_SP, self.initial_sp)
        uc.reg_write(UC_ARM_REG_PC, self.reset_addr | 1)
        uc.reg_write(UC_ARM_REG_LR, 0xFFFFFFFF)

    def _invalid_mem(self, uc, access, address, size, value, ud):
        pc = uc.reg_read(UC_ARM_REG_PC)
        print(f"[emu] invalid memory access type={access} addr=0x{address:08X} "
              f"size={size} value={value} pc=0x{pc:08X}")
        return False

    def reset(self, reload_firmware: bool = False) -> None:
        """Hard-reset the CPU and peripherals, keeping the EEPROM contents.

        With reload_firmware=True the .bin (and sibling ELF) is re-read from
        disk first, so a firmware rebuild can be tested by resetting.
        """
        if reload_firmware:
            self._load_firmware_file(self.firmware_path)
        self.lcd = ST7565()
        self.bk4819 = BK4819()
        self.bk4819.loopback = self.aprs_loopback
        self.mmio = bytearray(MMIO_SIZE)
        self.scs = bytearray(SCS_SIZE)
        self.uart_output = bytearray()
        self.gpio_latch = [0, 0, 0]
        self.gpio_dir = [0, 0, 0]
        self.pressed_keys.clear()
        self._key_press_tick.clear()
        self._key_release_tick.clear()
        self.systick_csr = 0
        self.systick_rvr = 0
        self.systick_val = 0
        self.tick_count = 0
        self.emulated_seconds = 0.0
        self._pending_streak = 0
        self.eeprom._reset_bus()
        self._create_cpu()

    # ---------------- memory / register helpers ----------------

    @staticmethod
    def _store(mmio: bytearray, off: int, size: int, value: int) -> None:
        for i in range(size):
            if off + i < len(mmio):
                mmio[off + i] = (value >> (8 * i)) & 0xFF

    @staticmethod
    def _load(buf: bytearray, off: int, size: int) -> int:
        value = 0
        for i in range(size):
            if off + i < len(buf):
                value |= buf[off + i] << (8 * i)
        return value

    # ---------------- MMIO: peripherals ----------------

    def _mmio_read(self, off: int, size: int) -> int:
        # GPIO banks
        if GPIOA_OFF <= off < GPIOA_OFF + 8:
            return self._gpio_read(0, off - GPIOA_OFF) & ((1 << (size * 8)) - 1)
        if GPIOB_OFF <= off < GPIOB_OFF + 8:
            return self._gpio_read(1, off - GPIOB_OFF) & ((1 << (size * 8)) - 1)
        if GPIOC_OFF <= off < GPIOC_OFF + 8:
            return self._gpio_read(2, off - GPIOC_OFF) & ((1 << (size * 8)) - 1)

        # UART1
        if UART1_OFF <= off < UART1_OFF + 0x40:
            reg = off - UART1_OFF
            if reg == UART_IF:
                return 0           # TX FIFO not full, no RX events
            if reg == UART_RDR:
                return 0
            return self._load(self.mmio, off, size)

        # SPI0 / SPI1
        if SPI0_OFF <= off < SPI0_OFF + 0x40:
            reg = off - SPI0_OFF
            if reg == 0x14:        # IF
                return SPI_IF_READY
            if reg == 0x18:        # FIFOST
                return SPI_FIFOST_READY
            return self._load(self.mmio, off, size)
        if SPI1_OFF <= off < SPI1_OFF + 0x40:
            reg = off - SPI1_OFF
            if reg == 0x14:
                return SPI_IF_READY
            if reg == 0x18:
                return SPI_FIFOST_READY
            return self._load(self.mmio, off, size)

        # SARADC
        if SARADC_OFF <= off < SARADC_OFF + 0x100:
            return self._saradc_read(off, size)

        # AES status: pretend every block transform has completed (only used
        # by the UART programming protocol).
        if AES_OFF <= off < AES_OFF + 0x40:
            reg = off - AES_OFF
            if reg == 0x04:        # AES_SR
                return 1 << 0      # CCF complete
            if reg == 0x0C:        # AES_DOUTR
                return 0
            return self._load(self.mmio, off, size)

        # PWM_PLUS0
        if PWM_PLUS0_OFF <= off < PWM_PLUS0_OFF + 0x100:
            return self._load(self.mmio, off, size)

        # Generic backing store for SYSCON/PMU/DMA/CRC/PORTCON/flash/etc.
        return self._load(self.mmio, off, size)

    def _mmio_write(self, off: int, size: int, value: int) -> None:
        value &= (1 << (size * 8)) - 1

        if GPIOA_OFF <= off < GPIOA_OFF + 8:
            self._gpio_write(0, off - GPIOA_OFF, value)
            return
        if GPIOB_OFF <= off < GPIOB_OFF + 8:
            self._gpio_write(1, off - GPIOB_OFF, value)
            return
        if GPIOC_OFF <= off < GPIOC_OFF + 8:
            self._gpio_write(2, off - GPIOC_OFF, value)
            return

        if UART1_OFF <= off < UART1_OFF + 0x40:
            reg = off - UART1_OFF
            if reg == UART_TDR:
                self.uart_output.append(value & 0xFF)
                return
            self._store(self.mmio, off, size, value)
            return

        if SPI0_OFF <= off < SPI0_OFF + 0x40:
            reg = off - SPI0_OFF
            self._store(self.mmio, off, size, value)
            if reg == 0x04:        # WDR write: one byte out to the ST7565
                a0 = (self.gpio_latch[1] >> 9) & 1
                if a0:
                    self.lcd.write_data(value & 0xFF)
                else:
                    self.lcd.write_command(value & 0xFF)
            return

        if SARADC_OFF <= off < SARADC_OFF + 0x100:
            self._store(self.mmio, off, size, value)
            return

        self._store(self.mmio, off, size, value)

    def _saradc_read(self, off: int, size: int) -> int:
        reg = off - SARADC_OFF
        if SARADC_CH0_OFF <= reg < SARADC_CH0_OFF + 16 * 8:
            ch = (reg - SARADC_CH0_OFF) // 8
            ch_reg = (reg - SARADC_CH0_OFF) % 8
            if ch_reg == SARADC_CH_STAT:
                return 1           # EOC complete
            if ch_reg == SARADC_CH_DATA:
                if ch == 4:        # battery voltage
                    return self._battery_raw() & 0xFFF
                if ch == 9:        # battery current
                    return self.current_raw & 0xFFF
                return 0
        return self._load(self.mmio, off, size)

    def _battery_raw(self) -> int:
        cal = self.eeprom.data[0x1F46] | (self.eeprom.data[0x1F47] << 8)
        if cal == 0:
            cal = DEFAULT_BATTERY_CALIBRATION[3]
        raw = int(round(self.battery_voltage_10mv * cal / 760.0))
        return max(0, min(0xFFF, raw))

    # ---------------- SCS: SysTick ----------------

    def _scs_read(self, off: int, size: int) -> int:
        if off == SCS_SYST_CSR:
            return self.systick_csr
        if off == SCS_SYST_RVR:
            return self.systick_rvr
        if off == SCS_SYST_CALIB:
            return 0
        if off == SCS_SYST_CVR:
            if self.systick_csr & 1:
                modulus = (self.systick_rvr + 1) or 0x1000000
                self.systick_val = (self.systick_val - self.SYSTICK_STEP) % modulus
            return self.systick_val
        return self._load(self.scs, off, size)

    def _scs_write(self, off: int, size: int, value: int) -> None:
        if off == SCS_SYST_CSR:
            self.systick_csr = value & 0x7
        elif off == SCS_SYST_RVR:
            self.systick_rvr = value & 0xFFFFFF
        elif off == SCS_SYST_CVR:
            self.systick_val = 0
        else:
            self._store(self.scs, off, size, value)

    # ---------------- GPIO ----------------

    def _gpio_read(self, port: int, reg: int) -> int:
        if reg == 0:  # DATA
            return self._gpio_data_read(port)
        if reg == 4:  # DIR
            return self.gpio_dir[port]
        return 0

    def _gpio_write(self, port: int, reg: int, value: int) -> None:
        if reg == 0:  # DATA
            old_latch = self.gpio_latch[port]
            new_latch = value & 0xFFFF
            self.gpio_latch[port] = new_latch
            self._gpio_lines_changed(port, old_latch, self.gpio_dir[port],
                                     new_latch, self.gpio_dir[port])
        elif reg == 4:  # DIR
            latch = self.gpio_latch[port]
            old_dir = self.gpio_dir[port]
            new_dir = value & 0xFFFF
            self.gpio_dir[port] = new_dir
            self._gpio_lines_changed(port, latch, old_dir, latch, new_dir)

    def _gpio_lines_changed(self, port: int, old_latch: int, old_dir: int,
                            new_latch: int, new_dir: int) -> None:
        if port == 0:
            old_scl = (old_latch >> 10) & 1
            new_scl = (new_latch >> 10) & 1
            old_sda = (old_latch >> 11) & 1 if (old_dir >> 11) & 1 else 1
            new_sda = (new_latch >> 11) & 1 if (new_dir >> 11) & 1 else 1
            if old_scl != new_scl or old_sda != new_sda:
                self.eeprom.update(old_scl, old_sda, new_scl, new_sda)
        elif port == 1:
            old_res = (old_latch >> 11) & 1
            new_res = (new_latch >> 11) & 1
            if old_res == 1 and new_res == 0:
                self.lcd.reset()
        elif port == 2:
            # BK4819 only cares about its output latch lines (dir is output)
            if old_latch != new_latch:
                self.bk4819.update(old_latch, new_latch)

    def _gpio_data_read(self, port: int) -> int:
        latch = self.gpio_latch[port]
        direction = self.gpio_dir[port]
        if port == 0:
            value = (latch & direction) | ((~direction) & 0xFFFF)
            # Keypad columns A3..A6 (inputs with pull-ups)
            col_low = 0
            for name, col_pin in SIDE_KEYS.items():
                if name in self.pressed_keys:
                    col_low |= 1 << col_pin
            for name, (row_pin, col_pin) in KEYPAD.items():
                if name in self.pressed_keys:
                    if (direction & (1 << row_pin)) and not (latch & (1 << row_pin)):
                        col_low |= 1 << col_pin
            value &= ~(col_low & ~direction)
            # EEPROM SDA on A11 when it is an input
            if not (direction & (1 << 11)):
                if self.eeprom.sda_input == 0:
                    value &= ~(1 << 11)
                else:
                    value |= 1 << 11
            return value & 0xFFFF
        if port == 2:
            value = (latch & direction) | ((~direction) & 0xFFFF)
            # PTT on C5, active low
            if not (direction & (1 << 5)) and "PTT" in self.pressed_keys:
                value &= ~(1 << 5)
            # BK4819 SDA on C2 when input
            if not (direction & (1 << 2)):
                if self.bk4819.sda_out == 0:
                    value &= ~(1 << 2)
                else:
                    value |= 1 << 2
            return value & 0xFFFF
        # GPIOB
        return ((latch & direction) | ((~direction) & 0xFFFF)) & 0xFFFF

    # ---------------- keys ----------------

    def press_key(self, name: str) -> None:
        name = name.upper()
        if name not in ALL_KEYS:
            raise KeyError(f"unknown key {name!r}; expected one of {ALL_KEYS}")
        if name not in self.pressed_keys:
            self.pressed_keys.add(name)
            self._key_press_tick[name] = self.tick_count
            self._key_release_tick.pop(name, None)

    def release_key(self, name: str) -> None:
        name = name.upper()
        if name not in self.pressed_keys:
            return
        pressed_tick = self._key_press_tick.get(name, self.tick_count)
        if self.tick_count - pressed_tick < self.MIN_KEY_TICKS:
            self._key_release_tick[name] = pressed_tick + self.MIN_KEY_TICKS
        else:
            self._do_release(name)

    def _do_release(self, name: str) -> None:
        self.pressed_keys.discard(name)
        self._key_press_tick.pop(name, None)
        self._key_release_tick.pop(name, None)

    def _process_pending_releases(self) -> None:
        for name in list(self._key_release_tick):
            if self.tick_count >= self._key_release_tick[name]:
                self._do_release(name)

    # ---------------- LCD / misc inspection ----------------

    def backlight_level(self) -> float:
        comp = self._load(self.mmio, PWM_PLUS0_OFF + PWM_CH0_COMP, 4) & 0xFFFFFFFF
        # Full brightness is 255 * 4 = 1020 in the firmware's table
        return max(0.0, min(1.0, comp / 1020.0))

    def render_lcd_rgb(self) -> bytearray:
        return self.lcd.render_rgb(self.backlight_level())

    def save_screenshot(self, path: str | Path, scale: int = 4) -> None:
        from PIL import Image
        rgb = self.render_lcd_rgb()
        img = Image.frombytes("RGB", (128, 64), bytes(rgb))
        if scale > 1:
            img = img.resize((128 * scale, 64 * scale), Image.NEAREST)
        img.save(path)

    def uart_text(self) -> str:
        return self.uart_output.decode("utf-8", "replace")

    def eeprom_save(self, force: bool = False) -> None:
        if not self.eeprom_path:
            return
        if not force and not self.eeprom.dirty:
            return
        self.eeprom_path.parent.mkdir(parents=True, exist_ok=True)
        self.eeprom_path.write_bytes(bytes(self.eeprom.data))
        self.eeprom.dirty = False

    # ---------------- CPU execution ----------------

    def _run_main(self, instructions: int) -> None:
        uc = self.uc
        assert uc is not None
        pc = uc.reg_read(UC_ARM_REG_PC)
        try:
            # In UC_MODE_THUMB begin/until addresses need the Thumb bit set
            uc.emu_start(pc | 1, 0, count=instructions)
        except UcError as exc:
            pc = uc.reg_read(UC_ARM_REG_PC)
            raise RuntimeError(f"CPU error at PC=0x{pc:08X}: {exc}") from exc

    def _inject_systick(self) -> None:
        """Call the firmware's SysTick handler once, preserving CPU state."""
        uc = self.uc
        assert uc is not None
        ctx = uc.context_save()
        sp = uc.reg_read(UC_ARM_REG_SP)
        uc.reg_write(UC_ARM_REG_SP, (sp - 0x100) & ~7)
        uc.reg_write(UC_ARM_REG_LR, SENTINEL | 1)
        uc.reg_write(UC_ARM_REG_PC, self.systick_handler | 1)
        try:
            uc.emu_start(self.systick_handler | 1, 0, count=200_000)
        except UcError as exc:
            pc = uc.reg_read(UC_ARM_REG_PC)
            uc.context_restore(ctx)
            raise RuntimeError(f"SysTick handler error at PC=0x{pc:08X}: {exc}") from exc
        uc.context_restore(ctx)

    def _next_timeslice_pending(self) -> bool:
        if not self._next_timeslice_addr:
            return False
        uc = self.uc
        assert uc is not None
        return uc.mem_read(self._next_timeslice_addr, 1)[0] != 0

    def _in_boot_wait(self) -> bool:
        if not self._boot_counter_addr:
            return False
        uc = self.uc
        assert uc is not None
        return uc.mem_read(self._boot_counter_addr, 1)[0] != 0

    def run_tick(self) -> None:
        """Advance the firmware by one 10ms SysTick period."""
        boot_fast = self._in_boot_wait()
        if not boot_fast and self._boot_counter_addr is None and self._pending_streak > 10:
            # No ELF symbols available and the timeslice flag has been pending
            # for many ticks: almost certainly the boot wait loop.  Use the
            # small slice so emulation stays fast.
            boot_fast = True

        if boot_fast:
            # The firmware busy-polls the keypad while showing the power-on
            # screen.  A small instruction slice per tick is plenty to notice
            # a key press and avoids emulating millions of pointless loops.
            self._run_main(self.BOOT_TICK_INSTRUCTIONS)
            pending = False
        else:
            self._run_main(self.instructions_per_tick)
            pending = self._next_timeslice_pending()

            # If the firmware hasn't yet started the previous timeslice
            # handler, give it more time so no ticks are silently coalesced.
            if pending:
                for _ in range(20):
                    self._run_main(50_000)
                    if not self._next_timeslice_pending():
                        pending = False
                        break

        self._pending_streak = self._pending_streak + 1 if pending else 0

        self._inject_systick()
        self.tick_count += 1
        self.emulated_seconds = self.tick_count / self.TICK_HZ
        self._process_pending_releases()
        if self.eeprom.dirty and (time.monotonic() - self._eeprom_dirty_at) > 1.0:
            self._eeprom_dirty_at = time.monotonic()
            self.eeprom_save()

    def run_ticks(self, ticks: int, on_tick=None, sleep: bool = False) -> None:
        """Run a number of ticks.  `on_tick(emulator)` is called after each."""
        for _ in range(ticks):
            t0 = time.monotonic()
            self.run_tick()
            self.run_time += time.monotonic() - t0
            if on_tick:
                on_tick(self)
            if sleep:
                time.sleep(0.01)

    # ---------------- convenience wrappers for tests ----------------

    def inject_fsk_capture(self, capture: bytes, *, finish: bool = True) -> None:
        """Queue a raw FSK line-level bit capture for the BK4819 RX engine."""
        self.bk4819.inject_rx_capture(capture, finish=finish)

    def read_ram(self, addr: int, size: int) -> bytes:
        assert self.uc is not None
        return bytes(self.uc.mem_read(addr, size))

    def read_symbol(self, name: str, size: int = 4) -> int | None:
        addr = self.symbols.get(name)
        if not addr:
            return None
        data = self.read_ram(addr, size)
        return int.from_bytes(data, "little")

    def close(self) -> None:
        self.eeprom_save(force=True)


def find_default_firmware(repo_root: Path) -> Path | None:
    for name in ("f4hwn.bin", "firmware.bin"):
        candidate = repo_root / name
        if candidate.exists():
            return candidate
    return None


if __name__ == "__main__":
    # Tiny smoke test: boot for 3 emulated seconds and dump UART + screenshot
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--firmware", default=None)
    parser.add_argument("--eeprom", default=None)
    parser.add_argument("--ticks", type=int, default=350)
    parser.add_argument("--screenshot", default=None)
    args = parser.parse_args()

    repo = Path(__file__).resolve().parent.parent
    fw = Path(args.firmware) if args.firmware else find_default_firmware(repo)
    if fw is None:
        raise SystemExit("firmware .bin not found; build it first")
    emu = UVK5Emulator(fw, args.eeprom, persist_eeprom=False)
    emu.run_ticks(args.ticks)
    print(f"ticks={emu.tick_count} time={emu.emulated_seconds:.1f}s wall={emu.run_time:.2f}s")
    print("UART:", repr(emu.uart_text()))
    if args.screenshot:
        emu.save_screenshot(args.screenshot)
        print("screenshot:", args.screenshot)
