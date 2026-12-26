#!/usr/bin/env python3
"""Pygame front-end for the UV-K5 firmware emulator."""

from __future__ import annotations

import time
from pathlib import Path

import pygame

from uvk5_emu import ALL_KEYS, UVK5Emulator

# ---------------------------------------------------------------------------
# Layout
# ---------------------------------------------------------------------------

WINDOW_W, WINDOW_H = 880, 580
LCD_SCALE = 4
LCD_W, LCD_H = 128 * LCD_SCALE, 64 * LCD_SCALE
LCD_RECT = pygame.Rect(44, 46, LCD_W, LCD_H)
BEZEL_RECT = pygame.Rect(32, 34, LCD_W + 24, LCD_H + 24)

# 4x4 keypad exactly as wired in the UV-K5 matrix
KEYPAD_ROWS = [
    ["MENU", "1", "4", "7"],
    ["UP",   "2", "5", "8"],
    ["DOWN", "3", "6", "9"],
    ["EXIT", "STAR", "0", "F"],
]
KEY_LABELS = {"STAR": "*", "SIDE1": "SIDE1", "SIDE2": "SIDE2", "PTT": "PTT"}

KEY_W, KEY_H, KEY_GAP = 122, 44, 8
KEYPAD_X = LCD_RECT.x
KEYPAD_Y = LCD_RECT.bottom + 22

# Colours
BG = (24, 28, 34)
PANEL = (39, 45, 54)
PANEL_BORDER = (62, 71, 84)
BEZEL = (15, 18, 22)
BTN = (58, 66, 79)
BTN_BORDER = (92, 103, 120)
BTN_TEXT = (230, 235, 242)
BTN_ACTIVE = (70, 145, 225)
BTN_ACTIVE_BORDER = (140, 195, 255)
PTT_BTN = (110, 45, 45)
PTT_BORDER = (160, 80, 80)
PTT_ACTIVE = (200, 65, 65)
SIDEBAR = (32, 38, 46)
MUTED = (150, 160, 174)
ACCENT = (120, 200, 255)


def _build_buttons() -> list[tuple[str, pygame.Rect, str]]:
    buttons: list[tuple[str, pygame.Rect, str]] = []
    for r, row in enumerate(KEYPAD_ROWS):
        for c, key in enumerate(row):
            x = KEYPAD_X + c * (KEY_W + KEY_GAP)
            y = KEYPAD_Y + r * (KEY_H + KEY_GAP)
            rect = pygame.Rect(x, y, KEY_W, KEY_H)
            buttons.append((key, rect, KEY_LABELS.get(key, key)))
    return buttons


KEYPAD_BUTTONS = _build_buttons()

SIDE_PANEL = pygame.Rect(600, 16, 264, 548)
PTT_RECT = pygame.Rect(616, 52, 232, 62)
SIDE1_RECT = pygame.Rect(616, 126, 112, 46)
SIDE2_RECT = pygame.Rect(736, 126, 112, 46)
RESET_RECT = pygame.Rect(616, 184, 112, 38)
SHOT_RECT = pygame.Rect(736, 184, 112, 38)
QUIT_RECT = pygame.Rect(616, 226, 232, 32)


# ---------------------------------------------------------------------------
# GUI
# ---------------------------------------------------------------------------

class EmulatorGUI:
    def __init__(self, emu: UVK5Emulator) -> None:
        self.emu = emu
        self.running = True
        self.mouse_key: str | None = None
        self.kb_keys: dict[int, str] = {}
        self.lcd_cache_key: tuple | None = None
        self.lcd_surface: pygame.Surface | None = None
        self.toast = ""
        self.toast_until = 0.0
        self.uart_text_cache = ""
        self.next_tick_time = time.monotonic()

        self._init_fonts()

    def _init_fonts(self) -> None:
        def font(size: int, bold: bool = False) -> pygame.font.Font:
            try:
                return pygame.font.SysFont("dejavusans,arial", size, bold=bold)
            except Exception:
                return pygame.font.Font(None, size)

        def mono(size: int, bold: bool = False) -> pygame.font.Font:
            try:
                return pygame.font.SysFont("dejavusansmono,monospace,couriernew", size, bold=bold)
            except Exception:
                return pygame.font.Font(None, size)

        self.font_btn = font(19, True)
        self.font_small_btn = font(15, True)
        self.font_side = font(14, True)
        self.font_title = font(20, True)
        self.font_text = font(14)
        self.font_mono = mono(13)
        self.font_mono_small = mono(12)

    # ---------------- input ----------------

    def _radio_key_for_keydown(self, event: pygame.event.Event) -> str | None:
        key = event.key
        if key == pygame.K_UP:
            return "UP"
        if key == pygame.K_DOWN:
            return "DOWN"
        if key in (pygame.K_ESCAPE, pygame.K_BACKSPACE):
            return "EXIT"
        if key == pygame.K_SPACE:
            return "PTT"
        if key in (pygame.K_ASTERISK, pygame.K_KP_MULTIPLY):
            return "STAR"
        ch = (event.unicode or "").lower()
        if ch == "*":
            return "STAR"
        if ch in "0123456789":
            return ch
        if ch == "m":
            return "MENU"
        if ch == "f":
            return "F"
        if ch == "e":
            return "EXIT"
        if ch == "q":
            return "SIDE1"
        if ch == "w":
            return "SIDE2"
        if ch == "p":
            return "PTT"
        return None

    def _show_toast(self, text: str, seconds: float = 2.5) -> None:
        self.toast = text
        self.toast_until = time.monotonic() + seconds

    def _take_screenshot(self) -> None:
        out_dir = Path(__file__).resolve().parent / "screenshots"
        out_dir.mkdir(exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        path = out_dir / f"uvk5_{stamp}.png"
        self.emu.save_screenshot(path, scale=4)
        self._show_toast(f"Saved {path.name}")

    def _reset(self) -> None:
        try:
            self.emu.reset(reload_firmware=True)
        except Exception as exc:
            self._show_toast(f"Reload failed: {exc}", seconds=4.0)
            return
        self.mouse_key = None
        self.kb_keys.clear()
        self.uart_text_cache = ""
        self.lcd_cache_key = None
        self._show_toast("Firmware reloaded & reset")

    def _release_all_keys(self) -> None:
        for k in list(self.kb_keys.values()):
            self.emu.release_key(k)
        self.kb_keys.clear()
        if self.mouse_key:
            self.emu.release_key(self.mouse_key)
            self.mouse_key = None

    def handle_event(self, event: pygame.event.Event) -> None:
        if event.type == pygame.QUIT:
            self.running = False
            return

        if event.type == pygame.KEYDOWN:
            if event.key == pygame.K_F12:
                self._take_screenshot()
                return
            if event.key == pygame.K_F5:
                self._reset()
                return
            if event.key == pygame.K_q and (event.mod & pygame.KMOD_CTRL):
                self.running = False
                return
            if event.key in self.kb_keys:
                return
            key = self._radio_key_for_keydown(event)
            if key is not None:
                self.kb_keys[event.key] = key
                self.emu.press_key(key)
            return

        if event.type == pygame.KEYUP:
            key = self.kb_keys.pop(event.key, None)
            if key is not None:
                self.emu.release_key(key)
            return

        if event.type == pygame.WINDOWFOCUSLOST:
            self._release_all_keys()
            return

        if event.type == pygame.MOUSEBUTTONDOWN and event.button == 1:
            pos = event.pos
            if RESET_RECT.collidepoint(pos):
                self._reset()
                return
            if SHOT_RECT.collidepoint(pos):
                self._take_screenshot()
                return
            if QUIT_RECT.collidepoint(pos):
                self.running = False
                return
            if PTT_RECT.collidepoint(pos):
                self.mouse_key = "PTT"
                self.emu.press_key("PTT")
                return
            if SIDE1_RECT.collidepoint(pos):
                self.mouse_key = "SIDE1"
                self.emu.press_key("SIDE1")
                return
            if SIDE2_RECT.collidepoint(pos):
                self.mouse_key = "SIDE2"
                self.emu.press_key("SIDE2")
                return
            for key, rect, _ in KEYPAD_BUTTONS:
                if rect.collidepoint(pos):
                    self.mouse_key = key
                    self.emu.press_key(key)
                    return
            return

        if event.type == pygame.MOUSEBUTTONUP and event.button == 1:
            if self.mouse_key is not None:
                self.emu.release_key(self.mouse_key)
                self.mouse_key = None
            return

    # ---------------- timing ----------------

    def run_due_ticks(self, max_ticks: int = 4) -> None:
        now = time.monotonic()
        ticks = 0
        while now >= self.next_tick_time and ticks < max_ticks:
            self.emu.run_tick()
            self.next_tick_time += 1.0 / self.emu.TICK_HZ
            ticks += 1
        # If the emulator is slower than real time, don't build up a huge
        # backlog; just continue from "now".
        if time.monotonic() - self.next_tick_time > 0.25:
            self.next_tick_time = time.monotonic()

    # ---------------- drawing ----------------

    def _get_lcd_surface(self) -> pygame.Surface:
        lcd = self.emu.lcd
        backlight_q = int(round(self.emu.backlight_level() * 255))
        cache_key = (id(lcd), lcd.version, backlight_q)
        if cache_key != self.lcd_cache_key or self.lcd_surface is None:
            rgb = self.emu.render_lcd_rgb()
            raw = pygame.image.frombuffer(bytes(rgb), (128, 64), "RGB")
            self.lcd_surface = pygame.transform.scale(raw, (LCD_W, LCD_H))
            self.lcd_cache_key = cache_key
        return self.lcd_surface

    def _draw_button(self, surface: pygame.Surface, rect: pygame.Rect, label: str,
                     active: bool = False, font: pygame.font.Font | None = None,
                     color: tuple = BTN, active_color: tuple = BTN_ACTIVE,
                     border: tuple = BTN_BORDER, active_border: tuple = BTN_ACTIVE_BORDER) -> None:
        fill = active_color if active else color
        edge = active_border if active else border
        pygame.draw.rect(surface, fill, rect, border_radius=8)
        pygame.draw.rect(surface, edge, rect, width=2, border_radius=8)
        f = font or self.font_btn
        text = f.render(label, True, BTN_TEXT)
        surface.blit(text, text.get_rect(center=rect.center))

    def _draw_text_lines(self, surface: pygame.Surface, lines: list[str], x: int, y: int,
                         font: pygame.font.Font, color: tuple, line_h: int) -> int:
        for line in lines:
            img = font.render(line, True, color)
            surface.blit(img, (x, y))
            y += line_h
        return y

    def _wrap_text(self, text: str, font: pygame.font.Font, max_width: int) -> list[str]:
        words = text.split(" ")
        lines: list[str] = []
        cur = ""
        for word in words:
            test = word if not cur else cur + " " + word
            if font.size(test)[0] <= max_width:
                cur = test
            else:
                if cur:
                    lines.append(cur)
                cur = word
        if cur:
            lines.append(cur)
        return lines

    def draw(self, screen: pygame.Surface) -> None:
        screen.fill(BG)

        # Radio body panel
        radio_rect = pygame.Rect(16, 16, 568, WINDOW_H - 32)
        pygame.draw.rect(screen, PANEL, radio_rect, border_radius=14)
        pygame.draw.rect(screen, PANEL_BORDER, radio_rect, width=2, border_radius=14)

        # LCD bezel + screen
        pygame.draw.rect(screen, BEZEL, BEZEL_RECT, border_radius=8)
        pygame.draw.rect(screen, (45, 52, 62), BEZEL_RECT, width=2, border_radius=8)
        lcd_surface = self._get_lcd_surface()
        screen.blit(lcd_surface, LCD_RECT.topleft)

        # Keypad
        for key, rect, label in KEYPAD_BUTTONS:
            active = key in self.emu.pressed_keys
            self._draw_button(screen, rect, label, active=active, font=self.font_btn)

        # Side panel
        pygame.draw.rect(screen, SIDEBAR, SIDE_PANEL, border_radius=14)
        pygame.draw.rect(screen, PANEL_BORDER, SIDE_PANEL, width=2, border_radius=14)
        title = self.font_title.render("UV-K5 Emulator", True, BTN_TEXT)
        screen.blit(title, (616, 22))

        # Side buttons
        self._draw_button(screen, PTT_RECT, "PTT  [Space]", "PTT" in self.emu.pressed_keys,
                          font=self.font_btn, color=PTT_BTN, active_color=PTT_ACTIVE,
                          border=PTT_BORDER, active_border=(255, 140, 140))
        self._draw_button(screen, SIDE1_RECT, "SIDE1 [Q]", "SIDE1" in self.emu.pressed_keys,
                          font=self.font_side)
        self._draw_button(screen, SIDE2_RECT, "SIDE2 [W]", "SIDE2" in self.emu.pressed_keys,
                          font=self.font_side)
        self._draw_button(screen, RESET_RECT, "Reload [F5]", False, font=self.font_side)
        self._draw_button(screen, SHOT_RECT, "Shot [F12]", False, font=self.font_side)
        self._draw_button(screen, QUIT_RECT, "Quit [Ctrl+Q]", False, font=self.font_side)

        # Status block
        y = 272
        fw_name = self.emu.firmware_path.name
        status_lines = [
            f"Firmware: {fw_name}",
            f"Time: {self.emu.emulated_seconds:6.2f} s   Tick: {self.emu.tick_count}",
            f"Battery: {self.emu.battery_voltage_10mv / 100:.2f} V   "
            f"Backlight: {int(round(self.emu.backlight_level() * 100))}%",
        ]
        y = self._draw_text_lines(screen, status_lines, 616, y, self.font_text, MUTED, 19)

        # UART log
        y += 10
        screen.blit(self.font_side.render("UART output", True, ACCENT), (616, y))
        y += 20
        uart_text = self.emu.uart_text().replace("\r", "")
        if uart_text != self.uart_text_cache:
            self.uart_text_cache = uart_text
        log_lines: list[str] = []
        for line in uart_text.splitlines():
            log_lines.extend(self._wrap_text(line, self.font_mono_small, 232))
        if not log_lines:
            log_lines = ["(no output yet)"]
        log_lines = log_lines[-6:]
        y = self._draw_text_lines(screen, log_lines, 616, y, self.font_mono_small,
                                  (185, 200, 210), 15)

        # Key help
        y = 468
        help_lines = [
            "M=Menu  Arrows=Up/Down",
            "E/Esc=Exit  *=Star  F=Func",
            "0-9=Digits  P/Space=PTT",
            "Q=SIDE1  W=SIDE2",
            "Or click/hold buttons above",
        ]
        self._draw_text_lines(screen, help_lines, 616, y, self.font_mono_small, MUTED, 14)

        # Toast / feedback
        if self.toast and time.monotonic() < self.toast_until:
            img = self.font_mono_small.render(self.toast, True, ACCENT)
            screen.blit(img, (616, SIDE_PANEL.bottom - 22))

    # ---------------- main loop ----------------

    def run(self) -> None:
        pygame.display.set_caption(f"UV-K5 Emulator - {self.emu.firmware_path.name}")
        screen = pygame.display.get_surface()
        clock = pygame.time.Clock()
        assert screen is not None
        self.next_tick_time = time.monotonic()
        while self.running:
            for event in pygame.event.get():
                self.handle_event(event)
            self.run_due_ticks()
            self.draw(screen)
            pygame.display.flip()
            clock.tick(60)


def run_gui(emu: UVK5Emulator) -> None:
    pygame.init()
    pygame.display.set_mode((WINDOW_W, WINDOW_H))
    gui = EmulatorGUI(emu)
    try:
        gui.run()
    finally:
        pygame.quit()
