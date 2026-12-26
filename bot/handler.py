"""消息处理：调模型、执行工具、存上下文、回复消息。

上下文策略：
- 单聊（C2C）按用户隔离：c2c:{user_openid}
- 群聊按群共享：group:{group_openid}（同一群内所有成员共用一份上下文）

回复策略：
- 单聊默认使用流式消息（/v2/users/{openid}/stream_messages，可用 /stream off 关闭），
  并开放 50MB 私有文件空间工具与网页工具
- 群聊没有流式接口，使用普通文本分条回复；工作空间与沙箱按群共享，
  同样支持网页搜索、抓取与文件处理
- 用户发送图片时，下载后以 base64 data URL 作为多模态输入传给模型
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import io
import json
import logging
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable
from urllib.parse import urlsplit

import aiohttp

try:
    from PIL import Image
except ImportError:  # 未安装 Pillow 时不做压缩
    Image = None

from bot.api import QQBotAPI, QQBotAPIError
from bot.commands import CommandRouter
from bot.events import MessageEvent, attachment_kind, split_text_with_rest
from config import Config
from services.admins import AdminStore
from services.asr import ASRClient, ASRError
from services.blocklist import BlockStore
from services.console import ManualConsole
from services.context import ContextStore
from services.continuation import ContinuationStore
from services.deepseek import DeepSeekClient, LLMError, StreamState
from services.documents import DocumentError, extract_text
from services.imagegen import ImageClient, ImageError, TOOL_NAME as IMAGE_TOOL_NAME
from services.markdown import close_fences, split_markdown_chunks_with_rest, tail_after
from services.preferences import PreferenceStore
from services.quota import QuotaManager
from services.reset_codes import ResetCodeStore
from services.web import WebError, WebTools, _validate_url
from services.workspace import MEMORY_FILE, ToolError, WorkspaceTools

logger = logging.getLogger(__name__)

WEB_TOOL_NAMES = {"web_search", "web_fetch"}
SHOW_FILE_TOOL = "show_file"
SHOW_FILE_DONE = "已把文件内容直接展示给用户，请不要重复粘贴这段内容。"
ATTACHMENT_DOWNLOAD_TIMEOUT = 20.0

RESET_COMMANDS = {"/reset", "/clear", "重置上下文", "清空上下文"}
CANCEL_COMMANDS = {"/cancel", "/c", "/stop"}
SETTINGS_COMMANDS = {
    "/progress",
    "/过程",
    "/markdown",
    "/md",
    "/渲染",
    "/thinking",
    "/思考",
    "/stream",
    "/流式",
    "/length",
    "/输出",
    "/长度",
    "/context",
    "/上下文",
    "/model",
    "/模型",
    "/切换模型",
    "/welcome",
    "/欢迎语",
    "/群欢迎",
    "/入群欢迎",
}
MAX_CHUNKS = 5  # 群聊/回退消息被动回复同一个 msg_id 最多 5 条
CHUNK_INTERVAL = 0.25

STREAM_FLUSH_INTERVAL = 0.6  # 秒，避免每来一个 token 都调一次接口
STREAM_MAX_SECONDS = 240.0  # 单条流式消息的更新时限，超时后改用普通消息续发
STREAM_MAX_CHARS = 2000
STREAM_SAFE_CHARS = 1900  # 给 QQ 端与 Markdown 围栏留安全余量
# 流式消息首帧固定发送零宽空格：QQ 要求已下发内容前缀不可修改（40111001），
# 后续所有分片都必须是「STREAM_PREFIX + 已累积正文」的严格追加。
STREAM_PREFIX = "\u200b"
MAX_TOOL_ROUNDS = 8
MAX_TOOL_CALLS_PER_ROUND = 8
MAX_C2C_PASSIVE_REPLIES = 4  # 单聊同一条消息最多回复 4 次（含流式消息）
DIRECT_UPLOAD_MAX_BYTES = 5 * 1024 * 1024  # 超过后走分片上传
PENDING_UPLOAD_TTL = 600  # 只发附件后，等待提示词的最长时间（秒）
MAX_PENDING_ATTACHMENTS = 10
MAX_PENDING_SESSIONS = 128  # 暂存附件的会话数硬上限，防止内存随用户数增长
MAX_PROGRESS_CHARS = 400
THINKING_STREAM_CHARS = 800  # 私聊开启思考显示时，最多把多少字追加到流式正文
HEARTBEAT_INTERVAL = 8.0  # 思考或工具执行期间维持流式连接
MAX_FULL_ANSWER_CHARS = 20000
CONTINUE_HINT = "\n\n……\n\n发送[/继续]继续"
CONTINUE_EMPTY = "没有更多需要继续的内容。"
CONTINUE_CHARS = 1800
GROUP_EVENT_MAX_TOKENS = 1024  # 入群自我介绍 / 新人欢迎语输出上限
GROUP_EVENT_MAX_CHARS = 500
GROUP_EVENT_DEDUP_TTL = 3600  # 群事件去重窗口（秒）
# 模型在欢迎语里用 {at} 占位，落到 QQ 文本前替换成 @新成员 的标记
WELCOME_AT_PLACEHOLDER = "{at}"
_AT_PLACEHOLDER_RE = re.compile(r"@?\s*\{\s*at\s*\}", re.IGNORECASE)
PLAIN_TEXT_SUFFIX = (
    "当前会话已关闭 Markdown 渲染，回复内容尽量不使用 Markdown 格式，"
    "不要使用 # 标题、** 加粗、列表符号或表格，直接用纯文本自然表达。"
)
FALLBACK_REPLY = "抱歉，我这边暂时出了点问题，请稍后再试～"
TRUNCATED_TOOL_RESULT = (
    "本次工具调用参数因输出达到长度上限被截断，未执行。"
    "请缩短内容，分批调用 write_file/append_file 等工具。"
)


def _fill_welcome_mention(text: str, member_openid: str) -> str:
    """把欢迎语里的 {at} 占位符替换成真正的 @新成员 标记。"""
    if not text:
        return text
    if not member_openid:
        return _AT_PLACEHOLDER_RE.sub("", text).strip()
    return _AT_PLACEHOLDER_RE.sub(f"<@!{member_openid}>", text)


def _strip_leading_blank(text: str) -> str:
    """群欢迎语不以换行（或其它前导空白）开头。"""
    return (text or "").lstrip("\r\n\t \u3000")


@dataclass
class RunState:
    """一次会话处理的运行状态，用于 /cancel 中断与部分内容补发。"""

    task: asyncio.Task | None = None
    streaming: bool = False
    partial: str = ""
    history_text: str = ""  # 本轮用户输入（写入上下文用）
    answer: str = ""  # 已实际下发的回复正文（取消时写入上下文）
    close_callback: Callable[[], Awaitable[None]] | None = None
    context_written: bool = False  # 本轮是否已写入上下文，避免取消时重复追加
    stream_count: int = 0  # 已创建的流式消息条数
    next_seq: int = 1  # 下一条被动回复可用的 msg_seq


@dataclass
class PendingUploads:
    """用户只发附件、还没发提示词时暂存的内容。"""

    images: list[str] = field(default_factory=list)
    document_blocks: list[str] = field(default_factory=list)
    voice_texts: list[str] = field(default_factory=list)
    attachments: list[dict] = field(default_factory=list)
    updated_at: float = 0.0


def _short(value: object, limit: int = 80) -> str:
    text = str(value or "").replace("\r", " ").replace("\n", " ").strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _clip_text(value: object, limit: int) -> str:
    """按字符数截断，保留原有换行（用于思考内容等长文本）。"""
    text = str(value or "").strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _tool_arg(arguments: str, key: str) -> str:
    try:
        args = json.loads(arguments or "{}")
    except (TypeError, ValueError):
        return ""
    if not isinstance(args, dict):
        return ""
    return str(args.get(key) or "").strip()


MEMORY_READ_LABEL = "读取记忆"
MEMORY_WRITE_LABEL = "修改记忆"
MEMORY_WRITE_TOOLS = {
    "write_file",
    "append_file",
    "edit_file",
    "replace_lines",
    "delete_file",
    "delete_dir",
    "copy_path",
    "rename_path",
}
# 命令里出现这些写法视为“写” MEMORY.md，否则按读取处理
_COMMAND_WRITE_RE = re.compile(
    r"(?<![0-9&])>>?|\btee\b|\bsed\s+-i\b|\brm\b|\bmv\b|\bcp\b|\btruncate\b|\bdd\b"
)


def _is_memory_path(path: str) -> bool:
    return Path(str(path or "").strip()).name.lower() == MEMORY_FILE.lower()


def _memory_label(name: str, arguments: str) -> str:
    """读写默认记忆文件 MEMORY.md 时返回专用提示，其余返回空串。"""
    if name == "run_command":
        command = _tool_arg(arguments, "command")
        if MEMORY_FILE.lower() not in command.lower():
            return ""
        if _COMMAND_WRITE_RE.search(command):
            return MEMORY_WRITE_LABEL
        return MEMORY_READ_LABEL
    if name == "read_file":
        return MEMORY_READ_LABEL if _is_memory_path(_tool_arg(arguments, "path")) else ""
    if name in MEMORY_WRITE_TOOLS:
        paths = (_tool_arg(arguments, "path"), _tool_arg(arguments, "new_path"))
        if any(_is_memory_path(item) for item in paths):
            return MEMORY_WRITE_LABEL
    return ""


@dataclass
class ProgressItem:
    label: str


@dataclass
class ProgressTracker:
    """按发生顺序记录工具调用，用于流式过程展示。"""

    items: list[ProgressItem] = field(default_factory=list)
    _last: ProgressItem | None = field(default=None, repr=False)

    def record(self, name: str, arguments: str) -> None:
        path = _tool_arg(arguments, "path")
        new_path = _tool_arg(arguments, "new_path")
        memory = _memory_label(name, arguments)
        if memory:
            item = ProgressItem(memory)
        elif name == "show_file":
            item = ProgressItem(f"展示文件{_short(path or '文件', 60)}")
        elif name == "read_file":
            item = ProgressItem(f"阅读文档{_short(path or '文件', 60)}")
        elif name == "run_command":
            item = ProgressItem(
                "执行" + _short(_tool_arg(arguments, "command") or "命令", 80)
            )
        elif name == "write_file":
            item = ProgressItem(f"创建文档{_short(path or '文件', 60)}")
        elif name in {"append_file", "edit_file", "replace_lines"}:
            item = ProgressItem(f"编辑文档{_short(path or '文件', 60)}")
        elif name in {"copy_path", "rename_path"}:
            item = ProgressItem(f"编辑文档{_short(new_path or path or '文件', 60)}")
        elif name in {"delete_file", "delete_dir"}:
            item = ProgressItem(f"删除{_short(path or '文件', 60)}")
        elif name == "create_dir":
            item = ProgressItem(f"创建目录{_short(path or '目录', 60)}")
        elif name == "list_files":
            item = ProgressItem("查看文件列表")
        elif name == "workspace_usage":
            item = ProgressItem("查看空间占用")
        elif name == "web_search":
            item = ProgressItem(f"搜索“{_short(_tool_arg(arguments, 'query'), 40)}”")
        elif name == "web_fetch":
            item = ProgressItem(f"抓取网页：{_short(_tool_arg(arguments, 'url'), 60)}")
        elif name == "save_attachment":
            item = ProgressItem("保存附件")
        elif name == "send_file":
            item = ProgressItem(f"发送文件：{_short(path, 40)}")
        else:
            item = ProgressItem(f"调用 {name}")
        self.items.append(item)
        self._last = item

    @property
    def last_label(self) -> str:
        """最近一次工具调用的简短描述。"""
        return self._last.label if self._last is not None else ""

    def render(self) -> str:
        lines = [f"[{_short(item.label, 80)}]" for item in self.items[-8:]]
        text = "\n".join(lines)
        if len(text) > MAX_PROGRESS_CHARS:
            text = text[: MAX_PROGRESS_CHARS - 1].rstrip() + "…"
        return text


def _sniff_image_mime(data: bytes, *candidates: str) -> str:
    """优先按文件头判断图片类型，拿不准时返回空字符串而不是猜 jpeg。"""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith(b"BM"):
        return "image/bmp"
    for value in candidates:
        mime = str(value or "").split(";")[0].strip().lower()
        if mime in SUPPORTED_IMAGE_MIMES:
            return mime
    return ""


SUPPORTED_IMAGE_MIMES = {
    "image/png",
    "image/jpeg",
    "image/jpg",
    "image/webp",
    "image/gif",
    "image/bmp",
}
IMAGE_SHRINK_BYTES = 1_200_000
IMAGE_MAX_SIDE = 1600


def _prepare_image(data: bytes, mime: str) -> tuple[bytes, str]:
    """统一成模型支持的图片格式；体积过大时压缩成 JPEG。"""
    if mime == "image/jpg":
        mime = "image/jpeg"
    small_enough = len(data) <= IMAGE_SHRINK_BYTES
    if mime in SUPPORTED_IMAGE_MIMES and small_enough:
        return data, mime
    if Image is None:
        return (data, mime) if mime in SUPPORTED_IMAGE_MIMES else (b"", "")
    try:
        with Image.open(io.BytesIO(data)) as img:
            converted = img.convert("RGB")
            converted.thumbnail((IMAGE_MAX_SIDE, IMAGE_MAX_SIDE))
            buffer = io.BytesIO()
            converted.save(buffer, format="JPEG", quality=85, optimize=True)
            result = buffer.getvalue()
        if not result:
            return b"", ""
        if mime in SUPPORTED_IMAGE_MIMES and len(result) >= len(data):
            return data, mime
        return result, "image/jpeg"
    except Exception:
        logger.warning("图片转码失败，已跳过", exc_info=True)
        return b"", ""

SEND_FILE_SCHEMA = {
    "type": "function",
    "function": {
        "name": "send_file",
        "description": (
            "把私有空间中的文件直接发送给当前用户（单个文件最大 200MB，超过 5MB 会自动分片上传）。"
            "发送后用户会收到文件卡片；每次发送会占用一次被动回复次数。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "要发送的文件相对路径"}
            },
            "required": ["path"],
        },
    },
}

SAVE_ATTACHMENT_SCHEMA = {
    "type": "function",
    "function": {
        "name": "save_attachment",
        "description": (
            "把当前可处理附件（文档、图片、语音等，含刚上传的附件）下载到私有空间。"
            "index 从 1 开始，对应提示中的[可处理附件]列表；"
            "path 省略时使用原文件名，overwrite=true 可覆盖同名文件。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "index": {"type": "integer", "description": "附件序号，从 1 开始"},
                "path": {
                    "type": "string",
                    "description": "保存到私有空间的相对路径，可省略",
                },
                "overwrite": {
                    "type": "boolean",
                    "description": "同名文件是否覆盖，默认 false",
                },
            },
            "required": ["index"],
        },
    },
}

SETTINGS_TOOL_NAME = "update_settings"
SETTINGS_SCHEMA = {
    "type": "function",
    "function": {
        "name": SETTINGS_TOOL_NAME,
        "description": (
            "修改当前会话的对话设置。仅当用户明确要求更改设置时调用，"
            "不要因为用户描述偏好或假设而主动调整。"
            "群聊中只有群主、群管理员或 Bot 管理员可以修改本群设置；"
            "progress、stream、thinking_show 仅私聊有效。"
            "修改后从下一条消息开始生效，回复时不要提及工具名称。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "setting": {
                    "type": "string",
                    "enum": [
                        "progress",
                        "markdown",
                        "thinking",
                        "thinking_show",
                        "stream",
                        "length",
                        "context",
                    ],
                    "description": (
                        "progress=过程显示，markdown=Markdown 渲染，"
                        "thinking=思考强度，thinking_show=思考内容显示，"
                        "stream=流式输出，length=单次输出上限，context=上下文预算"
                    ),
                },
                "value": {
                    "type": "string",
                    "description": (
                        "目标值：progress 用 off/on/default；"
                        "markdown/stream/thinking_show 用 on/off/default；"
                        "thinking 用 off/low/medium/high/max/default；"
                        "length/context 用数字或 32k/default"
                    ),
                },
            },
            "required": ["setting", "value"],
        },
    },
}

MINECRAFT_TOOL_NAME = "minecraft_status"
MINECRAFT_SCHEMA = {
    "type": "function",
    "function": {
        "name": MINECRAFT_TOOL_NAME,
        "description": (
            "查询 Minecraft Java 版服务器状态：延迟、版本、在线人数与 MOTD，支持 SRV 记录。"
            "用户询问某个服务器是否在线、人数、版本或 MOTD 时调用；"
            "仅支持公网地址，address 可带端口。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "address": {
                    "type": "string",
                    "description": "服务器地址，如 mc.hypixel.net 或 play.example.com:25565",
                }
            },
            "required": ["address"],
        },
    },
}



class ChatHandler:
    def __init__(
        self,
        config: Config,
        api: QQBotAPI,
        llm: DeepSeekClient,
        contexts: ContextStore,
        workspace: WorkspaceTools,
        quota: QuotaManager,
        preferences: PreferenceStore,
        reset_codes: ResetCodeStore,
        admins: AdminStore,
        web: WebTools,
        image: ImageClient,
        asr: ASRClient,
        blocks: BlockStore | None = None,
        console: ManualConsole | None = None,
        updater=None,
        continuations: ContinuationStore | None = None,
    ) -> None:
        self._config = config
        self._api = api
        self._llm = llm
        self._contexts = contexts
        self._workspace = workspace
        self._quota = quota
        self._preferences = preferences
        self._reset_codes = reset_codes
        self._admins = admins
        self._web = web
        self._image = image
        self._asr = asr
        self._blocks = blocks or BlockStore(config.block_file)
        self._console = console
        self._updater = updater
        self._continuations = continuations or ContinuationStore()
        self._needs_continue: set[str] = set()
        self._commands = CommandRouter(
            config,
            quota,
            preferences,
            reset_codes,
            admins,
            workspace,
            self._blocks,
            updater=updater,
        )
        self._pending_uploads: dict[str, PendingUploads] = {}
        self._group_events_seen: dict[str, float] = {}
        self._group_event_lock = asyncio.Lock()
        self._runs: dict[str, list[RunState]] = {}
        self._context_locks: dict[str, asyncio.Lock] = {}

    async def handle(self, event: MessageEvent) -> None:
        """入口：/cancel 立即处理，其余消息按会话串行在后台执行。"""
        text = (event.content or "").strip()
        if text.lower() in CANCEL_COMMANDS:
            await self._cancel_current(event)
            return
        key = event.context_key
        state = RunState()
        task = asyncio.create_task(self._run_serialized(event, state))
        state.task = task
        self._runs.setdefault(key, []).append(state)
        task.add_done_callback(
            lambda finished, k=key, s=state: self._finish_run(k, s, finished)
        )

    async def _run_serialized(self, event: MessageEvent, state: RunState) -> None:
        lock = self._context_locks.setdefault(event.context_key, asyncio.Lock())
        async with lock:
            await self._handle_event(event, state)

    async def shutdown(self) -> None:
        """退出前取消所有仍在处理的会话任务。"""
        tasks = [
            state.task
            for states in self._runs.values()
            for state in states
            if state.task is not None and not state.task.done()
        ]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def _finish_run(self, key: str, state: RunState, task: asyncio.Task) -> None:
        states = self._runs.get(key)
        if states and state in states:
            states.remove(state)
        if not states:
            self._runs.pop(key, None)
            # 该会话已无任务，释放串行锁，避免长期运行后无限增长
            self._context_locks.pop(key, None)
        if task.cancelled():
            return
        try:
            exc = task.exception()
        except asyncio.CancelledError:
            return
        if exc is not None:
            # 异常中断时也要收尾流式消息并写入上下文，避免留下空消息或失忆
            if state.close_callback is not None:
                async def finalize_crashed() -> None:
                    with contextlib.suppress(Exception):
                        await state.close_callback()
                    if not state.context_written and state.history_text:
                        self._contexts.append_turn(
                            key,
                            state.history_text,
                            state.answer or "（本次回复异常中断）",
                        )
                        state.context_written = True

                asyncio.create_task(finalize_crashed())
            elif not state.context_written and state.history_text:
                self._contexts.append_turn(
                    key,
                    state.history_text,
                    state.answer or "（本次回复异常中断）",
                )
                state.context_written = True
            logger.error("处理消息失败：%s", key, exc_info=exc)

    async def _cancel_current(self, event: MessageEvent) -> None:
        """取消当前会话所有任务；非流式任务先把已生成内容补发出来。"""
        key = event.context_key
        states = [
            state
            for state in self._runs.get(key, [])
            if state.task is not None and not state.task.done()
        ]
        if not states:
            await self._reply(event, "当前没有正在进行的任务。")
            return
        for state in states:
            state.task.cancel()
        await asyncio.gather(
            *(state.task for state in states if state.task is not None),
            return_exceptions=True,
        )
        for state in states:
            if state.close_callback is not None:
                with contextlib.suppress(Exception):
                    await state.close_callback()
        winner = max(states, key=lambda item: (len(item.answer), len(item.partial)))
        partial = winner.partial
        streamed = any(state.streaming for state in states)
        # 取消也要写入上下文，避免模型“失忆”；只记录同一轮已下发的部分
        if not winner.context_written and winner.history_text:
            self._contexts.append_turn(
                key,
                winner.history_text,
                winner.answer or "（用户取消了本次回复）",
            )
            winner.context_written = True
        max_replies = (
            MAX_CHUNKS if event.kind == "group" else MAX_C2C_PASSIVE_REPLIES
        )
        start_seq = max(1, winner.next_seq)
        remaining_slots = max_replies - start_seq + 1
        if remaining_slots <= 0:
            logger.warning("被动回复次数已用完，无法发送取消提示：%s", event.msg_id)
            return
        if partial and not streamed:
            # 给取消结果预留空间，和部分内容合并成一次回复，避免占用额外被动次数
            cap = max(
                200,
                self._config.max_reply_chars * max(1, remaining_slots - 1),
            )
            if len(partial) > cap:
                partial = partial[:cap].rstrip() + "…"
            await self._reply(
                event,
                partial + "\n\n已取消当前会话的任务。",
                start_seq=start_seq,
            )
        else:
            # 流式消息或已发文件占用的序号之后继续，避免 msg_seq 重复
            await self._reply(
                event, "已取消当前会话的任务。", start_seq=start_seq
            )

    async def _handle_event(self, event: MessageEvent, state: RunState | None = None) -> None:
        key = event.context_key
        text = event.content

        logger.info(
            "收到消息 %s %s：%s",
            event.kind,
            key,
            (text or "[非文本]").replace("\n", " ")[:300],
        )

        # 不串行化整个处理流程：沙箱任务由自身并发槽位排队，
        # 一个耗时任务不会阻塞其他消息的回复。
        if self._blocks.is_blocked(event.user_openid) and not self._admins.is_admin(
            event.user_openid
        ):
            await self._reply(event, "你已被限制使用本服务。")
            return

        if text.strip().lower() in ("/continue", "/继续"):
            # 预留一条消息给“继续”提示，避免分条发送时提示被截断
            chunk_limit = max(
                200,
                min(CONTINUE_CHARS, max(200, self._config.max_reply_chars * 3))
                - len(CONTINUE_HINT)
                - 16,
            )
            markdown_on = await self._preferences.get(key, "markdown") != "off"
            item = self._continuations.take(key, chunk_limit, markdown=markdown_on)
            if item is None:
                needs = key in getattr(self, "_needs_continue", set())
                logger.info(
                    "继续请求：无续传文本，needs_continue=%s", needs
                )
                if needs:
                    await self._continue_generation(event, key, state)
                    return
                await self._reply(
                    event, "没有需要继续的内容，或已超过 1 小时。"
                )
                return
            chunk, rest = item
            content = chunk + (CONTINUE_HINT if rest else "")
            # 续传优先用一条流式消息一次性发出已生成部分，避免分条占用被动次数；
            # 会话关闭流式时仍按普通消息发送。
            stream_off = await self._preferences.get(key, "stream") == "off"
            if (
                event.kind == "c2c"
                and not stream_off
                and await self._stream_once(event, content, markdown=markdown_on)
            ):
                return
            await self._reply(event, content, markdown=markdown_on)
            return

        reset_parts = text.split()
        if reset_parts and reset_parts[0].lower() in RESET_COMMANDS:
            target = key
            if len(reset_parts) > 1 and self._admins.is_admin(event.user_openid):
                raw = reset_parts[1].strip()
                if raw:
                    target = raw if ":" in raw else f"group:{raw}"
            self._contexts.reset(target)
            self._pending_uploads.pop(target, None)
            self._continuations.clear(target)
            self._mark_needs_continue(target, False)
            logger.info("清空上下文：%s", target)
            if target == key:
                await self._reply(event, "上下文已清空，我们重新开始吧。")
            else:
                await self._reply(event, f"已清空会话上下文：{target}")
            return

        if text.startswith("/"):
            command = text.split()[0].lower()
            console = getattr(self, "_console", None)
            if command in ("/console", "/控制台", "/验证码"):
                if event.kind != "c2c":
                    reply = "网页控制台验证码仅能在私聊中获取。"
                elif console is None:
                    reply = "网页控制台未启用（CONSOLE_ENABLED=off）。"
                elif not self._admins.is_admin(event.user_openid):
                    reply = "仅 Bot 管理员可以获取网页控制台验证码。"
                else:
                    reply = console.code_text()
                await self._reply(event, reply)
                return
            # 群@消息不保证带 member_role，改设置前补查一次群成员角色
            if (
                event.kind == "group"
                and not event.group_role
                and command in SETTINGS_COMMANDS
            ):
                event.group_role = await self._api.group_member_role(
                    event.group_openid or "", event.user_openid
                )
            try:
                reply = await self._commands.route(event, text)
            except Exception:
                logger.exception("指令执行失败：%s", command)
                reply = "指令执行失败，请稍后再试。"
            await self._reply(event, reply)
            return

        console = getattr(self, "_console", None)
        self._mark_needs_continue(key, False)
        if console is not None and await console.submit(event):
            # 人工接管：消息已进入网页控制台，等待人工回复
            logger.info("会话处于人工接管，跳过 AI 回复：%s", key)
            return

        if not text and (event.image_attachments or event.document_attachments):
            await self._handle_attachment_only(event, key)
            return

        unlimited = self._admins.is_admin(event.user_openid)
        output_limit = await self._output_limit(key)
        context_limit = await self._context_limit(key, unlimited)
        if unlimited:
            remaining = output_limit
            logger.info("管理员不限额度：%s", event.user_openid)
        else:
            remaining, reason = await self._quota.check(key)
            if reason:
                logger.info("额度不足，拒绝请求 %s：%s", key, reason)
                await self._reply(event, reason)
                return
            remaining = min(remaining, output_limit)

        images = await self._load_images(event)
        doc_blocks, doc_errors = await self._load_documents(event)
        voice_texts, voice_errors = await self._load_voices(event)

        images, doc_blocks, voice_texts = self._merge_pending_uploads(
            key, event, images, doc_blocks, voice_texts
        )

        if not text and not images and not doc_blocks and not voice_texts:
            if event.voice_attachments:
                reason = (
                    voice_errors[0]
                    if voice_errors
                    else "语音识别失败，请重试或直接发文字。"
                )
                await self._reply(event, reason)
            elif event.document_attachments:
                reason = doc_errors[0] if doc_errors else "未提取到文本"
                await self._reply(event, f"文档解析失败：{reason}")
            elif event.image_attachments:
                await self._reply(event, "图片接收失败，请重新发送。")
            else:
                await self._reply(event, "消息为空。")
            return

        if text:
            prompt_text = text
        elif doc_blocks and images:
            prompt_text = "请阅读我发送的文档和图片。"
        elif doc_blocks:
            prompt_text = "请阅读并总结我发送的文档。"
        elif images:
            prompt_text = "请描述这张图片。"
        else:
            prompt_text = ""
        if voice_texts:
            transcripts = "\n".join(f"[语音]{item}" for item in voice_texts)
            prompt_text = (
                f"{prompt_text}\n\n{transcripts}" if prompt_text else transcripts
            )
        if doc_blocks:
            prompt_text = f"{prompt_text}\n\n" + "\n\n".join(doc_blocks)
        attachment_note = self._attachment_note(event)
        if attachment_note:
            prompt_text = (
                f"{prompt_text}\n\n{attachment_note}"
                if prompt_text
                else attachment_note
            )

        messages = self._contexts.load(key, max_tokens=context_limit) + [
            {"role": "user", "content": self._user_content(prompt_text, images)}
        ]
        history_text = self._history_text(
            text, len(images), len(doc_blocks), voice_texts
        )
        if state is not None:
            state.history_text = history_text

        thinking = await self._preferences.get(key, "thinking")
        thinking_enabled, reasoning_effort = self._thinking_params(thinking)
        stream_off = await self._preferences.get(key, "stream") == "off"
        progress_mode = self._progress_mode(
            await self._preferences.get(key, "progress")
        )
        thinking_display = (
            await self._preferences.get(key, "reasoning") == "on"
        )
        markdown_on = await self._preferences.get(key, "markdown") != "off"
        model_id = await self._preferences.get(key, "model")

        if event.kind == "c2c":
            c2c_tools = self._tool_schemas()
            if stream_off:
                # 关闭流式时仍保留私有空间与发送文件工具，并预留一条文本回复
                try:
                    await self._text_reply(
                        event,
                        messages,
                        key,
                        remaining,
                        thinking_enabled,
                        reasoning_effort,
                        history_text,
                        tools=c2c_tools,
                        reply_seq={"next": 1, "reserve": 1},
                        unlimited=unlimited,
                        output_limit=output_limit,
                        context_tokens=context_limit,
                        markdown=markdown_on,
                        progress_mode=progress_mode,
                        thinking_display=thinking_display,
                        run_state=state,
                        model_id=model_id,
                    )
                finally:
                    if console is not None:
                        await console.clear_live(key)
                return
            try:
                answer, ok = await self._stream_reply(
                    event,
                    messages,
                    remaining,
                    thinking_enabled,
                    reasoning_effort,
                    unlimited=unlimited,
                    output_limit=output_limit,
                    context_tokens=context_limit,
                    progress_mode=progress_mode,
                    thinking_display=thinking_display,
                    markdown_enabled=markdown_on,
                    run_state=state,
                    model_id=model_id,
                )
            except QQBotAPIError:
                logger.exception("流式回复不可用，回退普通消息")
                await self._text_reply(
                    event,
                    messages,
                    key,
                    remaining,
                    thinking_enabled,
                    reasoning_effort,
                    history_text,
                    tools=c2c_tools,
                    reply_seq={"next": 1, "reserve": 1},
                    unlimited=unlimited,
                    output_limit=output_limit,
                    context_tokens=context_limit,
                    markdown=markdown_on,
                    progress_mode=progress_mode,
                    thinking_display=thinking_display,
                    run_state=state,
                    model_id=model_id,
                )
                return
            finally:
                if console is not None:
                    await console.clear_live(key)
            if ok and answer:
                self._contexts.append_turn(
                    key, history_text, answer, max_tokens=context_limit
                )
                if state is not None:
                    state.context_written = True
            return

        # 群聊不支持流式，走普通分条回复；工作空间与沙箱按群共享
        group_tools = self._tool_schemas()
        try:
            await self._text_reply(
                event,
                messages,
                key,
                remaining,
                thinking_enabled,
                reasoning_effort,
                history_text,
                tools=group_tools,
                reply_seq={"next": 1, "reserve": 1},
                unlimited=unlimited,
                output_limit=output_limit,
                context_tokens=context_limit,
                markdown=markdown_on,
                progress_mode=progress_mode,
                thinking_display=thinking_display,
                run_state=state,
                model_id=model_id,
            )
        finally:
            if console is not None:
                await console.clear_live(key)

    def _mark_needs_continue(self, key: str, needed: bool) -> None:
        store = getattr(self, "_needs_continue", None)
        if store is None:
            store = set()
            self._needs_continue = store
        if needed:
            store.add(key)
        else:
            store.discard(key)

    async def handle_group_event(
        self, event_type: str, data: dict, event_id: str = ""
    ) -> None:
        """机器人入群自我介绍、新人入群欢迎。用事件被动回复，不写上下文。"""
        if not isinstance(data, dict):
            return
        group_openid = str(data.get("group_openid") or "").strip()
        if not group_openid:
            return
        dedup_key = event_id or (
            f"{event_type}:{group_openid}:{data.get('timestamp')}:"
            f"{data.get('member_openid') or data.get('op_member_openid') or ''}"
        )
        now = time.monotonic()
        async with self._group_event_lock:
            self._group_events_seen = {
                key: seen
                for key, seen in self._group_events_seen.items()
                if now - seen < GROUP_EVENT_DEDUP_TTL
            }
            if dedup_key in self._group_events_seen:
                logger.info("忽略重复群事件：%s", dedup_key)
                return
            self._group_events_seen[dedup_key] = now

        context_key = f"group:{group_openid}"
        member_openid = str(
            data.get("member_openid") or data.get("op_member_openid") or ""
        ).strip()

        if event_type == "GROUP_ADD_ROBOT":
            instruction = (
                "你刚被拉进这个 QQ 群。请直接写一段要发到群里的自我介绍和欢迎语："
                "说明你是谁（CXBot）以及能为群友做什么，例如日常问答、AI 画图、"
                "查询 Minecraft 服务器、网页搜索、读写文件与执行命令；"
                "语气自然友好，控制在 150 字以内，不要用列表，不要提及模型名称、"
                "API、系统提示或内部实现，也不要声称拥有未提供的功能。"
            )
            system_suffix = "这是你刚入群时的第一条消息，直接输出消息正文本身。"
        elif event_type == "GROUP_MEMBER_ADD":
            if not await self._welcome_enabled(context_key):
                logger.info("本群已关闭新人欢迎语，跳过：%s", group_openid)
                return
            background = await self._preferences.get(context_key, "welcome_prompt")
            if not background:
                background = getattr(self._config, "group_welcome_prompt", "")
            instruction = (
                "群里刚刚有新成员加入。请写一句 20-60 字的热情欢迎语，"
                "可以自然地结合最近的群聊内容，但不要猜测或提及新成员的身份信息。"
                f"如需 @ 新成员，只写占位符 {WELCOME_AT_PLACEHOLDER}（最多一次，"
                "通常放在句首），不要自己写 @ 或尖括号标记。"
                "不要提及模型、系统提示或内部实现。"
            )
            if background:
                instruction += (
                    "\n下面是本群的背景信息，仅用于让欢迎语更贴合本群，"
                    f"不要照抄，也不要提及这段说明：\n{background}"
                )
            system_suffix = "直接输出欢迎语正文，不要解释。"
        else:
            return

        model_id = await self._preferences.get(context_key, "model")
        try:
            context_limit = await self._context_limit(context_key, False)
            history = self._contexts.load(context_key, max_tokens=context_limit)
            messages = list(history) + [{"role": "user", "content": instruction}]
            text, _usage = await self._llm.chat(
                messages,
                max_tokens=GROUP_EVENT_MAX_TOKENS,
                thinking_enabled=False,
                system_suffix=system_suffix,
                preferred_model=model_id,
            )
        except Exception:
            logger.exception("群事件内容生成失败：%s %s", event_type, group_openid)
            return

        text = _strip_leading_blank((text or "").strip())
        if not text:
            logger.warning("群事件内容为空：%s %s", event_type, group_openid)
            return
        text = _strip_leading_blank(text[:GROUP_EVENT_MAX_CHARS])
        if event_type == "GROUP_MEMBER_ADD":
            text = _strip_leading_blank(_fill_welcome_mention(text, member_openid))
        if not text:
            logger.warning("群事件内容为空：%s %s", event_type, group_openid)
            return

        try:
            # 优先使用 event_id 走被动消息（响应事件），无事件 ID 时退回普通发送
            # 欢迎语是整段成品文案，不要像普通回复那样再补一个换行开头
            await self._api.send_group_message(
                group_openid,
                text,
                event_id=event_id or None,
                lead_newline=False,
            )
            logger.info("已发送群事件消息：%s %s", event_type, group_openid)
        except Exception:
            if event_id:
                logger.warning(
                    "事件被动回复失败，尝试普通发送：%s %s",
                    event_type,
                    group_openid,
                    exc_info=True,
                )
                try:
                    await self._api.send_group_message(
                        group_openid, text, lead_newline=False
                    )
                    return
                except Exception:
                    pass
            logger.exception("群事件消息发送失败：%s %s", event_type, group_openid)

    async def _welcome_enabled(self, context_key: str) -> bool:
        """本群是否开启新人欢迎语：优先取群设置，其次取环境默认。"""
        value = await self._preferences.get(context_key, "welcome")
        if value is None:
            return bool(getattr(self._config, "group_welcome_enabled", True))
        return value != "off"

    async def _continue_generation(
        self, event: MessageEvent, key: str, state: RunState | None = None
    ) -> None:
        """没有存量续传文本时，让模型从上次被截断的位置继续生成。"""
        logger.info("继续生成：%s", event.context_key)
        unlimited = self._admins.is_admin(event.user_openid)
        if unlimited:
            remaining = await self._output_limit(key)
        else:
            remaining, reason = await self._quota.check(key)
            if reason:
                await self._reply(event, reason)
                return
            remaining = min(remaining, await self._output_limit(key))
        context_limit = await self._context_limit(key, unlimited)
        history = self._contexts.load(key, max_tokens=context_limit)
        if not history:
            self._mark_needs_continue(key, False)
            await self._reply(event, "没有可以继续的内容。")
            return

        prompt = (
            "请从你上一条回复被截断的位置继续写，不要重复已发送的内容，"
            "也不要重新开头。"
        )
        messages = history + [{"role": "user", "content": prompt}]
        thinking = await self._preferences.get(key, "thinking")
        thinking_enabled, reasoning_effort = self._thinking_params(thinking)
        progress_mode = self._progress_mode(
            await self._preferences.get(key, "progress")
        )
        thinking_display = await self._preferences.get(key, "reasoning") == "on"
        markdown_on = await self._preferences.get(key, "markdown") != "off"
        model_id = await self._preferences.get(key, "model")
        self._mark_needs_continue(key, False)
        console = getattr(self, "_console", None)

        if event.kind == "c2c":
            tools = self._tool_schemas()
            stream_off = await self._preferences.get(key, "stream") == "off"
            if stream_off:
                try:
                    await self._text_reply(
                        event,
                        messages,
                        key,
                        remaining,
                        thinking_enabled,
                        reasoning_effort,
                        "（继续）",
                        tools=tools,
                        reply_seq={"next": 1, "reserve": 1},
                        unlimited=unlimited,
                        output_limit=remaining,
                        context_tokens=context_limit,
                        markdown=markdown_on,
                        progress_mode=progress_mode,
                        thinking_display=thinking_display,
                        run_state=state,
                        fallback=CONTINUE_EMPTY,
                        model_id=model_id,
                    )
                finally:
                    if console is not None:
                        await console.clear_live(key)
                return
            try:
                answer, ok = await self._stream_reply(
                    event,
                    messages,
                    remaining,
                    thinking_enabled,
                    reasoning_effort,
                    unlimited=unlimited,
                    output_limit=remaining,
                    context_tokens=context_limit,
                    progress_mode=progress_mode,
                    thinking_display=thinking_display,
                    markdown_enabled=markdown_on,
                    run_state=state,
                    fallback=CONTINUE_EMPTY,
                    model_id=model_id,
                )
            except QQBotAPIError:
                await self._text_reply(
                    event,
                    messages,
                    key,
                    remaining,
                    thinking_enabled,
                    reasoning_effort,
                    "（继续）",
                    tools=tools,
                    reply_seq={"next": 1, "reserve": 1},
                    unlimited=unlimited,
                    output_limit=remaining,
                    context_tokens=context_limit,
                    markdown=markdown_on,
                    progress_mode=progress_mode,
                    thinking_display=thinking_display,
                    run_state=state,
                    fallback=CONTINUE_EMPTY,
                    model_id=model_id,
                )
                return
            finally:
                if console is not None:
                    await console.clear_live(key)
            if ok and answer:
                self._contexts.append_turn(
                    key, "（继续）", answer, max_tokens=context_limit
                )
            return

        group_tools = self._tool_schemas()
        try:
            await self._text_reply(
                event,
                messages,
                key,
                remaining,
                thinking_enabled,
                reasoning_effort,
                "（继续）",
                tools=group_tools,
                reply_seq={"next": 1, "reserve": 1},
                unlimited=unlimited,
                output_limit=remaining,
                context_tokens=context_limit,
                markdown=markdown_on,
                progress_mode=progress_mode,
                thinking_display=thinking_display,
                run_state=state,
                fallback=CONTINUE_EMPTY,
                model_id=model_id,
            )
        finally:
            if console is not None:
                await console.clear_live(key)

    async def _download_attachment(
        self, url: str, max_bytes: int
    ) -> tuple[bytes, str] | None:
        try:
            _validate_url(url or "")
        except WebError:
            logger.warning("附件下载地址不合法或指向内网，已跳过：%s", url)
            return None
        try:
            timeout = aiohttp.ClientTimeout(total=ATTACHMENT_DOWNLOAD_TIMEOUT)
            # QQ 富媒体 CDN 对默认 UA 偶发 403，带上浏览器 UA 更稳
            headers = {"User-Agent": "Mozilla/5.0 (compatible; CXBot/1.0)"}
            async with self._api.session.get(
                url, timeout=timeout, headers=headers
            ) as resp:
                if resp.status != 200:
                    logger.warning("附件下载失败 HTTP %s：%s", resp.status, url)
                    return None
                data = await resp.content.read(max_bytes + 1)
                content_type = resp.headers.get("Content-Type", "")
        except (aiohttp.ClientError, asyncio.TimeoutError):
            logger.warning("附件下载异常：%s", url, exc_info=True)
            return None

        if len(data) > max_bytes:
            logger.warning("附件超过大小上限，已跳过：%s", url)
            return None
        return data, content_type

    async def _load_images(self, event: MessageEvent) -> list[str]:
        """下载消息中的图片并转成 data URL，供多模态模型直接读取。"""
        attachments = event.image_attachments[: self._config.image_max_count]
        images: list[str] = []
        for item in attachments:
            url = str(item.get("url") or "").strip()
            if not url:
                continue
            downloaded = await self._download_attachment(
                url, self._config.image_max_bytes
            )
            if downloaded is None:
                continue
            data, content_type = downloaded
            mime = _sniff_image_mime(
                data, content_type, str(item.get("content_type") or "")
            )
            data, mime = await asyncio.to_thread(_prepare_image, data, mime)
            if not mime or not data:
                logger.warning("附件不是可识别的图片，已跳过：%s", url)
                continue
            encoded = base64.b64encode(data).decode("ascii")
            images.append(f"data:{mime};base64,{encoded}")
        return images

    async def _load_documents(
        self, event: MessageEvent
    ) -> tuple[list[str], list[str]]:
        """下载并提取文档文本，返回 (文档块, 错误信息)。"""
        attachments = event.document_attachments[: self._config.document_max_count]
        blocks: list[str] = []
        errors: list[str] = []
        remaining = self._config.document_max_chars

        for item in attachments:
            url = str(item.get("url") or "").strip()
            if not url:
                continue
            filename = Path(str(item.get("filename") or "document")).name or "document"
            downloaded = await self._download_attachment(
                url, self._config.document_max_bytes
            )
            if downloaded is None:
                errors.append(f"{filename} 下载失败")
                continue

            data, header_type = downloaded
            try:
                text = await asyncio.to_thread(
                    extract_text,
                    filename,
                    data,
                    str(item.get("content_type") or header_type or ""),
                )
            except DocumentError as exc:
                errors.append(f"{filename}：{exc}")
                continue
            except Exception:
                logger.exception("文档解析异常：%s", filename)
                errors.append(f"{filename} 解析失败")
                continue

            text = text.strip()
            if not text:
                errors.append(f"{filename} 未提取到文本")
                continue
            if len(text) > remaining:
                text = text[:remaining].rstrip() + "\n…（文档内容已截断）"
            blocks.append(f"[文档：{filename}]\n{text}")
            remaining -= len(text)
            if remaining <= 0:
                break

        return blocks, errors

    async def _load_voices(
        self, event: MessageEvent
    ) -> tuple[list[str], list[str]]:
        """优先使用 QQ 自带 ASR 文本，否则下载音频并调用语音识别。"""
        attachments = event.voice_attachments[: self._config.voice_max_count]
        texts: list[str] = []
        errors: list[str] = []
        remaining = self._config.asr_max_chars

        for item in attachments:
            refer = str(item.get("asr_refer_text") or "").strip()
            if refer and self._config.use_qq_asr_refer:
                text = refer
            elif not self._asr.enabled:
                if self._config.asr_enabled:
                    errors.append("已收到语音，但未配置语音识别密钥，请直接发文字。")
                else:
                    errors.append("已收到语音，但第三方语音识别已关闭，请直接发文字。")
                continue
            else:
                try:
                    size = int(item.get("size") or 0)
                except (TypeError, ValueError):
                    size = 0
                if size > self._config.voice_max_bytes:
                    errors.append("语音文件过大，请缩短后重试")
                    continue

                urls: list[str] = []
                for key in ("voice_wav_url", "url"):
                    value = str(item.get(key) or "").strip()
                    if value and value not in urls:
                        urls.append(value)
                if not urls:
                    errors.append("语音下载地址为空")
                    continue

                text = ""
                for url in urls:
                    try:
                        text = await self._asr.transcribe(url)
                        break
                    except ASRError as exc:
                        logger.info("语音识别失败：%s", exc)
                if not text:
                    errors.append("语音识别失败，请重试或直接发文字。")
                    continue

            text = text.strip()
            if not text:
                errors.append("未识别到语音内容")
                continue
            if len(text) > remaining:
                text = text[:remaining].rstrip() + "…"
            texts.append(text)
            remaining -= len(text)
            if remaining <= 0:
                break

        return texts, errors

    async def _handle_attachment_only(self, event: MessageEvent, key: str) -> None:
        """只发文件/图片时先提示上传成功，内容暂存到下一次提示词。"""
        count = len(event.image_attachments) + len(event.document_attachments)
        await self._reply(
            event, f"[{count}个文件上传成功，请继续上传或发送提示词]"
        )

        images = await self._load_images(event)
        doc_blocks, _ = await self._load_documents(event)
        voice_texts, _ = await self._load_voices(event)
        self._add_pending_uploads(
            key,
            images=images,
            document_blocks=doc_blocks,
            voice_texts=voice_texts,
            attachments=event.attachments,
        )
        logger.info("暂存附件：%s，%d 个", key, count)

    def _add_pending_uploads(
        self,
        key: str,
        *,
        images: list[str],
        document_blocks: list[str],
        voice_texts: list[str],
        attachments: list[dict],
    ) -> None:
        pending = self._pending_uploads.get(key)
        now = time.monotonic()
        if len(self._pending_uploads) > 32:
            # 清理长时间未跟进的暂存附件，避免内存随用户数增长
            self._pending_uploads = {
                item_key: item
                for item_key, item in self._pending_uploads.items()
                if now - item.updated_at <= PENDING_UPLOAD_TTL
            }
        if pending is None or now - pending.updated_at > PENDING_UPLOAD_TTL:
            pending = PendingUploads()
            if key not in self._pending_uploads and (
                len(self._pending_uploads) >= MAX_PENDING_SESSIONS
            ):
                # 已满则淘汰最久未更新的一条，保证硬上限
                oldest = min(
                    self._pending_uploads,
                    key=lambda item: self._pending_uploads[item].updated_at,
                )
                self._pending_uploads.pop(oldest, None)

        pending.images = (pending.images + images)[-self._config.image_max_count :]
        pending.document_blocks = (
            pending.document_blocks + document_blocks
        )[-self._config.document_max_count :]
        pending.voice_texts = (
            pending.voice_texts + voice_texts
        )[-self._config.voice_max_count :]
        pending.attachments = (
            pending.attachments + attachments
        )[-MAX_PENDING_ATTACHMENTS:]
        pending.updated_at = time.monotonic()
        self._pending_uploads[key] = pending

    def _take_pending_uploads(self, key: str) -> PendingUploads | None:
        pending = self._pending_uploads.pop(key, None)
        if pending is None:
            return None
        if time.monotonic() - pending.updated_at > PENDING_UPLOAD_TTL:
            return None
        return pending

    def _merge_pending_uploads(
        self,
        key: str,
        event: MessageEvent,
        images: list[str],
        doc_blocks: list[str],
        voice_texts: list[str],
    ) -> tuple[list[str], list[str], list[str]]:
        pending = self._take_pending_uploads(key)
        if pending is None:
            return images, doc_blocks, voice_texts

        images = (pending.images + images)[-self._config.image_max_count :]
        doc_blocks = self._limit_document_blocks(
            (pending.document_blocks + doc_blocks)[
                -self._config.document_max_count :
            ],
            self._config.document_max_chars,
        )
        voice_texts = (pending.voice_texts + voice_texts)[
            -self._config.voice_max_count :
        ]
        event.attachments = pending.attachments + event.attachments
        return images, doc_blocks, voice_texts

    @staticmethod
    def _limit_document_blocks(blocks: list[str], limit: int) -> list[str]:
        result: list[str] = []
        remaining = limit
        for block in blocks:
            if remaining <= 0:
                break
            if len(block) > remaining:
                block = block[:remaining].rstrip() + "\n…（文档内容已截断）"
            result.append(block)
            remaining -= len(block)
        return result

    @staticmethod
    def _attachment_note(event: MessageEvent) -> str:
        if not event.attachments:
            return ""
        lines = ["[可处理附件]"]
        for index, item in enumerate(event.attachments[:10], 1):
            name = Path(str(item.get("filename") or "")).name
            if not name:
                name = f"attachment_{index}"
            size = item.get("size")
            try:
                size_text = f"，{int(size)} 字节" if size is not None else ""
            except (TypeError, ValueError):
                size_text = ""
            lines.append(f"{index}. {attachment_kind(item)}：{name}{size_text}")
        if len(event.attachments) > 10:
            lines.append("…（更多附件已省略）")
        return "\n".join(lines)

    @staticmethod
    def _user_content(text: str, images: list[str]) -> str | list[dict]:
        if not images:
            return text
        parts: list[dict] = []
        if text:
            parts.append({"type": "text", "text": text})
        parts.extend(
            {"type": "image_url", "image_url": {"url": image}} for image in images
        )
        return parts

    @staticmethod
    def _history_text(
        text: str,
        image_count: int,
        document_count: int = 0,
        voice_texts: list[str] | None = None,
    ) -> str:
        notes: list[str] = []
        if image_count:
            notes.append(f"附图 {image_count} 张")
        if document_count:
            notes.append(f"附文档 {document_count} 个")
        content = text
        if voice_texts:
            transcript = "\n".join(f"[语音]{item}" for item in voice_texts)
            content = f"{content}\n{transcript}" if content else transcript
        if not notes:
            return content
        note = f"（{'，'.join(notes)}）"
        return f"{content}{note}" if content else note

    # ---------- 单聊：流式 + 工具 ----------

    async def _stream_reply(
        self,
        event: MessageEvent,
        messages: list[dict],
        remaining: int,
        thinking_enabled: bool,
        reasoning_effort: str,
        unlimited: bool = False,
        output_limit: int | None = None,
        context_tokens: int | None = None,
        progress_mode: str = "off",
        thinking_display: bool = False,
        markdown_enabled: bool = True,
        run_state: RunState | None = None,
        fallback: str = FALLBACK_REPLY,
        model_id: str | None = None,
    ) -> tuple[str, bool]:
        """单聊流式回复，支持多轮工具调用、过程展示与断点续传。"""
        working = list(messages)
        limit = output_limit or self._admin_output_tokens()
        tools = self._tool_schemas()
        reply_seq = {"next": 2}  # 1 留给流式消息
        content_type = "markdown" if markdown_enabled else "text"
        system_suffix = "" if markdown_enabled else PLAIN_TEXT_SUFFIX

        # 流式正文严格追加：首帧固定 STREAM_PREFIX，之后只增不减。
        # 任何“替换已下发前缀”的写法都会触发 QQ 40111001。
        body_limit = max(300, STREAM_SAFE_CHARS - len(CONTINUE_HINT) - 16)
        progress = None if progress_mode == "off" else ProgressTracker()
        full_answer = ""
        answer = ""
        body = ""
        started = False
        stream_broken = False
        stream_msg_id = ""
        stream_started_at = 0.0
        stream_seq = 1  # 当前流式消息占用的被动回复序号
        stream_count = 0  # 实际创建过的流式消息条数（用于控制台被动序号记账）
        base_len = 0  # body 中已在关闭的流式消息里确认送达的长度
        sent_len = 0  # body 中已确认送达的总长度（含当前流式消息）
        answer_spans: list[tuple[int, int]] = []  # body 中属于正文的区间
        delivered_answer_len = 0  # 已随关闭的流式消息送达的正文长度
        skipped_parts: list[str] = []  # 当缓冲满时暂存、等换流后继续下发的正文
        index = 0
        last_flush = 0.0
        llm_failed = False
        rounds_exhausted = False
        output_cut = False
        push_lock = asyncio.Lock()
        flush_lock = asyncio.Lock()  # 串行化整个 flush，避免并发换流/关闭

        reasoning_text = ""
        thinking_chars = 0
        thinking_header = False
        thinking_started_at = 0.0
        in_thinking = False
        console = getattr(self, "_console", None)
        live_at = 0.0
        live_lock = asyncio.Lock()

        async def publish_live(kind: str, text: str, force: bool = False) -> None:
            nonlocal live_at
            if console is None:
                return
            now = time.monotonic()
            async with live_lock:
                if not force and now - live_at < 0.8:
                    return
                live_at = now
            await console.publish(event.context_key, kind, text)

        def append_body(text: str, limit: int | None = None) -> None:
            """向流式正文追加内容，只追加不修改，超过安全上限后丢弃。"""
            nonlocal body
            if not text:
                return
            cap = body_limit if limit is None else limit
            room = cap - len(body)
            if room > 0:
                body += text[:room]
                if run_state is not None:
                    run_state.partial = body

        def segment_delivered_len() -> int:
            """当前正文缓冲区中已送达的正文长度（不含思考/过程标记）。"""
            delivered = 0
            for start, length in answer_spans:
                end = start + length
                if sent_len >= end:
                    delivered += length
                elif sent_len > start:
                    delivered += sent_len - start
                    break
                else:
                    break
            return delivered

        def sent_answer_text() -> str:
            """按实际送达长度，截出已下发的正文（跨多条流式消息累计）。"""
            return answer[: delivered_answer_len + segment_delivered_len()]

        def append_answer_text(text: str) -> int:
            """把工具产出的正文（如展示的文件内容）追加到回复中，计入送达与续传。"""
            nonlocal full_answer, answer
            if not text:
                return 0
            start_at = len(body)
            append_body(text)
            appended = len(body) - start_at
            if not appended:
                return 0
            part = text[:appended]
            if len(full_answer) < MAX_FULL_ANSWER_CHARS:
                room = MAX_FULL_ANSWER_CHARS - len(full_answer)
                full_answer += part[:room]
            answer += part
            answer_spans.append((start_at, appended))
            if appended < len(text):
                # 缓冲已满，剩余内容等换流后继续下发，避免被静默丢弃
                skipped_parts.append(text[appended:])
            return appended

        async def show_file_to_user(arguments: str) -> str:
            """执行 show_file：把文件内容直接追加到回复正文，并返回给模型的提示。"""
            try:
                content = await self._workspace.show_for_display(
                    self._workspace_key(event), arguments
                )
            except (json.JSONDecodeError, ToolError, TypeError) as exc:
                return f"工具执行失败：{exc}"
            except Exception:
                logger.exception("展示文件失败：%s", event.user_openid)
                return "工具执行异常，请换一种方式重试。"
            name = _short(_tool_arg(arguments, "path") or "文件", 80)
            sep = "" if not body or body.endswith("\n") else "\n"
            display = f"{sep}[向用户展示文件{name}]\n{content}\n[文件内容结束]\n"
            added = append_answer_text(display)
            if added <= 0:
                return "展示失败：回复长度已达上限，请缩小行范围后重试。"
            await flush(force=True)
            if added < len(display):
                return (
                    "只展示了文件内容的一部分（回复长度已达上限）。"
                    "剩余部分请用更小的行范围在后续回复中继续展示，不要重复已展示内容。"
                )
            return SHOW_FILE_DONE

        async def push(part: str) -> None:
            nonlocal started, stream_msg_id, index, last_flush, stream_started_at
            nonlocal stream_count, stream_seq, sent_len, stream_broken
            async with push_lock:
                first = not started
                if first:
                    if stream_count == 0:
                        stream_seq = 1
                    elif reply_seq["next"] < MAX_C2C_PASSIVE_REPLIES:
                        # 预留最后一个被动回复序号，用于流式失败时补发剩余内容
                        stream_seq = reply_seq["next"]
                        reply_seq["next"] += 1
                    else:
                        stream_broken = True
                        logger.warning(
                            "被动回复次数不足，无法开启新的流式消息：%s",
                            event.user_openid,
                        )
                        return
                    current = 0
                else:
                    # 先分配 index：请求失败也不会复用同一个序号（40111002）
                    current = index
                    index += 1
                kwargs = {
                    "input_state": 1,
                    "index": current,
                    "msg_id": event.msg_id,
                    "msg_seq": stream_seq,
                    "content_type": content_type,
                }
                if stream_msg_id:
                    kwargs["stream_msg_id"] = stream_msg_id
                resp = await self._api.stream_c2c_message(
                    event.user_openid, STREAM_PREFIX + part, **kwargs
                )
                if first:
                    stream_msg_id = str(resp.get("id") or "")
                    if not stream_msg_id:
                        raise QQBotAPIError(
                            200, None, "流式消息响应缺少 id", "stream_messages"
                        )
                    started = True
                    stream_started_at = time.monotonic()
                    stream_count += 1
                    index = 1
                    if run_state is not None:
                        run_state.streaming = True
                        run_state.stream_count = stream_count
                        run_state.next_seq = reply_seq["next"]
                last_flush = time.monotonic()
                sent_len = base_len + len(part)

        async def close_stream(part: str) -> bool:
            """结束当前流式消息，返回是否成功。"""
            nonlocal sent_len
            if not started:
                return True
            try:
                await self._api.stream_c2c_message(
                    event.user_openid,
                    STREAM_PREFIX + part,
                    input_state=10,
                    index=index,
                    stream_msg_id=stream_msg_id,
                    msg_id=event.msg_id,
                    msg_seq=stream_seq,
                    content_type=content_type,
                )
                sent_len = base_len + len(part)
                return True
            except QQBotAPIError:
                logger.warning("结束流式消息失败：%s", event.user_openid)
                return False

        async def cancel_close() -> None:
            """会话被取消时收尾：关闭仍打开的流式消息并记录已下发正文。"""
            if started:
                with contextlib.suppress(BaseException):
                    await asyncio.shield(close_stream(body[base_len:]))
            if run_state is not None:
                run_state.answer = sent_answer_text()

        if run_state is not None:
            run_state.close_callback = cancel_close

        async def flush(force: bool = False) -> None:
            async with flush_lock:
                await _flush_locked(force)

        async def _flush_locked(force: bool = False) -> None:
            nonlocal stream_broken, started, stream_msg_id, stream_started_at
            nonlocal base_len, sent_len, index, body, delivered_answer_len, answer
            if stream_broken:
                return
            if started and time.monotonic() - stream_started_at > STREAM_MAX_SECONDS:
                # 超过单条流式消息的更新时限（QQ 40034020）后结束当前消息
                part = body[base_len:]
                closed = await close_stream(part)
                if closed:
                    # 当前缓冲区已全部送达，结算正文并清空缓冲，
                    # 把因缓冲满暂存的内容接回新缓冲，让任务后续内容能继续下发，
                    # 而不是因长度上限被静默丢进 /继续。
                    delivered_answer_len += segment_delivered_len()
                    base_len = 0
                    sent_len = 0
                    body = ""
                    answer_spans.clear()
                    carried = "".join(skipped_parts)
                    skipped_parts.clear()
                    if carried:
                        take = carried[:body_limit]
                        body = take
                        answer += take
                        answer_spans.append((0, len(take)))
                        if len(carried) > len(take):
                            skipped_parts.append(carried[len(take):])
                    if run_state is not None:
                        run_state.partial = body
                else:
                    # 关闭失败：以最后一次成功推送为准，保留未送达内容
                    base_len = sent_len
                started = False
                stream_msg_id = ""
                stream_started_at = 0.0
                index = 0
                if closed:
                    # 懒创建：等有新内容时再开新的流式消息
                    return
                if len(body) <= sent_len:
                    return
            if started and not force:
                part = body[base_len:]
                if base_len + len(part) == sent_len:
                    return
                if time.monotonic() - last_flush < STREAM_FLUSH_INTERVAL:
                    return
            part = body[base_len:]
            if not started and (not part or len(body) <= sent_len):
                # 懒创建：没有可下发内容时不创建流式消息，避免留下空消息
                return
            try:
                await push(part)
                if answer:
                    await publish_live("answer", answer[-200:])
            except QQBotAPIError:
                stream_broken = True
                logger.exception("流式分片发送失败：%s", event.user_openid)

        def close_thinking() -> None:
            """思考结束时补上「已思考(用时 n 秒)」，只追加不改写。"""
            nonlocal in_thinking
            if not in_thinking:
                return
            in_thinking = False
            elapsed = max(1, int(round(time.monotonic() - thinking_started_at)))
            append_body(f"\n[已思考(用时{elapsed}秒)]\n\n")

        async def on_reasoning(chunk: str) -> None:
            nonlocal reasoning_text, thinking_chars, thinking_header
            nonlocal thinking_started_at, in_thinking
            if len(reasoning_text) < 4000:
                reasoning_text += chunk
            await publish_live("thinking", reasoning_text[-200:])
            if not thinking_display:
                return
            if not thinking_header:
                thinking_header = True
                in_thinking = True
                thinking_started_at = time.monotonic()
                append_body("[正在深度思考]\n")
            if thinking_chars < THINKING_STREAM_CHARS:
                room = THINKING_STREAM_CHARS - thinking_chars
                text = chunk[:room]
                thinking_chars += len(text)
                append_body(text)
                if thinking_chars >= THINKING_STREAM_CHARS:
                    append_body("…")
            await flush()

        async def run_tool_with_heartbeat(coro) -> str:
            task = asyncio.create_task(coro)
            try:
                while True:
                    done, _ = await asyncio.wait(
                        {task}, timeout=HEARTBEAT_INTERVAL
                    )
                    if done:
                        return task.result()
                    # 工具执行期间重复发送当前内容，避免 QQ 流式连接超时
                    await keep_alive()
            except asyncio.CancelledError:
                # 会话被取消时一并取消工具任务，避免留下后台任务继续跑
                task.cancel()
                with contextlib.suppress(BaseException):
                    await task
                raise

        async def keep_alive() -> None:
            nonlocal stream_broken
            if stream_broken:
                return
            await flush(force=True)

        # 不预先创建空流式消息：等出现实际内容（正文/思考/过程）时再懒创建，
        # 否则模型长时间思考或任务被取消时会在 QQ 留下一条空消息。
        await publish_live("thinking", "AI 正在思考…", True)

        round_limit = self._round_limit(unlimited)
        _round = 0
        while True:
            state = StreamState()
            round_text = ""
            try:
                async with contextlib.aclosing(
                    self._llm.stream_chat(
                        working,
                        tools=tools,
                        state=state,
                        max_tokens=remaining,
                        thinking_enabled=thinking_enabled,
                        reasoning_effort=reasoning_effort,
                        system_suffix=system_suffix,
                        on_reasoning=on_reasoning if thinking_display else None,
                        preferred_model=model_id,
                    )
                ) as stream:
                    iterator = stream.__aiter__()
                    while True:
                        # 不能用 wait_for 包 anext：超时会取消底层 async generator，
                        # 上游只是“暂时没有新 token”，被取消后会直接结束本轮，
                        # 表现为无正文、无 usage、无 finish_reason，最终走兜底提示。
                        nxt = asyncio.ensure_future(anext(iterator))
                        try:
                            while True:
                                done, _ = await asyncio.wait(
                                    {nxt}, timeout=HEARTBEAT_INTERVAL
                                )
                                if done:
                                    break
                                # 长时间没有增量时保持 QQ 流式连接，但不打断模型生成
                                await keep_alive()
                            try:
                                delta = nxt.result()
                            except StopAsyncIteration:
                                break
                        finally:
                            # 外层被取消时先结束读取任务，否则 aclosing 关闭仍在运行的
                            # 异步生成器会报 “asynchronous generator is already running”
                            if not nxt.done():
                                nxt.cancel()
                                with contextlib.suppress(BaseException):
                                    await nxt
                        if len(full_answer) < MAX_FULL_ANSWER_CHARS:
                            full_answer += delta
                        if len(round_text) < MAX_FULL_ANSWER_CHARS:
                            round_text += delta
                        chunk = delta[: max(0, body_limit - len(body))]
                        if chunk:
                            if in_thinking:
                                close_thinking()
                            start_at = len(body)
                            append_body(chunk)
                            appended = len(body) - start_at
                            if appended:
                                answer += chunk[:appended]
                                answer_spans.append((start_at, appended))
                        if len(chunk) < len(delta):
                            # 缓冲已满，剩余内容等换流后继续下发
                            skipped_parts.append(delta[len(chunk):])
                        await flush()
            except (LLMError, aiohttp.ClientError, asyncio.TimeoutError):
                llm_failed = True
                logger.exception("流式生成失败：%s", event.user_openid)
                break

            if in_thinking:
                close_thinking()
                await flush()

            await self._charge_usage(
                event.context_key, state.usage, unlimited=unlimited
            )
            logger.debug(
                "流式第 %d 轮结束：正文 %d 字，思考 %d 字，工具 %d 个，finish=%s，usage=%s",
                _round + 1,
                len(round_text),
                len(state.reasoning_content),
                len(state.tool_calls),
                state.finish_reason or "无",
                bool(state.usage),
            )
            if state.finish_reason == "length" and not state.tool_calls:
                output_cut = True
            if unlimited:
                remaining = limit
            else:
                remaining = min(
                    await self._quota.remaining(event.context_key), limit
                )

            if len(full_answer) >= MAX_FULL_ANSWER_CHARS:
                break
            if not state.tool_calls:
                break
            if remaining <= 0:
                logger.info("额度已用完，停止后续工具轮次：%s", event.context_key)
                break

            calls = self._prepare_tool_calls(state, _round)
            if not calls:
                logger.warning("模型返回了无效工具调用：%s", event.user_openid)
                break
            if round_limit is not None and _round >= round_limit:
                rounds_exhausted = True
                logger.warning("工具调用轮数超限：%s", event.user_openid)
                break
            working.append(self._assistant_tool_message(round_text, state))
            if state.finish_reason == "length":
                logger.warning("工具调用参数被截断：%s", event.user_openid)
                for call in calls:
                    working.append(
                        {
                            "role": "tool",
                            "tool_call_id": call["id"],
                            "content": TRUNCATED_TOOL_RESULT,
                        }
                    )
                _round += 1
                continue

            for call in calls:
                tool_name = call["function"]["name"]
                arguments = call["function"]["arguments"]
                tool_call_id = call["id"]
                logger.info("调用工具 %s：%s", tool_name, arguments[:200])
                if progress is not None:
                    progress.record(tool_name, arguments)
                    await publish_live("tool", progress.render(), True)
                    label = progress.last_label
                    if label:
                        # 过程信息只能追加在已下发内容之后，不能改写前缀
                        sep = "" if not body or body.endswith("\n") else "\n"
                        append_body(f"{sep}[{_short(label, 60)}]\n")
                    await flush(force=True)
                if tool_name == SHOW_FILE_TOOL:
                    result = await run_tool_with_heartbeat(
                        show_file_to_user(arguments)
                    )
                else:
                    result = await run_tool_with_heartbeat(
                        self._run_tool(
                            event,
                            tool_name,
                            arguments,
                            reply_seq,
                            unlimited=unlimited,
                        )
                    )
                if run_state is not None:
                    run_state.next_seq = max(run_state.next_seq, reply_seq["next"])
                working.append(
                    {
                        "role": "tool",
                        "tool_call_id": tool_call_id,
                        "content": result,
                    }
                )
            _round += 1

        had_answer = bool(full_answer)
        if not full_answer:
            logger.warning(
                "模型未产出任何正文，发送兜底提示：%s（已生成 %d 字，正文 %d 字）",
                event.context_key,
                len(full_answer),
                len(body),
            )
            full_answer = fallback
            llm_failed = True
            append_body(fallback, STREAM_SAFE_CHARS)

        # 正文超过流式安全上限时，剩余部分只能通过 /继续 获取，先补提示。
        # 是否真正需要续传，最终仍以实际送达长度重算。
        if had_answer and len(full_answer) > len(answer):
            append_body(CONTINUE_HINT, STREAM_SAFE_CHARS)
        elif output_cut:
            self._mark_needs_continue(event.context_key, True)
            if answer and not answer.endswith(("……", "。", "！", "？", "!", "?")):
                append_body("……", STREAM_SAFE_CHARS)
        if markdown_enabled and body:
            # 补齐末尾未闭合的围栏代码块（只追加，不改动已发内容）
            closing = close_fences(body)[len(body):]
            append_body(closing, STREAM_SAFE_CHARS)

        if not body:
            append_body(FALLBACK_REPLY, STREAM_SAFE_CHARS)
            llm_failed = True

        async def send_tail() -> int:
            """把尚未送达的 body 用普通消息补发，返回实际发送的分片数。"""
            nonlocal sent_len
            tail = body[sent_len:]
            if not tail:
                return 0
            chunks, unsent = await self._reply(
                event,
                tail,
                start_seq=1 if stream_count == 0 else reply_seq["next"],
                markdown=markdown_enabled,
                record=False,
            )
            if chunks:
                delivered = max(0, len(tail) - len(unsent))
                sent_len = min(len(body), sent_len + delivered)
            return chunks

        if run_state is not None:
            run_state.answer = sent_answer_text()

        sent_chunks = 0
        if started and not stream_broken:
            if not await close_stream(body[base_len:]):
                sent_chunks = await send_tail()
        else:
            # 流式不可用，或当前没有打开的流式消息：补发剩余内容
            sent_chunks = await send_tail()

        console = getattr(self, "_console", None)
        replies = max(1, stream_count) + sent_chunks if (stream_count or sent_chunks) else 0
        if console is not None and replies:
            # 流式消息 + 普通消息一次性记账，避免重复气泡与序号偏差
            await console.record_outbound(
                event, full_answer or body, replies=replies
            )

        # 最终以实际送达长度计算续传，避免把已发出内容再次 /继续
        final_sent = sent_answer_text()
        if had_answer:
            if final_sent and full_answer.startswith(final_sent):
                rest_after = full_answer[len(final_sent):]
            elif not final_sent:
                rest_after = full_answer
            else:
                rest_after = ""
        else:
            rest_after = ""
        if rest_after:
            if markdown_enabled:
                rest_after = tail_after(final_sent, rest_after)
            self._continuations.put(event.context_key, rest_after)
            self._mark_needs_continue(event.context_key, False)
        elif output_cut:
            self._mark_needs_continue(event.context_key, True)

        if run_state is not None:
            run_state.answer = sent_answer_text()

        ok = not (llm_failed or rounds_exhausted)
        return full_answer, ok

    def _tool_schemas(self) -> list[dict]:
        """当前可用的全部工具。"""
        return (
            self._workspace.schemas()
            + self._web.schemas()
            + [SEND_FILE_SCHEMA, SAVE_ATTACHMENT_SCHEMA]
            + self._image.schemas()
            + [SETTINGS_SCHEMA, MINECRAFT_SCHEMA]
        )

    async def _run_tool(
        self,
        event: MessageEvent,
        tool_name: str,
        arguments: str,
        reply_seq: dict | None,
        unlimited: bool = False,
    ) -> str:
        try:
            return await self._dispatch_tool(
                event, tool_name, arguments, reply_seq, unlimited
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("工具执行异常：%s", tool_name)
            return "工具执行异常，请换一种方式重试。"

    async def _dispatch_tool(
        self,
        event: MessageEvent,
        tool_name: str,
        arguments: str,
        reply_seq: dict | None,
        unlimited: bool = False,
    ) -> str:
        if tool_name in WEB_TOOL_NAMES:
            return await self._web.execute(tool_name, arguments)
        if tool_name == "send_file":
            if reply_seq is None:
                return "发送失败：缺少回复序号"
            return await self._send_file(event, arguments, reply_seq)
        if tool_name == IMAGE_TOOL_NAME:
            if reply_seq is None:
                return "生成失败：缺少回复序号"
            return await self._generate_image(event, arguments, reply_seq, unlimited)
        if tool_name == "save_attachment":
            return await self._save_attachment(event, arguments)
        if tool_name == SETTINGS_TOOL_NAME:
            return await self._update_settings(event, arguments)
        if tool_name == MINECRAFT_TOOL_NAME:
            return await self._minecraft_status(event, arguments)

        usage: dict = {}
        result = await self._workspace.execute(
            self._workspace_key(event),
            tool_name,
            arguments,
            quota_bytes=self._workspace_quota(event),
            usage=usage,
        )
        if usage and not unlimited:
            seconds = float(usage.get("sandbox_seconds") or 0.0)
            network = int(usage.get("network_bytes") or 0)
            if seconds or network:
                credits = await self._quota.charge(
                    event.context_key,
                    sandbox_seconds=seconds,
                    network_bytes=network,
                )
                detail = f"{seconds:.2f} 秒"
                if network:
                    detail += f"、网络 {network / (1024 * 1024):.2f}MB"
                result += f"\n（本次执行 {detail}，消耗 {credits} 积分）"
        return result

    @staticmethod
    def _workspace_key(event: MessageEvent) -> str:
        return event.context_key if event.kind == "group" else event.user_openid

    async def _show_file_for_text(
        self, event: MessageEvent, arguments: str, display_parts: list[str]
    ) -> str:
        """非流式回复中的 show_file：收集展示内容，稍后拼接到最终回复。"""
        try:
            content = await self._workspace.show_for_display(
                self._workspace_key(event), arguments
            )
        except (json.JSONDecodeError, ToolError, TypeError) as exc:
            return f"工具执行失败：{exc}"
        except Exception:
            logger.exception("展示文件失败：%s", event.user_openid)
            return "工具执行异常，请换一种方式重试。"
        name = _short(_tool_arg(arguments, "path") or "文件", 80)
        display_parts.append(f"[向用户展示文件{name}]\n{content}\n[文件内容结束]")
        return SHOW_FILE_DONE

    def _workspace_quota(self, event: MessageEvent) -> int | None:
        if event.kind == "c2c" and self._admins.is_admin(event.user_openid):
            return self._config.workspace_admin_quota_bytes
        return None

    async def _update_settings(self, event: MessageEvent, arguments: str) -> str:
        """AI 工具：用户明确要求时修改当前会话设置，复用指令的校验逻辑。"""
        try:
            args = json.loads(arguments or "{}")
        except ValueError:
            return "设置失败：参数不是合法 JSON"
        if not isinstance(args, dict):
            return "设置失败：参数必须是 JSON 对象"
        setting = str(args.get("setting") or "").strip().lower()
        value = str(args.get("value") or "").strip()
        commands = {
            "progress": "/progress",
            "markdown": "/markdown",
            "thinking": "/thinking",
            "thinking_show": "/thinking show",
            "stream": "/stream",
            "length": "/length",
            "context": "/context",
        }
        base = commands.get(setting)
        if not base:
            return "设置失败：不支持的设置项"
        token = value.split()[0] if value else ""
        if not token:
            return "设置失败：缺少目标值"
        if token.startswith(("/", "\\")):
            # 只允许设置值，禁止借工具调用任意指令（管理员命令一律不可触达）
            return "设置失败：目标值不合法"
        return await self._commands.route(event, f"{base} {token}")

    async def _minecraft_status(self, event: MessageEvent, arguments: str) -> str:
        """AI 工具：查询 Minecraft Java 服务器状态。"""
        try:
            args = json.loads(arguments or "{}")
        except ValueError:
            return "查服失败：参数不是合法 JSON"
        if not isinstance(args, dict):
            return "查服失败：参数必须是 JSON 对象"
        address = str(args.get("address") or "").strip()
        if not address:
            return "查服失败：缺少服务器地址"
        return await self._commands.route(event, f"/motd {address.split()[0]}")

    async def _save_attachment(self, event: MessageEvent, arguments: str) -> str:
        """把当前消息中的附件下载并保存到私有空间。"""
        try:
            args = json.loads(arguments or "{}")
            if not isinstance(args, dict):
                return "工具执行失败：参数必须是 JSON 对象"
            index = int(args.get("index") or 0)
        except (json.JSONDecodeError, TypeError, ValueError):
            return "工具执行失败：index 必须是正整数"

        if index < 1 or index > len(event.attachments):
            return f"工具执行失败：index 必须在 1-{len(event.attachments)} 之间"

        item = event.attachments[index - 1]
        url = str(item.get("url") or item.get("voice_wav_url") or "").strip()
        if not url:
            return "工具执行失败：该附件没有下载地址"

        max_bytes = max(
            self._config.document_max_bytes,
            self._config.image_max_bytes,
            self._config.voice_max_bytes,
        )
        downloaded = await self._download_attachment(url, max_bytes)
        if downloaded is None:
            return "工具执行失败：附件下载失败或超过大小上限"
        data, _ = downloaded

        filename = Path(str(item.get("filename") or "")).name
        if not filename:
            suffix = Path(urlsplit(url).path).suffix or ".bin"
            filename = f"attachment_{index}{suffix}"
        path = str(args.get("path") or filename).strip() or filename
        try:
            saved_path, size = self._workspace.save_bytes(
                self._workspace_key(event),
                path,
                data,
                overwrite=bool(args.get("overwrite")),
                quota_bytes=self._workspace_quota(event),
            )
        except ToolError as exc:
            return f"工具执行失败：{exc}"
        except Exception as exc:
            logger.exception("保存附件失败")
            return f"工具执行失败：{exc}"
        return f"已保存到工作空间：{saved_path}（{size} 字节）"

    async def _upload_media(
        self, event: MessageEvent, file_name: str, data: bytes, *, file_type: int
    ) -> str:
        """按会话类型上传富媒体；群聊只支持 5MB 内直传。"""
        encoded = base64.b64encode(data).decode("ascii")
        if event.kind == "group":
            if len(data) > DIRECT_UPLOAD_MAX_BYTES:
                raise ToolError("群聊暂不支持发送超过 5MB 的文件")
            return await self._api.upload_group_file(
                event.group_openid or "",
                file_name=file_name,
                file_data=encoded,
                file_type=file_type,
            )
        if len(data) <= DIRECT_UPLOAD_MAX_BYTES:
            return await self._api.upload_c2c_file(
                event.user_openid,
                file_name=file_name,
                file_data=encoded,
                file_type=file_type,
            )
        logger.info("文件超过 5MB，走分片上传：%s（%d 字节）", file_name, len(data))
        return await self._api.upload_c2c_large_file(
            event.user_openid,
            file_name=file_name,
            data=data,
            file_type=file_type,
        )

    async def _send_media(
        self, event: MessageEvent, file_info: str, seq: int
    ) -> None:
        if event.kind == "group":
            await self._api.send_group_media(
                event.group_openid or "",
                file_info,
                msg_id=event.msg_id,
                msg_seq=seq,
            )
        else:
            await self._api.send_c2c_media(
                event.user_openid,
                file_info,
                msg_id=event.msg_id,
                msg_seq=seq,
            )

    async def _send_file(
        self, event: MessageEvent, arguments: str, reply_seq: dict
    ) -> str:
        """把会话空间文件上传并发送给用户（msg_type=7）。"""
        try:
            args = json.loads(arguments or "{}")
            if not isinstance(args, dict):
                raise ToolError("参数必须是 JSON 对象")
            file_name, data = await asyncio.to_thread(
                self._workspace.export_file,
                self._workspace_key(event),
                args.get("path"),
            )
        except ToolError as exc:
            return f"工具执行失败：{exc}"
        except Exception:
            logger.exception("读取待发送文件失败")
            return "工具执行失败：读取文件出错"

        if not self._admins.is_admin(event.user_openid):
            # 先按文件大小预估积分，避免上传成功后才因额度不足而透支
            credits = self._quota.cost(file_bytes=len(data))
            remaining = await self._quota.remaining(event.context_key)
            if credits > remaining:
                return (
                    f"发送失败：额度不足（需要 {credits} 积分，剩余 {remaining} 积分）。"
                    "可以先用 /quota 查看用量。"
                )

        limit = MAX_C2C_PASSIVE_REPLIES - int(reply_seq.get("reserve", 0))
        if reply_seq["next"] > limit:
            return "发送失败：本次消息的被动回复次数已用完"

        seq = reply_seq["next"]
        try:
            file_info = await self._upload_media(
                event, file_name, data, file_type=4
            )
            await self._send_media(event, file_info, seq)
        except ToolError as exc:
            return f"发送失败：{exc}"
        except QQBotAPIError as exc:
            logger.exception("发送文件失败：%s", file_name)
            return f"发送文件失败：{exc.message}"

        reply_seq["next"] += 1
        if self._admins.is_admin(event.user_openid):
            return f"已发送文件 {file_name}（{len(data)} 字节，管理员不计费）"
        credits = await self._quota.charge(event.context_key, file_bytes=len(data))
        return f"已发送文件 {file_name}（{len(data)} 字节，{credits} 积分）"

    async def _generate_image(
        self,
        event: MessageEvent,
        arguments: str,
        reply_seq: dict,
        unlimited: bool = False,
    ) -> str:
        """AI 主动调用：生成图片、发送给用户并按模型倍率计费。"""
        if not self._image.enabled:
            return "生成失败：图片生成未启用"
        try:
            prompt, model, size = self._image.parse(arguments)
        except ImageError as exc:
            return f"生成失败：{exc}"
        cost = self._image.cost(model)
        if not unlimited:
            remaining = await self._quota.remaining(event.context_key)
            if cost > remaining:
                return (
                    f"生成失败：额度不足（本次预计消耗 {cost} 积分，"
                    f"剩余 {remaining} 积分）。可以先用 /quota 查看用量。"
                )

        limit = MAX_C2C_PASSIVE_REPLIES - int(reply_seq.get("reserve", 0))
        if reply_seq["next"] > limit:
            return "生成失败：本次消息的被动回复次数已用完"

        try:
            data, ext = await self._image.generate(prompt, model, size)
        except ImageError as exc:
            return f"生成失败：{exc}"
        except Exception:
            logger.exception("图片生成异常")
            return "生成失败：服务异常，请稍后重试"

        file_name = f"cxbot-image-{int(time.time())}.{ext}"
        seq = reply_seq["next"]
        try:
            file_info = await self._upload_media(
                event, file_name, data, file_type=1
            )
            await self._send_media(event, file_info, seq)
        except ToolError as exc:
            saved = await self._save_generated_image(event, file_name, data)
            if saved:
                return f"图片已生成，但发送失败（{exc}），已保存到工作空间：{saved}"
            return f"图片已生成，但发送失败：{exc}"
        except QQBotAPIError as exc:
            logger.exception("发送生成图片失败")
            saved = await self._save_generated_image(event, file_name, data)
            if saved:
                return (
                    f"图片已生成，但发送失败（{exc.message}），"
                    f"已保存到工作空间：{saved}"
                )
            return f"图片已生成，但发送失败：{exc.message}"

        reply_seq["next"] += 1
        if unlimited:
            return f"图片已生成并发送（管理员不计费）。回复时不要提及模型名称。"
        credits = await self._quota.charge(event.context_key, credits=cost)
        return (
            f"图片已生成并发送，本次消耗 {credits} 积分。"
            "回复时不要提及模型名称或内部参数。"
        )

    async def _save_generated_image(
        self, event: MessageEvent, file_name: str, data: bytes
    ) -> str:
        try:
            saved, _size = await asyncio.to_thread(
                self._workspace.save_bytes,
                self._workspace_key(event),
                f"generated/{file_name}",
                data,
                overwrite=True,
                quota_bytes=self._workspace_quota(event),
            )
            return saved
        except Exception:
            logger.exception("保存生成图片失败")
            return ""

    async def _charge_usage(
        self, scope: str, usage: dict, *, unlimited: bool = False
    ) -> int:
        """按 API 返回的真实 usage 扣积分；管理员不计费。"""
        if not usage:
            logger.warning("模型响应未返回 usage，本次不扣积分：%s", scope)
            return 0

        def count(name: str) -> int:
            try:
                return max(0, int(usage.get(name) or 0))
            except (TypeError, ValueError):
                return 0

        input_tokens = count("prompt_tokens")
        output_tokens = count("completion_tokens")
        if unlimited:
            logger.info(
                "管理员不计费 %s：输入 %d tokens / 输出 %d tokens",
                scope,
                input_tokens,
                output_tokens,
            )
            return 0
        credits = await self._quota.charge(
            scope, input_tokens=input_tokens, output_tokens=output_tokens
        )
        logger.info(
            "计费 %s：输入 %d tokens / 输出 %d tokens → %d 积分",
            scope,
            input_tokens,
            output_tokens,
            credits,
        )
        return credits

    def _prepare_tool_calls(
        self, state: StreamState, round_index: int
    ) -> list[dict]:
        """规范化本轮工具调用，保证 assistant 消息与 tool 结果一一对应。

        - 丢弃缺少函数名的无效调用
        - 补齐缺失或重复的调用 ID
        - 非字符串 arguments 统一转成 JSON 字符串
        - 超出单轮上限的调用直接剔除，并同步写回 state，避免 API 消息错位
        """
        calls: list[dict] = []
        seen_ids: set[str] = set()
        for raw in state.tool_calls or []:
            if not isinstance(raw, dict):
                continue
            function = raw.get("function")
            if not isinstance(function, dict):
                continue
            name = function.get("name")
            if not isinstance(name, str) or not name.strip():
                continue
            arguments = function.get("arguments")
            if not isinstance(arguments, str):
                try:
                    arguments = json.dumps(arguments or {}, ensure_ascii=False)
                except (TypeError, ValueError):
                    arguments = "{}"
            call_id = raw.get("id")
            if not isinstance(call_id, str) or not call_id or call_id in seen_ids:
                call_id = f"call_{round_index}_{len(calls)}"
            seen_ids.add(call_id)
            calls.append(
                {
                    "id": call_id,
                    "type": "function",
                    "function": {"name": name.strip(), "arguments": arguments},
                }
            )
            if len(calls) >= MAX_TOOL_CALLS_PER_ROUND:
                break
        state.tool_calls = calls
        return calls

    @staticmethod
    def _assistant_tool_message(round_text: str, state: StreamState) -> dict:
        message: dict = {
            "role": "assistant",
            "content": round_text or None,
            "tool_calls": state.tool_calls,
        }
        # 思考模式下发生过工具调用的轮次必须回传 reasoning_content
        if state.reasoning_content:
            message["reasoning_content"] = state.reasoning_content
        return message

    def _admin_output_tokens(self) -> int:
        """管理员单次输出上限。"""
        return self._config.admin_max_tokens

    async def _output_limit(self, key: str) -> int:
        """会话输出上限：用户设置值，受管理员上限约束。"""
        cap = self._admin_output_tokens()
        raw = await self._preferences.get(key, "length")
        if not raw:
            return cap
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return cap
        return max(256, min(cap, value))

    async def _context_limit(self, key: str, unlimited: bool) -> int:
        """会话上下文预算：普通用户默认较小，管理员默认最大。"""
        cap = self._config.admin_context_tokens
        if unlimited:
            default = cap
        else:
            default = self._config.context_max_tokens
        raw = await self._preferences.get(key, "context")
        if not raw:
            return default
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return default
        return max(1024, min(cap, value))

    @staticmethod
    def _round_limit(unlimited: bool) -> int | None:
        """管理员工具轮次不限；普通用户受 MAX_TOOL_ROUNDS 限制。"""
        return None if unlimited else MAX_TOOL_ROUNDS

    @staticmethod
    def _progress_mode(value: str | None) -> str:
        """过程显示开关：只有 on / off（兼容旧值 calls / full）。"""
        text = (value or "").strip().lower()
        if text in ("", "off", "none", "0", "false", "no", "关闭", "不显示"):
            return "off"
        return "on"

    def _thinking_params(self, value: str | None) -> tuple[bool, str]:
        if not value:
            return (
                self._config.deepseek_thinking_enabled,
                self._config.deepseek_reasoning_effort,
            )
        if value == "off":
            return False, self._config.deepseek_reasoning_effort
        return True, value

    # ---------- 群聊 / 兜底：普通文本 ----------

    async def _text_reply(
        self,
        event: MessageEvent,
        messages: list[dict],
        key: str,
        max_tokens: int,
        thinking_enabled: bool,
        reasoning_effort: str,
        user_text: str,
        tools: list[dict] | None = None,
        reply_seq: dict | None = None,
        unlimited: bool = False,
        output_limit: int | None = None,
        context_tokens: int | None = None,
        markdown: bool = True,
        run_state: RunState | None = None,
        progress_mode: str = "off",
        thinking_display: bool = False,
        fallback: str = FALLBACK_REPLY,
        model_id: str | None = None,
    ) -> None:
        """群聊与流式兜底：非流式回复，支持网页搜索/抓取工具。"""
        working = list(messages)
        console = getattr(self, "_console", None)
        if console is not None:
            await console.publish(event.context_key, "thinking", "AI 正在思考…")
        limit = output_limit or self._admin_output_tokens()
        tool_schemas = self._web.schemas() if tools is None else tools
        system_suffix = "" if markdown else PLAIN_TEXT_SUFFIX
        answer = ""
        started_at = time.monotonic()
        progress = None if progress_mode == "off" else ProgressTracker()
        reasoning_text = ""
        display_parts: list[str] = []

        round_limit = self._round_limit(unlimited)
        _round = 0
        while True:
            state = StreamState()
            try:
                answer, usage = await self._llm.chat(
                    working,
                    tools=tool_schemas,
                    state=state,
                    max_tokens=max_tokens,
                    thinking_enabled=thinking_enabled,
                    reasoning_effort=reasoning_effort,
                    system_suffix=system_suffix,
                    preferred_model=model_id,
                )
            except (LLMError, aiohttp.ClientError, asyncio.TimeoutError):
                logger.exception("生成回复失败：%s", key)
                await self._reply(event, fallback, markdown=markdown)
                return

            if thinking_display and state.reasoning_content:
                reasoning_text += state.reasoning_content
            if run_state is not None and answer:
                run_state.partial = answer
                run_state.answer = answer
            await self._charge_usage(key, usage, unlimited=unlimited)
            if not state.tool_calls:
                if state.finish_reason == "length":
                    self._mark_needs_continue(key, True)
                    if answer and not answer.endswith(
                        ("…", "。", "！", "？", "!", "?")
                    ):
                        answer += "…"
                break

            if unlimited:
                max_tokens = limit
            else:
                remaining = min(await self._quota.remaining(key), limit)
                if remaining <= 0:
                    logger.info("额度已用完，停止后续工具轮次：%s", key)
                    break
                max_tokens = remaining

            calls = self._prepare_tool_calls(state, _round)
            if not calls:
                logger.warning("模型返回了无效工具调用：%s", key)
                break
            if round_limit is not None and _round >= round_limit:
                logger.warning("工具调用轮数超限：%s", key)
                break
            working.append(self._assistant_tool_message(answer, state))
            if state.finish_reason == "length":
                logger.warning("工具调用参数被截断：%s", key)
                for call in calls:
                    working.append(
                        {
                            "role": "tool",
                            "tool_call_id": call["id"],
                            "content": TRUNCATED_TOOL_RESULT,
                        }
                    )
                _round += 1
                continue

            for call in calls:
                tool_name = call["function"]["name"]
                arguments = call["function"]["arguments"]
                logger.info("调用工具 %s：%s", tool_name, arguments[:200])
                if progress is not None:
                    progress.record(tool_name, arguments)
                    if console is not None:
                        await console.publish(key, "tool", progress.render())
                if tool_name == SHOW_FILE_TOOL:
                    result = await self._show_file_for_text(
                        event, arguments, display_parts
                    )
                else:
                    result = await self._run_tool(
                        event, tool_name, arguments, reply_seq, unlimited=unlimited
                    )
                if run_state is not None and reply_seq is not None:
                    run_state.next_seq = max(run_state.next_seq, reply_seq["next"])
                working.append(
                    {
                        "role": "tool",
                        "tool_call_id": call["id"],
                        "content": result,
                    }
                )
            _round += 1

        if display_parts:
            display = "\n\n".join(display_parts)
            answer = f"{answer}\n\n{display}" if answer else display
        if not answer:
            answer = fallback
        notice_parts: list[str] = []
        if thinking_display and reasoning_text:
            elapsed = max(1, int(round(time.monotonic() - started_at)))
            notice_parts.append(
                "[正在深度思考]\n"
                + _clip_text(reasoning_text, THINKING_STREAM_CHARS)
                + f"\n[已思考(用时{elapsed}秒)]"
            )
        if progress is not None:
            rendered = progress.render()
            if rendered:
                notice_parts.append(rendered)
        notice = _clip_text(
            "\n\n".join(notice_parts), self._config.max_reply_chars - 1
        )
        self._contexts.append_turn(
            key,
            user_text,
            answer,
            max_tokens=context_tokens or self._config.admin_context_tokens,
        )
        if run_state is not None:
            run_state.context_written = True
            run_state.answer = answer
            # 正在发送最终回复，避免取消时重复补发同一段内容
            run_state.partial = ""
        seq = reply_seq["next"] if reply_seq else 1
        if run_state is not None:
            run_state.next_seq = max(run_state.next_seq, seq)
        if notice:
            # 非流式：用一条消息先发思考与工具调用，再发正文
            await self._reply(event, notice, start_seq=seq)
            seq += 1
            if reply_seq is not None:
                reply_seq["next"] = seq
            if run_state is not None:
                run_state.next_seq = max(run_state.next_seq, seq)
        _sent, rest = await self._reply(
            event,
            answer,
            start_seq=seq,
            markdown=markdown,
        )
        if rest:
            # 被动回复条数不足时保留剩余内容，回复末尾已附 /继续 提示
            self._continuations.put(key, rest)

    async def _stream_once(
        self, event: MessageEvent, text: str, *, markdown: bool = True
    ) -> bool:
        """用一条流式消息一次性发送文本（/继续 用）；首帧失败返回 False。"""
        if event.kind != "c2c" or not text:
            return False
        body = _clip_text(text, STREAM_SAFE_CHARS)
        content_type = "markdown" if markdown else "text"
        try:
            data = await self._api.stream_c2c_message(
                event.user_openid,
                STREAM_PREFIX + body,
                input_state=1,
                index=0,
                msg_id=event.msg_id,
                msg_seq=1,
                content_type=content_type,
            )
        except QQBotAPIError:
            logger.exception("续传流式首帧发送失败，回退普通消息：%s", event.msg_id)
            return False
        stream_msg_id = str((data or {}).get("id") or "")
        if not stream_msg_id:
            logger.warning("续传流式消息缺少 id，回退普通消息：%s", event.msg_id)
            return False
        try:
            await self._api.stream_c2c_message(
                event.user_openid,
                STREAM_PREFIX + body,
                input_state=10,
                index=1,
                stream_msg_id=stream_msg_id,
                msg_id=event.msg_id,
                msg_seq=1,
                content_type=content_type,
            )
        except QQBotAPIError:
            # 内容已经下发，结束帧失败只记录，不再重复发送
            logger.exception("续传流式结束帧发送失败：%s", event.msg_id)

        console = getattr(self, "_console", None)
        if console is not None:
            await console.record_outbound(event, body, replies=1)
        return True

    async def _reply(
        self,
        event: MessageEvent,
        text: str,
        start_seq: int = 1,
        markdown: bool = False,
        record: bool = True,
    ) -> tuple[int, str]:
        """发送文本，返回 (已发送分片数, 因条数上限未发送的剩余文本)。"""
        max_replies = (
            MAX_C2C_PASSIVE_REPLIES if event.kind == "c2c" else MAX_CHUNKS
        )
        max_chunks = min(MAX_CHUNKS, max_replies - start_seq + 1)
        if max_chunks <= 0:
            logger.warning("被动回复次数已用完，跳过文本回复：%s", event.msg_id)
            return 0, (text or "").strip()

        limit = self._config.max_reply_chars
        if markdown:
            chunks, rest = split_markdown_chunks_with_rest(text, limit, max_chunks)
        else:
            chunks, rest = split_text_with_rest(text, limit, max_chunks)
        if rest and chunks:
            hint = CONTINUE_HINT
            if not chunks[-1].endswith(hint):
                room = max(0, limit - len(hint))
                last = chunks[-1]
                if len(last) > room:
                    rest = last[room:] + rest
                    last = last[:room].rstrip()
                chunks[-1] = last + hint
        if not chunks:
            return 0, rest

        sent = 0
        for offset, chunk in enumerate(chunks):
            seq = start_seq + offset

            async def send_chunk(use_markdown: bool) -> None:
                if event.kind == "group":
                    await self._api.send_group_message(
                        event.group_openid or "",
                        chunk,
                        msg_id=event.msg_id,
                        msg_seq=seq,
                        markdown=use_markdown,
                    )
                else:
                    await self._api.send_c2c_message(
                        event.user_openid,
                        chunk,
                        msg_id=event.msg_id,
                        msg_seq=seq,
                        markdown=use_markdown,
                    )

            try:
                await send_chunk(markdown)
            except QQBotAPIError:
                if not markdown:
                    logger.exception("发送回复失败：%s", event.msg_id)
                    unsent = "\n".join(chunks[offset:])
                    if rest:
                        unsent = f"{unsent}\n{rest}" if unsent else rest
                    return sent, unsent
                logger.warning("Markdown 发送失败，回退纯文本：%s", event.msg_id)
                try:
                    await send_chunk(False)
                except QQBotAPIError:
                    logger.exception("发送回复失败：%s", event.msg_id)
                    unsent = "\n".join(chunks[offset:])
                    if rest:
                        unsent = f"{unsent}\n{rest}" if unsent else rest
                    return sent, unsent
            sent += 1

            if offset < len(chunks) - 1:
                await asyncio.sleep(CHUNK_INTERVAL)

        console = getattr(self, "_console", None)
        if console is not None and record:
            await console.record_outbound(event, text, replies=sent)
        return sent, rest
