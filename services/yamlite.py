"""极简 YAML 子集读写，只覆盖 CXBot 配置文件用到的语法，不引入第三方依赖。

支持：
- 注释（整行或行尾 #，引号内的 # 不算注释）
- 缩进映射、标量列表、对象列表
- 单引号 / 双引号字符串、整数、浮点、true/false、null
- 空集合 [] 与 {}

不支持锚点、标签、多文档、块标量（| / >），遇到直接报错并给出行号。
"""

from __future__ import annotations

import json
import re
from typing import Any

_INT_RE = re.compile(r"^-?\d+$")
_FLOAT_RE = re.compile(r"^-?\d+\.\d+$")
_PLAIN_STR_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_./:@+\- ]*$")
_KEY_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_.\-]*)\s*:(.*)$")


class YamlError(ValueError):
    """YAML 语法错误，消息里带行号。"""


def _strip_comment(line: str) -> str:
    quote = ""
    i = 0
    while i < len(line):
        ch = line[i]
        if quote:
            if ch == "\\" and quote == '"':
                i += 2
                continue
            if ch == quote:
                quote = ""
        elif ch in ("'", '"'):
            quote = ch
        elif ch == "#" and (i == 0 or line[i - 1].isspace()):
            return line[:i].rstrip()
        i += 1
    return line.rstrip()


class _Token:
    __slots__ = ("indent", "content", "lineno")

    def __init__(self, indent: int, content: str, lineno: int) -> None:
        self.indent = indent
        self.content = content
        self.lineno = lineno


def _tokenize(text: str) -> list[_Token]:
    tokens: list[_Token] = []
    for lineno, raw in enumerate(text.splitlines(), 1):
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        body = raw.lstrip(" ")
        indent = len(raw) - len(body)
        if "\t" in raw[:indent]:
            raise YamlError(f"第 {lineno} 行：缩进里不能有制表符")
        content = _strip_comment(body)
        if not content:
            continue
        tokens.append(_Token(indent, content, lineno))
    # 把「- key: value」展开成「-」+ 缩进两格的映射，后面统一按块解析
    expanded: list[_Token] = []
    for tok in tokens:
        if tok.content.startswith("- ") and _KEY_RE.match(tok.content[2:].lstrip()):
            rest = tok.content[2:].lstrip()
            expanded.append(_Token(tok.indent, "-", tok.lineno))
            expanded.append(_Token(tok.indent + 2, rest, tok.lineno))
        else:
            expanded.append(tok)
    return expanded


def _parse_scalar(text: str, lineno: int) -> Any:
    value = text.strip()
    if value == "":
        return None
    if value in ("[]", "{}"):
        return [] if value == "[]" else {}
    if value[0] in "|>":
        raise YamlError(f"第 {lineno} 行：不支持块标量，请改用双引号字符串")
    if value[0] in "[{":
        raise YamlError(f"第 {lineno} 行：不支持行内集合，请改用缩进写法")
    if value[0] == '"':
        try:
            return json.loads(value)
        except ValueError as exc:
            raise YamlError(f"第 {lineno} 行：双引号字符串格式错误") from exc
    if value[0] == "'":
        if len(value) < 2 or not value.endswith("'"):
            raise YamlError(f"第 {lineno} 行：单引号字符串未闭合")
        return value[1:-1].replace("''", "'")
    low = value.lower()
    if low in ("null", "~"):
        return None
    if low == "true":
        return True
    if low == "false":
        return False
    if _INT_RE.match(value):
        return int(value)
    if _FLOAT_RE.match(value):
        return float(value)
    return value


def _parse_block(tokens: list[_Token], idx: int, indent: int) -> tuple[Any, int]:
    tok = tokens[idx]
    if tok.indent != indent:
        raise YamlError(f"第 {tok.lineno} 行：缩进不一致")
    if tok.content == "-" or tok.content.startswith("- "):
        return _parse_list(tokens, idx, indent)
    return _parse_map(tokens, idx, indent)


def _parse_map(tokens: list[_Token], idx: int, indent: int) -> tuple[dict, int]:
    result: dict[str, Any] = {}
    while idx < len(tokens):
        tok = tokens[idx]
        if tok.indent < indent:
            break
        if tok.indent > indent:
            raise YamlError(f"第 {tok.lineno} 行：缩进过多")
        if tok.content == "-" or tok.content.startswith("- "):
            raise YamlError(f"第 {tok.lineno} 行：列表项出现在映射里")
        match = _KEY_RE.match(tok.content)
        if not match:
            raise YamlError(f"第 {tok.lineno} 行：缺少「键: 值」")
        key, rest = match.group(1), match.group(2).strip()
        if key in result:
            raise YamlError(f"第 {tok.lineno} 行：键 {key} 重复")
        idx += 1
        if rest:
            result[key] = _parse_scalar(rest, tok.lineno)
            continue
        if idx < len(tokens) and tokens[idx].indent > indent:
            value, idx = _parse_block(tokens, idx, tokens[idx].indent)
            result[key] = value
        else:
            result[key] = None
    return result, idx


def _parse_list(tokens: list[_Token], idx: int, indent: int) -> tuple[list, int]:
    result: list[Any] = []
    while idx < len(tokens):
        tok = tokens[idx]
        if tok.indent < indent:
            break
        if tok.indent > indent:
            raise YamlError(f"第 {tok.lineno} 行：缩进过多")
        if not (tok.content == "-" or tok.content.startswith("- ")):
            break
        rest = tok.content[1:].strip()
        idx += 1
        if rest:
            result.append(_parse_scalar(rest, tok.lineno))
            continue
        if idx < len(tokens) and tokens[idx].indent > indent:
            value, idx = _parse_block(tokens, idx, tokens[idx].indent)
            result.append(value)
        else:
            result.append(None)
    return result, idx


def loads(text: str) -> Any:
    tokens = _tokenize(text)
    if not tokens:
        return None
    value, idx = _parse_block(tokens, 0, tokens[0].indent)
    if idx != len(tokens):
        raise YamlError(f"第 {tokens[idx].lineno} 行：缩进不一致")
    return value


def load(path) -> Any:
    return loads(open(path, "r", encoding="utf-8").read())


def _dump_scalar(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return repr(value)
    text = str(value)
    if text and _PLAIN_STR_RE.match(text) and not _looks_non_string(text):
        return text
    return json.dumps(text, ensure_ascii=False)


def _looks_non_string(text: str) -> bool:
    low = text.lower()
    return (
        low in ("true", "false", "null", "~")
        or bool(_INT_RE.match(text))
        or bool(_FLOAT_RE.match(text))
    )


def _dump_lines(value: Any, indent: int) -> list[str]:
    pad = " " * indent
    lines: list[str] = []
    if isinstance(value, dict):
        if not value:
            return [pad + "{}"]
        for key, item in value.items():
            if isinstance(item, dict) and item:
                lines.append(f"{pad}{key}:")
                lines.extend(_dump_lines(item, indent + 2))
            elif isinstance(item, list) and item:
                lines.append(f"{pad}{key}:")
                lines.extend(_dump_lines(item, indent + 2))
            elif isinstance(item, dict):
                lines.append(f"{pad}{key}: {{}}")
            elif isinstance(item, list):
                lines.append(f"{pad}{key}: []")
            else:
                lines.append(f"{pad}{key}: {_dump_scalar(item)}")
        return lines
    if isinstance(value, list):
        if not value:
            return [pad + "[]"]
        for item in value:
            if isinstance(item, dict) and item:
                lines.append(f"{pad}-")
                lines.extend(_dump_lines(item, indent + 2))
            elif isinstance(item, list) and item:
                lines.append(f"{pad}-")
                lines.extend(_dump_lines(item, indent + 2))
            elif isinstance(item, dict):
                lines.append(f"{pad}- {{}}")
            elif isinstance(item, list):
                lines.append(f"{pad}- []")
            else:
                lines.append(f"{pad}- {_dump_scalar(item)}")
        return lines
    return [pad + _dump_scalar(value)]


def dumps(value: Any) -> str:
    return "\n".join(_dump_lines(value, 0)) + "\n"
