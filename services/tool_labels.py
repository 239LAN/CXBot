"""工具调用提示文案：控制台历史记录与 QQ 过程展示共用一套描述。"""

from __future__ import annotations

import json
import re

MEMORY_FILE = "MEMORY.md"
MEMORY_READ_LABEL = "读取记忆"
MEMORY_WRITE_LABEL = "修改记忆"
# 命令里出现这些写法视为写 MEMORY.md，否则按读取处理
_COMMAND_WRITE_RE = re.compile(
    r"(?<![0-9&])>>?|\btee\b|\bsed\s+-i\b|\brm\b|\bmv\b|\bcp\b|\btruncate\b|\bdd\b"
)


def short(value: object, limit: int = 80) -> str:
    text = str(value or "").replace("\r", " ").replace("\n", " ").strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def tool_arg(arguments: str, key: str) -> str:
    try:
        args = json.loads(arguments or "{}")
    except (TypeError, ValueError):
        return ""
    if not isinstance(args, dict):
        return ""
    return str(args.get(key) or "").strip()


def memory_label(name: str, arguments: str) -> str:
    """命令读写默认记忆文件时返回专用提示，其余返回空串。"""
    if name != "run_command":
        return ""
    command = tool_arg(arguments, "command")
    if MEMORY_FILE.lower() not in command.lower():
        return ""
    if _COMMAND_WRITE_RE.search(command):
        return MEMORY_WRITE_LABEL
    return MEMORY_READ_LABEL


def describe_tool(name: str, arguments: str) -> str:
    """工具调用的简短提示，与 QQ 过程展示的文案一致。"""
    path = tool_arg(arguments, "path")
    memory = memory_label(name, arguments)
    if memory:
        return memory
    if name == "show_file":
        return f"展示文件{short(path or '文件', 60)}"
    if name == "run_command":
        reason = tool_arg(arguments, "reason")
        if reason:
            return short(reason, 80)
        return "执行" + short(tool_arg(arguments, "command") or "命令", 80)
    if name == "bot_command":
        return "执行指令" + short(tool_arg(arguments, "command") or "指令", 60)
    if name == "save_attachment":
        return "保存附件"
    if name == "secret_save":
        secret_name = tool_arg(arguments, "name")
        return f"保存密钥：{short(secret_name or '密钥', 40)}"
    if name == "send_file":
        return f"发送文件：{short(path, 40)}"
    if name == "generate_image":
        prompt = tool_arg(arguments, "prompt") or "图片"
        return f"生成图片：{short(prompt, 40)}"
    if name == "view_image":
        return f"查看图片{short(path or '图片', 60)}"
    if name == "web_search":
        query = tool_arg(arguments, "query")
        return f"搜索{short(query or '内容', 60)}"
    if name == "web_fetch":
        url = tool_arg(arguments, "url")
        return f"抓取网页{short(url or '', 60)}"
    return "调用工具"


def tool_input(name: str, arguments: str) -> str:
    """展开工具调用时显示的输入文本：命令类取 command，其余显示格式化参数。"""
    try:
        args = json.loads(arguments or "{}")
    except (TypeError, ValueError):
        return str(arguments or "").strip()
    if isinstance(args, dict):
        command = str(args.get("command") or "").strip()
        if name == "run_command" and command:
            return command
        if command:
            return command
        return json.dumps(args, ensure_ascii=False, indent=2)
    return str(arguments or "").strip()


def result_ok(text: str) -> bool:
    """判断工具结果是否执行成功，用于控制台显示成功或失败状态。"""
    stripped = str(text or "").strip()
    first = stripped.splitlines()[0] if stripped else ""
    if first.startswith("退出码："):
        return first == "退出码：0"
    return not first.startswith(
        ("工具执行失败", "工具执行异常", "工具参数错误", "工具参数不是有效 JSON")
    )
