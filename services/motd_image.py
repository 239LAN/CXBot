"""Minecraft MOTD 组件解析与图片渲染。"""

from __future__ import annotations

import time
from dataclasses import dataclass, replace

from PIL import Image, ImageDraw

from services.textrender import (
    StreamingPng,
    darken,
    draw_text,
    line_metrics,
    text_width,
)

WIDTH = 880
PAD_X = 32
PAD_Y = 24
HEADER_SIZE = 22
MOTD_SIZE = 20
MAX_TEXT_CHARS = 600

VANILLA_COLORS = {
    "black": "#000000",
    "dark_blue": "#0000AA",
    "dark_green": "#00AA00",
    "dark_aqua": "#00AAAA",
    "dark_red": "#AA0000",
    "dark_purple": "#AA00AA",
    "gold": "#FFAA00",
    "gray": "#AAAAAA",
    "grey": "#AAAAAA",
    "dark_gray": "#555555",
    "dark_grey": "#555555",
    "blue": "#5555FF",
    "green": "#55FF55",
    "aqua": "#55FFFF",
    "red": "#FF5555",
    "light_purple": "#FF55FF",
    "yellow": "#FFFF55",
    "white": "#FFFFFF",
}
LEGACY_COLORS = "0123456789abcdef"
LEGACY_PALETTE = {
    "0": "#000000", "1": "#0000AA", "2": "#00AA00", "3": "#00AAAA",
    "4": "#AA0000", "5": "#AA00AA", "6": "#FFAA00", "7": "#AAAAAA",
    "8": "#555555", "9": "#5555FF", "a": "#55FF55", "b": "#55FFFF",
    "c": "#FF5555", "d": "#FF55FF", "e": "#FFFF55", "f": "#FFFFFF",
}


def legacy_style(base: Style, code: str) -> Style:
    return replace(base, color=LEGACY_PALETTE[code])


@dataclass(frozen=True)
class Style:
    color: str = "#FFFFFF"
    bold: bool = False
    italic: bool = False
    underline: bool = False
    strike: bool = False
    obfuscated: bool = False


@dataclass
class Run:
    text: str
    style: Style


def _resolve_color(value: object, current: str) -> str:
    if isinstance(value, bool) or value is None:
        return current
    if isinstance(value, int):
        return "#%06X" % (value & 0xFFFFFF)
    text = str(value).strip().lower()
    if not text:
        return current
    if text in VANILLA_COLORS:
        return VANILLA_COLORS[text]
    if text.startswith("#") and len(text) == 7:
        try:
            int(text[1:], 16)
            return text.upper()
        except ValueError:
            return current
    return current


def _apply_style(base: Style, node: dict) -> Style:
    color = base.color
    if "color" in node:
        color = _resolve_color(node.get("color"), color)
    flags = {}
    for key, attr in (
        ("bold", "bold"),
        ("italic", "italic"),
        ("underlined", "underline"),
        ("underline", "underline"),
        ("strikethrough", "strike"),
        ("obfuscated", "obfuscated"),
    ):
        if key in node:
            flags[attr] = bool(node.get(key))
    return replace(base, color=color, **flags)


def _legacy_runs(text: str, base: Style) -> list[Run]:
    runs: list[Run] = []
    buf: list[str] = []
    style = base

    def flush() -> None:
        if buf:
            runs.append(Run("".join(buf), style))
            buf.clear()

    index = 0
    length = len(text)
    while index < length:
        ch = text[index]
        if ch == "§" and index + 1 < length:
            code = text[index + 1].lower()
            if code == "x" and index + 13 < length:
                parts = text[index + 2:index + 14]
                ok = True
                digits = []
                for pos in range(0, 12, 2):
                    if parts[pos] != "§":
                        ok = False
                        break
                    digits.append(parts[pos + 1])
                if ok:
                    hex_text = "".join(digits)
                    try:
                        color = "#" + hex_text.upper()
                        int(hex_text, 16)
                        flush()
                        style = replace(
                            style,
                            color=color,
                            bold=False,
                            italic=False,
                            underline=False,
                            strike=False,
                            obfuscated=False,
                        )
                        index += 14
                        continue
                    except ValueError:
                        pass
            if code in LEGACY_COLORS:
                flush()
                style = replace(
                    legacy_style(style, code),
                    bold=False,
                    italic=False,
                    underline=False,
                    strike=False,
                    obfuscated=False,
                )
                index += 2
                continue
            if code == "r":
                flush()
                style = Style()
                index += 2
                continue
            if code == "k":
                flush()
                style = replace(style, obfuscated=True)
                index += 2
                continue
            if code == "l":
                flush()
                style = replace(style, bold=True)
                index += 2
                continue
            if code == "m":
                flush()
                style = replace(style, strike=True)
                index += 2
                continue
            if code == "n":
                flush()
                style = replace(style, underline=True)
                index += 2
                continue
            if code == "o":
                flush()
                style = replace(style, italic=True)
                index += 2
                continue
        buf.append(ch)
        index += 1
    flush()
    return runs


def _walk(node: object, style: Style, runs: list[Run], depth: int = 0) -> None:
    if depth > 24 or node is None:
        return
    if isinstance(node, str):
        runs.extend(_legacy_runs(node, style))
        return
    if isinstance(node, list):
        for item in node:
            _walk(item, style, runs, depth + 1)
        return
    if not isinstance(node, dict):
        return
    current = _apply_style(style, node)
    text = node.get("text")
    if isinstance(text, str):
        runs.extend(_legacy_runs(text, current))
    elif isinstance(node.get("translate"), str):
        fallback = node.get("fallback")
        literal = fallback if isinstance(fallback, str) else node["translate"]
        runs.extend(_legacy_runs(str(literal), current))
    extra = node.get("extra")
    if isinstance(extra, list):
        for item in extra:
            _walk(item, current, runs, depth + 1)


def parse_motd(description: object, plain: str = "") -> list[Run]:
    runs: list[Run] = []
    if description is None or description == "":
        if plain:
            runs.extend(_legacy_runs(plain, Style()))
        return runs
    _walk(description, Style(), runs)
    if not runs and plain:
        runs.extend(_legacy_runs(plain, Style()))
    total = 0
    limited: list[Run] = []
    for run in runs:
        text = "".join(ch for ch in run.text if ch == "\n" or ord(ch) >= 32)
        if not text:
            continue
        if total + len(text) > MAX_TEXT_CHARS:
            text = text[: max(0, MAX_TEXT_CHARS - total)]
        if text:
            limited.append(Run(text, run.style))
            total += len(text)
        if total >= MAX_TEXT_CHARS:
            break
    return limited


def _font_kind(style: Style) -> str:
    if style.bold and style.italic:
        return "bold_italic"
    if style.bold:
        return "bold"
    if style.italic:
        return "italic"
    return "regular"


def _display_text(text: str, style: Style) -> str:
    if not style.obfuscated:
        return text
    alphabet = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789#$%&"
    seed = sum(ord(ch) for ch in text)
    out = []
    for index, ch in enumerate(text):
        if ch.isspace():
            out.append(ch)
        else:
            out.append(alphabet[(seed + index * 7) % len(alphabet)])
    return "".join(out)


def _truncate_line(runs: list[Run], max_width: int, size: int) -> list[Run]:
    while runs and text_width(_display_text(runs[-1].text, runs[-1].style), _font_kind(runs[-1].style), size) == 0:
        runs.pop()
    if not runs:
        return runs
    total = sum(
        text_width(_display_text(run.text, run.style), _font_kind(run.style), size)
        for run in runs
    )
    if total <= max_width:
        return runs
    budget = max_width - text_width("…", "regular", size)
    out: list[Run] = []
    used = 0.0
    for run in runs:
        shown = _display_text(run.text, run.style)
        kind = _font_kind(run.style)
        kept = []
        for ch in shown:
            w = text_width(ch, kind, size)
            if used + w > budget:
                break
            kept.append(ch)
            used += w
        if kept:
            out.append(Run("".join(kept), run.style))
        if len(kept) < len(shown):
            break
    out.append(Run("…", Style(color=runs[-1].style.color)))
    return out


def _wrap_runs(runs: list[Run], max_width: int, size: int) -> list[list[Run]]:
    lines: list[list[Run]] = [[]]
    current_width = 0.0
    for run in runs:
        kind = _font_kind(run.style)
        shown = _display_text(run.text, run.style)
        buf: list[str] = []
        for ch in shown:
            if ch == "\n":
                if buf:
                    lines[-1].append(Run("".join(buf), run.style))
                    buf.clear()
                lines.append([])
                current_width = 0.0
                continue
            w = text_width(ch, kind, size)
            if current_width + w > max_width and (buf or lines[-1]):
                if buf:
                    lines[-1].append(Run("".join(buf), run.style))
                    buf.clear()
                lines.append([])
                current_width = 0.0
            buf.append(ch)
            current_width += w
        if buf:
            lines[-1].append(Run("".join(buf), run.style))
    if len(lines) > 2:
        lines = lines[:2]
        lines[1] = _truncate_line(lines[1], max_width, size)
    if len(lines) == 1 and lines[0] and current_width > max_width:
        lines[0] = _truncate_line(lines[0], max_width, size)
    return lines


def render_motd_image(result) -> bytes:
    """把探测结果渲染成黑底 MOTD 图片。"""
    started = time.perf_counter()
    runs = parse_motd(getattr(result, "description", None), getattr(result, "motd", ""))
    if not runs:
        runs = [Run(getattr(result, "motd", "") or "(无 MOTD)", Style())]
    max_width = WIDTH - PAD_X * 2
    lines = _wrap_runs(runs, max_width, MOTD_SIZE)

    address = str(getattr(result, "address", "") or "")
    ping_text = "%dms" % int(getattr(result, "ping_ms", 0) or 0)
    header_ascent, header_descent = line_metrics("bold", HEADER_SIZE)
    header_h = header_ascent + header_descent
    ping_w = text_width(ping_text, "bold", HEADER_SIZE)
    addr_budget = max(60.0, max_width - ping_w - 24)
    shown_addr = address
    if text_width(shown_addr, "bold", HEADER_SIZE) > addr_budget:
        while shown_addr and text_width(shown_addr + "…", "bold", HEADER_SIZE) > addr_budget:
            shown_addr = shown_addr[:-1]
        shown_addr += "…"

    ascent, descent = line_metrics("regular", MOTD_SIZE)
    line_h = ascent + descent + 10
    footer_size = 16
    footer_top = PAD_Y + header_h + 16 + max(1, len(lines)) * line_h + 10
    height = footer_top + footer_size + 24
    image = Image.new("RGB", (WIDTH, height), "#000000")
    draw = ImageDraw.Draw(image)

    draw_text(
        image, draw, PAD_X, PAD_Y, shown_addr, "bold", HEADER_SIZE, "#FFFFFF"
    )
    draw_text(
        image,
        draw,
        WIDTH - PAD_X - ping_w,
        PAD_Y,
        ping_text,
        "bold",
        HEADER_SIZE,
        "#55FF55",
    )

    y = PAD_Y + header_h + 16
    for line in lines:
        x = float(PAD_X)
        if not line:
            line = [Run("", Style())]
        for run in line:
            kind = _font_kind(run.style)
            text = _display_text(run.text, run.style)
            if not text:
                continue
            draw_text(
                image,
                draw,
                x,
                y,
                text,
                kind,
                MOTD_SIZE,
                run.style.color,
                underline=run.style.underline,
                strike=run.style.strike,
                shadow_color=darken(run.style.color, 0.25),
                shadow_offset=2,
            )
            x += text_width(text, kind, MOTD_SIZE)
        y += line_h

    elapsed_ms = int(round((time.perf_counter() - started) * 1000))
    footer = "渲染用时%dms" % max(0, elapsed_ms)
    footer_w = text_width(footer, "regular", footer_size)
    draw_text(
        image,
        draw,
        (WIDTH - footer_w) / 2,
        footer_top,
        footer,
        "regular",
        footer_size,
        "#8A919F",
    )

    writer = StreamingPng(WIDTH, height)
    writer.write_band(image)
    return writer.finish()
