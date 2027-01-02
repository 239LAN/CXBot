"""私聊用户的独立工作空间（默认 50MB），对模型暴露为工具。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import time
from contextvars import ContextVar
from pathlib import Path

from services.sandbox import CommandSandbox

logger = logging.getLogger(__name__)

MB = 1024 * 1024
MAX_READ_BYTES = 64 * 1024
# 超长工具结果由上下文层溢出到工作空间文件并只保留摘要，这里只做兜底
MAX_TOOL_RESULT_CHARS = 200_000
MAX_SEND_FILE_BYTES = 200 * MB  # QQ 富媒体文件硬上限
MEMORY_FILE = "MEMORY.md"  # 默认记忆文件（会话空间根目录）

TOOL_SCHEMAS: list[dict] = [
    {
        "type": "function",
        "function": {
            "name": "show_file",
            "description": (
                "将私有空间中的文本文件内容直接展示给用户，内容追加到回复中。"
                "展示后不得重复粘贴相同内容；文件较长时应分批展示。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "文件相对路径，例如 notes/todo.md。"},
                    "start_line": {
                        "type": "integer",
                        "description": "起始行号，从 1 开始，包含该行；省略时从第一行开始。",
                    },
                    "end_line": {
                        "type": "integer",
                        "description": "结束行号，包含该行；省略时展示至文件末尾。",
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
                "在当前会话空间内执行 shell 命令，用于空间内文件与目录的查看、读写、编辑、复制、移动、删除和统计。"
                "命令工作目录为当前会话空间，运行于受限沙箱，Linux 环境优先使用 bubblewrap 隔离进程，"
                "仅私有空间可写；网络可用性由部署配置决定。单次输出上限 8000 字符，"
                "可使用 cat 等命令读取或重定向写入默认记忆文件 MEMORY.md，不得用于安装系统软件或修改系统文件。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {
                        "type": "string",
                        "description": (
                            "要执行的 shell 命令；可使用 {{secret:名称}} 占位符，"
                            "执行时替换为当前会话密钥库中对应密钥的临时文件路径。"
                        ),
                    },
                    "reason": {
                        "type": "string",
                        "description": (
                            "本次执行目的，将展示给用户，例如「提交代码到GitHub」「整理下载的图片」。"
                            "应简洁说明执行目标。"
                        ),
                    },
                    "timeout": {
                        "type": "integer",
                        "description": "超时秒数，范围 1 至 30，默认 10。",
                    },
                    "secret_name": {
                        "type": "string",
                        "description": (
                            "可选。指定后将命令标准输出保存为当前会话密钥库中的该名称，命令输出不回显。"
                        ),
                    },
                },
                "required": ["command"],
            },
        },
    },
]

ALLOWED_TOOL_NAMES = {
    item["function"]["name"] for item in TOOL_SCHEMAS
}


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
        on_output=None,
    ) -> str:
        """执行工具，返回给模型看的文本结果；异常不外抛。

        usage 传入可变字典时，run_command 会写入执行时长与网络流量，供计费使用。
        """
        token = self._quota_override.set(
            max(1, quota_bytes) if quota_bytes else None
        )
        try:
            return await self._execute(
                user_openid, name, arguments, usage, on_output=on_output
            )
        finally:
            self._quota_override.reset(token)

    async def _execute(
        self,
        user_openid: str,
        name: str,
        arguments: str,
        usage: dict | None = None,
        *,
        on_output=None,
    ) -> str:
        try:
            if name not in ALLOWED_TOOL_NAMES:
                raise ToolError(f"未知工具：{name}")
            args = json.loads(arguments or "{}")
            if not isinstance(args, dict):
                raise ToolError("参数必须是 JSON 对象")

            root = self._root(user_openid)
            if name == "run_command":
                result = await self._sandbox.run(
                    root,
                    args.get("command"),
                    args.get("timeout"),
                    usage,
                    on_output=on_output,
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
                "请缩短本次内容，分批执行命令或缩小展示的行范围。"
            )
        except ToolError as exc:
            return f"工具执行失败：{exc}"
        except TypeError as exc:
            return f"工具参数错误：{exc}"
        except Exception as exc:
            logger.exception("工具执行异常：%s", name)
            return f"工具执行异常：{exc}"

    async def run_command_raw(
        self,
        user_openid: str,
        command: str,
        timeout=None,
        *,
        quota_bytes: int | None = None,
        usage: dict | None = None,
        on_output=None,
    ):
        """执行命令并返回 SandboxResult，保留原始标准输出供密钥保存使用。"""
        token = self._quota_override.set(
            max(1, quota_bytes) if quota_bytes else None
        )
        try:
            root = self._root(user_openid)
            result = await self._sandbox.run(
                root, command, timeout, usage, on_output=on_output
            )
            limit = self._quota_override.get() or self._quota
            await asyncio.to_thread(self._enforce_quota, root, limit)
            return result
        finally:
            self._quota_override.reset(token)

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

    def root_for(self, user_openid: str) -> Path:
        """会话工作空间根目录（上下文溢出文件也放在这里）。"""
        return self._root(user_openid)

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

    def used_bytes(
        self, user_openid: str, *, quota_bytes: int | None = None
    ) -> int:
        """当前会话空间已用字节数（含管理员配额覆盖）。"""
        return self._used_bytes(self._root(user_openid))

    def limit_bytes(self, user_openid: str, *, quota_bytes: int | None = None) -> int:
        """当前会话空间的容量上限。"""
        return quota_bytes or self._quota_override.get() or self._quota

    def remaining_bytes(
        self, user_openid: str, *, quota_bytes: int | None = None
    ) -> int:
        """当前会话空间还能写多少字节（上下文溢出文件写之前用来核对）。"""
        limit = self.limit_bytes(user_openid, quota_bytes=quota_bytes)
        return max(0, limit - self.used_bytes(user_openid, quota_bytes=quota_bytes))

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
        total = 0
        for item in root.rglob("*"):
            if not item.is_file():
                continue
            total += item.lstat().st_size
        return total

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
        files = [
            item
            for item in root.rglob("*")
            if item.is_file()
        ]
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

    def _read_text(
        self,
        root: Path,
        path: str,
        start_line: int | None = None,
        end_line: int | None = None,
    ) -> str:
        """读取私有空间中的文本文件内容（不加行号）。"""
        target = self._resolve(root, path)
        if not target.is_file():
            raise ToolError(f"文件不存在：{path}")
        self._touch(root, target)

        if start_line is None and end_line is None:
            # 只读取上限附近的内容，避免把最大 200MB 的文件整体读进内存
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

    def _tool_show_file(
        self,
        root: Path,
        path: str,
        start_line: int | None = None,
        end_line: int | None = None,
    ) -> str:
        """读取要直接展示给用户的文件正文（不加行号）。"""
        return self._read_text(root, path, start_line, end_line)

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
