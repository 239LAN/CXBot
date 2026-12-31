"""轻量 Markdown 解析，供任务回复图片使用，不依赖第三方库。"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace


@dataclass(frozen=True)
class Inline:
    text: str
    bold: bool = False
    italic: bool = False
    strike: bool = False
    code: bool = False
    link: bool = False


_HEADING = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.*?)[ \t]*#*[ \t]*$")
_HR = re.compile(r"^ {0,3}([-*_])(?:[ \t]*\1){2,}[ \t]*$")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_LIST = re.compile(r"^(\s*)([-+*]|\d+[.)])[ \t]+(.*)$")
_QUOTE = re.compile(r"^ {0,3}>[ \t]?(.*)$")
_TABLE_SEP = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(?:\|\s*:?-{2,}:?\s*)+\|?\s*$")


def _add(out: list[Inline], text: str, **flags) -> None:
    if not text:
        return
    if out:
        last = out[-1]
        if (
            last.bold == flags.get("bold", False)
            and last.italic == flags.get("italic", False)
            and last.strike == flags.get("strike", False)
            and last.code == flags.get("code", False)
            and last.link == flags.get("link", False)
        ):
            out[-1] = replace(last, text=last.text + text)
            return
    out.append(Inline(text, **flags))


def parse_inline(
    text: str,
    *,
    bold: bool = False,
    italic: bool = False,
    strike: bool = False,
    link: bool = False,
    depth: int = 0,
) -> list[Inline]:
    out: list[Inline] = []
    if depth > 8:
        _add(out, text, bold=bold, italic=italic, strike=strike, link=link)
        return out
    index = 0
    length = len(text)
    buf: list[str] = []

    def flush() -> None:
        if buf:
            _add(out, "".join(buf), bold=bold, italic=italic, strike=strike, link=link)
            buf.clear()

    while index < length:
        ch = text[index]
        if ch == "\\" and index + 1 < length:
            buf.append(text[index + 1])
            index += 2
            continue
        if ch == "`":
            ticks = 1
            while index + ticks < length and text[index + ticks] == "`":
                ticks += 1
            close = text.find("`" * ticks, index + ticks)
            if close != -1:
                flush()
                _add(
                    out,
                    text[index + ticks:close],
                    bold=bold,
                    italic=italic,
                    strike=strike,
                    code=True,
                    link=link,
                )
                index = close + ticks
                continue
        if ch == "!" and index + 1 < length and text[index + 1] == "[":
            close_br = text.find("]", index + 2)
            if close_br != -1 and close_br + 1 < length and text[close_br + 1] == "(":
                close_par = text.find(")", close_br + 2)
                if close_par != -1:
                    flush()
                    alt = text[index + 2:close_br]
                    _add(out, alt, bold=bold, italic=italic, strike=strike, link=False)
                    index = close_par + 1
                    continue
        if ch == "[":
            close_br = text.find("]", index + 1)
            if close_br != -1 and close_br + 1 < length and text[close_br + 1] == "(":
                close_par = text.find(")", close_br + 2)
                if close_par != -1:
                    flush()
                    label = text[index + 1:close_br]
                    out.extend(
                        parse_inline(
                            label,
                            bold=bold,
                            italic=italic,
                            strike=strike,
                            link=True,
                            depth=depth + 1,
                        )
                    )
                    index = close_par + 1
                    continue
        if ch == "<":
            end = text.find(">", index + 1)
            if end != -1 and end - index <= 300:
                inside = text[index + 1:end].strip()
                if inside.startswith(("http://", "https://")):
                    flush()
                    _add(out, inside, bold=bold, italic=italic, strike=strike, link=True)
                    index = end + 1
                    continue
        matched = None
        if text.startswith("**", index) or text.startswith("__", index):
            token = text[index:index + 2]
            close = text.find(token, index + 2)
            if close != -1 and close > index + 2:
                flush()
                out.extend(
                    parse_inline(
                        text[index + 2:close],
                        bold=True,
                        italic=italic,
                        strike=strike,
                        link=link,
                        depth=depth + 1,
                    )
                )
                index = close + 2
                matched = True
        elif text.startswith("~~", index):
            close = text.find("~~", index + 2)
            if close != -1 and close > index + 2:
                flush()
                out.extend(
                    parse_inline(
                        text[index + 2:close],
                        bold=bold,
                        italic=italic,
                        strike=True,
                        link=link,
                        depth=depth + 1,
                    )
                )
                index = close + 2
                matched = True
        elif ch in ("*", "_"):
            close = text.find(ch, index + 1)
            if close != -1 and close > index + 1 and not text[close - 1].isspace():
                flush()
                out.extend(
                    parse_inline(
                        text[index + 1:close],
                        bold=bold,
                        italic=True,
                        strike=strike,
                        link=link,
                        depth=depth + 1,
                    )
                )
                index = close + 1
                matched = True
        if matched:
            continue
        buf.append(ch)
        index += 1
    flush()
    return out


def _split_table_row(line: str) -> list[str]:
    text = line.strip()
    if text.startswith("|"):
        text = text[1:]
    if text.endswith("|"):
        text = text[:-1]
    cells: list[str] = []
    buf: list[str] = []
    escaped = False
    for ch in text:
        if escaped:
            buf.append(ch)
            escaped = False
            continue
        if ch == "\\":
            escaped = True
            continue
        if ch == "|":
            cells.append("".join(buf).strip())
            buf.clear()
            continue
        buf.append(ch)
    cells.append("".join(buf).strip())
    return cells


def parse_markdown(text: str, *, limit: int = 30000) -> list[dict]:
    """把 Markdown 文本解析成块列表。"""
    source = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    if len(source) > limit:
        source = source[:limit] + "\n…"
    lines = source.split("\n")
    blocks: list[dict] = []
    index = 0
    total = len(lines)
    while index < total:
        line = lines[index]
        if not line.strip():
            index += 1
            continue
        fence = _FENCE.match(line)
        if fence:
            marker = fence.group(1)
            code_lines: list[str] = []
            index += 1
            while index < total:
                if lines[index].strip().startswith(marker[0] * len(marker)):
                    index += 1
                    break
                code_lines.append(lines[index])
                index += 1
            blocks.append({"type": "code", "lines": code_lines})
            continue
        heading = _HEADING.match(line)
        if heading:
            blocks.append(
                {
                    "type": "heading",
                    "level": len(heading.group(1)),
                    "text": heading.group(2),
                }
            )
            index += 1
            continue
        if _HR.match(line):
            blocks.append({"type": "hr"})
            index += 1
            continue
        if _QUOTE.match(line):
            quote_lines: list[str] = []
            while index < total:
                matched = _QUOTE.match(lines[index])
                if not matched:
                    break
                quote_lines.append(matched.group(1))
                index += 1
            blocks.append({"type": "quote", "text": "\n".join(quote_lines)})
            continue
        if "|" in line and index + 1 < total and _TABLE_SEP.match(lines[index + 1]):
            header = _split_table_row(line)
            rows: list[list[str]] = []
            index += 2
            while index < total and lines[index].strip() and "|" in lines[index]:
                rows.append(_split_table_row(lines[index]))
                index += 1
            width = max([len(header)] + [len(row) for row in rows]) if rows else len(header)
            header += [""] * (width - len(header))
            rows = [row + [""] * (width - len(row)) for row in rows]
            blocks.append({"type": "table", "header": header, "rows": rows})
            continue
        item = _LIST.match(line)
        if item:
            items: list[dict] = []
            while index < total:
                matched = _LIST.match(lines[index])
                if matched:
                    indent = len(matched.group(1).replace("\t", "    "))
                    marker = matched.group(2)
                    ordered = marker[0].isdigit()
                    items.append(
                        {
                            "level": min(3, indent // 2),
                            "ordered": ordered,
                            "number": int(re.match(r"\d+", marker).group(0)) if ordered else 0,
                            "text": matched.group(3),
                        }
                    )
                    index += 1
                    continue
                if lines[index].startswith((" ", "\t")) and lines[index].strip() and items:
                    items[-1]["text"] += "\n" + lines[index].strip()
                    index += 1
                    continue
                break
            blocks.append({"type": "list", "items": items})
            continue
        para_lines = [line]
        index += 1
        while index < total and lines[index].strip():
            nxt = lines[index]
            if (
                _FENCE.match(nxt)
                or _HEADING.match(nxt)
                or _HR.match(nxt)
                or _QUOTE.match(nxt)
                or _LIST.match(nxt)
            ):
                break
            if "|" in nxt and index + 1 < total and _TABLE_SEP.match(lines[index + 1]):
                break
            para_lines.append(nxt)
            index += 1
        blocks.append({"type": "paragraph", "text": "\n".join(para_lines)})
    return blocks
