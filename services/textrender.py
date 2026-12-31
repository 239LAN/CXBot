"""轻量文本排版与流式 PNG 编码，供 MOTD 图片与任务回复图片共用。"""

from __future__ import annotations

import io
import os
import struct
import zlib
from dataclasses import dataclass
from functools import lru_cache

from PIL import Image, ImageDraw, ImageFont

_CJK_CANDIDATES = (
    "/usr/share/fonts/truetype/msyh/msyh.ttc",
    "/usr/share/fonts/truetype/msyh/msyh.ttf",
    "/usr/share/fonts/truetype/msttcorefonts/msyh.ttc",
    "/usr/local/share/fonts/msyh.ttc",
    "/usr/share/fonts/msyh.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJKsc-Regular.otf",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf",
    "/usr/share/fonts/truetype/arphic/uming.ttc",
)
_EMOJI_CANDIDATES = (
    "/usr/share/fonts/truetype/emoji/NotoEmoji-Regular.ttf",
    "/usr/share/fonts/truetype/noto/NotoEmoji-Regular.ttf",
    "/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf",
)
_CJK_BOLD_CANDIDATES = (
    "/usr/share/fonts/truetype/msyh/msyhbd.ttc",
    "/usr/share/fonts/truetype/msyh/msyhbd.ttf",
    "/usr/share/fonts/truetype/msttcorefonts/msyhbd.ttc",
    "/usr/local/share/fonts/msyhbd.ttc",
    "/usr/share/fonts/msyhbd.ttc",
)
_REGULAR_CANDIDATES = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
)
_BOLD_CANDIDATES = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
)
_MONO_CANDIDATES = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationMono-Regular.ttf",
)
_MONO_BOLD_CANDIDATES = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationMono-Bold.ttf",
)
_MONO_ITALIC_CANDIDATES = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Oblique.ttf",
)


def _first_existing(paths: tuple[str, ...], env: str = "") -> str:
    if env:
        value = os.environ.get(env, "").strip()
        if value and os.path.isfile(value):
            return value
    for path in paths:
        if os.path.isfile(path):
            return path
    return ""


def cjk_font_path() -> str:
    return _first_existing(_CJK_CANDIDATES, "CXBOT_CJK_FONT")


def emoji_font_path() -> str:
    return _first_existing(_EMOJI_CANDIDATES, "CXBOT_EMOJI_FONT")


def regular_font_path() -> str:
    return cjk_font_path() or _first_existing(_REGULAR_CANDIDATES, "CXBOT_FONT")


def bold_font_path() -> str:
    cjk = cjk_font_path()
    if cjk:
        if "msyh" in os.path.basename(cjk).lower():
            found = _first_existing(_CJK_BOLD_CANDIDATES)
            if found:
                return found
        return cjk
    found = _first_existing(_BOLD_CANDIDATES)
    if found:
        return found
    return regular_font_path()


def mono_font_path(bold: bool = False) -> str:
    candidates = _MONO_BOLD_CANDIDATES if bold else _MONO_CANDIDATES
    found = _first_existing(candidates, "CXBOT_MONO_FONT")
    if found:
        return found
    if bold:
        return mono_font_path(False)
    return regular_font_path()


def mono_italic_exists() -> bool:
    return bool(_first_existing(_MONO_ITALIC_CANDIDATES))


@dataclass(frozen=True)
class FontSpec:
    font: object
    path: str
    size: int
    bold_stroke: int = 0
    synthetic_italic: bool = False
    mono: bool = False


@lru_cache(maxsize=48)
def _load_font(path: str, size: int):
    try:
        return ImageFont.truetype(path, size, layout_engine=ImageFont.Layout.BASIC)
    except Exception:
        try:
            return ImageFont.truetype(path, size)
        except Exception:
            return ImageFont.load_default(size)


def resolve_font(kind: str, size: int) -> FontSpec:
    """按字体用途取字体；缺少粗体或斜体文件时用描边或倾斜模拟。"""
    kind = (kind or "regular").lower()
    bold = "bold" in kind
    italic = "italic" in kind
    mono = kind.startswith("mono")
    size = max(8, int(size))
    if kind == "emoji":
        path = emoji_font_path()
        if path:
            return FontSpec(_load_font(path, size), path, size, 0, False, False)
        kind = "regular"
    if mono:
        if italic and mono_italic_exists():
            path = _first_existing(_MONO_ITALIC_CANDIDATES)
            font = _load_font(path, size)
            return FontSpec(font, path, size, 0, False, True)
        path = mono_font_path(bold)
        font = _load_font(path, size)
        fake = max(1, size // 26) if bold and "Bold" not in os.path.basename(path) else 0
        return FontSpec(font, path, size, fake, italic, True)
    path = bold_font_path() if bold else regular_font_path()
    font = _load_font(path, size)
    fake = max(1, size // 26) if bold and path == regular_font_path() else 0
    return FontSpec(font, path, size, fake, italic, False)


def _needs_cjk_fallback(ch: str) -> bool:
    code = ord(ch)
    return code >= 0x2E80


def _is_emoji_code(code: int) -> bool:
    return (
        0x1F000 <= code <= 0x1FAFF
        or 0x2600 <= code <= 0x27BF
        or 0x2300 <= code <= 0x23FF
        or 0x2B00 <= code <= 0x2BFF
        or 0x1F1E6 <= code <= 0x1F1FF
        or code in (0x00A9, 0x00AE, 0x203C, 0x2049, 0x2122, 0x2139)
    )


def _is_emoji_extend(code: int) -> bool:
    return (
        code in (0xFE0E, 0xFE0F, 0x200D, 0x20E3)
        or 0x1F3FB <= code <= 0x1F3FF
        or 0xE0020 <= code <= 0xE007F
    )


@lru_cache(maxsize=8192)
def _has_glyph_cached(path: str, size: int, ch: str) -> bool:
    font = _load_font(path, size)
    try:
        notdef = bytes(font.getmask("\U0010FFFF"))
        return bytes(font.getmask(ch)) != notdef
    except Exception:
        return False


def _has_glyph(spec: FontSpec, ch: str) -> bool:
    return _has_glyph_cached(spec.path, spec.size, ch)


def split_font_runs(text: str, kind: str, size: int) -> list[tuple[str, FontSpec]]:
    """按字符选择能显示字形的字体，中文与 Emoji 回退对应字体，无法渲染的字符直接剔除。"""
    spec = resolve_font(kind, size)
    cjk_fallback_spec = None
    mono_fallback_spec = None
    if spec.mono:
        if cjk_font_path():
            cjk_kind = "regular"
            if "bold" in kind:
                cjk_kind = "bold_italic" if "italic" in kind else "bold"
            elif "italic" in kind:
                cjk_kind = "italic"
            cjk_fallback_spec = resolve_font(cjk_kind, size)
    else:
        mono_fallback_spec = resolve_font("mono", size)
    emoji_spec = None
    if kind != "emoji" and emoji_font_path():
        emoji_spec = resolve_font("emoji", size)
    candidates = [spec]
    for extra in (cjk_fallback_spec, emoji_spec, mono_fallback_spec):
        if extra is not None and extra not in candidates:
            candidates.append(extra)
    runs: list[tuple[str, FontSpec]] = []
    buf: list[str] = []
    current = None
    for ch in text:
        code = ord(ch)
        if ch.isspace():
            chosen = spec
        else:
            if emoji_spec is not None and (_is_emoji_code(code) or _is_emoji_extend(code)):
                order = [emoji_spec, spec, cjk_fallback_spec, mono_fallback_spec]
            elif cjk_fallback_spec is not None and code >= 0x2E80:
                order = [cjk_fallback_spec, spec, emoji_spec, mono_fallback_spec]
            else:
                order = [spec, cjk_fallback_spec, emoji_spec, mono_fallback_spec]
            chosen = None
            for candidate in order:
                if candidate is not None and _has_glyph(candidate, ch):
                    chosen = candidate
                    break
            if chosen is None:
                continue
        if current is not chosen and buf:
            runs.append(("".join(buf), current))
            buf = []
        current = chosen
        buf.append(ch)
    if buf:
        runs.append(("".join(buf), current))
    return runs


def text_width(text: str, kind: str, size: int) -> float:
    if not text:
        return 0.0
    total = 0.0
    try:
        for part, spec in split_font_runs(text, kind, size):
            total += float(spec.font.getlength(part)) + spec.bold_stroke * 0.8
        return total
    except Exception:
        return float(len(text) * size * 0.6)


def line_metrics(kind: str, size: int) -> tuple[int, int]:
    spec = resolve_font(kind, size)
    try:
        ascent, descent = spec.font.getmetrics()
        return int(ascent), int(descent)
    except Exception:
        return int(size * 0.9), int(size * 0.3)


def _draw_segment(
    img: Image.Image,
    draw: ImageDraw.ImageDraw,
    x: float,
    y: float,
    text: str,
    spec: FontSpec,
    fill: str,
    shadow_color: str | None = None,
    shadow_offset: int = 0,
) -> float:
    if not text:
        return 0.0
    width = float(spec.font.getlength(text)) + spec.bold_stroke * 0.8
    def _once(px: float, py: float, color: str) -> None:
        if spec.synthetic_italic:
            ascent, descent = spec.font.getmetrics()
            pad = 4
            tile_w = max(2, int(width) + pad * 2)
            tile_h = max(2, ascent + descent + pad)
            tile = Image.new("RGBA", (tile_w, tile_h), (0, 0, 0, 0))
            td = ImageDraw.Draw(tile)
            kwargs = {"font": spec.font, "fill": color, "anchor": "la"}
            if spec.bold_stroke:
                kwargs["stroke_width"] = spec.bold_stroke
                kwargs["stroke_fill"] = color
            td.text((pad, 0), text, **kwargs)
            tan = 0.2
            new_w = tile_w + int(tan * tile_h) + 2
            tile = tile.transform(
                (new_w, tile_h),
                Image.Transform.AFFINE,
                (1.0, tan, -tan * tile_h, 0.0, 1.0, 0.0),
                resample=Image.Resampling.BILINEAR,
            )
            img.paste(tile, (int(px) - int(tan * tile_h), int(py)), tile)
            return
        kwargs = {"font": spec.font, "fill": color, "anchor": "la"}
        if spec.bold_stroke:
            kwargs["stroke_width"] = spec.bold_stroke
            kwargs["stroke_fill"] = color
        draw.text((px, py), text, **kwargs)

    if shadow_color and shadow_offset:
        _once(x + shadow_offset, y + shadow_offset, shadow_color)
    _once(x, y, fill)
    return width


def draw_text(
    img: Image.Image,
    draw: ImageDraw.ImageDraw,
    x: float,
    y: float,
    text: str,
    kind: str,
    size: int,
    fill: str,
    *,
    underline: bool = False,
    strike: bool = False,
    shadow_color: str | None = None,
    shadow_offset: int = 0,
) -> float:
    """绘制一段文本，返回占用宽度；支持下划线、删除线、阴影与合成斜体。"""
    if not text:
        return 0.0
    cursor = x
    total_width = 0.0
    for part, spec in split_font_runs(text, kind, size):
        if not part:
            continue
        width = _draw_segment(
            img, draw, cursor, y, part, spec, fill, shadow_color, shadow_offset
        )
        cursor += width
        total_width += width
    if underline or strike:
        ascent, descent = line_metrics(kind, size)
        baseline = y + ascent
        if underline:
            uy = int(baseline + max(1, descent * 0.45))
            draw.line((x, uy, x + total_width, uy), fill=fill, width=max(1, size // 18))
        if strike:
            sy = int(baseline - ascent * 0.32)
            draw.line((x, sy, x + total_width, sy), fill=fill, width=max(1, size // 20))
    return total_width


def hex_to_rgb(value: str) -> tuple[int, int, int]:
    text = str(value or "").strip()
    if text.startswith("#"):
        text = text[1:]
    if len(text) == 3:
        text = "".join(ch * 2 for ch in text)
    if len(text) >= 6:
        try:
            return int(text[0:2], 16), int(text[2:4], 16), int(text[4:6], 16)
        except ValueError:
            pass
    return 255, 255, 255


def darken(color: str, factor: float = 0.28) -> str:
    r, g, b = hex_to_rgb(color)
    return "#%02x%02x%02x" % (
        max(0, min(255, int(r * factor))),
        max(0, min(255, int(g * factor))),
        max(0, min(255, int(b * factor))),
    )


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    return (
        struct.pack(">I", len(data))
        + tag
        + data
        + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    )


class StreamingPng:
    """按横向分块写入 RGB 像素并流式压缩为单张 PNG，避免整张大画布常驻内存。"""

    def __init__(self, width: int, height: int) -> None:
        self.width = int(width)
        self.height = int(height)
        self._buf = io.BytesIO()
        self._z = zlib.compressobj(6)
        self._rows = 0
        self._buf.write(b"\x89PNG\r\n\x1a\n")
        ihdr = struct.pack(
            ">IIBBBBB", self.width, self.height, 8, 2, 0, 0, 0
        )
        self._buf.write(_png_chunk(b"IHDR", ihdr))

    def write_band(self, image: Image.Image) -> None:
        if image.mode != "RGB":
            image = image.convert("RGB")
        if image.width != self.width:
            raise ValueError("band width mismatch")
        stride = self.width * 3
        raw = image.tobytes()
        pending = bytearray()
        for offset in range(0, len(raw), stride):
            row = raw[offset:offset + stride]
            pending.extend(self._z.compress(b"\x00" + row))
        self._rows += image.height
        if pending:
            self._buf.write(_png_chunk(b"IDAT", bytes(pending)))

    def finish(self) -> bytes:
        tail = self._z.flush()
        if tail:
            self._buf.write(_png_chunk(b"IDAT", tail))
        self._buf.write(_png_chunk(b"IEND", b""))
        return self._buf.getvalue()
