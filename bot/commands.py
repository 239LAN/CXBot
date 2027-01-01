"""以 / 开头的聊天指令。"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from datetime import datetime

from bot import __author__, __version__
from bot.events import MessageEvent
from config import Config
from services.admins import AdminStore, normalize_identifier
from services.blocklist import BlockStore
from services.motd_image import render_motd_image
from services.minecraft import MinecraftError, ping_server
from services.secrets import SecretError
from services.preferences import PreferenceStore
from services.llm_formats import clamp_effort, model_levels, supported_levels
from services.quota import QuotaManager
from services.reset_codes import ResetCodeError, ResetCodeStore
from services.workspace import WorkspaceTools

PERIOD_LABELS = (("day", "今日"), ("week", "本周"), ("month", "本月"))
THINKING_VALUES = {"off", "low", "medium", "high", "xhigh", "max", "default", "def", "默认"}
DEFAULT_GROUP_PREFIXES = ("_", "。")
THINKING_LABELS = {
    "off": "关闭",
    "low": "低",
    "medium": "中",
    "high": "高",
    "xhigh": "超高",
    "max": "最高",
}
PROGRESS_VALUES = {
    "off": None,
    "none": None,
    "关闭": None,
    "不显示": None,
    "default": None,
    "def": None,
    "默认": None,
    "on": "on",
    "calls": "on",
    "brief": "on",
    "仅调用": "on",
    "开启": "on",
}
STATS_VALUES = {
    "off": "off",
    "关闭": "off",
    "不显示": "off",
    "default": None,
    "def": None,
    "默认": None,
    "on": "on",
    "开启": "on",
}

SEND_MODE_VALUES = {
    "text": "text",
    "纯文本": "text",
    "markdown": "markdown",
    "md": "markdown",
    "image": "image",
    "图片": "image",
    "default": None,
    "def": None,
    "默认": None,
}
SEND_MODE_LABELS = {"text": "纯文本", "markdown": "Markdown", "image": "图片"}
MOTD_IMAGE_VALUES = {
    "on": "on",
    "开启": "on",
    "off": "off",
    "关闭": "off",
    "default": None,
    "def": None,
    "默认": None,
}
GROUP_SETTINGS_DENIED = "只有群主、群管理员或 Bot 管理员可以修改本群设置。"
UNKNOWN_COMMAND_REPLY = "未知指令。发送 /help 查看可用指令。"


def _is_default(value: str) -> bool:
    return str(value or "").strip().lower() in ("default", "def", "默认")


def is_command_syntax_error(reply: str) -> bool:
    """指令回复是否属于未知指令或用法错误，用于群全部消息模式下不回复。"""
    text = (reply or "").strip()
    if not text:
        return True
    return (
        text == UNKNOWN_COMMAND_REPLY
        or text.startswith("用法：")
        or text.startswith("思考强度可选：")
    )


def _parse_tokens(raw: str) -> int | None:
    """解析 4096、32k 这类 token 数量。"""
    text = (raw or "").strip().lower().replace("_", "")
    multiplier = 1
    if text.endswith("k"):
        text = text[:-1]
        multiplier = 1000
    if not text.isdigit():
        return None
    value = int(text) * multiplier
    return value if value > 0 else None

HELP_COMMON = """基础：
/help — 查看可用指令
/about — 查看版本、开源协议与当前设置
/id — 查看当前会话标识
/quota — 查看剩余额度
/quota detail — 查看各周期已用额度与上限
/workspace — 查看当前会话的空间占用
/reset — 恢复当前会话所有设置为默认
/clear — 清空当前对话上下文
/continue — 继续发送被截断的内容
/cancel — 取消当前会话正在进行的任务
/redeem <重置码> — 使用重置码恢复额度
/motd <地址> — 查询 Minecraft Java 服务器状态
/motd image on|off|default — 设置 MOTD 以图片或文字显示
/secret set <名称> <值> — 保存密钥，群聊需管理员
/secret list — 列出密钥名称
/secret del <名称> — 删除密钥
/secret rename <旧名> <新名> — 重命名密钥"""

HELP_SETTINGS = """对话设置：
/sendmode — 查看回复发送模式
/sendmode text|markdown|image|default — 设置回复发送模式，text 为纯文本，markdown 为 QQ 渲染，image 为任务图片
/think — 查看思考强度与思考显示
/think off|low|medium|high|xhigh|max|default — 设置思考强度
/thinkshow on|off|default — 开启或关闭思考内容显示
/commandprefix — 查看命令前缀
/commandprefix <前缀值>|default — 设置本会话命令前缀
/prefix — 查看本群触发前缀
/prefix add|remove|list|clear|default [值] — 管理本群触发前缀，仅群聊生效
/progress — 查看过程显示状态
/progress off|on|default — 开启或关闭过程显示
/stats — 查看任务统计状态
/stats on|off|default — 开启或关闭任务统计
/length — 查看单次输出上限
/length <tokens>|default — 设置单次输出上限，参数为 token 数
/context — 查看上下文预算与服务端上下文用量
/context <tokens>|default — 设置上下文预算，参数为 token 数
/model — 查看可用模型列表
/model <序号>|default — 切换模型或恢复自动选择
/welcome — 查看本群新人欢迎语设置
/welcome on|off|default — 开启或关闭新人入群欢迎语
/welcome prompt <提示词> — 设置本群欢迎语提示词
/welcome prompt clear — 清空本群欢迎语提示词"""

HELP_STREAM = """/stream — 查看流式输出状态
/stream on|off|default — 开启或关闭流式输出"""

HELP_GROUP_NOTE = "仅群主、群管理员或 Bot 管理员可以修改以上设置。"

HELP_TIPS = """提示：
- 群聊中请先 @机器人 再发送指令
- 也可直接让 AI 修改设置，例如「把过程显示打开」"""

HELP_ADMIN = """管理员：
/gencode [数量] [天数] — 生成重置码
/resetquota [群标识] — 重置群额度，群聊默认重置本群
/block <用户标识> — 拉黑用户
/unblock <用户标识> — 解除拉黑
/console — 获取网页控制台验证码，仅限私聊，30 秒刷新，别名 /控制台、/验证码
/update — 检查并安装最新版本"""


def help_text(*, group: bool, admin: bool) -> str:
    settings = HELP_SETTINGS
    if not group:
        settings = f"{settings}\n{HELP_STREAM}"
    parts = [HELP_COMMON, settings]
    if group:
        parts.append(HELP_GROUP_NOTE)
    parts.append(HELP_TIPS)
    if admin:
        parts.append(HELP_ADMIN)
    return "\n\n".join(parts)


@dataclass
class CommandReply:
    """指令可以直接返回图片附件，文本字段作为图片说明和失败时的兜底。"""

    text: str = ""
    image_name: str = ""
    image_data: bytes = b""


class CommandRouter:
    def __init__(
        self,
        config: Config,
        quota: QuotaManager,
        preferences: PreferenceStore,
        reset_codes: ResetCodeStore,
        admins: AdminStore,
        workspace: WorkspaceTools,
        blocks: BlockStore,
        updater=None,
        contexts=None,
        secrets=None,
    ) -> None:
        self._config = config
        self._quota = quota
        self._preferences = preferences
        self._reset_codes = reset_codes
        self._admins = admins
        self._workspace = workspace
        self._blocks = blocks
        self._updater = updater
        self._contexts = contexts
        self._secrets = secrets

    async def route(self, event: MessageEvent, text: str) -> str:
        parts = text.split()
        command = parts[0].lower()
        args = parts[1:]

        if command in ("/secret", "/密钥"):
            return await self._secret_reply(event, text)
        if command in ("/help", "/帮助"):
            return help_text(
                group=event.kind == "group",
                admin=self._admins.is_admin(event.user_openid),
            )
        if command in ("/about", "/关于", "/version", "/版本"):
            return await self._about_reply(event)
        if command in ("/quota", "/额度"):
            return await self._quota_reply(event, args)
        if command in ("/workspace", "/空间", "/files", "/文件"):
            return await self._workspace_reply(event)
        if command in ("/think", "/thinking", "/思考"):
            return await self._thinking_reply(event, args)
        if command in ("/thinkshow",):
            return await self._thinking_reply(event, ["show", *args])
        if command in ("/prefix",):
            return await self._prefix_reply(event, text)
        if command in ("/commandprefix",):
            return await self._commandprefix_reply(event, args)
        if command in ("/progress", "/过程"):
            return await self._progress_reply(event, args)
        if command in ("/stats", "/统计"):
            return await self._stats_reply(event, args)
        if command in ("/length", "/输出", "/长度"):
            return await self._length_reply(event, args)
        if command in ("/context", "/上下文"):
            return await self._context_reply(event, args)
        if command in ("/sendmode", "/发送模式"):
            return await self._sendmode_reply(event, args)
        if command in ("/markdown", "/md", "/渲染"):
            return await self._markdown_reply(event, args)
        if command in ("/model", "/模型", "/切换模型"):
            return await self._model_reply(event, args)
        if command in ("/welcome", "/欢迎语", "/群欢迎", "/入群欢迎"):
            return await self._welcome_reply(event, text)
        if command in ("/stream", "/流式"):
            return await self._stream_setting_reply(event, args)
        if command in ("/gencode", "/生成重置码"):
            return await self._gencode_reply(event, args)
        if command in ("/resetquota", "/重置额度"):
            return await self._reset_quota_reply(event, args)
        if command in ("/block", "/拉黑"):
            return self._block_reply(event, args)
        if command in ("/unblock", "/解除拉黑"):
            return self._unblock_reply(event, args)
        if command in ("/update", "/更新"):
            return await self._update_reply(event)
        if command == "/motd":
            return await self._motd_reply(event, args)
        if command in ("/redeem", "/兑换", "/重置码"):
            return await self._redeem_reply(event, args)
        if command == "/id":
            lines = [
                f"当前会话标识：{event.context_key}",
                f"你的用户标识：{event.user_openid}",
            ]
            if event.kind == "group":
                lines.append(f"群标识：{event.group_openid}")
            return "\n".join(lines)
        return UNKNOWN_COMMAND_REPLY

    async def _about_reply(self, event: MessageEvent) -> str:
        scope = event.context_key
        send_mode = await self._effective_send_mode(scope)
        thinking = await self._preferences.get(scope, "thinking")
        progress = await self._preferences.get(scope, "progress")
        stats = await self._preferences.get(scope, "stats")
        reasoning = await self._preferences.get(scope, "reasoning")
        model_id = await self._preferences.get(scope, "model")
        profiles = list(getattr(self._config, "llm_profiles", []) or [])
        selected = next((item for item in profiles if item.id == model_id), None)
        model_label = selected.label if selected else "Auto"

        if event.kind == "c2c":
            stream = await self._preferences.get(scope, "stream")
            stream_label = "关闭" if stream == "off" else "开启"
        else:
            stream_label = "不支持"
        progress_label = self._progress_label(progress)
        reasoning_label = "开启" if reasoning == "on" else "关闭"

        lines = [
            f"CXBot v{__version__}",
            f"© {datetime.now().year} {__author__}",
            "",
            "新一代 QQ 机器人 AI 助手",
            "",
            "当前设置",
            f"发送模式　{SEND_MODE_LABELS.get(send_mode, send_mode)}",
            f"流式输出　{stream_label}",
            f"过程显示　{progress_label}",
            f"任务统计　{self._stats_label(stats)}",
            f"思考强度　{self._thinking_label(thinking, selected)}",
            f"思考显示　{reasoning_label}",
            f"模型　　{model_label}",
            "",
            "主要功能",
            "- 流式对话与长文续传",
            "- 会话空间与在线命令执行，运行于沙箱",
            "- 附件下载、图片查看、语音转写",
            "- AI 画图与 Minecraft 查服，图片保存到工作空间",
            "- 群聊公用与额度管理",
            "",
            "通过 AGPL-3.0 协议开源",
            "请勿商业使用",
            "github.com/239LAN/CXBot",
            "",
            "发送 /help 查看指令",
        ]
        return "\n".join(lines)

    async def _quota_reply(self, event: MessageEvent, args: list[str]) -> str:
        if self._admins.is_admin(event.user_openid):
            if event.kind == "group":
                return "你是管理员，额度不限，使用不计费（本群额度不受影响）。"
            return "你是管理员，额度不限，使用不计费。"

        usage = await self._quota.usage(event.context_key)
        _remaining, reason = await self._quota.check(event.context_key)
        subject = "本群" if event.kind == "group" else "你"
        detailed = bool(args) and args[0].lower() in ("detail", "详情")

        if detailed:
            lines = [f"{subject}的额度使用详情："]
            for period, label in PERIOD_LABELS:
                item = usage[period]
                used = item["used"]
                limit = item["limit"]
                lines.append(
                    f"{label}：已用 {used} / {limit}，剩余 {max(0, limit - used)}"
                )
        else:
            lines = [f"{subject}的剩余额度："]
            for period, label in PERIOD_LABELS:
                item = usage[period]
                limit = item["limit"]
                lines.append(
                    f"{label}：剩余 {max(0, limit - item['used'])}（上限 {limit}）"
                )

        if reason:
            lines.append(reason)
        lines.append(
            "计费：1 积分 = 1 输出 token = 4 输入 token；10 积分 = 1MB 文件；"
            "沙箱 100 积分/秒；沙箱流量 1 积分/MB。"
        )
        return "\n".join(lines)

    async def _workspace_reply(self, event: MessageEvent) -> str:
        identifier = (
            event.context_key if event.kind == "group" else event.user_openid
        )
        quota = None
        if event.kind == "c2c" and self._admins.is_admin(event.user_openid):
            quota = self._config.workspace_admin_quota_bytes
        return await asyncio.to_thread(
            self._workspace.usage_text, identifier, quota_bytes=quota
        )

    async def _thinking_reply(self, event: MessageEvent, args: list[str]) -> str:
        scope = event.context_key
        current = await self._preferences.get(scope, "thinking")
        show = await self._preferences.get(scope, "reasoning") == "on"
        model_id = await self._preferences.get(scope, "model")
        profile = self._profile_by_id(model_id)

        if not args:
            lines = [f"当前思考强度：{self._thinking_label(current, profile)}"]
            if profile is not None:
                lines.append(
                    f"该模型档位：{self._profile_levels_text(profile)}，"
                    f"默认 {profile.thinking_default}"
                )
            lines.append(f"思考显示：{'开启' if show else '关闭'}")
            return "\n".join(lines)

        value = args[0].lower()
        if _is_default(value):
            value = "default"
        if value in ("show", "display", "显示"):
            if len(args) < 2:
                return "用法：/thinkshow on|off|default"
            mode = args[1].lower()
            if _is_default(mode):
                mode = "default"
            if mode not in ("on", "off", "default"):
                return "用法：/thinkshow on|off|default"
            if not self._can_change_settings(event):
                return GROUP_SETTINGS_DENIED
            await self._preferences.set(
                scope, "reasoning", "on" if mode == "on" else None
            )
            if mode == "default":
                return "思考显示已恢复默认。"
            return f"思考显示已{'开启' if mode == 'on' else '关闭'}。"

        if value not in THINKING_VALUES:
            if profile is not None:
                return (
                    "该模型思考强度可选："
                    + " / ".join(supported_levels(profile))
                    + " / default"
                )
            return "思考强度可选：off / low / medium / high / xhigh / max / default"

        if profile is not None and value != "default":
            allowed = supported_levels(profile)
            if value not in allowed:
                if value == "off":
                    return (
                        "该模型不支持关闭思考，可选档位："
                        + self._profile_levels_text(profile)
                        + "。"
                    )
                return (
                    "该模型不支持该档位，可选："
                    + " / ".join(allowed)
                    + "。"
                )
        if not self._can_change_settings(event):
            return GROUP_SETTINGS_DENIED
        await self._preferences.set(
            scope, "thinking", None if value == "default" else value
        )
        if value == "default":
            return f"已恢复默认思考强度：{self._default_thinking(profile)}。"
        if value == "off":
            return "已关闭思考模式。"
        if profile is not None:
            mapped = clamp_effort(profile, value)
            if mapped != value:
                return f"思考强度已设为 {value}，实际发送 {mapped}。"
        return f"思考强度已设为 {value}。"

    async def _progress_reply(
        self, event: MessageEvent, args: list[str]
    ) -> str:
        scope = event.context_key
        current = await self._preferences.get(scope, "progress")
        if not args:
            suffix = "（默认）" if current is None else ""
            return (
                f"过程显示：{self._progress_label(current)}{suffix}\n"
                "可设为 off / on"
            )
        value = args[0].lower()
        if value not in PROGRESS_VALUES:
            return "用法：/progress on|off|default"
        if not self._can_change_settings(event):
            return GROUP_SETTINGS_DENIED
        stored = PROGRESS_VALUES[value]
        await self._preferences.set(scope, "progress", stored)
        if stored is None:
            return "过程显示已关闭。"
        return "过程显示已开启：回复中显示命令与工具调用。"

    async def _stats_reply(self, event: MessageEvent, args: list[str]) -> str:
        scope = event.context_key
        current = await self._preferences.get(scope, "stats")
        default_label = "开启" if self._config.output_stats_footer else "关闭"
        if not args:
            if current is None:
                head = f"任务统计：默认{default_label}"
            else:
                head = f"任务统计：{self._stats_label(current)}"
            return f"{head}\n可设为 off / on"
        value = args[0].lower()
        if value not in STATS_VALUES:
            return "用法：/stats on|off|default"
        if not self._can_change_settings(event):
            return GROUP_SETTINGS_DENIED
        stored = STATS_VALUES[value]
        await self._preferences.set(scope, "stats", stored)
        if stored is None:
            return f"任务统计已恢复默认：{default_label}。"
        if stored == "on":
            return "任务统计已开启：回复末尾显示模型名、输出 Token 数与平均速度。"
        return "任务统计已关闭。"

    async def _length_reply(
        self, event: MessageEvent, args: list[str]
    ) -> str:
        scope = event.context_key
        default = self._config.default_output_tokens
        cap = self._config.max_output_tokens
        current = await self._preferences.get(scope, "length")
        if not args:
            value = current or str(default)
            suffix = "（默认）" if current is None else ""
            return (
                f"单次输出上限：{value} tokens{suffix}\n"
                f"可设为 256-{cap} tokens，例如 /length 4096"
            )
        if not self._can_change_settings(event):
            return GROUP_SETTINGS_DENIED
        raw = args[0].lower()
        if _is_default(raw):
            await self._preferences.set(scope, "length", None)
            return f"单次输出上限已恢复默认（{default} tokens）。"
        value = _parse_tokens(raw)
        if value is None:
            return "用法：/length <tokens>|default，例如 /length 4096"
        value = max(256, min(cap, value))
        await self._preferences.set(scope, "length", str(value))
        return f"单次输出上限已设为 {value} tokens（上限 {cap} tokens）。"

    async def _context_reply(
        self, event: MessageEvent, args: list[str]
    ) -> str:
        scope = event.context_key
        default = self._config.default_context_tokens
        cap = self._config.context_max_tokens
        current = await self._preferences.get(scope, "context")
        if not args:
            value = current or str(default)
            suffix = "（默认）" if current is None else ""
            lines = [
                f"上下文预算：{value} tokens{suffix}",
                f"可设为 1024-{cap} tokens，例如 /context 32000",
            ]
            if self._contexts is not None:
                used = self._contexts.token_usage(scope)
                tasks = 0
                counter = getattr(self._contexts, "task_count", None)
                if counter is not None:
                    tasks = counter(scope)
                detail = f"服务端已存上下文：约 {used} tokens"
                if tasks:
                    detail += f"，{tasks} 个任务"
                lines.append(detail + "（存完整上下文，按上面的预算裁剪后用于生成）")
            return "\n".join(lines)
        if not self._can_change_settings(event):
            return GROUP_SETTINGS_DENIED
        raw = args[0].lower()
        if _is_default(raw):
            await self._preferences.set(scope, "context", None)
            return f"上下文预算已恢复默认（{default} tokens）。"
        value = _parse_tokens(raw)
        if value is None:
            return "用法：/context <tokens>|default，例如 /context 32000"
        value = max(1024, min(cap, value))
        await self._preferences.set(scope, "context", str(value))
        return f"上下文预算已设为 {value} tokens（上限 {cap} tokens）。"

    async def _model_reply(
        self, event: MessageEvent, args: list[str]
    ) -> str:
        scope = event.context_key
        profiles = list(getattr(self._config, "llm_profiles", []) or [])
        if not profiles:
            return "当前没有可用的模型配置。"
        current = await self._preferences.get(scope, "model")
        raw = args[0].strip().lower() if args else ""

        known = {profile.id for profile in profiles}
        auto_current = not current or current not in known
        if not raw or raw in ("list", "列表"):
            lines = ["可用模型："]
            auto_mark = "  ← 当前" if auto_current else ""
            lines.append(f"0. Auto{auto_mark}")
            for index, profile in enumerate(profiles, 1):
                mark = "  ← 当前" if profile.id == current else ""
                lines.append(f"{index}. {profile.label}{mark}")
            return "\n".join(lines)

        if raw in ("0", "default", "def", "auto", "默认", "自动"):
            if not self._can_change_settings(event):
                return GROUP_SETTINGS_DENIED
            await self._preferences.set(scope, "model", None)
            return "已切换到 Auto（自动），按倍率从低到高依次尝试直到成功。"

        if not raw.isdigit():
            return "用法：/model <序号>，0 为 Auto；发送 /model 查看列表。"
        index = int(raw)
        if index < 1 or index > len(profiles):
            return f"序号超出范围，可选 0-{len(profiles)}。"
        if not self._can_change_settings(event):
            return GROUP_SETTINGS_DENIED
        profile = profiles[index - 1]
        await self._preferences.set(scope, "model", profile.id)
        return f"已切换到 {profile.label}，后续对话生效。"

    async def _welcome_reply(self, event: MessageEvent, text: str) -> str:
        """群新人欢迎语：开关与自定义提示词（提示词用于插入群背景信息）。"""
        if event.kind != "group":
            return "群欢迎语只在群聊中生效，请在群内使用该指令。"

        scope = event.context_key
        pieces = text.split(None, 1)
        rest = pieces[1].strip() if len(pieces) > 1 else ""
        sub = rest.split(None, 1)[0].lower() if rest else ""
        payload = rest.split(None, 1)[1].strip() if sub and len(rest.split(None, 1)) > 1 else ""

        current = await self._preferences.get(scope, "welcome")
        prompt = await self._preferences.get(scope, "welcome_prompt")

        if not sub:
            enabled = current != "off"
            if current is None and not self._config.group_welcome_enabled:
                enabled = False
            suffix = "（默认）" if current is None else ""
            lines = [f"本群新人欢迎语：{'开启' if enabled else '关闭'}{suffix}"]
            if prompt:
                lines.append(f"欢迎语提示词：{prompt}")
            elif self._config.group_welcome_prompt:
                lines.append(f"欢迎语提示词（默认）：{self._config.group_welcome_prompt}")
            else:
                lines.append("欢迎语提示词：未设置")
            lines.append("发送 /welcome on|off 开关，/welcome prompt <内容> 设置提示词。")
            return "\n".join(lines)

        if sub in ("prompt", "提示词", "背景"):
            if not payload:
                if prompt:
                    return f"本群欢迎语提示词：{prompt}"
                if self._config.group_welcome_prompt:
                    return (
                        "本群欢迎语提示词（默认）："
                        f"{self._config.group_welcome_prompt}"
                    )
                return "本群暂未设置欢迎语提示词。"
            if payload.lower() in ("clear", "reset", "default", "def", "清除", "清空", "默认"):
                if not self._can_change_settings(event):
                    return GROUP_SETTINGS_DENIED
                await self._preferences.set(scope, "welcome_prompt", None)
                return "已清空本群欢迎语提示词。"
            if not self._can_change_settings(event):
                return GROUP_SETTINGS_DENIED
            limit = getattr(self._config, "group_welcome_prompt_max_chars", 500)
            content = payload.replace("\r\n", "\n").strip()
            clipped = len(content) > limit
            if clipped:
                content = content[:limit]
            await self._preferences.set(scope, "welcome_prompt", content)
            tail = f"（超出 {limit} 字已截断）" if clipped else ""
            return f"已设置本群欢迎语提示词，之后的新人欢迎语会参考这段背景信息{tail}。"

        if sub in ("on", "off", "default", "def", "开启", "关闭", "默认"):
            if not self._can_change_settings(event):
                return GROUP_SETTINGS_DENIED
            if sub in ("default", "def", "默认"):
                await self._preferences.set(scope, "welcome", None)
                default_on = self._config.group_welcome_enabled
                return f"已恢复默认，新人欢迎语{'开启' if default_on else '关闭'}。"
            if sub in ("on", "开启"):
                await self._preferences.set(scope, "welcome", "on")
                return "已开启本群新人欢迎语。"
            await self._preferences.set(scope, "welcome", "off")
            return "已关闭本群新人欢迎语，新成员入群时不再自动欢迎。"

        return "用法：/welcome on|off|default，或 /welcome prompt <提示词>。"

    async def _effective_send_mode(self, scope: str) -> str:
        value = await self._preferences.get(scope, "sendmode")
        if value in ("text", "markdown", "image"):
            return value
        legacy = await self._preferences.get(scope, "markdown")
        if legacy == "off":
            return "text"
        return "markdown"

    async def _sendmode_reply(
        self, event: MessageEvent, args: list[str]
    ) -> str:
        scope = event.context_key
        current = await self._preferences.get(scope, "sendmode")
        mode = await self._effective_send_mode(scope)
        if not args:
            suffix = "（默认）" if current is None else ""
            return (
                f"发送模式：{SEND_MODE_LABELS.get(mode, mode)}{suffix}\n"
                "可设为 text / markdown / image"
            )
        value = args[0].lower()
        if value not in SEND_MODE_VALUES:
            return "用法：/sendmode text|markdown|image|default"
        if not self._can_change_settings(event):
            return GROUP_SETTINGS_DENIED
        stored = SEND_MODE_VALUES[value]
        await self._preferences.set(scope, "sendmode", stored)
        await self._preferences.set(scope, "markdown", None)
        if stored is None:
            return "已恢复默认发送模式：Markdown。"
        if stored == "text":
            return "发送模式已设为纯文本：不渲染 Markdown，系统提示词会要求不使用 Markdown。"
        if stored == "image":
            return "发送模式已设为图片：任务完成后渲染为图片发送。"
        return "发送模式已设为 Markdown：回复按 QQ Markdown 渲染。"

    async def _markdown_reply(
        self, event: MessageEvent, args: list[str]
    ) -> str:
        scope = event.context_key
        mode = await self._effective_send_mode(scope)
        if not args:
            return f"发送模式：{SEND_MODE_LABELS.get(mode, mode)}（/markdown 已合并到 /sendmode）"
        value = args[0].lower()
        if _is_default(value):
            value = "default"
        if value not in ("on", "off", "default"):
            return "用法：/markdown on|off|default"
        if not self._can_change_settings(event):
            return GROUP_SETTINGS_DENIED
        stored = "markdown" if value == "on" else ("text" if value == "off" else None)
        await self._preferences.set(scope, "sendmode", stored)
        await self._preferences.set(scope, "markdown", None)
        if value == "off":
            return "发送模式已设为纯文本：不渲染 Markdown。"
        if value == "on":
            return "发送模式已设为 Markdown。"
        return "已恢复默认发送模式：Markdown。"

    async def _stream_setting_reply(
        self, event: MessageEvent, args: list[str]
    ) -> str:
        if event.kind != "c2c":
            return "群聊不支持流式输出，该设置仅在私聊生效。"

        scope = event.context_key
        current = await self._preferences.get(scope, "stream")
        enabled = current != "off"

        if not args:
            suffix = "（默认）" if current is None else ""
            return f"流式输出：{'开启' if enabled else '关闭'}{suffix}"

        value = args[0].lower()
        if _is_default(value):
            value = "default"
        if value not in ("on", "off", "default"):
            return "用法：/stream on|off|default"
        await self._preferences.set(scope, "stream", "off" if value == "off" else None)
        return f"流式输出已{'关闭' if value == 'off' else '开启'}。"

    async def _secret_reply(self, event: MessageEvent, text: str) -> str:
        scope = event.context_key
        if self._secrets is None or not getattr(self._secrets, "enabled", False):
            return "密码管理器未启用，缺少 SECRET_MASTER_KEY。"
        if not self._can_change_settings(event):
            return GROUP_SETTINGS_DENIED
        parts = text.split(maxsplit=3)
        args = parts[1:]
        if not args or args[0].lower() in ("list", "ls", "列表"):
            try:
                items = self._secrets.list(scope)
            except SecretError as exc:
                return f"密钥操作失败：{exc}"
            if not items:
                return "当前会话还没有保存密钥。通过 /secret set <名称> <值> 添加。"
            lines = ["当前会话密钥："]
            for item in items:
                lines.append(f"{item['name']}  使用 {item['uses']} 次")
            return "\n".join(lines)
        action = args[0].lower()
        if action in ("set", "add", "保存", "添加"):
            if len(parts) < 4:
                return "用法：/secret set <名称> <值>"
            name = parts[2]
            value = parts[3]
            try:
                self._secrets.set(scope, name, value)
            except SecretError as exc:
                return f"密钥保存失败：{exc}"
            return f"已保存密钥：{self._secrets.validate_name(name)}"
        if action in ("del", "delete", "rm", "删除"):
            if len(args) < 2:
                return "用法：/secret del <名称>"
            try:
                removed = self._secrets.delete(scope, args[1])
            except SecretError as exc:
                return f"密钥删除失败：{exc}"
            return f"已删除密钥：{args[1]}" if removed else f"密钥不存在：{args[1]}"
        if action in ("rename", "mv", "重命名"):
            if len(args) < 3:
                return "用法：/secret rename <旧名> <新名>"
            try:
                moved = self._secrets.rename(scope, args[1], args[2])
            except SecretError as exc:
                return f"密钥重命名失败：{exc}"
            return f"已重命名密钥：{args[1]} -> {args[2]}" if moved else f"密钥不存在：{args[1]}"
        if action in ("get", "show", "read", "查看"):
            return "密钥不支持查看明文，只能在命令中使用占位符 {{secret:名称}}。"
        return "用法：/secret set <名称> <值> | /secret list | /secret del <名称> | /secret rename <旧名> <新名>"

    async def _group_prefixes(self, scope: str) -> list[str]:
        raw = await self._preferences.get(scope, "group_prefixes")
        if raw is None:
            return list(DEFAULT_GROUP_PREFIXES)
        try:
            value = json.loads(raw)
            if isinstance(value, list):
                return [str(item) for item in value if str(item)]
        except (ValueError, TypeError):
            pass
        return list(DEFAULT_GROUP_PREFIXES)

    @staticmethod
    def _valid_prefix(value: str) -> bool:
        text = str(value or "").strip()
        if not text or len(text) > 8 or text in ("/", "@"):
            return False
        return not any(ch.isspace() for ch in text)

    async def _prefix_reply(self, event: MessageEvent, text: str) -> str:
        if event.kind != "group":
            return "该指令仅在群聊生效。"
        scope = event.context_key
        parts = text.split(maxsplit=2)
        action = parts[1].lower() if len(parts) > 1 else ""
        current = await self._group_prefixes(scope)
        if action in ("", "list"):
            lines = ["当前本群触发前缀有："]
            lines.extend(current)
            return "\n".join(lines)
        if action in ("default", "def", "默认", "clear", "清空", "add", "remove", "添加", "移除"):
            if not self._can_change_settings(event):
                return GROUP_SETTINGS_DENIED
        if action in ("default", "def", "默认"):
            await self._preferences.set(scope, "group_prefixes", None)
            return "已恢复默认本群触发前缀。"
        if action in ("clear", "清空"):
            await self._preferences.set(scope, "group_prefixes", "[]")
            return "已清空本群触发前缀，现在只能通过 @Bot 触发。"
        if action in ("add", "remove", "添加", "移除"):
            if len(parts) < 3:
                return "用法：/prefix add|remove <前缀值>"
            value = parts[2].strip()
            if not self._valid_prefix(value):
                return "前缀不能为空、不能含空白、不能是 / 或 @，长度不超过 8 个字符"
            items = list(current)
            if action in ("add", "添加"):
                if value in items:
                    return f"前缀已存在：{value}"
                if len(items) >= 10:
                    return "触发前缀数量已达上限"
                items.append(value)
                await self._preferences.set(scope, "group_prefixes", json.dumps(items, ensure_ascii=False))
                return f"已添加触发前缀：{value}"
            if value not in items:
                return f"前缀不存在：{value}"
            items.remove(value)
            await self._preferences.set(scope, "group_prefixes", json.dumps(items, ensure_ascii=False))
            return f"已移除触发前缀：{value}"
        return "用法：/prefix add|remove|list|clear|default [值]"

    async def _commandprefix_reply(self, event: MessageEvent, args: list[str]) -> str:
        scope = event.context_key
        current_raw = await self._preferences.get(scope, "command_prefix")
        current = current_raw or "/"
        if not args:
            suffix = "（默认）" if not current_raw else ""
            return f"当前命令前缀：{current}{suffix}\n用法：/commandprefix <前缀值>|default"
        value = args[0].strip()
        if not self._can_change_settings(event):
            return GROUP_SETTINGS_DENIED
        if _is_default(value):
            await self._preferences.set(scope, "command_prefix", None)
            return "已恢复默认命令前缀：/"
        if not self._valid_prefix(value):
            return "命令前缀不能为空、不能含空白、不能是 / 或 @，长度不超过 8 个字符"
        await self._preferences.set(scope, "command_prefix", value)
        return f"命令前缀已设为：{value}"

    @staticmethod
    def _motd_text(result) -> str:
        lines = [f"{result.address}  {result.ping_ms}ms"]
        meta: list[str] = []
        if result.version:
            meta.append(f"版本 {result.version}")
        if result.players_max is not None:
            online = result.players_online or 0
            meta.append(f"在线 {online}/{result.players_max}")
        if result.srv:
            meta.append("SRV")
        if meta:
            lines.append("  ".join(meta))
        lines.append(result.motd or "(无 MOTD)")
        return "\n".join(lines)

    async def _motd_reply(self, event: MessageEvent, args: list[str]) -> object:
        scope = event.context_key
        if not args:
            return "用法：/motd <地址>，例如 /motd mc.hypixel.net；/motd image on|off|default"
        if args[0].lower() in ("image", "图片"):
            current = await self._preferences.get(scope, "motd_image")
            enabled = current != "off"
            if len(args) == 1:
                suffix = "（默认）" if current is None else ""
                return f"MOTD 图片显示：{'开启' if enabled else '关闭'}{suffix}\n可设为 on / off"
            value = args[1].lower()
            if value not in MOTD_IMAGE_VALUES:
                return "用法：/motd image on|off|default"
            if not self._can_change_settings(event):
                return GROUP_SETTINGS_DENIED
            stored = MOTD_IMAGE_VALUES[value]
            await self._preferences.set(scope, "motd_image", stored)
            if stored == "off":
                return "MOTD 图片已关闭，之后使用纯文本显示。"
            if stored == "on":
                return "MOTD 图片已开启。"
            return "MOTD 图片已恢复默认：开启。"
        address = args[0]
        try:
            result = await ping_server(address)
        except MinecraftError as exc:
            return f"查服失败：{exc}"
        text = self._motd_text(result)
        current = await self._preferences.get(scope, "motd_image")
        if current == "off":
            return text
        try:
            data = await asyncio.to_thread(render_motd_image, result)
        except Exception:
            return text
        if not data:
            return text
        safe = "".join(
            ch if ch.isalnum() or ch in ".-_" else "_" for ch in address
        )[:48] or "server"
        return CommandReply(
            text=text, image_name=f"motd-{safe}.png", image_data=data
        )

    async def _redeem_reply(self, event: MessageEvent, args: list[str]) -> str:
        if not args:
            return "用法：/redeem <重置码>"
        ok, reason = await self._reset_codes.redeem(args[0], event.context_key)
        if not ok:
            return f"兑换失败：{reason}"

        await self._quota.reset(event.context_key)
        usage = await self._quota.usage(event.context_key)
        subject = "本群" if event.kind == "group" else "你"
        lines = [f"兑换成功，{subject}的额度已重置："]
        for period, label in PERIOD_LABELS:
            item = usage[period]
            lines.append(f"{label}：剩余 {item['limit']} / {item['limit']}")
        return "\n".join(lines)

    def _scope(self, raw: str) -> str:
        value = (raw or "").strip()
        if not value:
            return ""
        if ":" in value:
            return value
        return f"group:{value}"

    async def _gencode_reply(
        self, event: MessageEvent, args: list[str]
    ) -> str:
        if not self._admins.is_admin(event.user_openid):
            return "仅管理员可以生成重置码。"
        try:
            count = int(args[0]) if args else 1
            days = int(args[1]) if len(args) > 1 else 30
        except ValueError:
            return "用法：/gencode [数量] [有效天数]"
        count = max(1, min(10, count))
        days = max(1, min(365, days))
        try:
            codes = await self._reset_codes.generate(count, days)
        except ResetCodeError as exc:
            return f"生成失败：{exc}"
        lines = ["已生成重置码（仅本次可见）：", *codes]
        lines.append(f"有效期 {days} 天；用户发送 /redeem <码> 兑换。")
        return "\n".join(lines)

    async def _reset_quota_reply(
        self, event: MessageEvent, args: list[str]
    ) -> str:
        if not self._admins.is_admin(event.user_openid):
            return "仅管理员可以重置额度。"
        if event.kind == "group" and not args:
            scope = event.context_key
        elif args:
            scope = self._scope(args[0])
        else:
            return "用法：/resetquota <群标识>"
        if not scope.startswith("group:"):
            return "只能重置群聊额度，请提供群标识。"
        await self._quota.reset(scope)
        return f"已重置群聊额度：{scope}"

    def _block_reply(self, event: MessageEvent, args: list[str]) -> str:
        if not self._admins.is_admin(event.user_openid):
            return "仅管理员可以拉黑用户。"
        if not args:
            return "用法：/block <用户标识>"
        target = normalize_identifier(args[0])
        if not target:
            return "用户标识无效。"
        if self._admins.is_admin(target):
            return "不能拉黑管理员。"
        added = self._blocks.add(target)
        return f"已拉黑：{target}" if added else f"已在黑名单：{target}"

    def _unblock_reply(self, event: MessageEvent, args: list[str]) -> str:
        if not self._admins.is_admin(event.user_openid):
            return "仅管理员可以解除拉黑。"
        if not args:
            return "用法：/unblock <用户标识>"
        target = normalize_identifier(args[0])
        removed = self._blocks.remove(target)
        return f"已解除拉黑：{target}" if removed else f"不在黑名单：{target}"

    async def _update_reply(self, event: MessageEvent) -> str:
        if not self._admins.is_admin(event.user_openid):
            return "仅管理员可以执行更新检查。"
        if self._updater is None:
            return "当前环境未启用更新功能。"
        return await self._updater.check_and_update()

    def _can_change_settings(self, event: MessageEvent) -> bool:
        """私聊可改自己的设置；群聊仅群主、群管理员或 Bot 管理员可改。"""
        if event.kind != "group":
            return True
        if self._admins is not None and self._admins.is_admin(event.user_openid):
            return True
        return (event.group_role or "").lower() in ("owner", "admin")

    def _profile_by_id(self, model_id: str | None):
        """按会话选定的模型标识取模型条目，Auto 返回 None。"""
        profiles = list(getattr(self._config, "llm_profiles", []) or [])
        if not model_id:
            return None
        return next((item for item in profiles if item.id == model_id), None)

    @staticmethod
    def _profile_levels_text(profile) -> str:
        return " / ".join(model_levels(profile))

    def _default_thinking(self, profile=None) -> str:
        if not self._config.llm_thinking_enabled:
            return "关闭"
        if profile is not None:
            return f"开启，强度 {profile.thinking_default}"
        return f"开启，强度 {self._config.llm_reasoning_effort}"

    def _thinking_label(self, value: str | None, profile=None) -> str:
        if value is None:
            if not self._config.llm_thinking_enabled:
                return "关闭"
            if profile is not None:
                value = profile.thinking_default
            else:
                value = self._config.llm_reasoning_effort
        return THINKING_LABELS.get(value, value)

    @staticmethod
    def _progress_label(value: str | None) -> str:
        if value in (None, "", "off", "none"):
            return "不显示"
        return "开启（仅显示调用）"

    def _stats_label(self, value: str | None) -> str:
        if value is None:
            return "开启" if self._config.output_stats_footer else "关闭"
        return "开启" if value == "on" else "关闭"
