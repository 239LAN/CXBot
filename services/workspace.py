"""私聊用户的独立工作空间（默认 50MB），对模型暴露为工具。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import shutil
import time
from contextvars import ContextVar
from pathlib import Path

from services.sandbox import CommandSandbox

logger = logging.getLogger(__name__)

MB = 1024 * 1024
MAX_READ_BYTES = 64 * 1024
MAX_LIST_ENTRIES = 200
MAX_TOOL_RESULT_CHARS = 8000
MAX_SEND_FILE_BYTES = 200 * MB  # QQ 富媒体文件硬上限
MEMORY_FILE = "MEMORY.md"  # 默认记忆文件（会话空间根目录）

TOOL_SCHEMAS: list[dict] = [
    {
        "type": "function",
        "function": {
            "name": "list_files",
            "description": "列出你在当前会话空间中的文件（含子目录），只显示路径和大小。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "要列出的子目录，留空表示根目录",
                    }
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "workspace_usage",
            "description": "查看当前会话空间的占用情况：已用空间、上限、文件数量以及占用最大的文件。",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": (
                "读取私有空间中的文本文件。单次最多读取 64KB，超出部分会被截断。"
                "可通过 start_line / end_line 按行读取（行号从 1 开始，包含结束行），"
                "按行读取时结果会带行号。默认记忆文件是 MEMORY.md，读取它可以恢复长期记忆。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "文件相对路径，例如 notes/todo.md"},
                    "start_line": {
                        "type": "integer",
                        "description": "起始行号（含），从 1 开始，可省略",
                    },
                    "end_line": {
                        "type": "integer",
                        "description": "结束行号（含），可省略",
                    },
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "show_file",
            "description": (
                "把私有空间中的文本文件内容直接展示给用户（追加到回复里，"
                "不是只给自己看）。可用 start_line / end_line 指定行范围（从 1 开始，"
                "包含结束行）。展示后不要再重复粘贴同一段内容；文件较长时请分批指定行数展示。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "文件相对路径，例如 notes/todo.md"},
                    "start_line": {
                        "type": "integer",
                        "description": "起始行号（含），从 1 开始，可省略",
                    },
                    "end_line": {
                        "type": "integer",
                        "description": "结束行号（含），可省略",
                    },
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "创建或整体覆盖私有空间中的文本文件，目录不存在会自动创建。需要长期记住的信息写入默认记忆文件 MEMORY.md。内容超过约 2000 字时，先写入开头，再用 append_file 分段追加，避免单次参数过长被截断。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "文件相对路径"},
                    "content": {"type": "string", "description": "要写入的完整文本内容"},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "append_file",
            "description": "在已有文本文件末尾追加内容，文件不存在时自动创建。长内容请分多次调用，每次约 2000 字以内。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "文件相对路径"},
                    "content": {"type": "string", "description": "要追加的文本内容"},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "edit_file",
            "description": "在文本文件中把 old_string 替换为 new_string。默认要求 old_string 唯一匹配。按行替换请用 replace_lines。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "文件相对路径"},
                    "old_string": {"type": "string", "description": "要替换的原文本"},
                    "new_string": {"type": "string", "description": "替换后的新文本"},
                    "replace_all": {
                        "type": "boolean",
                        "description": "是否替换所有匹配项，默认 false",
                    },
                },
                "required": ["path", "old_string", "new_string"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "replace_lines",
            "description": (
                "按行号替换文本文件内容：把第 start_line 到 end_line 行（含）替换为 content。"
                "content 为空表示删除这些行。行号从 1 开始。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "文件相对路径"},
                    "start_line": {"type": "integer", "description": "起始行号（含）"},
                    "end_line": {"type": "integer", "description": "结束行号（含）"},
                    "content": {"type": "string", "description": "替换后的文本，可为空"},
                },
                "required": ["path", "start_line", "end_line", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "delete_file",
            "description": "删除私有空间中的指定文件，无法删除目录。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "文件相对路径"}
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "copy_path",
            "description": "复制文件或目录到私有空间中的新路径，目录会递归复制。目标已存在时默认报错。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "源文件或目录的相对路径"},
                    "new_path": {"type": "string", "description": "目标相对路径"},
                    "overwrite": {
                        "type": "boolean",
                        "description": "目标已存在时是否覆盖，默认 false",
                    },
                },
                "required": ["path", "new_path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "rename_path",
            "description": "重命名或移动文件/目录，目标已存在时报错，不允许覆盖。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "源文件或目录的相对路径"},
                    "new_path": {"type": "string", "description": "新路径"},
                },
                "required": ["path", "new_path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "create_dir",
            "description": "在私有空间中创建目录，父目录不存在会自动创建。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "目录相对路径"}
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "delete_dir",
            "description": "删除私有空间中的目录。默认只能删除空目录；非空目录需设置 recursive=true。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "目录相对路径"},
                    "recursive": {
                        "type": "boolean",
                        "description": "是否递归删除非空目录，默认 false",
                    },
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_command",
            "description": (
                "在当前会话空间内执行 shell 命令。命令的工作目录就是当前会话空间，"
                "默认超时 10 秒，输出最多 8000 字符。运行环境为受限沙箱（Linux 优先使用 "
                "bubblewrap，隔离进程；仅私有空间可写），网络是否可用由部署配置决定，"
                "通常可以访问外网。适合运行脚本、处理文本、查看文件等；"
                "可用 cat 等命令读取默认记忆文件 MEMORY.md，或重定向写入其中。"
                "不要用于安装系统软件或修改系统文件。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "要执行的 shell 命令"},
                    "timeout": {
                        "type": "integer",
                        "description": "超时秒数，范围 1-30，默认 10",
                    },
                },
                "required": ["command"],
            },
        },
    },
]


class ToolError(RuntimeError):
    """工具参数或执行错误，会作为结果返回给模型。"""


class WorkspaceTools:
    def __init__(
        self,
        base_dir: Path,
        quota_bytes: int = 50 * MB,
        sandbox: CommandSandbox | None = None,
        cleanup_days: int = 30,
    ) -> None:
        self._base = Path(base_dir)
        self._base.mkdir(parents=True, exist_ok=True)
        self._quota = max(1, quota_bytes)
        self._quota_override: ContextVar[int | None] = ContextVar(
            "workspace_quota_override", default=None
        )
        self._sandbox = sandbox or CommandSandbox()
        self._cleanup_days = max(1, cleanup_days)
        self._access_file = self._base / "_access.json"

    def schemas(self) -> list[dict]:
        return TOOL_SCHEMAS

    async def execute(
        self,
        user_openid: str,
        name: str,
        arguments: str,
        *,
        quota_bytes: int | None = None,
        usage: dict | None = None,
    ) -> str:
        """执行工具，返回给模型看的文本结果；异常不外抛。

        usage 传入可变字典时，run_command 会写入执行时长与网络流量，供计费使用。
        """
        token = self._quota_override.set(
            max(1, quota_bytes) if quota_bytes else None
        )
        try:
            return await self._execute(user_openid, name, arguments, usage)
        finally:
            self._quota_override.reset(token)

    async def _execute(
        self,
        user_openid: str,
        name: str,
        arguments: str,
        usage: dict | None = None,
    ) -> str:
        try:
            args = json.loads(arguments or "{}")
            if not isinstance(args, dict):
                raise ToolError("参数必须是 JSON 对象")

            root = self._root(user_openid)
            if name == "run_command":
                result = await self._sandbox.run(
                    root, args.get("command"), args.get("timeout"), usage
                )
                text = result.output
                limit = self._quota_override.get() or self._quota
                warning = await asyncio.to_thread(self._enforce_quota, root, limit)
                if warning:
                    text += "\n" + warning
            else:
                tool = getattr(self, f"_tool_{name}", None)
                if tool is None:
                    raise ToolError(f"未知工具：{name}")
                text = await asyncio.to_thread(tool, root, **args)

            if len(text) > MAX_TOOL_RESULT_CHARS:
                text = text[:MAX_TOOL_RESULT_CHARS] + "\n…（结果已截断）"
            return text
        except json.JSONDecodeError as exc:
            logger.warning("工具参数 JSON 解析失败：%s（%s）", name, exc)
            return (
                "工具参数不是有效 JSON，通常是单次输出过长被截断。"
                "请缩短本次内容，分批调用 write_file/append_file。"
            )
        except ToolError as exc:
            return f"工具执行失败：{exc}"
        except TypeError as exc:
            return f"工具参数错误：{exc}"
        except Exception as exc:
            logger.exception("工具执行异常：%s", name)
            return f"工具执行异常：{exc}"

    async def show_for_display(self, user_openid: str, arguments: str) -> str:
        """读取文件内容用于直接展示给用户；参数错误时抛出 ToolError。"""
        args = json.loads(arguments or "{}")
        if not isinstance(args, dict):
            raise ToolError("参数必须是 JSON 对象")
        root = self._root(user_openid)
        return await asyncio.to_thread(self._tool_show_file, root, **args)

    # ---------- 内部工具实现 ----------

    def _root(self, user_openid: str) -> Path:
        digest = hashlib.sha256(user_openid.encode("utf-8")).hexdigest()[:24]
        root = self._base / digest
        root.mkdir(parents=True, exist_ok=True)
        return root

    def export_file(self, user_openid: str, path: str) -> tuple[str, bytes]:
        """读取私有空间中的文件，返回 (文件名, 内容)，用于发送给用户。"""
        target = self._resolve(self._root(user_openid), path)
        if not target.is_file():
            raise ToolError(f"文件不存在：{path}")
        if target.stat().st_size > MAX_SEND_FILE_BYTES:
            raise ToolError("文件超过 200MB，QQ 不支持发送")
        return target.name, target.read_bytes()

    def save_bytes(
        self,
        user_openid: str,
        path: str,
        data: bytes,
        overwrite: bool = False,
        *,
        quota_bytes: int | None = None,
    ) -> tuple[str, int]:
        """把二进制内容写入私有空间，返回 (相对路径, 字节数)。"""
        root = self._root(user_openid)
        target = self._resolve(root, path)
        if target == root.resolve() or target.is_dir():
            raise ToolError("路径必须是文件")
        if target.exists() and not overwrite:
            raise ToolError(f"目标已存在：{path}（可指定其他 path 或 overwrite=true）")

        old_size = target.stat().st_size if target.exists() else 0
        self._check_quota(root, len(data) - old_size, quota_bytes)

        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        self._touch(root, target)
        return target.relative_to(root.resolve()).as_posix(), len(data)

    def usage_text(
        self, user_openid: str, *, quota_bytes: int | None = None
    ) -> str:
        """返回供用户查看的空间占用摘要。"""
        return self._usage_text(self._root(user_openid), quota_bytes)

    # ---------- 访问记录与自动清理 ----------

    def _load_access(self) -> dict[str, float]:
        try:
            raw = json.loads(self._access_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(raw, dict):
            return {}
        result: dict[str, float] = {}
        for key, value in raw.items():
            try:
                result[str(key)] = float(value)
            except (TypeError, ValueError):
                continue
        return result

    def _save_access(self, data: dict[str, float]) -> None:
        try:
            tmp = self._access_file.with_suffix(".tmp")
            tmp.write_text(
                json.dumps(data, ensure_ascii=False), encoding="utf-8"
            )
            os.replace(tmp, self._access_file)
        except OSError:
            logger.warning("访问记录写入失败", exc_info=True)

    def _touch(self, root: Path, target: Path) -> None:
        """记录文件最近一次读取/写入时间。"""
        try:
            rel = target.resolve().relative_to(root.resolve()).as_posix()
        except (ValueError, OSError):
            return
        data = self._load_access()
        data[f"{root.name}/{rel}"] = time.time()
        self._save_access(data)

    def cleanup(
        self, admin_ids: list[str] | None = None, now: float | None = None
    ) -> int:
        """删除超过 N 天未读取/写入的文件，管理员空间跳过。返回删除数量。"""
        cutoff = (now if now is not None else time.time()) - (
            self._cleanup_days * 86400
        )
        admin_roots = {
            hashlib.sha256(str(item).encode("utf-8")).hexdigest()[:24]
            for item in (admin_ids or [])
        }
        access = self._load_access()
        kept: dict[str, float] = {}
        deleted = 0

        for root in self._base.iterdir():
            if not root.is_dir() or root.name in admin_roots:
                continue
            for path in sorted(root.rglob("*")):
                if not path.is_file():
                    continue
                key = f"{root.name}/{path.relative_to(root).as_posix()}"
                try:
                    mtime = path.stat().st_mtime
                except OSError:
                    continue
                last = max(access.get(key, 0.0), mtime)
                if last < cutoff:
                    try:
                        path.unlink()
                        deleted += 1
                    except OSError:
                        logger.warning("清理文件失败：%s", path, exc_info=True)
                        kept[key] = last
                else:
                    kept[key] = last
            for directory in sorted(
                (item for item in root.rglob("*") if item.is_dir()),
                key=lambda item: len(item.parts),
                reverse=True,
            ):
                try:
                    if not any(directory.iterdir()):
                        directory.rmdir()
                except OSError:
                    pass

        if deleted:
            logger.info("工作空间清理完成，删除 %d 个文件", deleted)
        self._save_access(kept)
        return deleted

    def _resolve(self, root: Path, rel: str) -> Path:
        if not isinstance(rel, str):
            raise ToolError("path 必须是字符串")
        rel = rel.strip()
        if ":" in rel:
            raise ToolError("路径不能包含盘符")
        path = Path(rel)
        if path.is_absolute() or any(part == ".." for part in path.parts):
            raise ToolError("非法路径")
        target = (root / path).resolve()
        root_resolved = root.resolve()
        if target != root_resolved and root_resolved not in target.parents:
            raise ToolError("非法路径")
        return target

    def _used_bytes(self, root: Path) -> int:
        return sum(f.lstat().st_size for f in root.rglob("*") if f.is_file())

    def _check_quota(self, root: Path, delta: int, quota: int | None = None) -> None:
        used = self._used_bytes(root)
        limit = quota or self._quota_override.get() or self._quota
        if used + delta > limit:
            raise ToolError(
                f"空间不足：已用 {self._fmt_size(used)}，本次需要 {self._fmt_size(delta)}，"
                f"上限 {self._fmt_size(limit)}"
            )

    def _enforce_quota(self, root: Path, limit: int) -> str:
        """命令执行后兜底：超出配额时删除最近写入的文件，避免写满宿主磁盘。

        文件工具本身已做配额校验，但 shell 命令可以直接写文件，这里补充检查。
        MEMORY.md 不参与清理。
        """
        entries: list[tuple[float, int, Path]] = []
        total = 0
        for path in root.rglob("*"):
            try:
                if not path.is_file():
                    continue
                stat = path.stat()
            except OSError:
                continue
            entries.append((stat.st_mtime, stat.st_size, path))
            total += stat.st_size
        if total <= limit:
            return ""
        entries.sort(key=lambda item: item[0], reverse=True)
        removed = 0
        for _mtime, size, path in entries:
            if total <= limit:
                break
            if path.name == MEMORY_FILE:
                continue
            try:
                path.unlink()
            except OSError:
                continue
            total -= size
            removed += 1
        if not removed:
            return f"（工作空间已超出 {self._fmt_size(limit)} 配额，且无法自动清理，请手动删除文件）"
        return (
            f"（工作空间超出 {self._fmt_size(limit)} 配额，"
            f"已清理最近写入的 {removed} 个文件）"
        )

    @staticmethod
    def _fmt_size(size: int) -> str:
        if size >= MB:
            return f"{size / MB:.1f}MB"
        if size >= 1024:
            return f"{size / 1024:.0f}KB"
        return f"{size} 字节"

    def _usage_text(self, root: Path, quota: int | None = None) -> str:
        files = [item for item in root.rglob("*") if item.is_file()]
        used = sum(item.lstat().st_size for item in files)
        limit = quota or self._quota_override.get() or self._quota
        percent = used / limit * 100 if limit else 0
        lines = [
            f"已用 {self._fmt_size(used)} / {self._fmt_size(limit)}"
            f"（{percent:.1f}%）",
            f"文件数量：{len(files)} 个",
        ]
        if files:
            largest = sorted(
                files, key=lambda item: item.lstat().st_size, reverse=True
            )[:5]
            lines.append("占用最大的文件：")
            for item in largest:
                lines.append(
                    f"- {item.relative_to(root).as_posix()}"
                    f"（{self._fmt_size(item.stat().st_size)}）"
                )
        return "\n".join(lines)

    def _tool_workspace_usage(self, root: Path) -> str:
        return self._usage_text(root)

    def _tool_list_files(self, root: Path, path: str = "") -> str:
        target = self._resolve(root, path)
        if not target.exists():
            raise ToolError(f"路径不存在：{path}")
        if target.is_file():
            return f"{path} ({target.stat().st_size} 字节)"

        lines = []
        for item in sorted(target.rglob("*")):
            if item.is_dir():
                continue
            rel = item.relative_to(root).as_posix()
            lines.append(f"{rel} ({item.stat().st_size} 字节)")
            if len(lines) >= MAX_LIST_ENTRIES:
                lines.append("…（文件过多，已截断）")
                break
        if not lines:
            return "空间为空。"
        return "当前文件：\n" + "\n".join(lines)

    def _tool_read_file(
        self,
        root: Path,
        path: str,
        start_line: int | None = None,
        end_line: int | None = None,
    ) -> str:
        target = self._resolve(root, path)
        if not target.is_file():
            raise ToolError(f"文件不存在：{path}")
        self._touch(root, target)

        if start_line is None and end_line is None:
            # 只读取上限附近的内容，避免一次性把大文件（最大 200MB）读进内存
            with target.open("rb") as handle:
                raw = handle.read(MAX_READ_BYTES + 4)
            truncated = len(raw) > MAX_READ_BYTES
            chunk = raw[:MAX_READ_BYTES] if truncated else raw
            try:
                text = chunk.decode("utf-8")
            except UnicodeDecodeError as exc:
                if truncated and exc.reason == "unexpected end of data":
                    # 截断恰好落在多字节字符中间，丢掉不完整的尾部
                    text = chunk[: exc.start].decode("utf-8")
                else:
                    raise ToolError("不是 UTF-8 文本文件，暂不支持读取二进制内容")
            if truncated:
                text += "\n…（内容超过 64KB，已截断）"
            return text

        start = self._line_no(start_line, "start_line", 1)
        end = self._line_no(end_line, "end_line", None)
        if end is not None and end < start:
            raise ToolError("end_line 不能小于 start_line")

        numbered: list[str] = []
        chars = 0
        truncated = False
        try:
            with target.open("r", encoding="utf-8") as handle:
                for number, line in enumerate(handle, 1):
                    if number < start:
                        continue
                    if end is not None and number > end:
                        break
                    text = line.rstrip("\n")
                    if chars + len(text) > MAX_READ_BYTES:
                        truncated = True
                        break
                    numbered.append(f"{number}\t{text}")
                    chars += len(text) + 1
        except UnicodeDecodeError:
            raise ToolError("不是 UTF-8 文本文件，暂不支持读取二进制内容")

        if not numbered:
            return "指定行范围没有内容。"
        result = "\n".join(numbered)
        if truncated:
            result += "\n…（内容超过 64KB，已截断）"
        return result

    def _tool_show_file(
        self,
        root: Path,
        path: str,
        start_line: int | None = None,
        end_line: int | None = None,
    ) -> str:
        """读取要直接展示给用户的文件正文（不加行号）。"""
        if start_line is None and end_line is None:
            return self._tool_read_file(root, path)

        target = self._resolve(root, path)
        if not target.is_file():
            raise ToolError(f"文件不存在：{path}")
        self._touch(root, target)

        start = self._line_no(start_line, "start_line", 1)
        end = self._line_no(end_line, "end_line", None)
        if end is not None and end < start:
            raise ToolError("end_line 不能小于 start_line")

        lines: list[str] = []
        chars = 0
        truncated = False
        try:
            with target.open("r", encoding="utf-8") as handle:
                for number, line in enumerate(handle, 1):
                    if number < start:
                        continue
                    if end is not None and number > end:
                        break
                    text = line.rstrip("\n")
                    if chars + len(text) + 1 > MAX_READ_BYTES:
                        truncated = True
                        break
                    lines.append(text)
                    chars += len(text) + 1
        except UnicodeDecodeError:
            raise ToolError("不是 UTF-8 文本文件，暂不支持读取二进制内容")

        if not lines:
            return "指定行范围没有内容。"
        result = "\n".join(lines)
        if truncated:
            result += "\n…（内容超过 64KB，已截断，请缩小行范围）"
        return result

    def _tool_replace_lines(
        self,
        root: Path,
        path: str,
        start_line: int,
        end_line: int,
        content: str,
    ) -> str:
        if not isinstance(content, str):
            raise ToolError("content 必须是字符串")
        target = self._resolve(root, path)
        if not target.is_file():
            raise ToolError(f"文件不存在：{path}")

        text = target.read_text(encoding="utf-8")
        lines = text.splitlines()
        total = len(lines)
        if total == 0:
            raise ToolError("文件为空，无法按行替换")

        start = self._line_no(start_line, "start_line")
        end = self._line_no(end_line, "end_line")
        if start > end:
            raise ToolError("start_line 不能大于 end_line")
        if start > total or end > total:
            raise ToolError(f"行号超出范围（文件共 {total} 行）")

        new_lines = content.splitlines() if content else []
        updated_lines = lines[: start - 1] + new_lines + lines[end:]
        updated = "\n".join(updated_lines)
        if text.endswith("\n"):
            updated += "\n"

        new_size = len(updated.encode("utf-8"))
        self._check_quota(root, new_size - len(text.encode("utf-8")))

        target.write_text(updated, encoding="utf-8")
        self._touch(root, target)
        return f"已替换第 {start}-{end} 行（{total} 行 → {len(updated_lines)} 行）"

    @staticmethod
    def _line_no(value: int | None, name: str, default: int | None = None) -> int | None:
        if value is None:
            return default
        if isinstance(value, bool):
            raise ToolError(f"{name} 必须是正整数")
        try:
            number = int(value)
        except (TypeError, ValueError):
            raise ToolError(f"{name} 必须是正整数")
        if number < 1:
            raise ToolError(f"{name} 必须大于等于 1")
        return number

    def _tool_write_file(self, root: Path, path: str, content: str) -> str:
        if not isinstance(content, str):
            raise ToolError("content 必须是字符串")
        target = self._resolve(root, path)
        if target == root.resolve() or target.is_dir():
            raise ToolError("路径必须是文件")

        old_size = target.stat().st_size if target.exists() else 0
        new_size = len(content.encode("utf-8"))
        self._check_quota(root, new_size - old_size)

        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        self._touch(root, target)
        return f"已写入 {path}（{new_size} 字节）"

    def _tool_append_file(self, root: Path, path: str, content: str) -> str:
        if not isinstance(content, str):
            raise ToolError("content 必须是字符串")
        target = self._resolve(root, path)
        if target.exists() and not target.is_file():
            raise ToolError("路径必须是文件")

        added = len(content.encode("utf-8"))
        self._check_quota(root, added)

        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as handle:
            handle.write(content)
        self._touch(root, target)
        return f"已追加 {path}（新增 {added} 字节）"

    def _tool_edit_file(
        self,
        root: Path,
        path: str,
        old_string: str,
        new_string: str,
        replace_all: bool = False,
    ) -> str:
        if not isinstance(old_string, str) or not isinstance(new_string, str):
            raise ToolError("old_string / new_string 必须是字符串")
        target = self._resolve(root, path)
        if not target.is_file():
            raise ToolError(f"文件不存在：{path}")
        if not old_string:
            raise ToolError("old_string 不能为空")

        text = target.read_text(encoding="utf-8")
        count = text.count(old_string)
        if count == 0:
            raise ToolError("原文中找不到 old_string")
        if count > 1 and not replace_all:
            raise ToolError(f"old_string 匹配到 {count} 处，请补充上下文或设置 replace_all")

        updated = text.replace(old_string, new_string) if replace_all else text.replace(
            old_string, new_string, 1
        )
        new_size = len(updated.encode("utf-8"))
        self._check_quota(root, new_size - len(text.encode("utf-8")))

        target.write_text(updated, encoding="utf-8")
        self._touch(root, target)
        return f"已修改 {path}（替换 {count if replace_all else 1} 处）"

    def _tool_delete_file(self, root: Path, path: str) -> str:
        target = self._resolve(root, path)
        if not target.is_file():
            raise ToolError(f"文件不存在：{path}")
        target.unlink()
        return f"已删除 {path}"

    def _path_size(self, target: Path) -> int:
        if target.is_file():
            return target.stat().st_size
        return sum(f.lstat().st_size for f in target.rglob("*") if f.is_file())

    def _tool_copy_path(
        self, root: Path, path: str, new_path: str, overwrite: bool = False
    ) -> str:
        source = self._resolve(root, path)
        target = self._resolve(root, new_path)
        root_resolved = root.resolve()

        if not source.exists():
            raise ToolError(f"源路径不存在：{path}")
        if source == root_resolved:
            raise ToolError("不能复制整个空间根目录")
        if target == source:
            raise ToolError("源和目标路径相同")
        if source.is_dir() and source in target.parents:
            raise ToolError("不能把目录复制到它自己内部")
        if target.exists() and not overwrite:
            raise ToolError(f"目标已存在：{new_path}")

        source_size = self._path_size(source)
        old_size = self._path_size(target) if target.exists() else 0
        self._check_quota(root, source_size - old_size)

        if target.exists():
            if target.is_dir():
                shutil.rmtree(target)
            else:
                target.unlink()

        target.parent.mkdir(parents=True, exist_ok=True)
        if source.is_dir():
            shutil.copytree(source, target, symlinks=True)
        else:
            shutil.copy2(source, target, follow_symlinks=False)
        return f"已复制 {path} -> {new_path}（{source_size} 字节）"

    def _tool_rename_path(self, root: Path, path: str, new_path: str) -> str:
        source = self._resolve(root, path)
        target = self._resolve(root, new_path)
        root_resolved = root.resolve()

        if not source.exists():
            raise ToolError(f"源路径不存在：{path}")
        if source == root_resolved:
            raise ToolError("不能重命名整个空间根目录")
        if source.is_dir() and source in target.parents:
            raise ToolError("不能把目录移动到它自己内部")
        if target.exists():
            raise ToolError(f"目标已存在：{new_path}")

        target.parent.mkdir(parents=True, exist_ok=True)
        source.rename(target)
        return f"已重命名 {path} -> {new_path}"

    def _tool_create_dir(self, root: Path, path: str) -> str:
        target = self._resolve(root, path)
        if target == root.resolve():
            return "目录已存在"
        if target.exists() and not target.is_dir():
            raise ToolError(f"同名文件已存在：{path}")
        target.mkdir(parents=True, exist_ok=True)
        return f"已创建目录 {path}"

    def _tool_delete_dir(self, root: Path, path: str, recursive: bool = False) -> str:
        target = self._resolve(root, path)
        if target == root.resolve():
            raise ToolError("不能删除整个空间根目录")
        if not target.is_dir():
            raise ToolError(f"目录不存在：{path}")

        if recursive:
            shutil.rmtree(target)
        else:
            if any(target.iterdir()):
                raise ToolError("目录非空；如需递归删除请设置 recursive=true")
            target.rmdir()
        return f"已删除目录 {path}"
