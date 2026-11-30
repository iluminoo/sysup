#!/usr/bin/env python3
"""Painel do sysup — HUD de atualização com visual angular (preto/vermelho)."""
from __future__ import annotations

import argparse
import json
import math
import os
import random
import re
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import cairo
import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (  # noqa: E402
    HISTORY_FILE,
    ICONS,
    LABELS,
    LIB_DIR,
    LOG_DIR,
    SOCKET_FILE,
    STATUS_LABELS,
    STAGES,
    elapsed,
    fmt_bytes,
    fmt_duration,
    fmt_when,
    load_config,
    load_json,
    load_state,
    save_config,
)

VERSION = "1.1.0"

RED = (1.00, 0.17, 0.27)
AMBER = (1.00, 0.82, 0.25)
WHITE = (0.96, 0.95, 0.94)
MINT = (0.36, 1.00, 0.69)
DIM = (0.48, 0.48, 0.58)
STAGE_COLORS = {"pacman": RED, "flatpak": AMBER, "yay": WHITE}

# Visual: contraste duro, cortes oblíquos, sombra descartável e tipão torto.
CSS = """
.sysup-window { background-color: #08080e; color: #f2f0ec; }
.sysup-window headerbar {
    background: linear-gradient(180deg, rgba(26,22,34,0.96), rgba(9,9,15,0.96));
    border-bottom: 1px solid rgba(255,43,70,0.35);
}
.glass-card {
    background: linear-gradient(150deg, rgba(27,26,40,0.90), rgba(12,12,20,0.94));
    border: 1px solid rgba(255,255,255,0.09);
    border-radius: 12px;
    padding: 16px;
}
.hud-label {
    font-family: monospace;
    font-size: 10px;
    letter-spacing: 1.5px;
    color: #85869a;
}
.hud-value { font-family: monospace; font-size: 20px; font-weight: bold; color: #f2f0ec; }
.hud-value-sm { font-family: monospace; font-size: 14px; font-weight: bold; color: #e6e4df; }
.hud-stage-name {
    font-family: monospace;
    font-size: 15px;
    font-weight: bold;
    letter-spacing: 1.2px;
    font-style: italic;
}
.hud-section {
    font-family: monospace;
    font-size: 11px;
    font-weight: bold;
    font-style: italic;
    letter-spacing: 2px;
    color: #ff2b46;
}
.hero-sub { font-family: monospace; font-size: 12px; color: #b8b8c6; }
.led { font-size: 16px; }
.led-pending, .led-skipped { color: #4a4a5c; }
.led-running { color: #ff2b46; }
.led-paused { color: #ffd23f; }
.led-success { color: #5dffb0; }
.led-failed, .led-cancelled, .led-interrupted { color: #ff2b46; }
.pill {
    font-family: monospace;
    font-size: 10px;
    font-weight: bold;
    font-style: italic;
    letter-spacing: 1px;
    padding: 2px 9px;
    border-radius: 3px;
    background: rgba(255,255,255,0.06);
}
.pill-running { color: #fff; background: #ff2b46; }
.pill-paused { color: #17130a; background: #ffd23f; }
.pill-success { color: #0d1a12; background: #5dffb0; }
.pill-failed, .pill-cancelled, .pill-interrupted { color: #fff; background: #a31229; }
.pill-pending, .pill-skipped { color: #85869a; }
.hud-notes > header { background: rgba(10,10,17,0.75); }
.hud-notes > header tabs tab {
    font-family: monospace;
    font-size: 11px;
    font-weight: bold;
    font-style: italic;
    color: #85869a;
    padding: 6px 12px;
    border-bottom: 2px solid transparent;
}
.hud-notes > header tabs tab:checked { color: #ff2b46; border-bottom-color: #ff2b46; }
textview.hud-term {
    background: #06060b;
    color: #c7c9d4;
    font-family: monospace;
    font-size: 11px;
}
.hud-bottom {
    background: rgba(10,10,16,0.96);
    border-top: 1px solid rgba(255,43,70,0.45);
    padding: 5px 16px;
    font-family: monospace;
    font-size: 10px;
    color: #85869a;
}
button:focus-visible, .hud-click:focus-visible { outline: 2px solid #ff2b46; }
"""

STATUS_CSS = {name: f"pill-{name}" for name in STATUS_LABELS}
LED_CSS = {name: f"led-{name}" for name in STATUS_LABELS}

# Verbos de jogo no cartão; o significado técnico continua no `detail`.
STATUS_VERBS = {
    "pending": "READY",
    "running": "GO!",
    "paused": "HOLD",
    "success": "CLEAR",
    "failed": "MISS",
    "skipped": "SKIP",
    "cancelled": "ABORT",
    "interrupted": "MISS",
}


def mono_label(text: str = "", css: str | None = None, ellipsis: bool = False) -> Gtk.Label:
    widget = Gtk.Label(label=text, xalign=0)
    if css:
        widget.add_css_class(css)
    if ellipsis:
        widget.set_ellipsize(Pango.EllipsizeMode.END)
    return widget


def stat_cell(caption: str, css: str = "hud-value-sm") -> tuple[Gtk.Box, Gtk.Label]:
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
    box.set_hexpand(True)
    value = mono_label("—", css, ellipsis=True)
    value.set_hexpand(True)
    box.append(mono_label(caption, "hud-label"))
    box.append(value)
    return box, value


def clear_classes(widget: Gtk.Widget, classes: list[str]) -> None:
    for css_class in classes:
        widget.remove_css_class(css_class)


# --- gráficos Cairo ---------------------------------------------------------

class HudBackground(Gtk.DrawingArea):
    """Base: halftone, speed lines, '5' fantasma e slash vermelho no canto."""

    def __init__(self) -> None:
        super().__init__(hexpand=True, vexpand=True)
        self.set_draw_func(self._draw)

    def _draw(self, _area: Gtk.DrawingArea, cr: cairo.Context, w: int, h: int) -> None:
        cr.set_source_rgb(0.030, 0.030, 0.052)
        cr.paint()

        glow = cairo.RadialGradient(w * 0.10, h * 0.02, 8, w * 0.10, h * 0.02, max(w, h) * 0.9)
        glow.add_color_stop_rgba(0, 0.62, 0.04, 0.13, 0.26)
        glow.add_color_stop_rgba(1, 0, 0, 0, 0)
        cr.set_source(glow)
        cr.rectangle(0, 0, w, h)
        cr.fill()

        # speed lines saindo do canto superior direito
        for i in range(30):
            y = h * 0.03 + i * (h / 30)
            length = 30 + (i % 6) * 28 + (i * 17) % 52
            cr.set_source_rgba(*RED, 0.035 + (i % 4) * 0.018)
            cr.set_line_width(1 + (i % 3) * 0.6)
            cr.move_to(w - length, y)
            cr.line_to(w, y - length * 0.32)
            cr.stroke()

        # halftone de impressão fanzine
        cr.set_source_rgba(1, 1, 1, 0.028)
        for y in range(6, int(h), 10):
            for x in range(6, int(w), 10):
                cr.arc(x, y, 0.9, 0, 2 * math.pi)
                cr.fill()

        # "5" fantasma — assinatura visual da série
        cr.save()
        cr.select_font_face("Sans", cairo.FONT_SLANT_ITALIC, cairo.FONT_WEIGHT_BOLD)
        cr.set_font_size(min(h * 0.52, 400))
        cr.set_source_rgba(*WHITE, 0.022)
        cr.move_to(w * 0.62, h * 0.80)
        cr.show_text("5")
        cr.restore()

        # slash angular no canto: branco fino + vermelho agressivo
        cr.set_source_rgba(*RED, 0.18)
        cr.move_to(w, 0)
        cr.line_to(w, 175)
        cr.line_to(w - 235, 0)
        cr.close_path()
        cr.fill()
        cr.set_source_rgba(*WHITE, 0.80)
        cr.move_to(w, 0)
        cr.line_to(w, 9)
        cr.line_to(w - 175, 0)
        cr.close_path()
        cr.fill()
        cr.set_source_rgba(*RED, 0.92)
        cr.move_to(w, 9)
        cr.line_to(w, 56)
        cr.line_to(w - 76, 0)
        cr.line_to(w - 63, 0)
        cr.close_path()
        cr.fill()


class Gauge(Gtk.DrawingArea):
    """Medidor circular com ticks duros, arco vermelho e raios de ALL-OUT."""

    def __init__(self) -> None:
        super().__init__(width_request=150, height_request=150)
        self.value = 0.0
        self.color = RED
        self.radiate = False
        self.set_draw_func(self._draw)

    def set_state(self, value: float, color: tuple[float, float, float], radiate: bool = False) -> None:
        self.value = max(0.0, min(1.0, value))
        self.color = color
        self.radiate = radiate
        self.queue_draw()

    def _draw(self, _area: Gtk.DrawingArea, cr: cairo.Context, w: int, h: int) -> None:
        cx, cy = w / 2, h / 2
        radius = min(w, h) / 2 - 17

        if self.radiate:
            cr.save()
            cr.translate(cx, cy)
            for i in range(32):
                angle = i * 2 * math.pi / 32
                inner = radius + 12
                outer = inner + (26 if i % 2 == 0 else 11)
                cr.set_source_rgba(*RED, 0.60 if i % 2 == 0 else 0.28)
                cr.set_line_width(3 if i % 2 == 0 else 1.5)
                cr.move_to(math.cos(angle) * inner, math.sin(angle) * inner)
                cr.line_to(math.cos(angle) * outer, math.sin(angle) * outer)
                cr.stroke()
            cr.restore()

        for i in range(36):
            angle = -math.pi / 2 + i * 2 * math.pi / 36
            major = i % 3 == 0
            inner = radius - (11 if major else 5)
            cr.set_source_rgba(*WHITE, 0.70 if major else 0.16)
            cr.set_line_width(2 if major else 1)
            cr.move_to(cx + math.cos(angle) * inner, cy + math.sin(angle) * inner)
            cr.line_to(cx + math.cos(angle) * (radius + 4), cy + math.sin(angle) * (radius + 4))
            cr.stroke()

        cr.set_source_rgba(1, 1, 1, 0.09)
        cr.set_line_width(8)
        cr.arc(cx, cy, radius, 0, 2 * math.pi)
        cr.stroke()

        end = -math.pi / 2 + 2 * math.pi * max(0.012, self.value)
        cr.set_source_rgba(*self.color, 0.28)
        cr.set_line_width(22)
        cr.arc(cx, cy, radius, -math.pi / 2, end)
        cr.stroke()
        cr.set_source_rgba(*self.color, 1)
        cr.set_line_width(8)
        cr.arc(cx, cy, radius, -math.pi / 2, end)
        cr.stroke()

        cr.set_source_rgba(*WHITE, 1)
        cr.select_font_face("Sans", cairo.FONT_SLANT_ITALIC, cairo.FONT_WEIGHT_BOLD)
        cr.set_font_size(30)
        text = f"{int(self.value * 100):02d}"
        ext = cr.text_extents(text)
        cr.move_to(cx - (ext.x_bearing + ext.width / 2), cy - (ext.y_bearing + ext.height / 2) - 4)
        cr.show_text(text)
        cr.set_source_rgba(*self.color, 0.95)
        cr.set_font_size(9)
        cr.move_to(cx - 22, cy + 21)
        cr.show_text("SYNC")


class ActivityGraph(Gtk.DrawingArea):
    """Barras inclinadas de atividade (contador de combo)."""

    def __init__(self) -> None:
        super().__init__(height_request=40, hexpand=True)
        self.samples = [0.0] * 80
        self.color = RED
        self.set_draw_func(self._draw)

    def push(self, value: float, color: tuple[float, float, float]) -> None:
        self.samples.pop(0)
        self.samples.append(max(0.0, min(1.0, value)))
        self.color = color
        self.queue_draw()

    def _draw(self, _area: Gtk.DrawingArea, cr: cairo.Context, w: int, h: int) -> None:
        cr.set_source_rgba(1, 1, 1, 0.025)
        cr.rectangle(0, 0, w, h)
        cr.fill()
        step = w / len(self.samples)
        for i, sample in enumerate(self.samples):
            height = 2 + sample * (h - 5)
            x = i * step + 1
            cr.set_source_rgba(*self.color, 0.25 + 0.75 * sample)
            cr.move_to(x, h - 1)
            cr.line_to(x + step * 0.66 + 3, h - 1)
            cr.line_to(x + step * 0.66 + 3, h - height)
            cr.line_to(x, h - height)
            cr.close_path()
            cr.fill()
            if sample > 0.6:
                cr.set_source_rgba(*WHITE, 0.55)
                cr.set_line_width(1)
                cr.move_to(x, h - height)
                cr.line_to(x + step * 0.66 + 3, h - height)
                cr.stroke()


class RansomNoteBanner(Gtk.DrawingArea):
    """Faixa 'ransom note': letra por letra, torta, às vezes invertida, com sombra dura."""

    def __init__(self) -> None:
        super().__init__(height_request=64, hexpand=True)
        self.text = "TAKE YOUR TIME"
        self.emphasis = False
        self.seed = 1
        self.set_draw_func(self._draw)

    def set_text(self, text: str, emphasis: bool = False) -> None:
        if text != self.text or emphasis != self.emphasis:
            self.text = text
            self.emphasis = emphasis
            self.seed = sum((i + 1) * ord(c) for i, c in enumerate(text)) % 9973
            self.queue_draw()

    def _draw(self, _area: Gtk.DrawingArea, cr: cairo.Context, w: int, h: int) -> None:
        def plate(dx: float, dy: float, color: tuple[float, float, float, float]) -> None:
            cr.move_to(10 + dx, 4 + dy)
            cr.line_to(w - 24 + dx, 4 + dy)
            cr.line_to(w - 8 + dx, h - 5 + dy)
            cr.line_to(dx, h - 5 + dy)
            cr.close_path()
            cr.set_source_rgba(*color)
            cr.fill()

        plate(7, 7, (0, 0, 0, 0.95))  # sombra descartável
        plate(0, 0, (*RED, 1.0))

        cr.select_font_face("Sans", cairo.FONT_SLANT_ITALIC, cairo.FONT_WEIGHT_BOLD)
        base_size = min(26.0, max(14.0, (w - 80) / max(1, len(self.text)) * 1.35))
        cr.set_font_size(base_size)
        total = sum(cr.text_extents(c).width for c in self.text) + len(self.text) * 3
        if total > w - 60:
            base_size *= (w - 60) / total
            cr.set_font_size(base_size)

        rng = random.Random(self.seed)
        x = 16.0
        baseline = h * 0.70
        for i, ch in enumerate(self.text):
            if ch == " ":
                x += base_size * 0.42
                continue
            size = base_size * rng.uniform(0.90, 1.08)
            angle = rng.uniform(-0.14, 0.14)
            invert = (i % 5 == 2) or (ch in "!?" and i % 2 == 0)
            cr.save()
            cr.translate(x, baseline + rng.uniform(-2, 2))
            cr.rotate(angle)
            cr.set_font_size(size)
            ext = cr.text_extents(ch)
            cr.set_source_rgba(0, 0, 0, 0.92)
            cr.move_to(3, 3)
            cr.show_text(ch)
            if invert:
                cr.set_source_rgba(*WHITE, 1)
                cr.rectangle(ext.x_bearing - 3, ext.y_bearing - 2, ext.width + 6, ext.height + 4)
                cr.fill()
                cr.set_source_rgba(*RED, 1)
            else:
                cr.set_source_rgba(*WHITE, 1)
            cr.move_to(0, 0)
            cr.show_text(ch)
            cr.restore()
            x += ext.width + rng.uniform(3.0, 6.0)

        if self.emphasis:
            cr.set_source_rgba(*WHITE, 0.60)
            cr.set_line_width(2)
            for k in range(5):
                yy = 8 + k * (h - 16) / 4
                cr.move_to(w - 30 - k * 5, yy)
                cr.line_to(w - 8 - k * 5, yy - 6)
                cr.stroke()


class SlashBar(Gtk.DrawingArea):
    """Barra segmentada em paralelogramos com cortes diagonais."""

    def __init__(self, color: tuple[float, float, float]) -> None:
        super().__init__(height_request=16, hexpand=True)
        self.value = 0.0
        self.color = color
        self.active = False
        self.phase = 0.0
        self.set_draw_func(self._draw)

    def set_state(self, value: float, color: tuple[float, float, float], active: bool) -> None:
        self.value = max(0.0, min(1.0, value))
        self.color = color
        self.active = active
        self.queue_draw()

    def _draw(self, _area: Gtk.DrawingArea, cr: cairo.Context, w: int, h: int) -> None:
        segments = max(8, int(w // 24))
        step = w / segments
        for i in range(segments):
            x = i * step
            filled = i / segments < self.value
            cr.move_to(x + 6, 2)
            cr.line_to(x + step - 3 + 6, 2)
            cr.line_to(x + step - 3, h - 2)
            cr.line_to(x, h - 2)
            cr.close_path()
            cr.set_source_rgba(*self.color, 1 if filled else 0.07)
            cr.fill()
            cr.set_source_rgba(1, 1, 1, 0.22 if filled else 0.10)
            cr.set_line_width(1)
            cr.stroke()

        if self.active and self.value > 0:
            limit = w * self.value
            cr.save()
            cr.rectangle(0, 0, limit, h)
            cr.clip()
            for x in range(-int(h), int(limit) + int(h), 12):
                offset = int(self.phase * 12) % 12
                cr.set_source_rgba(0, 0, 0, 0.22)
                cr.move_to(x + offset, h)
                cr.line_to(x + offset + 6, h)
                cr.line_to(x + offset + 6 + h, 0)
                cr.line_to(x + offset + h, 0)
                cr.close_path()
                cr.fill()
            cr.restore()


class CardPlate(Gtk.DrawingArea):
    """Fundo dos cartões: recorte angular, sombra dura e cunha vermelha quando ativo."""

    def __init__(self, color: tuple[float, float, float], index: int) -> None:
        super().__init__(hexpand=True, vexpand=True)
        self.color = color
        self.index = index
        self.active = False
        self.set_draw_func(self._draw)

    def set_state(self, active: bool) -> None:
        if self.active != active:
            self.active = active
            self.queue_draw()

    @staticmethod
    def _shape(cr: cairo.Context, w: float, h: float, cut: float = 18) -> None:
        cr.move_to(0, cut)
        cr.line_to(cut, 0)
        cr.line_to(w, 0)
        cr.line_to(w, h - cut)
        cr.line_to(w - cut, h)
        cr.line_to(0, h)
        cr.close_path()

    def _draw(self, _area: Gtk.DrawingArea, cr: cairo.Context, w: int, h: int) -> None:
        cut = 18

        cr.save()
        cr.translate(6, 6)
        self._shape(cr, w - 7, h - 7, cut)
        cr.set_source_rgba(0, 0, 0, 0.88)
        cr.fill()
        cr.restore()

        base = cairo.LinearGradient(0, 0, w, h)
        if self.active:
            base.add_color_stop_rgba(0, 0.17, 0.04, 0.08, 0.97)
            base.add_color_stop_rgba(1, 0.05, 0.05, 0.09, 0.98)
        else:
            base.add_color_stop_rgba(0, 0.075, 0.073, 0.11, 0.94)
            base.add_color_stop_rgba(1, 0.040, 0.040, 0.065, 0.96)
        self._shape(cr, w - 1, h - 1, cut)
        cr.set_source(base)
        cr.fill()

        cr.set_line_width(1.6 if self.active else 1)
        cr.set_source_rgba(*(self.color if self.active else WHITE), 0.90 if self.active else 0.12)
        self._shape(cr, w - 1, h - 1, cut)
        cr.stroke()

        if self.active:
            # cunha no corte superior esquerdo + barra lateral
            cr.set_source_rgba(*self.color, 0.98)
            cr.move_to(0, cut)
            cr.line_to(cut, 0)
            cr.line_to(cut + 10, 0)
            cr.line_to(10, cut)
            cr.close_path()
            cr.fill()
            cr.rectangle(0, cut + 5, 4, max(0, h - cut - 12))
            cr.fill()

        cr.set_source_rgba(*self.color, 0.16 if self.active else 0.06)
        for y in range(max(0, int(h) - 24), int(h) - 4, 5):
            for x in range(max(0, int(w) - 42), int(w) - 6, 5):
                cr.arc(x, y, 0.8, 0, 2 * math.pi)
                cr.fill()


class SlashButton(Gtk.DrawingArea):
    """Botão-lâmina: paralelogramo com ponta, sombra dura e clique por gesto."""

    def __init__(self, label: str, primary: bool = False, danger: bool = False) -> None:
        super().__init__(height_request=44, hexpand=True)
        self.add_css_class("hud-click")
        self.label = label
        self.primary = primary
        self.danger = danger
        self.hover = False
        self.on_click: Any = None
        self.set_draw_func(self._draw)

        click = Gtk.GestureClick.new()
        click.connect("released", self._released)
        self.add_controller(click)
        motion = Gtk.EventControllerMotion.new()
        motion.connect("enter", lambda *_: self._set_hover(True))
        motion.connect("leave", lambda *_: self._set_hover(False))
        self.add_controller(motion)

    def set_label(self, label: str) -> None:
        if self.label != label:
            self.label = label
            self.queue_draw()

    def _set_hover(self, value: bool) -> None:
        self.hover = value
        self.queue_draw()

    def _released(self, _gesture: Gtk.GestureClick, _n: int, _x: float, _y: float) -> None:
        if self.get_sensitive() and self.on_click:
            self.on_click()

    @staticmethod
    def _shape(cr: cairo.Context, w: float, h: float, cut: float = 15) -> None:
        cr.move_to(0, 2)
        cr.line_to(w - cut, 2)
        cr.line_to(w, h / 2)
        cr.line_to(w - cut, h - 2)
        cr.line_to(0, h - 2)
        cr.line_to(9, h / 2)
        cr.close_path()

    def _draw(self, _area: Gtk.DrawingArea, cr: cairo.Context, w: int, h: int) -> None:
        sensitive = self.get_sensitive()
        if not sensitive:
            color, text = (0.16, 0.16, 0.22), (0.42, 0.42, 0.50)
        elif self.primary:
            color, text = RED, WHITE
        elif self.danger:
            color, text = (0.42, 0.05, 0.10), WHITE
        else:
            color, text = (0.11, 0.11, 0.17), WHITE

        cr.save()
        cr.translate(5, 5)
        self._shape(cr, w, h)
        cr.set_source_rgba(0, 0, 0, 0.92)
        cr.fill()
        cr.restore()

        self._shape(cr, w, h)
        if self.hover and sensitive:
            cr.set_source_rgba(*(min(1, v * 1.25) for v in color), 1)
        else:
            cr.set_source_rgba(*color, 1)
        cr.fill()
        cr.set_line_width(1.2)
        cr.set_source_rgba(*(WHITE if self.primary else RED), 0.85 if sensitive else 0.25)
        self._shape(cr, w, h)
        cr.stroke()

        cr.select_font_face("Sans", cairo.FONT_SLANT_ITALIC, cairo.FONT_WEIGHT_BOLD)
        size = 13.0
        cr.set_font_size(size)
        while True:
            ext = cr.text_extents(self.label)
            if ext.width <= w - 22 or size <= 8:
                break
            size -= 1
            cr.set_font_size(size)
        cr.set_source_rgba(*text, 1)
        cr.move_to(w / 2 - ext.x_bearing - ext.width / 2, h / 2 - ext.y_bearing - ext.height / 2)
        cr.show_text(self.label)


# --- cartão de etapa --------------------------------------------------------

class StageCard(Gtk.Box):
    def __init__(self, name: str, app: "SysupApp", index: int = 0) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.set_hexpand(True)
        self.name = name
        self.app = app
        self.index = index

        self.plate = CardPlate(STAGE_COLORS[name], index + 1)
        overlay = Gtk.Overlay()
        overlay.set_hexpand(True)
        # o GTK dimensiona o Overlay pelo filho principal (o fundo, sem altura
        # própria), então reservamos a altura do conteúdo explicitamente.
        overlay.set_size_request(-1, 176)
        overlay.set_child(self.plate)
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        content.set_halign(Gtk.Align.FILL)
        content.set_valign(Gtk.Align.FILL)
        content.set_margin_start(22)
        content.set_margin_end(18)
        content.set_margin_top(12)
        content.set_margin_bottom(14)
        overlay.add_overlay(content)
        self.append(overlay)

        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        header.append(mono_label(f"{index + 1:02d}", "hud-label"))
        self.led = mono_label("●", "led led-pending")
        header.append(self.led)
        header.append(mono_label(LABELS[name].upper(), "hud-stage-name"))
        self.status = mono_label("READY", "pill pill-pending")
        header.append(self.status)
        header.append(Gtk.Box(hexpand=True))

        self.skip_button = Gtk.Button.new_from_icon_name("media-skip-forward-symbolic")
        self.skip_button.set_tooltip_text("Pular esta etapa")
        self.skip_button.connect("clicked", lambda *_: app.command("skip"))
        header.append(self.skip_button)
        log_button = Gtk.Button.new_from_icon_name("text-x-generic-symbolic")
        log_button.set_tooltip_text("Ver log")
        log_button.connect("clicked", lambda *_: app.show_log(name))
        header.append(log_button)
        content.append(header)

        self.detail = mono_label("Aguardando a vez...", "hero-sub", ellipsis=True)
        content.append(self.detail)

        self.progress = SlashBar(STAGE_COLORS[name])
        content.append(self.progress)

        grid = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=20)
        cell, self.elapsed_value = stat_cell("TEMPO")
        grid.append(cell)
        cell, self.items_value = stat_cell("ITENS")
        grid.append(cell)
        cell, self.net_value = stat_cell("DOWNLOAD")
        grid.append(cell)
        cell, self.lines_value = stat_cell("LOG")
        grid.append(cell)
        cell, self.exit_value = stat_cell("EXIT")
        grid.append(cell)
        content.append(grid)

    def update(self, stage: dict[str, Any], now: float) -> None:
        status = stage.get("status", "pending")
        clear_classes(self.status, list(STATUS_CSS.values()))
        clear_classes(self.led, list(LED_CSS.values()))
        self.status.add_css_class(STATUS_CSS.get(status, "pill-pending"))
        self.led.add_css_class(LED_CSS.get(status, "led-pending"))
        self.status.set_label(STATUS_VERBS.get(status, status.upper()))
        self.detail.set_label(stage.get("detail") or "—")
        self.elapsed_value.set_label(fmt_duration(elapsed(stage, now)))

        total = int(stage.get("total") or 0)
        items = int(stage.get("items") or 0)
        fraction = min(1.0, items / total) if total else (0.0 if status not in ("running", "paused") else 0.12)
        bar_color = {
            "paused": AMBER,
            "success": MINT,
            "failed": RED,
            "cancelled": RED,
        }.get(status, STAGE_COLORS[self.name])
        self.progress.set_state(fraction, bar_color, status in ("running", "paused"))

        self.items_value.set_label(f"{items}/{total}" if total else str(items))
        downloaded = int(stage.get("bytes") or 0)
        expected = int(stage.get("expected_bytes") or 0)
        self.net_value.set_label(fmt_bytes(downloaded) + (f"/{fmt_bytes(expected)}" if expected else ""))
        self.lines_value.set_label(str(stage.get("lines") or 0))
        code = stage.get("exit_code")
        self.exit_value.set_label("—" if code is None else str(code))
        self.skip_button.set_sensitive(status in ("running", "paused"))

        active = status in ("running", "paused")
        self.plate.set_state(active)
        if active:
            self.queue_draw()


# --- app --------------------------------------------------------------------

class SysupApp(Adw.Application):
    def __init__(self, demo: bool = False) -> None:
        super().__init__(application_id="io.github.sysup.Sysup", flags=Gio.ApplicationFlags.DEFAULT_FLAGS)
        self.demo = demo
        self.window: Adw.ApplicationWindow | None = None
        self.cards: dict[str, StageCard] = {}
        self.textviews: dict[str, Gtk.TextView] = {}
        self.buffers: dict[str, Gtk.TextBuffer] = {}
        self.log_offsets: dict[str, int] = {name: 0 for name in STAGES}
        self.notebook = Gtk.Notebook()
        self.config = load_config()
        self.last_total_lines = 0
        self.current_phase = "idle"
        self._last_phase: str | None = None

    # --- ciclo de vida ------------------------------------------------------
    def do_startup(self) -> None:
        Adw.Application.do_startup(self)
        Adw.StyleManager.get_default().set_color_scheme(Adw.ColorScheme.FORCE_DARK)
        actions = {
            "start": self.on_start,
            "pause": self.on_pause,
            "cancel": self.on_cancel,
            "skip": self.on_skip,
            "refresh": self.on_refresh,
            "preferences": self.on_preferences,
            "history": self.on_history,
            "logs": self.on_logs,
            "about": self.on_about,
        }
        for name, callback in actions.items():
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", callback)
            self.add_action(action)
        self.set_accels_for_action("app.refresh", ["<Ctrl>r"])
        self.set_accels_for_action("app.start", ["<Ctrl>u"])
        self.set_accels_for_action("app.pause", ["<Ctrl>p"])

    def do_activate(self) -> None:
        if self.window is None:
            self.build_window()
        self.window.present()

    def build_window(self) -> None:
        provider = Gtk.CssProvider()
        provider.load_from_data(CSS.encode("utf-8"))
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        )

        self.window = Adw.ApplicationWindow(application=self, title="SYSUP // PHANTOM UPDATE")
        self.window.add_css_class("sysup-window")
        self.window.set_default_size(1000, 870)
        self.window.set_size_request(680, 600)

        overlay = Gtk.Overlay()
        overlay.set_child(HudBackground())
        self.toast_overlay = Adw.ToastOverlay()
        overlay.add_overlay(self.toast_overlay)
        self.window.set_content(overlay)

        view = Adw.ToolbarView()
        self.toast_overlay.set_child(view)
        header = Adw.HeaderBar()
        # HUD limpo: sem controles de janela dentro do app.
        header.set_show_start_title_buttons(False)
        header.set_show_end_title_buttons(False)
        view.add_top_bar(header)
        title_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
        title_box.append(mono_label("SYSUP // PHANTOM UPDATE", "hud-stage-name"))
        header.set_title_widget(title_box)
        self.clock = mono_label("", "hud-label")
        header.pack_end(self.clock)

        scroll = Gtk.ScrolledWindow(hexpand=True, vexpand=True)
        view.set_content(scroll)
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        content.set_margin_start(22)
        content.set_margin_end(22)
        content.set_margin_top(18)
        content.set_margin_bottom(22)
        scroll.set_child(content)

        # HERO
        hero = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        hero.add_css_class("glass-card")
        self.banner = RansomNoteBanner()
        hero.append(self.banner)

        mid = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=20)
        self.gauge = Gauge()
        mid.append(self.gauge)
        right = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        right.set_hexpand(True)
        self.hero_message = mono_label("Aguardando ordem...", "hero-sub")
        right.append(self.hero_message)
        self.activity = ActivityGraph()
        right.append(self.activity)

        telemetry = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=24)
        cell, self.total_time = stat_cell("TEMPO")
        telemetry.append(cell)
        cell, self.total_bytes = stat_cell("REDE")
        telemetry.append(cell)
        cell, self.total_items = stat_cell("ITENS")
        telemetry.append(cell)
        cell, self.total_lines = stat_cell("LINHAS")
        telemetry.append(cell)
        right.append(telemetry)

        actions_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.cta_start = SlashButton("▶  INICIAR ATUALIZAÇÃO", primary=True)
        self.cta_start.on_click = lambda: self.command("start")
        actions_row.append(self.cta_start)
        self.cta_pause = SlashButton("⏸  PAUSAR")
        self.cta_pause.on_click = lambda: self.command("resume" if self.current_phase == "paused" else "pause")
        actions_row.append(self.cta_pause)
        self.cta_cancel = SlashButton("⏹  CANCELAR", danger=True)
        self.cta_cancel.on_click = lambda: self.command("cancel")
        actions_row.append(self.cta_cancel)
        right.append(actions_row)
        mid.append(right)
        hero.append(mid)
        content.append(hero)

        # PIPELINE
        content.append(mono_label("// PIPELINE  01 → 02 → 03", "hud-section"))
        for index, name in enumerate(STAGES):
            card = StageCard(name, self, index)
            self.cards[name] = card
            content.append(card)

        # TERMINAL
        content.append(mono_label("// LIVE OUTPUT", "hud-section"))
        terminal = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        terminal.add_css_class("glass-card")
        term_head = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        term_head.set_margin_bottom(8)
        for css in ("led-failed", "led-paused", "led-success"):
            term_head.append(mono_label("●", f"led {css}"))
        self.term_title = mono_label("STDOUT // PACMAN", "hud-label")
        term_head.append(self.term_title)
        term_head.append(Gtk.Box(hexpand=True))
        clear_btn = Gtk.Button.new_from_icon_name("edit-clear-symbolic")
        clear_btn.set_tooltip_text("Limpar logs da tela")
        clear_btn.connect("clicked", lambda *_: self.clear_log_view())
        term_head.append(clear_btn)
        terminal.append(term_head)

        self.notebook.add_css_class("hud-notes")
        self.notebook.set_hexpand(True)
        for name in STAGES:
            textview = Gtk.TextView(
                editable=False,
                monospace=True,
                wrap_mode=Gtk.WrapMode.NONE,
                top_margin=8,
                bottom_margin=8,
                left_margin=10,
                right_margin=10,
            )
            textview.add_css_class("hud-term")
            buffer = textview.get_buffer()
            for tag_name, color in (
                ("sys", "#ff2b46"),
                ("err", "#ff5c70"),
                ("info", "#ffffff"),
                ("ok", "#ffd23f"),
                ("warn", "#ffd23f"),
                ("plain", "#c7c9d4"),
            ):
                buffer.create_tag(tag_name, foreground=color)
            self.textviews[name] = textview
            self.buffers[name] = buffer
            scroll_log = Gtk.ScrolledWindow(hexpand=True, vexpand=True)
            scroll_log.set_min_content_height(190)
            scroll_log.set_child(textview)
            self.notebook.append_page(scroll_log, mono_label(f" {LABELS[name]} ", "hud-label"))
        terminal.append(self.notebook)
        content.append(terminal)

        bottom = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=14)
        bottom.add_css_class("hud-bottom")
        self.daemon_led = mono_label("● OFFLINE", "led led-pending")
        bottom.append(self.daemon_led)
        bottom.append(mono_label("│", "hud-label"))
        self.bottom_last = mono_label("ÚLTIMA: —", "hud-label")
        bottom.append(self.bottom_last)
        bottom.append(Gtk.Box(hexpand=True))
        self.bottom_clock = mono_label("", "hud-label")
        bottom.append(self.bottom_clock)
        bottom.append(mono_label("│ CTRL+U START · CTRL+P PAUSE", "hud-label"))
        view.add_bottom_bar(bottom)

        GLib.timeout_add(1000, self.tick_clock)
        GLib.timeout_add(300, self.tick)
        self.tick_clock()
        self.tick()

    # --- comunicação --------------------------------------------------------
    def ensure_daemon(self) -> None:
        if SOCKET_FILE.exists():
            return
        try:
            result = subprocess.run(
                ["systemctl", "--user", "start", "sysup-daemon.service"], capture_output=True, timeout=5
            )
            started = result.returncode == 0
        except (OSError, subprocess.SubprocessError):
            started = False
        if not started:
            subprocess.Popen(
                [sys.executable, str(LIB_DIR / "sysup.py"), "daemon"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        for _ in range(30):
            if SOCKET_FILE.exists():
                return
            time.sleep(0.1)

    def command(self, cmd: str, config: dict[str, Any] | None = None, quiet: bool = False) -> None:
        self.ensure_daemon()
        request: dict[str, Any] = {"cmd": cmd}
        if config is not None:
            request["config"] = config
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.settimeout(4)
                client.connect(str(SOCKET_FILE))
                client.sendall(json.dumps(request, ensure_ascii=False).encode("utf-8") + b"\n")
                data = b""
                while b"\n" not in data:
                    chunk = client.recv(65536)
                    if not chunk:
                        break
                    data += chunk
                response = json.loads(data.decode("utf-8", "replace"))
            if response.get("extra"):
                self.config = response["extra"].get("config", self.config)
            if not quiet:
                self.toast(response.get("message", ""))
        except (OSError, ValueError) as exc:
            self.toast(f"SEM CONEXÃO: {exc}")
        self.tick()

    def toast(self, message: str) -> None:
        if getattr(self, "toast_overlay", None) and message:
            self.toast_overlay.add_toast(Adw.Toast.new(message))

    # --- ações --------------------------------------------------------------
    def on_start(self, *_: Any) -> None:
        self.command("start")

    def on_pause(self, *_: Any) -> None:
        self.command("resume" if self.current_phase == "paused" else "pause")

    def on_cancel(self, *_: Any) -> None:
        self.command("cancel")

    def on_skip(self, *_: Any) -> None:
        self.command("skip")

    def on_refresh(self, *_: Any) -> None:
        self.tick()
        self.toast("Tela sincronizada.")

    def on_logs(self, *_: Any) -> None:
        GLib.spawn_command_line_async(f"xdg-open {LOG_DIR}")

    def show_log(self, name: str) -> None:
        self.notebook.set_current_page(STAGES.index(name))

    def clear_log_view(self) -> None:
        for buffer in self.buffers.values():
            buffer.set_text("")
        self.log_offsets = {name: 0 for name in STAGES}
        self.tick()

    def on_about(self, *_: Any) -> None:
        dialog = Adw.AboutDialog(
            application_name="SYSUP // PHANTOM UPDATE",
            application_icon="software-update-available-symbolic",
            version=VERSION,
            developer_name="sysup",
            comments="HUD de atualizações: pacman → flatpak → yay com telemetria ao vivo.",
        )
        dialog.present(self.window)

    # --- preferências -------------------------------------------------------
    def save_pref(self, patch: dict[str, Any]) -> None:
        self.config = {**load_config(), **patch}
        save_config(self.config)
        self.command("setconfig", self.config, quiet=True)

    def on_stage_toggle(self, name: str, active: bool) -> None:
        cfg = load_config()
        cfg["enabled"][name] = active
        self.save_pref(cfg)

    def on_preferences(self, *_: Any) -> None:
        dialog = Adw.PreferencesDialog(title="SYSUP // CONFIG")
        page = Adw.PreferencesPage()
        dialog.add(page)

        group = Adw.PreferencesGroup(title="Execução")
        row = Adw.SwitchRow(
            title="Atualizar no login",
            subtitle="Roda em segundo plano; a janela nunca abre sozinha.",
            active=bool(self.config.get("auto_run", True)),
        )
        row.connect("notify::active", lambda r, _p: self.save_pref({"auto_run": r.get_active()}))
        group.add(row)
        group.add(Adw.ActionRow(title="Janela do painel", subtitle="Somente manual: menu ou `sysup gui`."))

        adjustment = Gtk.Adjustment(value=float(self.config.get("start_delay", 60)), lower=0, upper=900, step_increment=5)
        delay = Adw.SpinRow(
            title="Atraso após o login",
            subtitle="Segundos para a rede estabilizar antes de começar.",
            adjustment=adjustment,
            digits=0,
            numeric=True,
        )
        delay.connect("notify::value", lambda r, _p: self.save_pref({"start_delay": int(r.get_value())}))
        group.add(delay)
        page.add(group)

        group = Adw.PreferencesGroup(title="Pipeline")
        for name in STAGES:
            row = Adw.SwitchRow(title=LABELS[name], active=bool(self.config["enabled"].get(name, True)))
            row.connect("notify::active", lambda r, _p, n=name: self.on_stage_toggle(n, r.get_active()))
            group.add(row)
        page.add(group)

        group = Adw.PreferencesGroup(title="Comportamento")
        for key, title, subtitle in (
            ("noconfirm", "Sem confirmações", "Responde automaticamente às perguntas do pacman/yay."),
            ("yay_devel", "yay --devel", "Verifica também pacotes AUR de desenvolvimento."),
            ("notify", "Notificações", "Avisa quando a atualização termina ou falha."),
        ):
            row = Adw.SwitchRow(title=title, subtitle=subtitle, active=bool(self.config.get(key, True)))
            row.connect("notify::active", lambda r, _p, k=key: self.save_pref({k: r.get_active()}))
            group.add(row)
        page.add(group)
        dialog.present(self.window)

    # --- histórico ----------------------------------------------------------
    def on_history(self, *_: Any) -> None:
        dialog = Adw.Dialog(title="SYSUP // HISTÓRICO")
        dialog.set_content_width(720)
        dialog.set_content_height(620)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        box.set_margin_top(16)
        box.set_margin_bottom(16)
        box.set_margin_start(16)
        box.set_margin_end(16)
        history = load_json(HISTORY_FILE, [])
        if not isinstance(history, list) or not history:
            box.append(Gtk.Label(label="NENHUMA EXECUÇÃO REGISTRADA", margin_top=40))
        else:
            scroll = Gtk.ScrolledWindow(hexpand=True, vexpand=True)
            listbox = Gtk.ListBox()
            listbox.add_css_class("boxed-list")
            for record in history[:50]:
                stages = ", ".join(
                    f"{s['name']}:{STATUS_VERBS.get(s['status'], s['status'])}" for s in record.get("stages", [])
                )
                listbox.append(
                    Adw.ActionRow(
                        title=fmt_when(record.get("finished_at")),
                        subtitle=f"{fmt_duration(record.get('elapsed'))}  •  {record.get('trigger', '—')}  •  {stages}",
                    )
                )
            scroll.set_child(listbox)
            box.append(scroll)
        dialog.set_child(box)
        dialog.present(self.window)

    # --- terminal -----------------------------------------------------------
    @staticmethod
    def line_tag(line: str) -> str:
        text = line.strip()
        if text.startswith("====="):
            return "sys"
        if re.search(r"\b(error|failed|fatal|critical)\b", text, re.I):
            return "err"
        if text.startswith(":: "):
            return "info"
        if text.startswith("-> ") or text.startswith("Done"):
            return "ok"
        if re.search(r"warning", text, re.I):
            return "warn"
        return "plain"

    def refresh_logs(self) -> None:
        for name in STAGES:
            path = LOG_DIR / f"{name}.log"
            try:
                size = path.stat().st_size
            except OSError:
                continue
            offset = self.log_offsets[name]
            if size < offset:
                offset = 0
                self.buffers[name].set_text("")
            start = max(0, size - 60000) if offset == 0 else offset
            if size <= start:
                self.log_offsets[name] = size
                continue
            with open(path, "rb") as fh:
                fh.seek(start)
                chunk = fh.read()
            self.log_offsets[name] = size
            buffer = self.buffers[name]
            for line in chunk.decode("utf-8", "replace").splitlines(keepends=True):
                buffer.insert_with_tags_by_name(buffer.get_end_iter(), line, self.line_tag(line))
            if buffer.get_char_count() > 160000:
                cut = buffer.get_iter_at_offset(buffer.get_char_count() - 120000)
                buffer.delete(buffer.get_start_iter(), cut)
            adjustment = self.textviews[name].get_parent().get_vadjustment()
            if adjustment:
                adjustment.set_value(adjustment.get_upper())

    # --- loop ---------------------------------------------------------------
    def tick_clock(self) -> bool:
        now = time.strftime("%H:%M:%S")
        self.clock.set_label(now)
        self.bottom_clock.set_label("AGORA: " + now)
        return True

    def tick(self) -> bool:
        if not getattr(self, "gauge", None):
            return True
        state = load_state()
        self.config = load_config()
        now = time.time()
        phase = state.get("phase", "idle")
        self.current_phase = phase
        stages = state["stages"]
        statuses = [stages[name]["status"] for name in STAGES]

        color = {
            "running": STAGE_COLORS.get(state.get("current_stage"), RED),
            "paused": AMBER,
            "done": RED,
            "cancelled": RED,
            "idle": RED,
        }.get(phase, RED)

        banner_text = {
            "running": f"GO! // {(state.get('current_stage') or 'PACMAN').upper()}",
            "paused": "HOLD UP!",
            "done": "ALL-OUT ATTACK!",
            "cancelled": "ABORT MISSION!",
            "idle": "TAKE YOUR TIME",
        }.get(phase, "TAKE YOUR TIME")
        self.banner.set_text(banner_text, emphasis=phase in ("done", "cancelled", "running"))
        self.hero_message.set_label(state.get("message") or "—")

        finished = sum(s in ("success", "failed", "skipped", "cancelled", "interrupted") for s in statuses)
        fraction = finished / len(STAGES)
        if phase == "running" and state.get("current_stage"):
            stage = stages[state["current_stage"]]
            if int(stage.get("total") or 0) > 0:
                fraction = (finished + min(1.0, int(stage.get("items") or 0) / int(stage["total"]))) / len(STAGES)
        self.gauge.set_state(fraction, color, radiate=(phase == "done"))

        total_lines = sum(int(stages[n].get("lines") or 0) for n in STAGES)
        self.activity.push(max(0, total_lines - self.last_total_lines) / 10, color)
        self.last_total_lines = total_lines

        self.total_time.set_label(fmt_duration(elapsed(state, now)))
        downloaded = sum(int(stages[n].get("bytes") or 0) for n in STAGES)
        expected = sum(int(stages[n].get("expected_bytes") or 0) for n in STAGES)
        self.total_bytes.set_label(fmt_bytes(downloaded) + (f"/{fmt_bytes(expected)}" if expected else ""))
        self.total_items.set_label(str(sum(int(stages[n].get("items") or 0) for n in STAGES)))
        self.total_lines.set_label(str(total_lines))
        self.bottom_last.set_label("ÚLTIMA: " + fmt_when(state.get("finished_at") or state.get("started_at")))
        online = SOCKET_FILE.exists()
        self.daemon_led.set_label("● ONLINE" if online else "● OFFLINE")
        clear_classes(self.daemon_led, list(LED_CSS.values()))
        self.daemon_led.add_css_class("led-success" if online else "led-pending")

        for name in STAGES:
            self.cards[name].update(stages[name], now)

        busy = phase in ("running", "paused", "queued")
        self.cta_start.set_sensitive(not busy)
        self.cta_pause.set_sensitive(busy)
        self.cta_cancel.set_sensitive(busy)
        self.cta_pause.set_label("▶  RETOMAR" if phase == "paused" else "⏸  PAUSAR")

        page_index = self.notebook.get_current_page()
        if page_index >= 0:
            self.term_title.set_label("STDOUT // " + STAGES[page_index].upper())
        self._log_tick = getattr(self, "_log_tick", 0) + 1
        if self._log_tick % 2 == 0:
            self.refresh_logs()
        return True


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--demo", action="store_true", help="marca o painel como modo demonstração")
    args = parser.parse_args()
    app = SysupApp(demo=args.demo)
    return app.run([sys.argv[0]])


if __name__ == "__main__":
    raise SystemExit(main())
