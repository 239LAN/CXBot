"""CXBot 入口：QQ 机器人 + 对话模型。"""

from __future__ import annotations

import asyncio
import logging

import aiohttp

from bot import __version__
from bot.api import QQBotAPI
from bot.gateway import GatewayClient
from bot.handler import ChatHandler
from bot.token import AccessTokenManager
from config import Config
from services.admins import AdminStore
from services.asr import ASRClient
from services.blocklist import BlockStore
from services.console import ManualConsole
from services.context import ContextStore
from services.continuation import ContinuationStore
from services.llm import LLMClient
from services.imagegen import ImageClient
from services.imaging import PASSTHROUGH_LIMIT, PILLOW_AVAILABLE
from services.preferences import PreferenceStore
from services.quota import QuotaManager
from services.reset_codes import ResetCodeStore
from services.sandbox import CommandSandbox
from services.updater import Updater
from services.webtools import WebTools
from services.workspace import WorkspaceTools

logger = logging.getLogger(__name__)


async def run(config: Config) -> None:
    async with aiohttp.ClientSession() as session:
        tokens = AccessTokenManager(config, session)
        api = QQBotAPI(config, tokens, session)
        llm = LLMClient(config, session)
        workspace = WorkspaceTools(
            config.workspace_dir,
            config.workspace_quota_bytes,
            CommandSandbox(
                config.sandbox_mode,
                allow_network=config.sandbox_network,
                cpu_percent=config.sandbox_cpu_percent,
                memory_bytes=config.sandbox_memory_bytes,
                total_cpu_percent=config.sandbox_total_cpu_percent,
                total_memory_bytes=config.sandbox_total_memory_bytes,
                max_parallel=config.sandbox_max_parallel,
            ),
            cleanup_days=config.workspace_cleanup_days,
        )
        # 上下文存 SQLite（data/cxbot.db）；超长工具结果的溢出文件放在
        # 对应工作空间的 .cxbot-context/ 里，模型用 run_command 就能读到全文
        contexts = ContextStore(
            config.context_dir,
            db_path=config.context_db,
            blob_root=lambda key: workspace.root_for(key.split(":", 1)[-1]),
            # 溢出文件一样占用工作空间配额，写之前先核对剩余空间
            blob_quota=lambda key, quota: workspace.remaining_bytes(
                key.split(":", 1)[-1], quota_bytes=quota
            ),
        )
        quota = QuotaManager(
            config.quota_file,
            user_daily=config.quota_user_daily,
            user_weekly=config.quota_user_weekly,
            user_monthly=config.quota_user_monthly,
            global_daily=config.quota_global_daily,
            global_weekly=config.quota_global_weekly,
            global_monthly=config.quota_global_monthly,
            input_tokens_per_credit=config.quota_input_tokens_per_credit,
            credits_per_mb=config.quota_credits_per_mb,
            credits_per_second=config.quota_credits_per_second,
            credits_per_mb_network=config.quota_credits_per_mb_network,
        )

        preferences = PreferenceStore(config.settings_file)
        reset_codes = ResetCodeStore(config.reset_code_file)
        admins = AdminStore(config.admin_file)
        blocks = BlockStore(config.block_file)
        asr = ASRClient(config, session)
        image = ImageClient(config, session)
        web = WebTools(config, session)

        async def context_limit(key: str) -> int:
            """控制台按该会话的实际 /context 设置裁剪展示内容。"""
            raw = await preferences.get(key, "context")
            if not raw:
                return config.default_context_tokens
            try:
                value = int(raw)
            except (TypeError, ValueError):
                return config.default_context_tokens
            return max(1024, min(config.context_max_tokens, value))

        console = None
        continuations = ContinuationStore(contexts)
        if config.console_enabled:
            console = ManualConsole(
                api,
                config.console_file,
                history=config.console_history,
                max_chars=config.max_reply_chars,
                host=config.console_host,
                port=config.console_port,
                session_hours=config.console_session_hours,
                max_upload_mb=config.console_upload_mb,
                cookie_secure=config.console_cookie_secure,
                continuations=continuations,
                contexts=contexts,
                context_limit=context_limit,
            )
            try:
                await console.start()
            except Exception:
                logger.exception("网页控制台启动失败，机器人继续运行")
                console = None

        updater = Updater(config, session)

        handler = ChatHandler(
            config,
            api,
            llm,
            contexts,
            workspace,
            quota,
            preferences,
            reset_codes,
            admins,
            image,
            asr,
            blocks,
            console=console,
            updater=updater,
            continuations=continuations,
            web=web,
        )
        gateway = GatewayClient(
            config,
            api,
            tokens,
            handler.handle,
            on_group_event=handler.handle_group_event,
        )

        cleanup_task = asyncio.create_task(_cleanup_loop(workspace, admins))
        update_task = asyncio.create_task(updater.loop())

        logger.info("CXBot v%s 启动，AppID=%s", __version__, config.app_id)
        if not PILLOW_AVAILABLE:
            logger.warning(
                "未安装 Pillow，用户发来的图片无法压缩，超过 %d KB 的图片会被跳过；"
                "请执行 pip install Pillow",
                PASSTHROUGH_LIMIT // 1024,
            )
        try:
            await gateway.run()
        finally:
            cleanup_task.cancel()
            update_task.cancel()
            for task in (cleanup_task, update_task):
                try:
                    await task
                except asyncio.CancelledError:
                    pass
            await handler.shutdown()
            if console is not None:
                await console.stop()


async def _cleanup_loop(workspace: WorkspaceTools, admins: AdminStore) -> None:
    """定期清理长期未访问的工作空间文件（管理员空间跳过）。"""
    while True:
        try:
            await asyncio.to_thread(workspace.cleanup, admins.ids())
        except Exception:
            logger.exception("工作空间自动清理失败")
        await asyncio.sleep(6 * 3600)


def main() -> None:
    try:
        config = Config.from_env()
    except RuntimeError as exc:
        print(f"配置错误：{exc}")
        raise SystemExit(1)

    logging.basicConfig(
        level=getattr(logging, config.log_level, logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    try:
        asyncio.run(run(config))
    except KeyboardInterrupt:
        logger.info("已停止")


if __name__ == "__main__":
    main()
