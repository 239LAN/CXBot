"""消息处理：调模型、执行工具、存上下文、回复消息。

上下文策略：
- 单聊（C2C）按用户隔离：c2c:{user_openid}
- 群聊按群共享：group:{group_openid}（同一群内所有成员共用一份上下文）
- 上下文存服务端 SQLite（data/cxbot.db）：每次用户输入分配一个任务 ID，
  该任务的工具调用链、思考内容、被截断但没继续的内容、取消时没发出的内容
  都在发生时立刻入库；/继续 沿用同一个任务 ID，不重复分配
- 生成与展示时再按会话的 /context 设置裁剪；上下文一律以服务端存储为准
- 用户引用某条消息时，把被引用消息所属任务的 ID 一起交给模型；
  合并转发消息格式化成带来源说明的记录交给模型

回复策略：
- 单聊默认使用流式消息（/v2/users/{openid}/stream_messages，可用 /stream off 关闭），
  并开放 50MB 私有文件空间（读写一律靠沙箱命令，需要联网时用 curl）
- 群聊没有流式接口，使用普通文本分条回复；工作空间与沙箱按群共享，
  工具与私聊一致
- 用户发来的图片与文件只给清单，模型需 save_attachment 下载后再用 view_image /
  run_command 查看；view_image 会把压缩后的图片放进这一轮上下文
- 回复就是普通被动回复，不再携带引用原消息的字段（平台没有这个接口）
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import os
import re
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable
from urllib.parse import urlsplit

import aiohttp

from bot.api import QQBotAPI, QQBotAPIError
from bot.commands import CommandReply, CommandRouter, is_command_syntax_error
from bot.events import MessageEvent, attachment_kind, split_text_with_rest
from config import Config
from services.admins import AdminStore
from services.asr import ASRClient, ASRError
from services.blocklist import BlockStore
from services.console import ManualConsole
from services.context import (
    TASK_CANCELLED,
    ContextStore,
    format_forward_block,
    format_user_entry,
)
from services.continuation import ContinuationStore
from services.llm import LLMClient, LLMError, StreamState
from services.task_image import render_blocks_image
from services.webtools import FETCH_TOOL, SEARCH_TOOL, WebTools, WebToolsError
from services.imagegen import ImageClient, ImageError, TOOL_NAME as IMAGE_TOOL_NAME
from services.imaging import image_dimensions, prepare_image
from services.markdown import close_fences, split_markdown_chunks_with_rest, tail_after
from services.preferences import PreferenceStore
from services.quota import QuotaManager
from services.reset_codes import ResetCodeStore
from services.secrets import PLACEHOLDER_RE, SecretError, SecretStore
from services.netguard import WebError, _validate_url
from services.tool_labels import describe_tool, result_ok
from services.workspace import MEMORY_FILE, ToolError, WorkspaceTools

logger = logging.getLogger(__name__)

SHOW_FILE_TOOL = "show_file"
SHOW_FILE_DONE = "已把文件内容直接展示给用户，请不要重复粘贴这段内容。"
VIEW_IMAGE_TOOL = "view_image"
ATTACHMENT_DOWNLOAD_TIMEOUT = 300.0
ATTACHMENT_READ_TIMEOUT = 60.0
ATTACHMENT_CHUNK_BYTES = 64 * 1024
MAX_ATTACHMENT_DOWNLOAD_BYTES = 100 * 1024 * 1024
MAX_TOOL_LIVE_CHARS = 20000  # 命令输出在控制台实时显示的最大字符数

RESET_SETTINGS_COMMANDS = {"/reset"}
CLEAR_CONTEXT_COMMANDS = {"/clear", "重置上下文", "清空上下文"}
CANCEL_COMMANDS = {"/cancel", "/c", "/stop"}
SETTINGS_COMMANDS = {
    "/progress",
    "/过程",
    "/stats",
    "/统计",
    "/sendmode",
    "/发送模式",
    "/motd",
    "/secret",
    "/密钥",
    "/prefix",
    "/commandprefix",
    "/markdown",
    "/md",
    "/渲染",
    "/think",
    "/thinkshow",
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
# 流式消息首帧固定发送零宽空格：QQ 要求已下发内容前缀不可修改，错误码 40111001，
# 后续所有分片都必须是「STREAM_PREFIX + 已累积正文」的严格追加。
STREAM_PREFIX = "\u200b"
MAX_TOOL_ROUNDS = 8
MAX_TOOL_CALLS_PER_ROUND = 8
MAX_C2C_PASSIVE_REPLIES = 4  # 单聊同一条消息最多回复 4 次（含流式消息）
DIRECT_UPLOAD_MAX_BYTES = 5 * 1024 * 1024  # 超过后走分片上传
PENDING_UPLOAD_TTL = 600  # 只发附件后，等待提示词的最长时间（秒）
MAX_PENDING_SESSIONS = 128  # 暂存附件的会话数硬上限，防止内存随用户数增长
MAX_PROGRESS_CHARS = 400
THINKING_STREAM_CHARS = 800  # 私聊开启思考显示时，最多把多少字追加到流式正文
HEARTBEAT_INTERVAL = 8.0  # 思考或工具执行期间维持流式连接
MAX_FULL_ANSWER_CHARS = 20000
CONTINUE_HINT = "\n\n……\n\n发送[/继续]继续"
STATS_RESERVE_CHARS = 96  # 任务统计行预留的正文空间
CONTINUE_EMPTY = "没有更多需要继续的内容。"
CONTINUE_CHARS = 1800
GROUP_EVENT_MAX_TOKENS = 1024  # 入群自我介绍 / 新人欢迎语输出上限
GROUP_EVENT_MAX_CHARS = 500
GROUP_EVENT_DEDUP_TTL = 3600  # 群事件去重窗口（秒）
GROUP_INPUT_MUTE_SECONDS = 60.0  # 被拉进群后一分钟内不响应用户输入
GROUP_INPUT_PREFIXES = ("_", "。")  # 群消息全部接收模式下视为输入的触发前缀
# 欢迎语用 Markdown 发送，模型用 {at} 占位，发送前替换成 QQ 群 Markdown 的 @成员 标记
WELCOME_AT_PLACEHOLDER = "{at}"
_AT_PLACEHOLDER_RE = re.compile(r"@?\s*\{\s*at\s*\}", re.IGNORECASE)
PLAIN_TEXT_SUFFIX = (
    "当前会话为纯文本发送模式，回复内容不使用 Markdown 格式，"
    "不要使用 # 标题、** 加粗、列表符号或表格，直接用纯文本自然表达。"
)
FALLBACK_REPLY = "抱歉，我这边暂时出了点问题，请稍后再试～"
TRUNCATED_TOOL_RESULT = (
    "本次工具调用参数因输出达到长度上限被截断，未执行。"
    "请缩短内容，分批执行命令或拆分本次调用。"
)


def _fill_welcome_mention(text: str, member_openid: str) -> str:
    """把欢迎语里的 {at} 占位符替换成 QQ 群 Markdown 的 @成员 标记。

    只有 Markdown 消息能 @ 成员，格式是 <qqbot-at-user id="openid" />。
    """
    if not text:
        return text
    if not member_openid:
        return _clean_welcome_markup(_AT_PLACEHOLDER_RE.sub("", text).strip())
    filled = _AT_PLACEHOLDER_RE.sub(
        f'<qqbot-at-user id="{member_openid}" />', text
    )
    return _clean_welcome_markup(filled)


def _clean_welcome_markup(text: str) -> str:
    """兜底清掉没被替换掉的占位符，避免把花括号原样发到群里。"""
    return _AT_PLACEHOLDER_RE.sub("", text or "").strip()


def _brief_llm_error(exc: Exception) -> str:
    """把模型调用错误压成一行给用户看的提示，顺带遮掉可能出现的密钥串。"""
    text = str(exc or "").strip().replace("\n", " ")
    text = re.sub(r"sk-[A-Za-z0-9_\-]+", "sk-***", text)
    return text[:300]


def _strip_leading_blank(text: str) -> str:
    """群欢迎语不以换行（或其它前导空白）开头。"""
    return (text or "").lstrip("\r\n\t \u3000")


def _usage_output_tokens(usage: dict) -> int:
    """取模型响应中的输出 Token 数。"""
    try:
        return max(0, int((usage or {}).get("completion_tokens") or 0))
    except (TypeError, ValueError):
        return 0


def _generation_seconds(state: StreamState) -> float:
    """单轮从首 Token 到输出结束的生成耗时，首尾缺失时返回 0。"""
    if state.first_token_at <= 0 or state.done_at <= 0:
        return 0.0
    return max(0.1, state.done_at - state.first_token_at)


def _stats_block(model_label: str, tokens: int, seconds: float) -> str:
    """任务统计行：模型名、输出 Token 数、平均每秒 Token。"""
    lines: list[str] = []
    if model_label:
        lines.append(model_label)
    if tokens > 0:
        lines.append(f"{tokens} Token")
        if seconds > 0:
            speed = tokens / seconds
            text = f"{speed:.0f}" if speed >= 100 else f"{speed:.1f}"
            lines.append(f"{text} Token/s")
    return "\n".join(lines)


@dataclass
class RunState:
    """一次会话处理的运行状态，用于 /cancel 中断与部分内容补发。"""

    task: asyncio.Task | None = None
    streaming: bool = False
    partial: str = ""
    task_id: str = ""  # 任务 ID，用户输入、模型输出与 /继续 内容都归属该任务
    assistant_row: int = 0  # 正在写的助手消息行号（取消时把未发出的内容补写进去）
    answer: str = ""  # 已实际下发的回复正文
    generated: str = ""  # 已生成的完整正文（含未发出的部分）
    close_callback: Callable[[], Awaitable[None]] | None = None
    context_written: bool = False  # 本轮任务是否已收尾，避免重复收尾
    stream_count: int = 0  # 已创建的流式消息条数
    next_seq: int = 1  # 下一条被动回复可用的 msg_seq
    progress: object | None = None  # ProgressTracker，取消时补发未发出的工具提示
    progress_on: bool = False  # 过程显示是否开启
    progress_sent: int = 0  # 已经发出的工具提示条数
    event: MessageEvent | None = None  # 原始消息事件，供重启后恢复发送
    snapshot_at: float = 0.0  # 上次写入运行快照的时间


@dataclass
class PendingUploads:
    """用户只发附件、还没发提示词时暂存的内容。"""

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
# 命令里出现这些写法视为“写” MEMORY.md，否则按读取处理
_COMMAND_WRITE_RE = re.compile(
    r"(?<![0-9&])>>?|\btee\b|\bsed\s+-i\b|\brm\b|\bmv\b|\bcp\b|\btruncate\b|\bdd\b"
)


def _memory_label(name: str, arguments: str) -> str:
    """命令里读写默认记忆文件 MEMORY.md 时返回专用提示，其余返回空串。"""
    if name != "run_command":
        return ""
    command = _tool_arg(arguments, "command")
    if MEMORY_FILE.lower() not in command.lower():
        return ""
    if _COMMAND_WRITE_RE.search(command):
        return MEMORY_WRITE_LABEL
    return MEMORY_READ_LABEL


@dataclass
class ProgressItem:
    label: str


@dataclass
class ProgressTracker:
    """按发生顺序记录工具调用，用于流式过程展示。"""

    items: list[ProgressItem] = field(default_factory=list)
    _last: ProgressItem | None = field(default=None, repr=False)

    def record(self, name: str, arguments: str) -> None:
        item = ProgressItem(describe_tool(name, arguments))
        self.items.append(item)
        self._last = item

    @property
    def last_label(self) -> str:
        """最近一次工具调用的简短描述。"""
        return self._last.label if self._last is not None else ""

    def render(self, *, limit: int | None = None, max_items: int | None = None) -> str:
        """渲染调用链；实时展示用短版，最终消息用完整版。"""
        cap = MAX_PROGRESS_CHARS if limit is None else limit
        items = self.items if max_items is None else self.items[-max_items:]
        lines = [f"[{item.label}]" for item in items]
        text = "\n".join(lines)
        if len(text) > cap:
            text = text[: cap - 1].rstrip() + "…"
        return text


SEND_FILE_SCHEMA = {
    "type": "function",
    "function": {
        "name": "send_file",
        "description": (
            "将私有空间中的文件直接发送给当前用户，发送后用户将收到文件卡片，"
            "每次发送占用一次被动回复次数。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "要发送的文件相对路径；单个文件最大 200MB，超过 5MB 时自动分片上传。",
                }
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
            "将用户发送的附件完整下载到私有空间，不做截断，支持图片与文件，不包含语音。"
            "空间不足时直接报错，不写入不完整文件；查看图片或解析文件前必须先下载，"
            "附件内容不会自动进入上下文。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "index": {
                    "type": "integer",
                    "description": "附件序号，从 1 开始，对应提示中的可处理附件清单。",
                },
                "path": {
                    "type": "string",
                    "description": "保存到私有空间的相对路径；省略时使用原文件名。",
                },
                "overwrite": {
                    "type": "boolean",
                    "description": "同名文件是否覆盖，默认 false。",
                },
            },
            "required": ["index"],
        },
    },
}

VIEW_IMAGE_SCHEMA = {
    "type": "function",
    "function": {
        "name": VIEW_IMAGE_TOOL,
        "description": (
            "查看私有空间中的图片并加入模型上下文，随后可获取画面内容，"
            "图片会自动压缩至模型可读大小。仅支持私有空间文件，"
            "用户发送的图片需先通过 save_attachment 下载。返回图片路径、尺寸与大小说明。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "图片在私有空间中的相对路径。",
                }
            },
            "required": ["path"],
        },
    },
}

BOT_COMMAND_TOOL = "bot_command"
BOT_COMMAND_SCHEMA = {
    "type": "function",
    "function": {
        "name": BOT_COMMAND_TOOL,
        "description": (
            "执行 CXBot 自身的聊天指令，写法与用户直接发送的指令一致，均以 / 开头。"
            "权限与用户本人一致；群聊中仅群主、群管理员或 Bot 管理员可修改本群设置，"
            "管理员指令不对模型开放。权限不足时指令直接返回拒绝原因，应如实转告用户，不得绕过。"
            "修改从下一条消息开始生效，回复时不得提及工具名称。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "command": {
                    "type": "string",
                    "description": (
                        "完整指令文本，与用户发送的一致，例如 /motd mc.hypixel.net、/think high、"
                        "/progress on、/welcome prompt 群规在公告里。适用于用户明确要求时替用户修改设置，"
                        "或查询服务器状态、空间占用、额度与版本；不得因用户描述偏好或假设主动调整。"
                    ),
                }
            },
            "required": ["command"],
        },
    },
}

SECRET_SAVE_SCHEMA = {
    "type": "function",
    "function": {
        "name": "secret_save",
        "description": (
            "将密码、令牌或密钥保存到当前会话的加密密钥库，仅支持写入，不支持读取。"
            "保存后可在命令中通过 {{secret:名称}} 占位符引用。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "description": "密钥名称，仅允许字母、数字与 . _ -，最长 32 个字符。",
                },
                "value": {"type": "string", "description": "要保存的密钥内容，与 command 二选一。"},
                "command": {
                    "type": "string",
                    "description": "执行一条沙箱命令并将标准输出保存为密钥，输出不回显，与 value 二选一。",
                },
                "reason": {"type": "string", "description": "本次保存目的。"},
                "timeout": {
                    "type": "integer",
                    "description": "command 的超时秒数，范围 1 至 30，默认 10。",
                },
            },
            "required": ["name"],
        },
    },
}

# 模型可代发的指令按首个词匹配，其余指令不开放
MODEL_COMMANDS = {
    "/progress",
    "/过程",
    "/stats",
    "/统计",
    "/markdown",
    "/md",
    "/渲染",
    "/think",
    "/thinkshow",
    "/thinking",
    "/思考",
    "/prefix",
    "/commandprefix",
    "/sendmode",
    "/发送模式",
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
    "/motd",
    "/quota",
    "/额度",
    "/workspace",
    "/空间",
    "/files",
    "/文件",
    "/about",
    "/关于",
    "/version",
    "/版本",
    "/id",
}


class ChatHandler:
    def __init__(
        self,
        config: Config,
        api: QQBotAPI,
        llm: LLMClient,
        contexts: ContextStore,
        workspace: WorkspaceTools,
        quota: QuotaManager,
        preferences: PreferenceStore,
        reset_codes: ResetCodeStore,
        admins: AdminStore,
        image: ImageClient,
        asr: ASRClient,
        blocks: BlockStore | None = None,
        console: ManualConsole | None = None,
        updater=None,
        continuations: ContinuationStore | None = None,
        web: WebTools | None = None,
        secrets: SecretStore | None = None,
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
        self._image = image
        self._asr = asr
        self._web = web
        self._blocks = blocks or BlockStore(config.block_file)
        self._console = console
        self._updater = updater
        self._continuations = continuations or ContinuationStore(contexts)
        if secrets is None:
            db_path = getattr(config, "context_db", None)
            if db_path:
                path_obj = Path(db_path)
                db_path = (
                    path_obj.with_name("secrets.db")
                    if path_obj.name
                    else path_obj / "secrets.db"
                )
            else:
                db_path = Path(tempfile.gettempdir()) / "cxbot-secrets-disabled.db"
            secrets = SecretStore(
                db_path,
                os.environ.get("SECRET_MASTER_KEY", ""),
                workspace_base=getattr(config, "workspace_dir", None),
            )
        self._secrets = secrets
        self._commands = CommandRouter(
            config,
            quota,
            preferences,
            reset_codes,
            admins,
            workspace,
            self._blocks,
            updater=updater,
            contexts=contexts,
            secrets=self._secrets,
        )
        self._pending_uploads: dict[str, PendingUploads] = {}
        self._group_events_seen: dict[str, float] = {}
        self._group_joined_at: dict[str, float] = {}  # 记录被拉进群的时间，用于入群静默
        self._group_event_lock = asyncio.Lock()
        self._runs: dict[str, list[RunState]] = {}
        self._context_locks: dict[str, asyncio.Lock] = {}

    async def handle(self, event: MessageEvent) -> None:
        """入口：/cancel 立即处理，其余消息按会话串行在后台执行。"""
        text = (event.content or "").strip()
        custom_prefix = await self._command_prefix(event.context_key)
        cmd_prefixes = self._command_prefixes(custom_prefix)
        if event.kind == "group":
            joined = self._group_joined_at.get(event.group_openid or "")
            if joined is not None and time.monotonic() - joined < GROUP_INPUT_MUTE_SECONDS:
                logger.info("入群未满一分钟，忽略群消息：%s", event.context_key)
                return
            if not event.mentioned:
                if self._match_prefix(text, cmd_prefixes):
                    pass
                else:
                    prefixes = await self._group_trigger_prefixes(event.context_key)
                    matched = self._match_prefix(text, prefixes)
                    if matched:
                        stripped = text[len(matched):].strip()
                        if not stripped and not event.attachments and not event.forward_items:
                            logger.info("群消息触发前缀后无内容，忽略：%s", event.context_key)
                            return
                        event.content = stripped
                        text = stripped
                    else:
                        logger.info(
                            "群消息非触发前缀，忽略：%s：%s",
                            event.context_key,
                            (text or "[非文本]").replace("\n", " ")[:80],
                        )
                        return
        if "\n" not in text:
            matched = self._match_prefix(text, cmd_prefixes)
            if matched and matched != "/":
                text = "/" + text[len(matched):]
                event.content = text
        if text.lower() in CANCEL_COMMANDS:
            await self._cancel_current(event)
            return
        key = event.context_key
        state = RunState()
        state.event = event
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
        """退出前保存运行快照并取消所有仍在处理的会话任务。"""
        for states in self._runs.values():
            for state in states:
                if state.task is not None and not state.task.done():
                    self._save_snapshot(state, force=True)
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

    def _save_snapshot(self, state: RunState, force: bool = False) -> None:
        """把正在处理任务的进度写入数据库，供进程重启后补发已完成部分。"""
        event = state.event
        if event is None or not state.task_id:
            return
        now = time.monotonic()
        if not force and now - state.snapshot_at < 1.0:
            return
        state.snapshot_at = now
        progress_lines: list[str] = []
        tracker = state.progress
        if state.progress_on and tracker is not None:
            items = getattr(tracker, "items", [])
            for item in items[state.progress_sent :]:
                line = f"[{item.label}]"
                if line not in progress_lines:
                    progress_lines.append(line)
        payload = {
            "key": event.context_key,
            "task_id": state.task_id,
            "kind": event.kind,
            "msg_id": event.msg_id,
            "user_openid": event.user_openid,
            "group_openid": event.group_openid,
            "mentioned": bool(event.mentioned),
            "reply_seq_start": int(event.reply_seq_start or 1),
            "partial": state.partial,
            "answer": state.answer,
            "generated": state.generated,
            "streaming": bool(state.streaming),
            "next_seq": int(state.next_seq or 1),
            "assistant_row": int(state.assistant_row or 0),
            "progress_lines": progress_lines,
        }
        try:
            self._contexts.save_snapshot(state.task_id, event.context_key, state.task_id, payload)
        except Exception:
            logger.debug("写入运行快照失败", exc_info=True)

    async def recover_interrupted(self) -> None:
        """启动时修复上次异常退出留下的任务，并尝试补发已完成内容。"""
        try:
            affected = self._contexts.interrupt_running_tasks()
        except Exception:
            logger.exception("重启恢复：修复中断任务失败")
            return
        if affected:
            logger.info("重启恢复：标记 %d 个任务为中断", len(affected))
        affected_ids = {str(item.get("task_id") or "") for item in affected}
        snapshots = self._contexts.load_snapshots()
        for snap in snapshots:
            sid = str(snap.get("_sid") or "")
            task_id = str(snap.get("task_id") or "")
            if task_id not in affected_ids:
                self._contexts.delete_snapshot(sid)
                continue
            try:
                await self._recover_snapshot(snap)
            except Exception:
                logger.exception("重启恢复：补发失败，已放弃：%s", snap.get("key"))
            finally:
                self._contexts.delete_snapshot(sid)

    async def _recover_snapshot(self, snap: dict) -> None:
        key = str(snap.get("key") or "")
        task_id = str(snap.get("task_id") or "")
        kind = str(snap.get("kind") or ("group" if key.startswith("group:") else "c2c"))
        msg_id = str(snap.get("msg_id") or "")
        user_openid = str(snap.get("user_openid") or "")
        group_openid = snap.get("group_openid")
        if kind == "group" and not group_openid:
            group_openid = key.split(":", 1)[-1]
        if not user_openid and kind == "c2c":
            user_openid = key.split(":", 1)[-1]
        event = MessageEvent(
            kind=kind,
            msg_id=msg_id,
            content="",
            user_openid=user_openid,
            group_openid=group_openid,
            mentioned=bool(snap.get("mentioned", True)),
            reply_seq_start=int(snap.get("reply_seq_start") or 1),
        )
        # 把已生成内容补写进上下文，之后 /继续 才能接着写
        generated = str(snap.get("generated") or snap.get("answer") or snap.get("partial") or "")
        if generated:
            try:
                self._save_assistant_text(
                    key,
                    task_id,
                    generated,
                    row_id=int(snap.get("assistant_row") or 0),
                )
            except Exception:
                logger.debug("重启恢复：补写助手内容失败", exc_info=True)
        start_seq = max(1, int(snap.get("next_seq") or 1))
        max_replies = MAX_CHUNKS if kind == "group" else MAX_C2C_PASSIVE_REPLIES
        remaining_slots = max_replies - start_seq + 1
        if remaining_slots <= 0:
            logger.warning("重启恢复：被动回复次数已用完，放弃补发：%s", key)
            return
        pieces: list[str] = []
        partial = str(snap.get("partial") or "")
        streamed = bool(snap.get("streaming"))
        if partial and not streamed:
            cap = max(200, self._config.max_reply_chars * max(1, remaining_slots - 1))
            if len(partial) > cap:
                partial = partial[:cap].rstrip() + "…"
            pieces.append(partial)
        progress_lines = [str(x) for x in (snap.get("progress_lines") or []) if x]
        if progress_lines:
            pieces.append("\n".join(progress_lines))
        pieces.append("【任务中断，请发送“继续”以继续任务。】")
        text = "\n\n".join(pieces)
        try:
            sent, _rest = await asyncio.wait_for(
                self._reply(event, text, start_seq=start_seq, task_id=task_id),
                timeout=15.0,
            )
        except Exception:
            logger.warning("重启恢复：发送超时或失败，放弃补发：%s", key)
            return
        if not sent:
            logger.warning("重启恢复：发送未成功，放弃补发：%s", key)
        else:
            logger.info("重启恢复：已补发中断任务内容：%s", key)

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
        if state.task_id:
            try:
                self._contexts.delete_snapshot(state.task_id)
            except Exception:
                logger.debug("清理运行快照失败", exc_info=True)
        try:
            exc = task.exception()
        except asyncio.CancelledError:
            return
        if exc is not None:
            # 异常中断时也要收尾流式消息并写下兜底说明，避免留下空回复
            if state.close_callback is not None:
                async def finalize_crashed() -> None:
                    with contextlib.suppress(Exception):
                        await state.close_callback()
                    self._close_task_on_error(key, state)

                asyncio.create_task(finalize_crashed())
            else:
                self._close_task_on_error(key, state)
            logger.error("处理消息失败：%s", key, exc_info=exc)

    def _close_task_on_error(self, key: str, state: RunState) -> None:
        """异常中断时把已生成内容写进上下文，并把任务标记为已取消。"""
        if not state.task_id or state.context_written:
            return
        text = (
            state.generated
            or state.answer
            or state.partial
            or "（本次回复异常中断）"
        )
        self._save_assistant_text(
            key, state.task_id, text, row_id=state.assistant_row
        )
        self._contexts.finish_task(state.task_id, TASK_CANCELLED)
        state.context_written = True
        with contextlib.suppress(Exception):
            self._contexts.delete_snapshot(state.task_id)

    def _save_assistant_text(
        self,
        key: str,
        task_id: str,
        text: str,
        *,
        row_id: int = 0,
        reasoning: str | None = None,
        reasoning_seconds: float | None = None,
    ) -> None:
        """把助手正文写进任务：有行号就更新那一行，否则追加一条。"""
        if not task_id:
            return
        if row_id:
            self._contexts.update_assistant(
                row_id,
                text,
                reasoning=reasoning,
                reasoning_seconds=reasoning_seconds,
            )
        elif text:
            message: dict = {"role": "assistant", "content": text}
            if reasoning:
                message["reasoning_content"] = reasoning
            if reasoning_seconds:
                message["reasoning_seconds"] = reasoning_seconds
            self._contexts.append(key, task_id, message)

    def _append_turn_message(
        self,
        key: str,
        task_id: str,
        message: dict,
        *,
        quota_bytes: int | None = None,
    ) -> dict:
        """工具链消息随写随存（不等任务结束），返回真正要放进上下文的那条。"""
        if self._secrets is not None and self._secrets.enabled:
            if isinstance(message.get("content"), str):
                message = {**message, "content": self._secrets.redact(key, message["content"])}
            if isinstance(message.get("reasoning_content"), str):
                message = {**message, "reasoning_content": self._secrets.redact(key, message["reasoning_content"])}
            if message.get("tool_calls"):
                message = {**message, "tool_calls": self._sanitize_tool_calls(key, message["tool_calls"])}
        if not task_id:
            return message
        role = str(message.get("role") or "")
        if role == "tool":
            shown = self._contexts.append_tool(
                key,
                task_id,
                str(message.get("tool_call_id") or ""),
                str(message.get("name") or ""),
                str(message.get("content") or ""),
                quota_bytes=quota_bytes,
            )
            return {**message, "content": shown}
        self._contexts.append(key, task_id, message)
        return message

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
        # 取消也要把已生成、还没发出的内容写进任务，模型不会失忆
        for state in states:
            if state.context_written or not state.task_id:
                continue
            cancelled_text = (
                state.generated
                or state.answer
                or state.partial
                or "（用户取消了本次回复）"
            )
            self._save_assistant_text(
                key, state.task_id, cancelled_text, row_id=state.assistant_row
            )
            self._contexts.finish_task(state.task_id, TASK_CANCELLED)
            state.context_written = True
        winner = max(states, key=lambda item: (len(item.answer), len(item.partial)))
        partial = winner.partial
        streamed = any(state.streaming for state in states)
        max_replies = (
            MAX_CHUNKS if event.kind == "group" else MAX_C2C_PASSIVE_REPLIES
        )
        start_seq = max(1, winner.next_seq)
        remaining_slots = max_replies - start_seq + 1
        if remaining_slots <= 0:
            logger.warning("被动回复次数已用完，无法发送取消提示：%s", event.msg_id)
            return
        # 过程显示开启时，把已经调用但还没发出去的工具提示补上
        progress_lines: list[str] = []
        for state in states:
            tracker = state.progress
            if not state.progress_on or tracker is None:
                continue
            items = getattr(tracker, "items", [])
            for item in items[state.progress_sent :]:
                line = f"[{item.label}]"
                if line not in progress_lines:
                    progress_lines.append(line)
        pieces: list[str] = []
        if partial and not streamed:
            # 给取消结果预留空间，和部分内容合并成一次回复，避免占用额外被动次数
            cap = max(
                200,
                self._config.max_reply_chars * max(1, remaining_slots - 1),
            )
            if len(partial) > cap:
                partial = partial[:cap].rstrip() + "…"
            pieces.append(partial)
        if progress_lines:
            pieces.append("\n".join(progress_lines))
        pieces.append("已取消当前会话的任务。")
        # 流式消息或已发文件占用的序号之后继续，避免 msg_seq 重复
        await self._reply(event, "\n\n".join(pieces), start_seq=start_seq)
        for state in states:
            if state.task_id:
                with contextlib.suppress(Exception):
                    self._contexts.delete_snapshot(state.task_id)

    async def _handle_batch_commands(self, event: MessageEvent, text: str) -> bool:
        custom_prefix = await self._command_prefix(event.context_key)
        prefixes = self._command_prefixes(custom_prefix)
        lines = text.splitlines()
        if len(lines) < 2:
            return False
        normalized: list[str] = []
        flags: list[bool] = []
        for raw in lines:
            line = raw.strip()
            matched = self._match_prefix(line, prefixes)
            flags.append(bool(matched))
            if matched:
                normalized.append(
                    "/" + line[len(matched):] if matched != "/" else line
                )
            else:
                normalized.append(line)
        if not any(flags):
            return False
        if not all(flags):
            return True
        results: list[str] = []
        for line in normalized:
            try:
                reply = await self._commands.route(event, line)
            except Exception:
                logger.exception("批量指令执行失败：%s", line)
                reply = "指令执行失败，请稍后再试。"
            if isinstance(reply, CommandReply):
                reply = reply.text
            results.append(str(reply))
        if results:
            await self._reply(event, "\n".join(results))
        return True

    async def _handle_event(self, event: MessageEvent, state: RunState | None = None) -> None:
        key = event.context_key
        text = event.content

        logger.info(
            "收到消息 %s %s：%s",
            event.kind,
            key,
            self._safe_log_text(key, text or "[非文本]"),
        )

        # 不串行化整个处理流程：沙箱任务由自身并发槽位排队，
        # 一个耗时任务不会阻塞其他消息的回复。
        if self._blocks.is_blocked(event.user_openid) and not self._admins.is_admin(
            event.user_openid
        ):
            await self._reply(event, "你已被限制使用本服务。")
            return

        if "\n" in (text or ""):
            if await self._handle_batch_commands(event, text):
                return
        custom_prefix = await self._command_prefix(key)
        prefixes = self._command_prefixes(custom_prefix)
        if "\n" not in (text or ""):
            line_text = (text or "").strip()
            matched = self._match_prefix(line_text, prefixes)
            if matched and matched != "/":
                text = "/" + line_text[len(matched):]
                event.content = text

        if text.strip().lower() in ("/continue", "/继续"):
            # 预留一条消息给“继续”提示，避免分条发送时提示被截断
            chunk_limit = max(
                200,
                min(CONTINUE_CHARS, max(200, self._config.max_reply_chars * 3))
                - len(CONTINUE_HINT)
                - 16,
            )
            markdown_on = await self._send_mode(key) == "markdown"
            item = self._continuations.take(key, chunk_limit, markdown=markdown_on)
            if item is None:
                pending = self._contexts.pending_task(key)
                logger.info("继续请求：无续传文本，待继续任务=%s", pending or "无")
                if pending:
                    await self._continue_generation(event, key, state)
                    return
                await self._reply(event, "没有需要继续的内容。")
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
        if reset_parts and reset_parts[0].lower() in RESET_SETTINGS_COMMANDS:
            target = key
            if len(reset_parts) > 1 and self._admins.is_admin(event.user_openid):
                raw = reset_parts[1].strip()
                if raw:
                    target = raw if ":" in raw else f"group:{raw}"
            if target == key:
                if event.kind == "group" and not event.group_role:
                    event.group_role = await self._api.group_member_role(
                        event.group_openid or "", event.user_openid
                    )
                if not self._commands._can_change_settings(event):
                    await self._reply(
                        event, "只有群主、群管理员或 Bot 管理员可以恢复本群设置。"
                    )
                    return
            await self._preferences.clear(target)
            logger.info("恢复默认设置：%s", target)
            if target == key:
                await self._reply(event, "已恢复当前会话所有设置为默认。")
            else:
                await self._reply(event, f"已恢复会话默认设置：{target}")
            return

        if reset_parts and reset_parts[0].lower() in CLEAR_CONTEXT_COMMANDS:
            target = key
            if len(reset_parts) > 1 and self._admins.is_admin(event.user_openid):
                raw = reset_parts[1].strip()
                if raw:
                    target = raw if ":" in raw else f"group:{raw}"
            self._contexts.reset(target)
            self._pending_uploads.pop(target, None)
            self._continuations.clear(target)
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
            if isinstance(reply, CommandReply):
                if (
                    event.kind == "group"
                    and not event.mentioned
                    and is_command_syntax_error(reply.text)
                ):
                    logger.info("群消息指令语法不正确，不回复：%s", command)
                    return
                await self._send_command_reply(event, reply)
                return
            if (
                event.kind == "group"
                and not event.mentioned
                and is_command_syntax_error(reply)
            ):
                logger.info("群消息指令语法不正确，不回复：%s", command)
                return
            await self._reply(event, reply)
            return

        console = getattr(self, "_console", None)
        self._mark_needs_continue(key, False)
        if console is not None and await console.submit(event):
            # 人工接管：消息已进入网页控制台，等待人工回复
            logger.info("会话处于人工接管，跳过 AI 回复：%s", key)
            return

        # 统一附件数上限：超限整条拒收，本条正文不处理，已暂存附件一并清空
        if await self._reject_oversized_attachments(event, key):
            return

        if not text and (event.image_attachments or event.document_attachments):
            await self._handle_attachment_only(event, key)
            return

        unlimited = self._admins.is_admin(event.user_openid)
        output_limit = await self._output_limit(key)
        context_limit = await self._context_limit(key)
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

        voice_texts, voice_errors = await self._load_voices(event)
        voice_texts = self._merge_pending_uploads(key, event, voice_texts)

        if not text and not voice_texts and not event.forward_items:
            if event.voice_attachments:
                reason = (
                    voice_errors[0]
                    if voice_errors
                    else "语音识别失败，请重试或直接发文字。"
                )
                await self._reply(event, reason)
            elif event.file_attachments:
                await self._reply(event, "附件接收失败，请重新发送。")
            else:
                await self._reply(event, "消息为空。")
            return

        prompt_text = text
        if voice_texts:
            transcripts = "\n".join(f"[语音转写]{item}" for item in voice_texts)
            prompt_text = (
                f"{prompt_text}\n\n{transcripts}" if prompt_text else transcripts
            )
        attachment_note = self._attachment_note(event)
        if attachment_note:
            prompt_text = (
                f"{prompt_text}\n\n{attachment_note}"
                if prompt_text
                else attachment_note
            )
        if not prompt_text:
            prompt_text = (
                "请看下面这段合并转发记录。"
                if event.forward_items
                else "请看下我发的附件。"
            )

        # 引用与合并转发：作为附加说明随任务 ID 一起写进用户输入
        notes: list[str] = []
        if event.quote_msg_id:
            notes.append(self._quote_note(key, event.quote_msg_id))
        if event.forward_items:
            notes.append(
                format_forward_block(event.forward_items, sender=event.user_openid)
            )
        # 新任务：分配任务 ID，用户输入连同时间、用户、任务 ID 与引用说明立刻入库
        task_id = self._contexts.new_task(
            key,
            prompt_text,
            user_id=event.user_openid,
            msg_id=event.msg_id,
            notes=notes,
        )
        if state is not None:
            state.task_id = task_id
            self._save_snapshot(state, force=True)
        # 生成一律以服务端存储为准，其中已包含当前用户输入
        messages = self._contexts.load(key, max_tokens=context_limit)

        thinking = await self._preferences.get(key, "thinking")
        thinking_enabled, reasoning_effort = self._thinking_params(thinking)
        stream_off = await self._preferences.get(key, "stream") == "off"
        progress_mode = self._progress_mode(
            await self._preferences.get(key, "progress")
        )
        thinking_display = (
            await self._preferences.get(key, "reasoning") == "on"
        )
        send_mode = await self._send_mode(key)
        markdown_on = send_mode == "markdown"
        image_mode = send_mode == "image"
        model_id = await self._preferences.get(key, "model")

        if event.kind == "c2c":
            c2c_tools = self._tool_schemas()
            if image_mode:
                try:
                    await self._text_reply(
                        event,
                        messages,
                        key,
                        remaining,
                        thinking_enabled,
                        reasoning_effort,
                        task_id,
                        tools=c2c_tools,
                        reply_seq={"next": max(1, event.reply_seq_start), "reserve": 1},
                        unlimited=unlimited,
                        output_limit=output_limit,
                        context_tokens=context_limit,
                        markdown=True,
                        progress_mode=progress_mode,
                        thinking_display=thinking_display,
                        run_state=state,
                        model_id=model_id,
                        image_mode=True,
                    )
                finally:
                    if console is not None:
                        await console.clear_live(key)
                return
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
                        task_id,
                        tools=c2c_tools,
                        reply_seq={"next": max(1, event.reply_seq_start), "reserve": 1},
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
                await self._stream_reply(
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
                    task_id,
                    tools=c2c_tools,
                    reply_seq={"next": max(1, event.reply_seq_start), "reserve": 1},
                    unlimited=unlimited,
                    output_limit=output_limit,
                    context_tokens=context_limit,
                    markdown=markdown_on,
                    progress_mode=progress_mode,
                    thinking_display=thinking_display,
                    run_state=state,
                    fallback=FALLBACK_REPLY,
                    model_id=model_id,
                )
                return
            finally:
                if console is not None:
                    await console.clear_live(key)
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
                task_id,
                tools=group_tools,
                reply_seq={"next": max(1, event.reply_seq_start), "reserve": 1},
                unlimited=unlimited,
                output_limit=output_limit,
                context_tokens=context_limit,
                markdown=markdown_on,
                progress_mode=progress_mode,
                thinking_display=thinking_display,
                run_state=state,
                fallback=FALLBACK_REPLY,
                model_id=model_id,
                image_mode=image_mode,
            )
        finally:
            if console is not None:
                await console.clear_live(key)

    def _mark_needs_continue(
        self, key: str, needed: bool, task_id: str = ""
    ) -> None:
        """把任务标记为「还没写完，等 /继续」或清除标记（落库，重启不丢）。"""
        if needed:
            if task_id:
                self._contexts.set_task_status(key, task_id, "truncated")
        else:
            self._contexts.clear_pending(key)

    def _quote_note(self, key: str, quote_msg_id: str) -> str:
        """用户引用了某条消息：定位它属于哪个任务、哪一侧发的。"""
        found = self._contexts.find_by_msg_id(key, quote_msg_id)
        if not found:
            return (
                "[用户引用了一条消息，但这条消息不在当前上下文范围内，"
                "你看不到它的内容，不要猜测被引用的内容]"
            )
        role = "用户" if found.get("role") == "user" else "助手"
        snippet = _short(found.get("content") or "", 200)
        return (
            f"[用户引用了任务 {found.get('task_id') or '未知'} 的{role}消息："
            f"{snippet}]"
        )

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
            self._group_joined_at[group_openid] = time.monotonic()
            instruction = (
                "你刚被拉进这个 QQ 群。请直接写一段要发到群里的自我介绍和欢迎语："
                "说明你是谁（CXBot）以及能为群友做什么，例如日常问答、AI 画图、"
                "查询 Minecraft 服务器、联网抓取、读写文件与执行命令；"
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
                "通常放在句首），不要自己写 @、尖括号或 HTML 标记。"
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
            context_limit = await self._context_limit(context_key)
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
            # 有 event_id 时走被动消息，无事件 ID 时退回普通发送
            # 欢迎语是整段成品文案，不要像普通回复那样再补一个换行开头
            await self._api.send_group_message(
                group_openid,
                text,
                event_id=event_id or None,
                markdown=True,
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
                        group_openid, text, markdown=True, lead_newline=False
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
        context_limit = await self._context_limit(key)
        history = self._contexts.load(key, max_tokens=context_limit)
        if not history:
            self._contexts.clear_pending(key)
            await self._reply(event, "没有可以继续的内容。")
            return

        prompt = (
            "请从你上一条回复被截断的位置继续写，不要重复已发送的内容，"
            "也不要重新开头。"
        )
        # /继续 沿用待继续任务的 ID，不重新分配任务
        task_id = self._contexts.pending_task(key)
        if task_id:
            self._contexts.append(
                key,
                task_id,
                {
                    "role": "user",
                    "content": format_user_entry(
                        prompt,
                        user_id=event.user_openid,
                        task_id=task_id,
                        notes=["[/继续：接上一次被截断的回复往下写]"],
                    ),
                },
            )
        else:
            task_id = self._contexts.new_task(
                key,
                prompt,
                user_id=event.user_openid,
                msg_id=event.msg_id,
                notes=["[/继续：接上一次被截断的回复往下写]"],
            )
        if state is not None:
            state.task_id = task_id
            self._save_snapshot(state, force=True)
        messages = self._contexts.load(key, max_tokens=context_limit)
        thinking = await self._preferences.get(key, "thinking")
        thinking_enabled, reasoning_effort = self._thinking_params(thinking)
        progress_mode = self._progress_mode(
            await self._preferences.get(key, "progress")
        )
        thinking_display = await self._preferences.get(key, "reasoning") == "on"
        send_mode = await self._send_mode(key)
        markdown_on = send_mode == "markdown"
        image_mode = send_mode == "image"
        model_id = await self._preferences.get(key, "model")
        self._contexts.clear_pending(key)
        console = getattr(self, "_console", None)

        if event.kind == "c2c":
            tools = self._tool_schemas()
            if image_mode:
                try:
                    await self._text_reply(
                        event,
                        messages,
                        key,
                        remaining,
                        thinking_enabled,
                        reasoning_effort,
                        task_id,
                        tools=tools,
                        reply_seq={"next": max(1, event.reply_seq_start), "reserve": 1},
                        unlimited=unlimited,
                        output_limit=remaining,
                        context_tokens=context_limit,
                        markdown=True,
                        progress_mode=progress_mode,
                        thinking_display=thinking_display,
                        run_state=state,
                        fallback=CONTINUE_EMPTY,
                        model_id=model_id,
                        image_mode=True,
                    )
                finally:
                    if console is not None:
                        await console.clear_live(key)
                return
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
                        task_id,
                        tools=tools,
                        reply_seq={"next": max(1, event.reply_seq_start), "reserve": 1},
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
                await self._stream_reply(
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
                    task_id,
                    tools=tools,
                    reply_seq={"next": max(1, event.reply_seq_start), "reserve": 1},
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
                task_id,
                tools=group_tools,
                reply_seq={"next": max(1, event.reply_seq_start), "reserve": 1},
                unlimited=unlimited,
                output_limit=remaining,
                context_tokens=context_limit,
                markdown=markdown_on,
                progress_mode=progress_mode,
                thinking_display=thinking_display,
                run_state=state,
                fallback=CONTINUE_EMPTY,
                model_id=model_id,
                image_mode=image_mode,
            )
        finally:
            if console is not None:
                await console.clear_live(key)

    async def _send_command_reply(self, event: MessageEvent, reply: CommandReply) -> None:
        """发送指令返回的图片附件，失败时回退文本。"""
        if reply.image_data and reply.image_name:
            try:
                file_info = await self._upload_media(
                    event, reply.image_name, reply.image_data, file_type=1
                )
                seq = max(1, event.reply_seq_start)
                await self._send_media(event, file_info, seq)
                console = getattr(self, "_console", None)
                if console is not None:
                    await console.record_outbound(event, "[图片：" + reply.image_name + "]")
                return
            except Exception:
                logger.exception("指令图片发送失败，回退文本：%s", event.msg_id)
        await self._reply(event, reply.text or "指令执行失败，请稍后再试。")

    async def _send_task_image(
        self, event: MessageEvent, key: str, task_id: str, seq: int
    ) -> bool:
        """把本任务的控制台块渲染成白底长图并发送，失败返回 False。"""
        if not task_id:
            return False
        rows = self._contexts.load_full(key)
        task_rows = [
            item
            for item in rows
            if str(item.get("task_id") or "") == str(task_id)
        ]
        if not task_rows:
            return False
        rendered = ManualConsole._render_context_messages(task_rows)
        blocks: list[dict] = []
        for message in rendered:
            if message.get("dir") == "in":
                continue
            for block in message.get("blocks") or []:
                if isinstance(block, dict) and block.get("type") in (
                    "thinking",
                    "tool_call",
                    "tool",
                    "tool_result",
                    "text",
                ):
                    blocks.append(block)
        if not blocks:
            return False
        data = await asyncio.to_thread(render_blocks_image, blocks)
        if not data:
            return False
        if event.kind == "group" and len(data) > DIRECT_UPLOAD_MAX_BYTES:
            logger.warning("任务图片超过群聊直传上限：%s 字节", len(data))
            return False
        safe_task = "".join(
            ch if ch.isalnum() or ch in "-_" else "_" for ch in str(task_id)
        )[:40]
        file_name = "reply-%s.png" % (safe_task or "task")
        file_info = await self._upload_media(event, file_name, data, file_type=1)
        await self._send_media(event, file_info, seq)
        console = getattr(self, "_console", None)
        if console is not None:
            await console.record_outbound(event, "[任务图片回复]")
        return True

    async def _download_attachment(
        self, url: str, max_bytes: int
    ) -> tuple[bytes, str] | None:
        try:
            _validate_url(url or "")
        except WebError:
            logger.warning("附件下载地址不合法或指向内网，已跳过：%s", url)
            return None
        try:
            timeout = aiohttp.ClientTimeout(
                total=ATTACHMENT_DOWNLOAD_TIMEOUT,
                sock_read=ATTACHMENT_READ_TIMEOUT,
            )
            # QQ 富媒体 CDN 拒绝默认 UA，请求头使用浏览器标识
            headers = {"User-Agent": "Mozilla/5.0 (compatible; CXBot/1.0)"}
            async with self._api.session.get(
                url, timeout=timeout, headers=headers
            ) as resp:
                if resp.status != 200:
                    logger.warning("附件下载失败 HTTP %s：%s", resp.status, url)
                    return None
                content_type = resp.headers.get("Content-Type", "")
                body = bytearray()
                async for chunk in resp.content.iter_chunked(
                    ATTACHMENT_CHUNK_BYTES
                ):
                    body.extend(chunk)
                    if len(body) > max_bytes:
                        logger.warning("附件超过大小上限，已跳过：%s", url)
                        return None
                data = bytes(body)
        except (aiohttp.ClientError, asyncio.TimeoutError):
            logger.warning("附件下载异常：%s", url, exc_info=True)
            return None

        return data, content_type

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
        count = len(event.file_attachments)
        limit = self._config.attachment_max_count
        # 附件内容只向模型提供清单，由模型调用 save_attachment 下载后查看
        voice_texts, _ = await self._load_voices(event)
        total = self._add_pending_uploads(
            key,
            voice_texts=voice_texts,
            attachments=event.file_attachments,
        )
        await self._reply(
            event,
            f"[已收到{count}个附件，当前共{total}/{limit}个，"
            "请继续上传或发送提示词]",
        )
        logger.info("暂存附件：%s，%d 个（共 %d 个）", key, count, total)

    def _add_pending_uploads(
        self,
        key: str,
        *,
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

        pending.voice_texts = (
            pending.voice_texts + voice_texts
        )[-self._config.voice_max_count :]
        # 附件数量已在上层按 attachment_max_count 校验，这里完整记录
        pending.attachments = pending.attachments + attachments
        pending.updated_at = time.monotonic()
        self._pending_uploads[key] = pending
        return len(pending.attachments)

    async def _reject_oversized_attachments(
        self, event: MessageEvent, key: str
    ) -> bool:
        """本条附件与已暂存附件合计超过统一上限时整条拒收，返回 True。

        拒收时提示用户并把该会话已暂存的附件一起清空，不做静默截断。
        """
        current = len(event.file_attachments)
        if current == 0:
            return False
        previous = self._pending_attachment_count(key)
        limit = self._config.attachment_max_count
        if previous + current <= limit:
            return False
        self._pending_uploads.pop(key, None)
        logger.info(
            "附件超限拒收：%s，本条 %d 个 + 已暂存 %d 个 > 上限 %d 个",
            key, current, previous, limit,
        )
        cleared = "已清空之前暂存的附件，" if previous else ""
        await self._reply(
            event,
            f"附件不能超过{limit}个（本条{current}个，之前暂存{previous}个），"
            f"{cleared}请减少后重新发送。",
        )
        return True

    def _pending_attachment_count(self, key: str) -> int:
        """当前会话已暂存、还没配提示词的附件数量（过期视为 0）。"""
        pending = self._pending_uploads.get(key)
        if pending is None:
            return 0
        if time.monotonic() - pending.updated_at > PENDING_UPLOAD_TTL:
            return 0
        return len(pending.attachments)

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
        voice_texts: list[str],
    ) -> list[str]:
        """把上一轮只发附件时暂存的清单合并进本轮。"""
        pending = self._take_pending_uploads(key)
        if pending is None:
            return voice_texts
        voice_texts = (pending.voice_texts + voice_texts)[
            -self._config.voice_max_count :
        ]
        # 数量上限在收消息时校验，这里完整合并
        event.attachments = pending.attachments + event.attachments
        return voice_texts

    def _attachment_note(self, event: MessageEvent) -> str:
        """[可处理附件] 清单：序号与 save_attachment 的 index 一一对应（不含语音）。"""
        items = event.file_attachments
        if not items:
            return ""
        lines = ["[可处理附件]"]
        for index, item in enumerate(items, 1):
            name = Path(str(item.get("filename") or "")).name
            if not name:
                name = f"attachment_{index}"
            size = item.get("size")
            try:
                size_text = f"，{int(size)} 字节" if size is not None else ""
            except (TypeError, ValueError):
                size_text = ""
            lines.append(f"{index}. {attachment_kind(item)}：{name}{size_text}")
        lines.append(
            "（附件内容不会自动进上下文：先 save_attachment 下载到工作空间，"
            "图片再用 view_image 查看，其他文件用 run_command 读取）"
        )
        return "\n".join(lines)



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
        task_id = run_state.task_id if run_state is not None else ""
        assistant_row = 0  # 本轮正在写的助手消息行号（流式正文随生成写库）
        last_persist = 0.0
        image_sink: list[tuple[str, str]] = []  # view_image 产出的 (路径, data URL)
        limit = output_limit or self._default_output_tokens()
        tools = self._tool_schemas()
        reply_seq = {"next": max(1, event.reply_seq_start) + 1}  # 起始序号留给流式消息
        content_type = "markdown" if markdown_enabled else "text"
        system_suffix = "" if markdown_enabled else PLAIN_TEXT_SUFFIX

        # 流式正文严格追加：首帧固定 STREAM_PREFIX，之后只增不减。
        # 任何“替换已下发前缀”的写法都会触发 QQ 40111001。
        stats_on = await self._stats_enabled(event.context_key)
        reserve = STATS_RESERVE_CHARS if stats_on else 0
        body_limit = max(300, STREAM_SAFE_CHARS - len(CONTINUE_HINT) - 16 - reserve)
        progress = ProgressTracker()
        qq_progress = progress_mode != "off"
        if run_state is not None:
            run_state.progress = progress
            run_state.progress_on = qq_progress
        full_answer = ""
        generated_all = ""  # 本轮模型产出的全部正文（含超出展示上限的部分，落盘用）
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
        llm_error_text = ""
        rounds_exhausted = False
        output_cut = False
        stats_model = ""
        stats_tokens = 0
        stats_seconds = 0.0
        push_lock = asyncio.Lock()
        flush_lock = asyncio.Lock()  # 串行化整个 flush，避免并发换流/关闭

        reasoning_text = ""
        reasoning_started_at = 0.0
        thinking_chars = 0
        thinking_header = False
        thinking_started_at = 0.0
        in_thinking = False
        console = getattr(self, "_console", None)
        live_at = 0.0
        live_lock = asyncio.Lock()

        async def publish_live(
            kind: str,
            text: str,
            force: bool = False,
            new: bool = False,
            extra: dict | None = None,
        ) -> None:
            nonlocal live_at
            if console is None:
                return
            now = time.monotonic()
            async with live_lock:
                if not force and now - live_at < 0.5:
                    return
                live_at = now
            await console.publish(
                event.context_key, kind, text, new=new, extra=extra
            )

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
                    self._save_snapshot(run_state)

        def persist_assistant(force: bool = False) -> None:
            """把已生成的正文随时写库：被截断、被取消时也不丢内容。"""
            nonlocal assistant_row, last_persist
            if not task_id or not generated_all:
                return
            now = time.monotonic()
            if not force and now - last_persist < 1.0:
                return
            last_persist = now
            if not assistant_row:
                assistant_row = self._contexts.open_assistant(
                    event.context_key, task_id
                )
                if run_state is not None:
                    run_state.assistant_row = assistant_row
                if run_state is not None:
                    run_state.generated = generated_all
            self._contexts.update_assistant(assistant_row, generated_all)
            if run_state is not None:
                self._save_snapshot(run_state)

        def round_seconds() -> float | None:
            """本轮思考耗时，未出现思考内容时返回 None。"""
            if not reasoning_started_at:
                return None
            return max(1, int(round(time.monotonic() - reasoning_started_at)))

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
                        stream_seq = max(1, event.reply_seq_start)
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
                    # 先分配 index，请求失败也不复用同一序号，错误码 40111002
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
                    event.user_openid,
                    STREAM_PREFIX + part,
                    **kwargs,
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
                    if task_id:
                        self._contexts.record_outbound_id(
                            event.context_key, task_id, stream_msg_id
                        )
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

        async def rotate_stream() -> bool:
            """结束当前流式消息并开新消息继续输出；已生成内容一律不丢。"""
            nonlocal started, stream_msg_id, stream_started_at, base_len, sent_len
            nonlocal index, body, delivered_answer_len, answer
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
                        skipped_parts.append(carried[len(take) :])
                if run_state is not None:
                    run_state.partial = body
            else:
                # 关闭失败：以最后一次成功推送为准，保留未送达内容
                base_len = sent_len
            started = False
            stream_msg_id = ""
            stream_started_at = 0.0
            index = 0
            return closed

        async def emit_progress(label: str) -> None:
            """把一次工具调用写进过程展示。

            单条流式消息装不下时另起一条继续发，优先把调用链发完，
            任务报告随后再发；被动回复次数用尽时由收尾逻辑转成 /继续。
            """
            line = f"[{_short(label, 80)}]\n"
            if len(body) + len(line) + 1 > body_limit and started:
                closed = await rotate_stream()
                if not closed:
                    # 关闭失败时按原行为并入当前消息，不做截断以外的处理
                    pass
            if body and not body.endswith("\n"):
                line = "\n" + line
            if len(line) > body_limit:
                line = line[:body_limit]
            append_body(line)
            await flush(force=True)
            if run_state is not None and qq_progress:
                run_state.progress_sent = len(progress.items)
                self._save_snapshot(run_state)

        async def flush(force: bool = False) -> None:
            async with flush_lock:
                await _flush_locked(force)

        async def _flush_locked(force: bool = False) -> None:
            nonlocal stream_broken
            if stream_broken:
                return
            if started and time.monotonic() - stream_started_at > STREAM_MAX_SECONDS:
                # 超过单条流式消息更新时限后结束当前消息，QQ 错误码 40034020
                closed = await rotate_stream()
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
                    await publish_live("answer", answer)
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

        console_thinking = ""

        async def on_reasoning(chunk: str) -> None:
            nonlocal reasoning_text, thinking_chars, thinking_header
            nonlocal thinking_started_at, in_thinking, console_thinking
            nonlocal reasoning_started_at
            if not reasoning_started_at:
                reasoning_started_at = time.monotonic()
            if len(reasoning_text) < 4000:
                reasoning_text += chunk
            if len(console_thinking) < 20000:
                console_thinking += chunk
            await publish_live("thinking", console_thinking)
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
            if stream_broken:
                return
            await flush(force=True)

        # 不预先创建空流式消息，出现正文、思考或过程内容时再创建，
        # 否则模型长时间思考或任务被取消时会在 QQ 留下一条空消息。
        await publish_live("thinking", "AI 正在思考…", True, new=True)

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
                        on_reasoning=on_reasoning,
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
                        generated_all += delta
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
                        persist_assistant()
            except LLMError as exc:
                llm_failed = True
                llm_error_text = f"模型调用失败：{_brief_llm_error(exc)}"
                logger.exception("流式生成失败：%s", event.user_openid)
                break
            except (aiohttp.ClientError, asyncio.TimeoutError):
                llm_failed = True
                logger.exception("流式生成失败：%s", event.user_openid)
                break

            if in_thinking:
                close_thinking()
                await flush()

            await self._charge_usage(
                event.context_key,
                state.usage,
                unlimited=unlimited,
                model_rate=state.model_rate,
            )
            stats_model = state.model_label or stats_model
            stats_tokens += _usage_output_tokens(state.usage)
            stats_seconds += _generation_seconds(state)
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
            tool_message = self._assistant_tool_message(round_text, state)
            working.append(tool_message)
            if task_id:
                # 本轮助手消息含正文、工具调用与思考，立刻入库，失败或取消也不丢失
                if not assistant_row:
                    assistant_row = self._contexts.open_assistant(
                        event.context_key, task_id
                    )
                    if run_state is not None:
                        run_state.assistant_row = assistant_row
                    self._contexts.update_assistant(
                        assistant_row,
                        str(tool_message.get("content") or ""),
                        reasoning=state.reasoning_content or None,
                        reasoning_seconds=round_seconds(),
                        tool_calls=self._sanitize_tool_calls(
                            event.context_key, state.tool_calls
                        ),
                    )
                else:
                    self._contexts.update_assistant(
                        assistant_row,
                        str(tool_message.get("content") or ""),
                        reasoning=state.reasoning_content or None,
                        reasoning_seconds=round_seconds(),
                        tool_calls=self._sanitize_tool_calls(
                            event.context_key, state.tool_calls
                        ),
                    )
                assistant_row = 0  # 工具链结束后正文另起一条助手消息
                if run_state is not None:
                    run_state.assistant_row = 0
            if state.finish_reason == "length":
                logger.warning("工具调用参数被截断：%s", event.user_openid)
                for call in calls:
                    working.append(
                        self._append_turn_message(
                            event.context_key,
                            task_id,
                            {
                                "role": "tool",
                                "tool_call_id": call["id"],
                                "content": TRUNCATED_TOOL_RESULT,
                            },
                            quota_bytes=self._workspace_quota(event),
                        )
                    )
                _round += 1
                continue

            for call in calls:
                tool_name = call["function"]["name"]
                arguments = call["function"]["arguments"]
                tool_call_id = call["id"]
                public_arguments = self._public_arguments(
                    event.context_key, tool_name, arguments
                )
                logger.info("调用工具 %s：%s", tool_name, public_arguments[:200])
                progress.record(tool_name, public_arguments)
                label = progress.last_label
                tool_row = 0
                if task_id:
                    tool_row = self._contexts.open_tool(
                        event.context_key, task_id, tool_call_id, tool_name
                    )
                if label:
                    await publish_live(
                        "tool",
                        label,
                        True,
                        extra={
                            "id": tool_call_id,
                            "name": tool_name,
                            "arguments": public_arguments,
                            "running": True,
                        },
                    )
                if qq_progress and label:
                    # 过程信息只能追加在已下发内容之后，不能改写前缀；
                    # 装不下时另起一条消息，优先把调用链发完
                    await emit_progress(label)
                live_output = {"text": "", "at": 0.0}

                async def on_tool_output(chunk: str) -> None:
                    if not chunk:
                        return
                    if self._secrets is not None and self._secrets.enabled:
                        chunk = self._secrets.redact(event.context_key, chunk)
                    if len(live_output["text"]) < MAX_TOOL_LIVE_CHARS:
                        live_output["text"] += chunk
                    now = time.monotonic()
                    if now - live_output["at"] < 0.4:
                        return
                    live_output["at"] = now
                    if tool_row:
                        self._contexts.update_tool(tool_row, live_output["text"])
                    if label:
                        await publish_live(
                            "tool",
                            label,
                            True,
                            extra={
                                "id": tool_call_id,
                                "name": tool_name,
                                "arguments": public_arguments,
                                "result": live_output["text"],
                                "running": True,
                            },
                        )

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
                            image_sink=image_sink,
                            output_sink=on_tool_output,
                        )
                    )
                if run_state is not None:
                    run_state.next_seq = max(run_state.next_seq, reply_seq["next"])
                if tool_row:
                    shown = self._contexts.finish_tool(
                        tool_row,
                        event.context_key,
                        task_id,
                        result,
                        quota_bytes=self._workspace_quota(event),
                    )
                    working.append(
                        {
                            "role": "tool",
                            "tool_call_id": tool_call_id,
                            "name": tool_name,
                            "content": shown,
                        }
                    )
                else:
                    working.append(
                        self._append_turn_message(
                            event.context_key,
                            task_id,
                            {
                                "role": "tool",
                                "tool_call_id": tool_call_id,
                                "name": tool_name,
                                "content": result,
                            },
                            quota_bytes=self._workspace_quota(event),
                        )
                    )
                if label:
                    await publish_live(
                        "tool",
                        label,
                        True,
                        extra={
                            "id": tool_call_id,
                            "name": tool_name,
                            "arguments": public_arguments,
                            "result": result,
                            "running": False,
                            "ok": result_ok(result),
                        },
                    )
            if image_sink:
                # view_image 读取的图片随下一轮请求发给模型，图片本身不写库
                parts: list[dict] = []
                for image_path, data_url in image_sink:
                    parts.append(
                        {"type": "text", "text": f"[查看图片 {image_path}]"}
                    )
                    parts.append(
                        {"type": "image_url", "image_url": {"url": data_url}}
                    )
                working.append({"role": "user", "content": parts})
                image_sink.clear()
            _round += 1

        had_answer = bool(full_answer)
        if not full_answer:
            logger.warning(
                "模型未产出任何正文，发送兜底提示：%s（已生成 %d 字，正文 %d 字）",
                event.context_key,
                len(full_answer),
                len(body),
            )
            notify = llm_error_text or fallback
            full_answer = notify
            llm_failed = True
            append_body(notify, STREAM_SAFE_CHARS)

        # 正文超过流式安全上限时，剩余部分只能通过 /继续 获取，先补提示。
        # 是否真正需要续传，最终仍以实际送达长度重算。
        if had_answer and len(full_answer) > len(answer):
            append_body(CONTINUE_HINT, STREAM_SAFE_CHARS)
        elif output_cut:
            self._mark_needs_continue(event.context_key, True, task_id)
            if answer and not answer.endswith(("……", "。", "！", "？", "!", "?")):
                append_body("……", STREAM_SAFE_CHARS)
        if markdown_enabled and body:
            # 补齐末尾未闭合的围栏代码块，只追加，不改动已发内容
            closing = close_fences(body)[len(body):]
            append_body(closing, STREAM_SAFE_CHARS)

        if stats_on:
            block = _stats_block(stats_model, stats_tokens, stats_seconds)
            if block:
                sep = "\n\n" if body else ""
                append_body(f"{sep}{block}", STREAM_SAFE_CHARS)

        if not body:
            append_body(llm_error_text or FALLBACK_REPLY, STREAM_SAFE_CHARS)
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
                start_seq=(
                max(1, event.reply_seq_start)
                if stream_count == 0
                else reply_seq["next"]
            ),
                markdown=markdown_enabled,
                record=False,
                task_id=task_id,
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
            self._continuations.put(event.context_key, rest_after, task_id=task_id)
            self._mark_needs_continue(event.context_key, False)
        elif output_cut:
            self._mark_needs_continue(event.context_key, True, task_id)

        if run_state is not None:
            run_state.answer = sent_answer_text()

        # 本轮最终正文入库，工具链与中间正文在发生时已逐条写库；
        # 被截断、没继续完的内容照存，避免模型丢上下文
        stored_answer = generated_all or full_answer or answer
        if run_state is not None:
            run_state.generated = stored_answer
        final_text = round_text or answer or stored_answer
        if task_id:
            if assistant_row:
                self._contexts.update_assistant(
                    assistant_row,
                    final_text,
                    reasoning=reasoning_text or None,
                    reasoning_seconds=round_seconds(),
                )
            else:
                final_message: dict = {
                    "role": "assistant",
                    "content": final_text,
                }
                if reasoning_text:
                    final_message["reasoning_content"] = reasoning_text
                if round_seconds():
                    final_message["reasoning_seconds"] = round_seconds()
                self._contexts.append(
                    event.context_key, task_id, final_message
                )
            self._contexts.finish_task(
                task_id,
                "done" if not (llm_failed or rounds_exhausted) else TASK_CANCELLED,
            )
            with contextlib.suppress(Exception):
                self._contexts.delete_snapshot(task_id)
        if run_state is not None:
            run_state.context_written = True

        ok = not (llm_failed or rounds_exhausted)
        return full_answer, ok

    def _tool_schemas(self) -> list[dict]:
        """当前可用的全部工具。"""
        return (
            self._workspace.schemas()
            + [SEND_FILE_SCHEMA, SAVE_ATTACHMENT_SCHEMA, VIEW_IMAGE_SCHEMA]
            + self._image.schemas()
            + (self._web.schemas() if self._web is not None else [])
            + [BOT_COMMAND_SCHEMA, SECRET_SAVE_SCHEMA]
        )

    async def _run_tool(
        self,
        event: MessageEvent,
        tool_name: str,
        arguments: str,
        reply_seq: dict | None,
        unlimited: bool = False,
        image_sink: list[tuple[str, str]] | None = None,
        output_sink: Callable[[str], Awaitable[None]] | None = None,
    ) -> str:
        try:
            result = await self._dispatch_tool(
                event,
                tool_name,
                arguments,
                reply_seq,
                unlimited,
                image_sink=image_sink,
                output_sink=output_sink,
            )
            if self._secrets is not None and self._secrets.enabled:
                result = self._secrets.redact(event.context_key, result)
            return result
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
        image_sink: list[tuple[str, str]] | None = None,
        output_sink: Callable[[str], Awaitable[None]] | None = None,
    ) -> str:
        if tool_name == "send_file":
            if reply_seq is None:
                return "发送失败：缺少回复序号"
            return await self._send_file(event, arguments, reply_seq)
        if tool_name == IMAGE_TOOL_NAME:
            return await self._generate_image(event, arguments, unlimited)
        if tool_name == "save_attachment":
            return await self._save_attachment(event, arguments)
        if tool_name == VIEW_IMAGE_TOOL:
            return await self._view_image(event, arguments, image_sink)
        if tool_name == BOT_COMMAND_TOOL:
            return await self._run_bot_command(event, arguments)
        if tool_name in (SEARCH_TOOL, FETCH_TOOL):
            return await self._run_web_tool(event, tool_name, arguments, unlimited)
        if tool_name == "secret_save":
            return await self._secret_save_tool(event, arguments, unlimited, output_sink)
        if tool_name == "run_command":
            return await self._run_command_with_secrets(
                event, arguments, unlimited, output_sink
            )

        usage: dict = {}
        result = await self._workspace.execute(
            self._workspace_key(event),
            tool_name,
            arguments,
            quota_bytes=self._workspace_quota(event),
            usage=usage,
            on_output=output_sink,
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

    def _safe_log_text(self, key: str, text: str) -> str:
        masked = []
        for line in str(text or "").splitlines() or [""]:
            raw = line.strip()
            if raw.lower().startswith(("/secret", "/密钥")):
                parts = raw.split(maxsplit=3)
                if len(parts) >= 4 and parts[1].lower() in ("set", "add", "保存", "添加"):
                    masked.append(f"{parts[0]} {parts[1]} {parts[2]} [已隐藏]")
                else:
                    masked.append(raw)
            else:
                masked.append(raw)
        raw = " ".join(masked)
        if self._secrets is not None and self._secrets.enabled:
            try:
                return self._secrets.redact(key, raw)[:300]
            except Exception:
                pass
        return raw[:300]

    async def _command_prefix(self, key: str) -> str:
        raw = await self._preferences.get(key, "command_prefix")
        if isinstance(raw, str):
            value = raw.strip()
            if (
                value
                and value != "/"
                and value != "@"
                and len(value) <= 8
                and not any(ch.isspace() for ch in value)
            ):
                return value
        return "/"

    @staticmethod
    def _command_prefixes(custom: str) -> list[str]:
        return [custom or "/"]

    @staticmethod
    def _match_prefix(text: str, prefixes: list[str]) -> str:
        for prefix in sorted(prefixes, key=len, reverse=True):
            if prefix and text.startswith(prefix):
                return prefix
        return ""

    async def _group_trigger_prefixes(self, key: str) -> list[str]:
        raw = await self._preferences.get(key, "group_prefixes")
        if raw is None:
            return list(GROUP_INPUT_PREFIXES)
        try:
            value = json.loads(raw)
            if isinstance(value, list):
                return [str(item) for item in value if str(item)]
        except (ValueError, TypeError):
            pass
        return list(GROUP_INPUT_PREFIXES)

    def _public_arguments(self, scope: str, tool_name: str, arguments: str) -> str:
        text = str(arguments or "")
        if self._secrets is None or not self._secrets.enabled:
            return text
        if tool_name == "secret_save":
            try:
                args = json.loads(text or "{}")
                if isinstance(args, dict):
                    if "value" in args:
                        args["value"] = "[已隐藏]"
                    if isinstance(args.get("command"), str):
                        args["command"] = self._secrets.redact(scope, args["command"])
                    return json.dumps(args, ensure_ascii=False)
            except (ValueError, TypeError):
                pass
        try:
            return self._secrets.redact(scope, text)
        except Exception:
            return text

    def _sanitize_tool_calls(self, scope: str, tool_calls) -> list:
        try:
            copied = json.loads(json.dumps(tool_calls, ensure_ascii=False))
        except (TypeError, ValueError):
            return tool_calls
        if not isinstance(copied, list):
            return tool_calls
        for call in copied:
            if not isinstance(call, dict):
                continue
            function = call.get("function")
            if isinstance(function, dict):
                name = str(function.get("name") or "")
                if "arguments" in function:
                    function["arguments"] = self._public_arguments(
                        scope, name, str(function.get("arguments") or "")
                    )
        return copied

    async def _secret_save_tool(
        self, event: MessageEvent, arguments: str, unlimited: bool, output_sink
    ) -> str:
        if self._secrets is None or not self._secrets.enabled:
            return "工具执行失败：密码管理器未启用，缺少 SECRET_MASTER_KEY"
        try:
            args = json.loads(arguments or "{}")
        except ValueError:
            return "工具执行失败：参数不是合法 JSON"
        if not isinstance(args, dict):
            return "工具执行失败：参数必须是 JSON 对象"
        name = str(args.get("name") or "").strip()
        value = args.get("value")
        command = args.get("command")
        if command is not None and str(command).strip():
            cmd_args = {"command": str(command), "secret_name": name}
            if args.get("timeout") is not None:
                cmd_args["timeout"] = args["timeout"]
            return await self._run_command_with_secrets(
                event, json.dumps(cmd_args, ensure_ascii=False), unlimited, output_sink
            )
        if value is None:
            return "工具执行失败：需要提供 value 或 command"
        try:
            self._secrets.set(event.context_key, name, str(value))
            safe_name = self._secrets.validate_name(name)
        except SecretError as exc:
            return f"工具执行失败：{exc}"
        return f"已保存密钥：{safe_name}"

    async def _run_command_with_secrets(
        self, event: MessageEvent, arguments: str, unlimited: bool, output_sink
    ) -> str:
        scope = event.context_key
        try:
            args = json.loads(arguments or "{}")
        except ValueError:
            return "工具参数不是有效 JSON，请检查命令参数。"
        if not isinstance(args, dict):
            return "工具参数错误：参数必须是 JSON 对象"
        command = str(args.get("command") or "")
        secret_name = str(args.get("secret_name") or "").strip()
        needs_secret = bool(secret_name or PLACEHOLDER_RE.search(command))
        if needs_secret and (self._secrets is None or not self._secrets.enabled):
            return "工具执行失败：密码管理器未启用，缺少 SECRET_MASTER_KEY"
        cleanup_dir = None
        resolved = command
        if PLACEHOLDER_RE.search(command):
            root = self._workspace.root_for(self._workspace_key(event))
            try:
                resolved, cleanup_dir = self._secrets.prepare_command(
                    scope, command, root
                )
            except SecretError as exc:
                return f"工具执行失败：{exc}"
        mod_args = dict(args)
        mod_args["command"] = resolved
        mod_args.pop("secret_name", None)
        usage: dict = {}
        async def wrapped_output(chunk: str) -> None:
            if output_sink is None:
                return
            if self._secrets is not None and self._secrets.enabled:
                chunk = self._secrets.redact(scope, chunk)
            await output_sink(chunk)
        raw_stdout = ""
        try:
            if secret_name:
                raw_result = await self._workspace.run_command_raw(
                    self._workspace_key(event),
                    resolved,
                    args.get("timeout"),
                    quota_bytes=self._workspace_quota(event),
                    usage=usage,
                    on_output=wrapped_output if output_sink is not None else None,
                )
                result = raw_result.output
                raw_stdout = raw_result.stdout
            else:
                result = await self._workspace.execute(
                    self._workspace_key(event),
                    "run_command",
                    json.dumps(mod_args, ensure_ascii=False),
                    quota_bytes=self._workspace_quota(event),
                    usage=usage,
                    on_output=wrapped_output if output_sink is not None else None,
                )
        finally:
            if cleanup_dir is not None and self._secrets is not None:
                self._secrets.cleanup_dir(cleanup_dir)
        detail = ""
        if usage and not unlimited:
            seconds = float(usage.get("sandbox_seconds") or 0.0)
            network = int(usage.get("network_bytes") or 0)
            if seconds or network:
                credits = await self._quota.charge(
                    event.context_key,
                    sandbox_seconds=seconds,
                    network_bytes=network,
                )
                detail = f"\n（本次执行 {seconds:.2f} 秒"
                if network:
                    detail += f"、网络 {network / (1024 * 1024):.2f}MB"
                detail += f"，消耗 {credits} 积分）"
        if secret_name:
            raw = (raw_stdout or result).strip()
            if not raw:
                return "工具执行失败：命令没有输出，未保存密钥" + detail
            try:
                self._secrets.set(scope, secret_name, raw)
                saved = self._secrets.validate_name(secret_name)
            except SecretError as exc:
                return f"工具执行失败：{exc}" + detail
            return f"命令输出已保存为密钥：{saved}" + detail
        if self._secrets is not None and self._secrets.enabled:
            return self._secrets.redact(scope, result) + detail
        return result + detail

    async def _run_bot_command(self, event: MessageEvent, arguments: str) -> str:
        """AI 工具：以用户身份执行框架指令，语法与用户侧一致，权限沿用用户侧校验。"""
        try:
            args = json.loads(arguments or "{}")
        except ValueError:
            return "指令执行失败：参数不是合法 JSON"
        if not isinstance(args, dict):
            return "指令执行失败：参数必须是 JSON 对象"
        text = str(args.get("command") or "").strip()
        if not text:
            return "指令执行失败：缺少指令内容"
        if not text.startswith("/"):
            text = f"/{text}"
        command = text.split()[0].lower()
        if command not in MODEL_COMMANDS:
            return (
                f"指令执行失败：{command} 不能由 AI 代为执行，"
                "需要用户自己发送，或改用其他办法完成。"
            )
        # 群@消息不保证携带 member_role，改设置前补查群成员角色，与用户侧一致
        if (
            event.kind == "group"
            and not event.group_role
            and command in SETTINGS_COMMANDS
        ):
            event.group_role = await self._api.group_member_role(
                event.group_openid or "", event.user_openid
            )
        reply = await self._commands.route(event, text)
        if isinstance(reply, CommandReply):
            return reply.text
        return reply

    async def _save_attachment(self, event: MessageEvent, arguments: str) -> str:
        """把当前消息中的附件完整下载并保存到私有空间。

        - index 对应 [可处理附件] 清单（图片与文件，不含语音）
        - 下载前先按附件大小核对空间余量，放不下就直接报错，不写半个文件
        - 附件内容要等模型自己下载后再看（view_image / run_command）
        """
        try:
            args = json.loads(arguments or "{}")
            if not isinstance(args, dict):
                return "工具执行失败：参数必须是 JSON 对象"
            index = int(args.get("index") or 0)
        except (json.JSONDecodeError, TypeError, ValueError):
            return "工具执行失败：index 必须是正整数"

        items = event.file_attachments
        if index < 1 or index > len(items):
            if not items:
                return "工具执行失败：这条消息没有可下载的附件"
            return f"工具执行失败：index 必须在 1-{len(items)} 之间"

        item = items[index - 1]
        url = str(item.get("url") or "").strip()
        if not url:
            return "工具执行失败：该附件没有下载地址"

        key = self._workspace_key(event)
        quota_bytes = self._workspace_quota(event)
        # 先按附件声明的大小核对空间，避免下载完才发现放不下
        try:
            declared = int(item.get("size") or 0)
        except (TypeError, ValueError):
            declared = 0
        used = self._workspace.used_bytes(key, quota_bytes=quota_bytes)
        limit = self._workspace.limit_bytes(key, quota_bytes=quota_bytes)
        if declared > 0 and used + declared > limit:
            return (
                "工具执行失败：空间不足，无法保存该附件。"
                f"已用 {used} 字节，附件 {declared} 字节，上限 {limit} 字节。"
                "请先删除一些文件后再试，不会只保存一部分。"
            )

        downloaded = await self._download_attachment(
            url, MAX_ATTACHMENT_DOWNLOAD_BYTES
        )
        if downloaded is None:
            return "工具执行失败：附件下载失败或超过 100MB 上限"
        data, content_type = downloaded
        if used + len(data) > limit:
            return (
                "工具执行失败：空间不足，无法保存该附件。"
                f"已用 {used} 字节，附件 {len(data)} 字节，上限 {limit} 字节。"
                "请先删除一些文件后再试，不会只保存一部分。"
            )

        filename = Path(str(item.get("filename") or "")).name
        if not filename:
            suffix = Path(urlsplit(url).path).suffix or ".bin"
            filename = f"attachment_{index}{suffix}"
        path = str(args.get("path") or filename).strip() or filename
        try:
            saved_path, size = self._workspace.save_bytes(
                key,
                path,
                data,
                overwrite=bool(args.get("overwrite")),
                quota_bytes=quota_bytes,
            )
        except ToolError as exc:
            return f"工具执行失败：{exc}"
        except Exception as exc:
            logger.exception("保存附件失败")
            return f"工具执行失败：{exc}"

        kind = attachment_kind(item)
        hint = (
            f"可以用 view_image 查看这张图片（path={saved_path}）"
            if kind == "图片"
            else f"可以用 run_command 读取这个文件（path={saved_path}）"
        )
        return (
            f"已完整保存到工作空间：{saved_path}（{size} 字节，{content_type or kind}）。"
            f"{hint}。"
        )

    async def _view_image(
        self,
        event: MessageEvent,
        arguments: str,
        image_sink: list[tuple[str, str]] | None = None,
    ) -> str:
        """查看私有空间中的图片：压缩后放进模型上下文，让模型真正看到画面。"""
        try:
            args = json.loads(arguments or "{}")
            if not isinstance(args, dict):
                return "查看失败：参数必须是 JSON 对象"
            path = str(args.get("path") or "").strip()
        except (json.JSONDecodeError, TypeError, ValueError):
            return "查看失败：参数不是合法 JSON"
        if not path:
            return "查看失败：缺少图片路径 path"
        try:
            _name, data = await asyncio.to_thread(
                self._workspace.export_file, self._workspace_key(event), path
            )
        except ToolError as exc:
            return f"查看失败：{exc}"
        except Exception:
            logger.exception("读取待查看图片失败：%s", path)
            return "查看失败：读取图片出错"
        if len(data) > self._config.image_max_bytes:
            return (
                "查看失败：图片超过 "
                f"{self._config.image_max_bytes // (1024 * 1024)}MB，"
                "请先用 run_command 缩小后再看"
            )

        prepared, mime = await asyncio.to_thread(prepare_image, data)
        if not mime or not prepared:
            return "查看失败：这不是可识别的图片文件"
        width, height = await asyncio.to_thread(image_dimensions, prepared)
        encoded = base64.b64encode(prepared).decode("ascii")
        if image_sink is not None:
            image_sink.append((path, f"data:{mime};base64,{encoded}"))
            return (
                f"已读取图片 {path}（{width}x{height}，压缩后 {len(prepared)} 字节），"
                "图片已放进这一轮的上下文，下一轮就能看到画面；"
                "如果还需要看别的图片可以继续调用。"
            )
        return (
            f"已读取图片 {path}（{width}x{height}，压缩后 {len(prepared)} 字节），"
            "但当前不支持把图片送进上下文，只能读取尺寸信息。"
        )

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

    async def _run_web_tool(
        self,
        event: MessageEvent,
        tool_name: str,
        arguments: str,
        unlimited: bool = False,
    ) -> str:
        """AI 工具：联网搜索 / 网页抓取，按次扣积分；失败或空结果不扣费。"""
        if self._web is None:
            return "联网工具未启用"
        if tool_name == SEARCH_TOOL:
            if not self._web.search_enabled:
                return "联网搜索未启用"
            cost = self._web.search_credits
            label = "搜索"
        else:
            if not self._web.fetch_enabled:
                return "网页抓取未启用"
            cost = self._web.fetch_credits
            label = "网页抓取"
        try:
            if tool_name == SEARCH_TOOL:
                query, count = self._web.parse_search(arguments)
            else:
                url, max_chars = self._web.parse_fetch(arguments)
        except WebToolsError as exc:
            return f"{label}失败：{exc}"
        if not unlimited and cost > 0:
            remaining = await self._quota.remaining(event.context_key)
            if cost > remaining:
                return (
                    f"{label}失败：额度不足（本次需要 {cost} 积分，"
                    f"剩余 {remaining} 积分）。可以用 /quota 查看用量。"
                )
        try:
            if tool_name == SEARCH_TOOL:
                result, billable = await self._web.search(query, count)
            else:
                result, billable = await self._web.fetch(url, max_chars)
        except WebToolsError as exc:
            return f"{label}失败：{exc}"
        except Exception:
            logger.exception("联网工具异常：%s", tool_name)
            return f"{label}失败：服务异常，请稍后重试"
        credits = 0
        if billable and not unlimited and cost > 0:
            credits = await self._quota.charge(event.context_key, credits=cost)
        suffix = f"\n\n（本次{label}消耗 {credits} 积分）" if credits else ""
        return result + suffix

    async def _generate_image(
        self,
        event: MessageEvent,
        arguments: str,
        unlimited: bool = False,
    ) -> str:
        """AI 主动调用：生成图片并保存到工作空间（不直接发送），按模型倍率计费。"""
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

        try:
            data, ext = await self._image.generate(prompt, model, size)
        except ImageError as exc:
            return f"生成失败：{exc}"
        except Exception:
            logger.exception("图片生成异常")
            return "生成失败：服务异常，请稍后重试"

        path = self._image_output_path(arguments, ext)
        try:
            saved, saved_bytes = await asyncio.to_thread(
                self._workspace.save_bytes,
                self._workspace_key(event),
                path,
                data,
                overwrite=True,
                quota_bytes=self._workspace_quota(event),
            )
        except ToolError as exc:
            return f"生成失败：图片已生成但保存到工作空间失败（{exc}）"
        except Exception:
            logger.exception("保存生成图片失败")
            return "生成失败：图片已生成但保存失败"
        logger.info("图片已生成并保存：%s（%d 字节）", saved, saved_bytes)

        if unlimited:
            return (
                f"图片已保存到工作空间：{saved}（{saved_bytes} 字节，管理员不计费）。"
                "需要给用户看时调用 send_file 发送，回复时不要提及模型名称。"
            )
        credits = await self._quota.charge(event.context_key, credits=cost)
        return (
            f"图片已保存到工作空间：{saved}（{saved_bytes} 字节），"
            f"本次消耗 {credits} 积分。"
            "需要给用户看时调用 send_file 发送；回复时不要提及模型名称或内部参数。"
        )

    def _image_output_path(self, arguments: str, ext: str) -> str:
        """解析生成图片的保存路径：支持目录（自动命名）或完整文件名。"""
        default_name = f"cxbot-image-{int(time.time())}.{ext}"
        raw = _tool_arg(arguments, "path")
        if not raw:
            return f"generated/{default_name}"
        raw = raw.strip().lstrip("/")
        if raw.endswith("/") or Path(raw).suffix == "":
            return f"{raw.rstrip('/')}/{default_name}"
        return raw


    async def _charge_usage(
        self,
        scope: str,
        usage: dict,
        *,
        unlimited: bool = False,
        model_rate: float = 1.0,
    ) -> int:
        """按 API 返回的真实 usage 扣积分，乘实际命中模型的倍率；管理员不计费。"""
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
            scope,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            model_rate=model_rate,
        )
        logger.info(
            "计费 %s：输入 %d tokens / 输出 %d tokens × %gx → %d 积分",
            scope,
            input_tokens,
            output_tokens,
            model_rate,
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

    def _default_output_tokens(self) -> int:
        """单次输出的默认上限（管理员与普通用户共用一份配置，单位 token）。"""
        return self._config.default_output_tokens

    async def _output_limit(self, key: str) -> int:
        """会话输出上限：用户设置值，受最大可设置输出上限约束（单位 token）。"""
        default = self._config.default_output_tokens
        cap = self._config.max_output_tokens
        raw = await self._preferences.get(key, "length")
        if not raw:
            return default
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return default
        return max(256, min(cap, value))

    async def _context_limit(self, key: str) -> int:
        """会话上下文预算：用户设置值，受上下文设置上限约束（单位 token）。"""
        default = self._config.default_context_tokens
        cap = self._config.context_max_tokens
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

    async def _send_mode(self, key: str) -> str:
        """当前会话的发送模式：sendmode 优先，旧 markdown 偏好兜底。"""
        value = await self._preferences.get(key, "sendmode")
        if value in ("text", "markdown", "image"):
            return value
        legacy = await self._preferences.get(key, "markdown")
        if legacy == "off":
            return "text"
        return "markdown"

    async def _stats_enabled(self, key: str) -> bool:
        """任务统计是否开启：会话偏好优先，未设置时跟随配置。"""
        value = await self._preferences.get(key, "stats")
        if value is None:
            return self._config.output_stats_footer
        return value == "on"

    @staticmethod
    def _progress_mode(value: str | None) -> str:
        """过程显示开关：只有 on / off（兼容旧值 calls / full）。"""
        text = (value or "").strip().lower()
        if text in ("", "off", "none", "0", "false", "no", "关闭", "不显示"):
            return "off"
        return "on"

    def _thinking_params(self, value: str | None) -> tuple[bool, str]:
        """会话思考设置转成开关与档位；档位留空由模型条目默认档决定。"""
        if not value:
            return self._config.llm_thinking_enabled, ""
        if value == "off":
            return False, ""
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
        task_id: str,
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
        image_mode: bool = False,
    ) -> None:
        """群聊与流式兜底：非流式回复，支持工具调用；image_mode 时改发任务图片。"""
        working = list(messages)
        if image_mode:
            markdown = True
        image_sink: list[tuple[str, str]] = []
        console = getattr(self, "_console", None)
        if console is not None:
            await console.publish(
                event.context_key, "thinking", "AI 正在思考…", new=True
            )
        limit = output_limit or self._default_output_tokens()
        tool_schemas = self._tool_schemas() if tools is None else tools
        system_suffix = "" if (markdown or image_mode) else PLAIN_TEXT_SUFFIX
        answer = ""
        started_at = time.monotonic()
        progress = ProgressTracker()
        qq_progress = progress_mode != "off"
        if run_state is not None:
            run_state.progress = progress
            run_state.progress_on = qq_progress
        reasoning_text = ""
        reasoning_started_at = 0.0
        console_thinking = ""
        live_answer = ""
        live_at = 0.0
        display_parts: list[str] = []
        stats_on = await self._stats_enabled(key)
        stats_model = ""
        stats_tokens = 0
        stats_seconds = 0.0

        round_limit = self._round_limit(unlimited)
        _round = 0
        while True:
            state = StreamState()
            answer = ""
            console_thinking = ""
            live_answer = ""

            async def on_reasoning(chunk: str) -> None:
                nonlocal console_thinking, live_at, reasoning_text
                nonlocal reasoning_started_at
                if not reasoning_started_at:
                    reasoning_started_at = time.monotonic()
                if len(console_thinking) < 20000:
                    console_thinking += chunk
                if len(reasoning_text) < 20000:
                    reasoning_text += chunk
                if console is None:
                    return
                now = time.monotonic()
                if now - live_at < 0.5:
                    return
                live_at = now
                await console.publish(key, "thinking", console_thinking)

            try:
                async with contextlib.aclosing(
                    self._llm.stream_chat(
                        working,
                        tools=tool_schemas,
                        state=state,
                        max_tokens=max_tokens,
                        thinking_enabled=thinking_enabled,
                        reasoning_effort=reasoning_effort,
                        system_suffix=system_suffix,
                        on_reasoning=on_reasoning,
                        preferred_model=model_id,
                    )
                ) as stream:
                    async for delta in stream:
                        if not delta:
                            continue
                        answer += delta
                        live_answer += delta
                        if console is not None:
                            now = time.monotonic()
                            if now - live_at >= 0.5:
                                live_at = now
                                await console.publish(key, "answer", live_answer)
                usage = state.usage
            except LLMError as exc:
                logger.exception("生成回复失败：%s", key)
                notify = f"模型调用失败：{_brief_llm_error(exc)}"
                self._save_assistant_text(key, task_id, notify)
                self._contexts.finish_task(task_id, TASK_CANCELLED)
                with contextlib.suppress(Exception):
                    self._contexts.delete_snapshot(task_id)
                if run_state is not None:
                    run_state.context_written = True
                await self._reply(event, notify, markdown=markdown)
                return
            except (aiohttp.ClientError, asyncio.TimeoutError):
                logger.exception("生成回复失败：%s", key)
                self._save_assistant_text(key, task_id, fallback)
                self._contexts.finish_task(task_id, TASK_CANCELLED)
                with contextlib.suppress(Exception):
                    self._contexts.delete_snapshot(task_id)
                if run_state is not None:
                    run_state.context_written = True
                await self._reply(event, fallback, markdown=markdown)
                return

            if thinking_display and state.reasoning_content:
                reasoning_text += state.reasoning_content
            if run_state is not None and answer:
                run_state.partial = answer
                run_state.answer = answer
                self._save_snapshot(run_state, force=True)
            await self._charge_usage(
                key, usage, unlimited=unlimited, model_rate=state.model_rate
            )
            stats_model = state.model_label or stats_model
            stats_tokens += _usage_output_tokens(state.usage)
            stats_seconds += _generation_seconds(state)
            if not state.tool_calls:
                if state.finish_reason == "length":
                    self._mark_needs_continue(key, True, task_id)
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
            working.append(
                self._append_turn_message(
                    key, task_id, self._assistant_tool_message(answer, state)
                )
            )
            if state.finish_reason == "length":
                logger.warning("工具调用参数被截断：%s", key)
                for call in calls:
                    working.append(
                        self._append_turn_message(
                            key,
                            task_id,
                            {
                                "role": "tool",
                                "tool_call_id": call["id"],
                                "content": TRUNCATED_TOOL_RESULT,
                            },
                            quota_bytes=self._workspace_quota(event),
                        )
                    )
                _round += 1
                continue

            for call in calls:
                tool_name = call["function"]["name"]
                arguments = call["function"]["arguments"]
                tool_call_id = call["id"]
                public_arguments = self._public_arguments(
                    event.context_key, tool_name, arguments
                )
                logger.info("调用工具 %s：%s", tool_name, public_arguments[:200])
                progress.record(tool_name, public_arguments)
                tool_label = progress.last_label
                tool_row = 0
                if task_id:
                    tool_row = self._contexts.open_tool(
                        key, task_id, tool_call_id, tool_name
                    )
                if console is not None and tool_label:
                    await console.publish(
                        key,
                        "tool",
                        tool_label,
                        extra={
                            "id": tool_call_id,
                            "name": tool_name,
                            "arguments": public_arguments,
                            "running": True,
                        },
                    )
                live_output = {"text": "", "at": 0.0}

                async def on_tool_output(chunk: str) -> None:
                    if not chunk:
                        return
                    if self._secrets is not None and self._secrets.enabled:
                        chunk = self._secrets.redact(event.context_key, chunk)
                    if len(live_output["text"]) < MAX_TOOL_LIVE_CHARS:
                        live_output["text"] += chunk
                    now = time.monotonic()
                    if now - live_output["at"] < 0.4:
                        return
                    live_output["at"] = now
                    if tool_row:
                        self._contexts.update_tool(tool_row, live_output["text"])
                    if console is not None and tool_label:
                        await console.publish(
                            key,
                            "tool",
                            tool_label,
                            extra={
                                "id": tool_call_id,
                                "name": tool_name,
                                "arguments": public_arguments,
                                "result": live_output["text"],
                                "running": True,
                            },
                        )

                if tool_name == SHOW_FILE_TOOL:
                    result = await self._show_file_for_text(
                        event, arguments, display_parts
                    )
                else:
                    result = await self._run_tool(
                        event,
                        tool_name,
                        arguments,
                        reply_seq,
                        unlimited=unlimited,
                        image_sink=image_sink,
                        output_sink=on_tool_output,
                    )
                if run_state is not None and reply_seq is not None:
                    run_state.next_seq = max(run_state.next_seq, reply_seq["next"])
                if tool_row:
                    shown = self._contexts.finish_tool(
                        tool_row,
                        key,
                        task_id,
                        result,
                        quota_bytes=self._workspace_quota(event),
                    )
                    working.append(
                        {
                            "role": "tool",
                            "tool_call_id": tool_call_id,
                            "name": tool_name,
                            "content": shown,
                        }
                    )
                else:
                    working.append(
                        self._append_turn_message(
                            key,
                            task_id,
                            {
                                "role": "tool",
                                "tool_call_id": tool_call_id,
                                "name": tool_name,
                                "content": result,
                            },
                            quota_bytes=self._workspace_quota(event),
                        )
                    )
                if console is not None and tool_label:
                    await console.publish(
                        key,
                        "tool",
                        tool_label,
                        extra={
                            "id": tool_call_id,
                            "name": tool_name,
                            "arguments": public_arguments,
                            "result": result,
                            "running": False,
                            "ok": result_ok(result),
                        },
                    )
            if image_sink:
                # view_image 读取的图片随下一轮请求交给模型，图片本身不写库
                parts: list[dict] = []
                for image_path, data_url in image_sink:
                    parts.append(
                        {"type": "text", "text": f"[查看图片 {image_path}]"}
                    )
                    parts.append(
                        {"type": "image_url", "image_url": {"url": data_url}}
                    )
                working.append({"role": "user", "content": parts})
                image_sink.clear()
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
        if qq_progress:
            # 最终消息里给出完整调用链，不截断
            rendered = progress.render(limit=4000, max_items=40)
            if rendered:
                notice_parts.append(rendered)
        # 思考、过程链与正文按顺序拼成一份文本，统一分段发送，不拆成两类消息
        reply_parts = [part for part in ("\n\n".join(notice_parts), answer) if part]
        if stats_on:
            block = _stats_block(stats_model, stats_tokens, stats_seconds)
            if block:
                reply_parts.append(block)
        reply_text = "\n\n".join(reply_parts)
        # 最终正文入库并收尾任务，工具链在调用时已逐条写库
        reasoning_seconds = (
            max(1, int(round(time.monotonic() - reasoning_started_at)))
            if reasoning_started_at
            else None
        )
        self._save_assistant_text(
            key,
            task_id,
            answer,
            reasoning=reasoning_text or None,
            reasoning_seconds=reasoning_seconds,
        )
        self._contexts.finish_task(task_id, "done")
        with contextlib.suppress(Exception):
            self._contexts.delete_snapshot(task_id)
        if run_state is not None:
            run_state.context_written = True
            run_state.answer = answer
            run_state.generated = answer
            # 正在发送最终回复，避免取消时重复补发同一段内容
            run_state.partial = ""
        seq = reply_seq["next"] if reply_seq else 1
        if run_state is not None:
            run_state.next_seq = max(run_state.next_seq, seq)
        if image_mode:
            sent_image = False
            try:
                sent_image = await self._send_task_image(event, key, task_id, seq)
            except Exception:
                logger.exception("任务图片发送失败，回退文本：%s", key)
            if sent_image:
                if reply_seq is not None:
                    reply_seq["next"] = max(reply_seq["next"], seq + 1)
                if run_state is not None:
                    run_state.next_seq = max(run_state.next_seq, seq + 1)
                return
        sent, rest = await self._reply(
            event,
            reply_text,
            start_seq=seq,
            markdown=markdown,
            task_id=task_id,
        )
        if reply_seq is not None:
            reply_seq["next"] = max(reply_seq["next"], seq + sent)
        if run_state is not None:
            run_state.next_seq = max(run_state.next_seq, seq + sent)
        if rest:
            # 被动回复条数不足时保留剩余内容，回复末尾已附 /继续 提示
            self._continuations.put(key, rest, task_id=task_id)
            self._mark_needs_continue(key, True, task_id)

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
            logger.exception(
                "续传流式首帧发送失败，回退普通消息：%s", event.msg_id
            )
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
        start_seq: int | None = None,
        markdown: bool = False,
        record: bool = True,
        max_chunks: int | None = None,
        task_id: str = "",
    ) -> tuple[int, str]:
        """发送文本，返回 (已发送分片数, 因条数上限未发送的剩余文本)。"""
        if start_seq is None:
            start_seq = max(1, event.reply_seq_start)
        max_replies = (
            MAX_C2C_PASSIVE_REPLIES if event.kind == "c2c" else MAX_CHUNKS
        )
        chunk_limit = MAX_CHUNKS if max_chunks is None else max(1, max_chunks)
        max_chunks = min(chunk_limit, max_replies - start_seq + 1)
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
        resolved_task = task_id
        for offset, chunk in enumerate(chunks):
            seq = start_seq + offset

            async def send_chunk(use_markdown: bool) -> dict:
                if event.kind == "group":
                    return await self._api.send_group_message(
                        event.group_openid or "",
                        chunk,
                        msg_id=event.msg_id,
                        msg_seq=seq,
                        markdown=use_markdown,
                        # 群聊里用户没有 @ 机器人时不补开头换行
                        lead_newline=event.mentioned,
                    )
                return await self._api.send_c2c_message(
                    event.user_openid,
                    chunk,
                    msg_id=event.msg_id,
                    msg_seq=seq,
                    markdown=use_markdown,
                )

            # 依次尝试：Markdown → 纯文本，任一成功即可
            attempts: list[bool] = []
            for option in (markdown, False):
                if option not in attempts:
                    attempts.append(option)
            delivered = False
            for index_attempt, use_markdown in enumerate(attempts):
                try:
                    data = await send_chunk(use_markdown)
                    delivered = True
                    sent_id = str((data or {}).get("id") or "")
                    if sent_id and resolved_task:
                        self._contexts.record_outbound_id(
                            event.context_key, resolved_task, sent_id
                        )
                    break
                except QQBotAPIError:
                    last_attempt = index_attempt == len(attempts) - 1
                    if last_attempt:
                        logger.exception("发送回复失败：%s", event.msg_id)
                    else:
                        logger.warning(
                            "Markdown 发送失败，回退纯文本：%s", event.msg_id
                        )
            if not delivered:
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
