"""任务回复图片渲染：把控制台历史块绘制成白底长图。"""

from __future__ import annotations

import datetime
import time

from PIL import Image, ImageDraw

from services.mdrender import Inline, parse_inline, parse_markdown
from services.textrender import (
    StreamingPng,
    draw_text,
    line_metrics,
    text_width,
)

WIDTH = 1280
PAD_X = 44
PAD_Y = 36
CONTENT_W = WIDTH - PAD_X * 2
BAND_H = 1024

BG = "#FFFFFF"
TEXT = "#1F2329"
MUTED = "#8A919F"
ACCENT = "#2563EB"
LINE = "#E5E7EB"
CODE_BG = "#F7F8FA"
INLINE_CODE_BG = "#EEF2F7"
QUOTE_BG = "#F7F8FA"

BODY_SIZE = 28
SMALL_SIZE = 23
CODE_SIZE = 24
HEADING_SIZES = {1: 40, 2: 36, 3: 32, 4: 30, 5: 29, 6: 28}


def _thinking_summary(blocks: list) -> tuple[bool, float]:
    found = False
    total = 0.0
    for block in blocks:
        if not isinstance(block, dict) or block.get("type") != "thinking":
            continue
        found = True
        value = block.get("seconds")
        try:
            seconds = float(value)
        except (TypeError, ValueError):
            seconds = 0.0
        if seconds > 0:
            total += seconds
    return found, total


def _thinking_label(total: float) -> str:
    seconds = max(1, int(total + 0.5))
    return f"已思考({seconds}秒)"


def _fmt_time(ts: float) -> str:
    try:
        value = float(ts or 0)
    except (TypeError, ValueError):
        value = 0.0
    if value <= 0:
        return ""
    if value > 1e11:
        value /= 1000.0
    try:
        dt = datetime.datetime.fromtimestamp(value)
    except (OverflowError, OSError, ValueError):
        return ""
    return dt.strftime("%H:%M")


def _kind_for(run: Inline, force_bold: bool = False) -> tuple[str, int, str, bool, bool]:
    bold = run.bold or force_bold
    italic = run.italic
    if run.code:
        kind = "mono_bold" if bold else "mono"
        if italic:
            kind = "mono_italic" if not bold else "mono_bold"
    else:
        if bold and italic:
            kind = "bold_italic"
        elif bold:
            kind = "bold"
        elif italic:
            kind = "italic"
        else:
            kind = "regular"
    color = "#2563EB" if run.link else (TEXT if not run.code else "#1F2329")
    underline = run.link
    strike = run.strike
    return kind, color, underline, strike, run.code


class Layout:
    def __init__(self, width: int = WIDTH) -> None:
        self.width = width
        self.content_w = width - PAD_X * 2
        self.rects: list[dict] = []
        self.texts: list[dict] = []
        self.y = float(PAD_Y)

    def add_rect(self, x, y, w, h, fill=None, outline=None, radius=0, width=1):
        if w <= 0 or h <= 0:
            return
        self.rects.append(
            {
                "x": float(x),
                "y": float(y),
                "w": float(w),
                "h": float(h),
                "fill": fill,
                "outline": outline,
                "radius": int(radius),
                "width": int(width),
            }
        )

    def add_text(self, x, y, text, kind, size, color, *, underline=False, strike=False, height=None):
        if not text or not text.strip():
            return
        ascent, descent = line_metrics(kind, size)
        self.texts.append(
            {
                "x": float(x),
                "y": float(y),
                "text": str(text),
                "kind": kind,
                "size": int(size),
                "color": color,
                "underline": bool(underline),
                "strike": bool(strike),
                "h": float(height if height is not None else ascent + descent + 8),
            }
        )

    def layout_inline(
        self,
        runs: list[Inline],
        x: float,
        max_width: float,
        size: int,
        *,
        force_bold: bool = False,
        base_color: str = TEXT,
        line_height: float | None = None,
        indent_hanging: float = 0.0,
    ) -> None:
        if not runs:
            runs = [Inline("")]
        ascent, descent = line_metrics("bold" if force_bold else "regular", size)
        lh = float(line_height if line_height is not None else size * 1.55)
        if lh < ascent + descent + 4:
            lh = float(ascent + descent + 6)
        line_top = self.y
        line_start = x
        line_width = 0.0
        pending: list[dict] = []

        def emit_line() -> None:
            nonlocal pending, line_top, line_width, line_start
            if pending:
                cursor = line_start
                for seg in pending:
                    w = text_width(seg["text"], seg["kind"], seg["size"])
                    if seg["code"]:
                        self.add_rect(
                            cursor - 3,
                            line_top + 2,
                            w + 6,
                            max(seg["size"] + 8, lh - 8),
                            fill=INLINE_CODE_BG,
                            radius=5,
                        )
                    self.add_text(
                        cursor,
                        line_top,
                        seg["text"],
                        seg["kind"],
                        seg["size"],
                        seg["color"],
                        underline=seg["underline"],
                        strike=seg["strike"],
                        height=lh,
                    )
                    cursor += w
            pending = []
            line_top += lh
            line_width = 0.0
            line_start = x + (indent_hanging if indent_hanging else 0.0)

        for run in runs:
            kind, color, underline, strike, is_code = _kind_for(run, force_bold)
            if base_color != TEXT and not run.link and not is_code:
                color = base_color
            text = run.text.replace("\t", "    ")
            for ch in text:
                if ch == "\n":
                    emit_line()
                    line_start = x + (indent_hanging if indent_hanging else 0.0)
                    continue
                w = text_width(ch, kind, size)
                if line_width > 0 and line_width + w > max_width:
                    emit_line()
                if (
                    pending
                    and pending[-1]["kind"] == kind
                    and pending[-1]["size"] == size
                    and pending[-1]["color"] == color
                    and pending[-1]["underline"] == underline
                    and pending[-1]["strike"] == strike
                    and pending[-1]["code"] == is_code
                ):
                    pending[-1]["text"] += ch
                else:
                    pending.append(
                        {
                            "text": ch,
                            "kind": kind,
                            "size": size,
                            "color": color,
                            "underline": underline,
                            "strike": strike,
                            "code": is_code,
                        }
                    )
                line_width += w
        if pending:
            emit_line()
        self.y = line_top

    # ---------------- Markdown 块 ----------------
    def render_markdown(self, blocks: list[dict]) -> None:
        for block in blocks:
            if not isinstance(block, dict):
                continue
            kind = block.get("type")
            if kind == "heading":
                size = HEADING_SIZES.get(int(block.get("level") or 1), 30)
                self.y += 10
                runs = parse_inline(block.get("text") or "")
                self.layout_inline(
                    runs,
                    PAD_X,
                    self.content_w,
                    size,
                    force_bold=True,
                    line_height=size * 1.4,
                )
                self.y += 10
            elif kind == "paragraph":
                runs = parse_inline(block.get("text") or "")
                self.layout_inline(runs, PAD_X, self.content_w, BODY_SIZE)
                self.y += 14
            elif kind == "code":
                self._render_code_block(block.get("lines") or [])
            elif kind == "list":
                for item in block.get("items") or []:
                    level = int(item.get("level") or 0)
                    indent = 8 + level * 30
                    marker = (
                        "%d." % int(item.get("number") or 1)
                        if item.get("ordered")
                        else "•"
                    )
                    marker_w = max(
                        text_width(marker, "regular", BODY_SIZE), 26.0
                    )
                    self.add_text(
                        PAD_X + indent,
                        self.y,
                        marker,
                        "regular",
                        BODY_SIZE,
                        MUTED,
                        height=BODY_SIZE * 1.55,
                    )
                    runs = parse_inline(item.get("text") or "")
                    self.layout_inline(
                        runs,
                        PAD_X + indent + marker_w,
                        self.content_w - indent - marker_w,
                        BODY_SIZE,
                        line_height=BODY_SIZE * 1.55,
                    )
                    self.y += 4
                self.y += 10
            elif kind == "quote":
                start_y = self.y
                runs = parse_inline(block.get("text") or "")
                self.layout_inline(
                    runs,
                    PAD_X + 18,
                    self.content_w - 18,
                    BODY_SIZE,
                    base_color="#6B7280",
                    line_height=BODY_SIZE * 1.55,
                )
                bar_h = max(12.0, self.y - start_y - 4)
                self.add_rect(PAD_X + 4, start_y, 4, bar_h, fill=LINE, radius=2)
                self.y += 14
            elif kind == "hr":
                self.y += 14
                self.add_rect(PAD_X, self.y, self.content_w, 2, fill=LINE)
                self.y += 18
            elif kind == "table":
                self._render_table(block)

    def _render_code_block(self, lines: list[str]) -> None:
        code_lines: list[str] = []
        for raw in list(lines)[:200]:
            text = str(raw).replace("\t", "    ")
            if len(text) > 1000:
                text = text[:999] + "…"
            code_lines.append(text)
        if not code_lines:
            code_lines = [""]
        max_width = self.content_w - 32
        size = CODE_SIZE
        ascent, descent = line_metrics("mono", size)
        lh = float(ascent + descent + 10)
        wrapped: list[str] = []
        for raw in code_lines:
            if not raw:
                wrapped.append("")
                continue
            buf = ""
            for ch in raw:
                if text_width(buf + ch, "mono", size) > max_width and buf:
                    wrapped.append(buf)
                    buf = ch
                else:
                    buf += ch
            wrapped.append(buf)
        pad = 16
        block_h = pad * 2 + len(wrapped) * lh
        self.add_rect(PAD_X, self.y, self.content_w, block_h, fill=CODE_BG, radius=8)
        ty = self.y + pad
        for line in wrapped:
            if line:
                self.add_text(
                    PAD_X + pad,
                    ty,
                    line,
                    "mono",
                    size,
                    TEXT,
                    height=lh,
                )
            ty += lh
        self.y += block_h + 16

    def _render_table(self, block: dict) -> None:
        header = [str(cell or "") for cell in block.get("header") or []]
        rows = [[str(cell or "") for cell in row] for row in block.get("rows") or []]
        cols = max([len(header)] + [len(r) for r in rows]) if rows else len(header)
        if cols <= 0:
            return
        header += [""] * (cols - len(header))
        rows = [r + [""] * (cols - len(r)) for r in rows]
        natural = [0.0] * cols
        for ri, row in enumerate([header] + rows):
            for ci, cell in enumerate(row):
                runs = parse_inline(cell)
                width = sum(
                    text_width(ch, "bold" if ri == 0 else "regular", BODY_SIZE - 2)
                    for r in runs
                    for ch in r.text
                )
                natural[ci] = max(natural[ci], width)
        available = self.content_w
        widths = [max(90.0, w + 30) for w in natural]
        total_w = sum(widths)
        if total_w < available:
            extra = (available - total_w) / max(1, cols)
            widths = [w + extra for w in widths]
        elif total_w > available:
            widths = [w * available / total_w for w in widths]
        self.y += 6
        header_h = BODY_SIZE * 1.55 + 16
        row_heights = []
        for row in rows:
            max_lines = 1
            for ci, cell in enumerate(row):
                runs = parse_inline(cell)
                lines = 1
                used = 0.0
                for run in runs:
                    kind, _c, _u, _s, _is_code = _kind_for(run)
                    for ch in run.text:
                        w = text_width(ch, kind, BODY_SIZE - 2)
                        if used + w > widths[ci] - 20 and used > 0:
                            lines += 1
                            used = 0.0
                        used += w
                max_lines = max(max_lines, min(lines, 6))
            row_heights.append(max_lines * (BODY_SIZE * 1.5) + 16)
        all_heights = [header_h] + row_heights
        total_h = sum(all_heights)
        self.add_rect(PAD_X, self.y, sum(widths), total_h, fill="#FFFFFF", outline=LINE, radius=4)
        cy = self.y
        for ri, row in enumerate([header] + rows):
            rh = all_heights[ri]
            if ri == 0:
                self.add_rect(PAD_X, cy, sum(widths), rh, fill="#F7F8FA")
            cx = PAD_X
            for ci, cell in enumerate(row):
                cw = widths[ci]
                runs = parse_inline(cell)
                sub = Layout(self.width)
                sub.y = cy + 8
                sub.layout_inline(
                    runs,
                    cx + 10,
                    max(20.0, cw - 20),
                    BODY_SIZE - 2,
                    force_bold=(ri == 0),
                    line_height=(BODY_SIZE * 1.5),
                )
                self.texts.extend(sub.texts)
                self.rects.extend(sub.rects)
                cx += cw
            cy += rh
        cx = PAD_X
        for ci in range(cols + 1):
            self.add_rect(cx if ci < cols + 1 else cx - 1, self.y, 1, total_h, fill=LINE)
            if ci < cols:
                cx += widths[ci]
        line_y = self.y
        self.add_rect(PAD_X, line_y, sum(widths), 1, fill=LINE)
        for rh in all_heights[:-1]:
            line_y += rh
            self.add_rect(PAD_X, line_y, sum(widths), 1, fill=LINE)
        self.y += total_h + 16

    # ---------------- 控制台消息 ----------------
    def render_messages(self, messages: list[dict]) -> None:
        all_blocks: list = []
        for message in messages:
            if isinstance(message, dict) and message.get("dir") != "in":
                all_blocks.extend(message.get("blocks") or [])
        has_thinking, thinking_total = _thinking_summary(all_blocks)
        thinking_shown = False
        for msg in messages:
            if not isinstance(msg, dict):
                continue
            is_user = msg.get("dir") == "in"
            who = "用户" if is_user else "AI"
            timestamp = _fmt_time(msg.get("ts") or 0)
            label = f"{who} {timestamp}".strip()
            self.add_text(PAD_X, self.y, label, "regular", SMALL_SIZE, MUTED, height=SMALL_SIZE * 1.5)
            self.y += SMALL_SIZE * 1.5 + 4
            if is_user:
                self._render_user_bubble(str(msg.get("text") or ""))
            else:
                blocks = msg.get("blocks") or []
                for block in blocks:
                    if not isinstance(block, dict):
                        continue
                    btype = block.get("type")
                    if btype == "thinking":
                        if has_thinking and not thinking_shown:
                            label = _thinking_label(thinking_total)
                            self.add_text(PAD_X, self.y, label, "regular", SMALL_SIZE, MUTED, height=SMALL_SIZE * 1.45)
                            self.y += SMALL_SIZE * 1.45 + 2
                            thinking_shown = True
                    elif btype in ("tool_call", "tool", "tool_result", "tool"):
                        label = str(
                            block.get("label") or block.get("name") or "调用工具"
                        ).strip() or "调用工具"
                        self.add_text(PAD_X, self.y, label, "regular", SMALL_SIZE, MUTED, height=SMALL_SIZE * 1.45)
                        self.y += SMALL_SIZE * 1.45 + 2
                    elif btype == "text":
                        text = str(block.get("text") or "")
                        if text.strip():
                            self.render_markdown(parse_markdown(text))
                        else:
                            self.y += 4
                    else:
                        text = str(block.get("text") or "")
                        if text.strip():
                            self.render_markdown(parse_markdown(text))
            self.y += 22

    def render_blocks(self, blocks: list[dict]) -> None:
        """只画思考摘要、工具调用摘要与 Markdown 正文，不含用户输入与消息头。"""
        has_thinking, thinking_total = _thinking_summary(blocks)
        thinking_shown = False
        for block in blocks:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "thinking":
                if has_thinking and not thinking_shown:
                    label = _thinking_label(thinking_total)
                    self.add_text(PAD_X, self.y, label, "regular", SMALL_SIZE, MUTED, height=SMALL_SIZE * 1.45)
                    self.y += SMALL_SIZE * 1.45 + 2
                    thinking_shown = True
            elif btype in ("tool_call", "tool", "tool_result"):
                label = str(block.get("label") or block.get("name") or "调用工具").strip() or "调用工具"
                self.add_text(PAD_X, self.y, label, "regular", SMALL_SIZE, MUTED, height=SMALL_SIZE * 1.45)
                self.y += SMALL_SIZE * 1.45 + 2
            elif btype == "text":
                text = str(block.get("text") or "")
                if text.strip():
                    self.render_markdown(parse_markdown(text))
                else:
                    self.y += 4
            else:
                text = str(block.get("text") or "")
                if text.strip():
                    self.render_markdown(parse_markdown(text))
        self.y += 10

    def _render_user_bubble(self, text: str) -> None:
        max_bubble = int(self.content_w * 0.72)
        inner_max = max_bubble - 36
        # 先在临时布局中折行，得到气泡高度
        probe = Layout(self.width)
        probe.y = 0.0
        runs = parse_inline(text)
        probe.layout_inline(runs, 0.0, inner_max, BODY_SIZE, line_height=BODY_SIZE * 1.55)
        lines_h = max(probe.y, BODY_SIZE * 1.55)
        max_line_w = 0.0
        if probe.texts:
            for item in probe.texts:
                w = text_width(item["text"], item["kind"], item["size"])
                max_line_w = max(max_line_w, item["x"] + w)
        pad_x = 18
        pad_y = 12
        bubble_w = min(float(max_bubble), max(80.0, max_line_w + pad_x * 2))
        bubble_h = lines_h + pad_y * 2 - 8
        bx = WIDTH - PAD_X - bubble_w
        by = self.y
        self.add_rect(bx, by, bubble_w, bubble_h, fill=ACCENT, radius=14)
        for item in probe.texts:
            self.add_text(
                bx + pad_x + item["x"],
                by + pad_y + item["y"],
                item["text"],
                item["kind"],
                item["size"],
                "#FFFFFF",
                underline=item["underline"],
                strike=item["strike"],
                height=item["h"],
            )
        for rect in probe.rects:
            self.add_rect(
                bx + pad_x + rect["x"],
                by + pad_y + rect["y"],
                rect["w"],
                rect["h"],
                fill="#FFFFFF",
                radius=rect["radius"],
            )
        self.y = by + bubble_h + 20


def _choose_bands(layout: Layout, total_h: int) -> list[tuple[int, int]]:
    cuts = {0, total_h}
    for item in layout.texts:
        top = int(item["y"])
        bottom = int(item["y"] + item["h"])
        if 0 < top < total_h:
            cuts.add(top)
        if 0 < bottom < total_h:
            cuts.add(bottom)
    for rect in layout.rects:
        if rect["radius"] > 0:
            bottom = int(rect["y"] + rect["h"])
            if 0 < bottom < total_h:
                cuts.add(bottom)
    ordered = sorted(c for c in cuts if 0 <= c <= total_h)
    bands: list[tuple[int, int]] = []
    start = 0
    while start < total_h:
        target = start + BAND_H
        candidates = [c for c in ordered if start < c <= target]
        if candidates:
            end = candidates[-1]
        else:
            after = [c for c in ordered if c > start]
            end = after[0] if after else total_h
        bands.append((start, end))
        start = end
    return bands or [(0, total_h)]


FOOTER_SIZE = 22
FOOTER_GAP = 18
FOOTER_H = 34
FOOTER_BOTTOM = 20


def _render_layout_bytes(layout: Layout, width: int) -> bytes:
    started = time.perf_counter()
    total_h = max(1, int(layout.y + FOOTER_GAP + FOOTER_H + FOOTER_BOTTOM))
    footer_top = total_h - FOOTER_BOTTOM - FOOTER_H
    writer = StreamingPng(width, total_h)
    for start, end in _choose_bands(layout, total_h):
        band_h = max(1, end - start)
        image = Image.new("RGB", (width, band_h), BG)
        draw = ImageDraw.Draw(image)
        for rect in layout.rects:
            ry = rect["y"]
            if ry + rect["h"] <= start or ry >= end:
                continue
            box = (
                rect["x"],
                ry - start,
                rect["x"] + rect["w"] - 1,
                ry + rect["h"] - 1 - start,
            )
            if rect["radius"] > 0:
                draw.rounded_rectangle(
                    box,
                    radius=rect["radius"],
                    fill=rect["fill"],
                    outline=rect["outline"],
                    width=rect["width"],
                )
            else:
                draw.rectangle(
                    box,
                    fill=rect["fill"],
                    outline=rect["outline"],
                    width=rect["width"],
                )
        for item in layout.texts:
            ty = item["y"]
            if ty + item["h"] <= start or ty >= end:
                continue
            draw_text(
                image,
                draw,
                item["x"],
                ty - start,
                item["text"],
                item["kind"],
                item["size"],
                item["color"],
                underline=item["underline"],
                strike=item["strike"],
            )
        if end == total_h:
            elapsed_ms = int(round((time.perf_counter() - started) * 1000))
            footer = "渲染用时%dms" % max(0, elapsed_ms)
            footer_w = text_width(footer, "regular", FOOTER_SIZE)
            draw_text(
                image,
                draw,
                (width - footer_w) / 2,
                footer_top - start,
                footer,
                "regular",
                FOOTER_SIZE,
                MUTED,
            )
        writer.write_band(image)
    return writer.finish()


def render_task_image(messages: list[dict], *, width: int = WIDTH) -> bytes:
    """把一次任务的控制台消息块渲染成单张白底长图。"""
    layout = Layout(width)
    layout.render_messages(messages)
    return _render_layout_bytes(layout, width)


def render_blocks_image(blocks: list[dict], *, width: int = WIDTH) -> bytes:
    """只渲染思考摘要、工具调用摘要与 Markdown 正文的单张长图。"""
    layout = Layout(width)
    layout.render_blocks(blocks)
    return _render_layout_bytes(layout, width)
