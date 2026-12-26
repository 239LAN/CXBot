"""安装升级时合并 config.py：保留用户已改的模型表与默认值。

用法：python merge_config.py <旧 config.py> <新 config.py>

- LLM_PROFILE_ROWS：旧文件里有就整段沿用旧文件的，新版的其它改动照常生效
- 其它模块级常量：旧值与新版默认值不同，视为用户改过，沿用旧值
"""

from __future__ import annotations

import ast
import sys


def _top_assignments(src: str) -> dict[str, ast.stmt]:
    found: dict[str, ast.stmt] = {}
    for node in ast.parse(src).body:
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            found[node.target.id] = node
        elif isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            found[node.targets[0].id] = node
    return found


_SENTINEL = object()


def _literal(node: ast.stmt) -> object:
    """常量节点的字面值；不是字面量（如表达式、函数调用）时返回哨兵。"""
    try:
        return ast.literal_eval(node.value)
    except Exception:
        return _SENTINEL


def merge(old_src: str, new_src: str) -> tuple[str, list[str]]:
    """返回合并后的新文件内容与说明。"""
    old_nodes = _top_assignments(old_src)
    new_nodes = _top_assignments(new_src)
    new_lines = new_src.splitlines(keepends=True)
    old_lines = old_src.splitlines(keepends=True)
    notes: list[str] = []
    # (起始行, 结束行, 替换成的内容)；先收集，最后从后往前替换，避免行号错位
    edits: list[tuple[int, int, list[str]]] = []

    # 1) 模型表整段沿用旧文件
    old_rows = old_nodes.get("LLM_PROFILE_ROWS")
    if old_rows is not None:
        old_block = old_lines[old_rows.lineno - 1 : old_rows.end_lineno]
        new_rows = new_nodes.get("LLM_PROFILE_ROWS")
        if new_rows is not None:
            edits.append((new_rows.lineno, new_rows.end_lineno, old_block))
        else:
            new_lines.append("\n\n" + "".join(old_block))
        notes.append("已保留本地的模型表 LLM_PROFILE_ROWS")

    # 2) 其它常量：旧值 != 新默认值，视为用户改过，沿用旧值
    for name, new_node in new_nodes.items():
        if name == "LLM_PROFILE_ROWS" or not name.isupper():
            continue
        old_node = old_nodes.get(name)
        if old_node is None:
            continue
        old_val, new_val = _literal(old_node), _literal(new_node)
        if old_val is _SENTINEL or new_val is _SENTINEL:
            # 不是字面量的不动，避免把 BASE_DIR = Path(...) 这类表达式误当作用户改动
            continue
        if old_val == new_val:
            continue
        edits.append(
            (
                new_node.lineno,
                new_node.end_lineno,
                old_lines[old_node.lineno - 1 : old_node.end_lineno],
            )
        )
        notes.append(f"沿用本地值：{name}")
    for start, end, block in sorted(edits, reverse=True):
        new_lines[start - 1 : end] = block
    return "".join(new_lines), notes


def main() -> int:
    if len(sys.argv) != 3:
        print(__doc__, file=sys.stderr)
        return 2
    old_path, new_path = sys.argv[1], sys.argv[2]
    old_src = open(old_path, encoding="utf-8").read()
    new_src = open(new_path, encoding="utf-8").read()
    merged, notes = merge(old_src, new_src)
    open(new_path, "w", encoding="utf-8").write(merged)
    for note in notes:
        print(f"   {note}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
