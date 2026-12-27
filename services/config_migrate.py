"""配置迁移器：把旧版本配置自动升级到当前版本。

版本 0：旧的 .env + config.py（模型列表写在 config.py 的 LLM_PROFILE_ROWS）
版本 1：统一的 config.yml，密钥只放在系统环境变量里

迁移分两步：先用旧版本的语法读（.env 键值、config.py 的模型表），
再按语义映射到新版本结构。迁移前会把旧文件另存备份。
"""

from __future__ import annotations

import ast
import logging
import os
import re
import shutil
import time
from pathlib import Path

from services import yamlite

logger = logging.getLogger(__name__)

CURRENT_VERSION = 1
SECRET_ENV_RE = re.compile(r"(_API_KEY|_SECRET)$")

_TRUTHY = {"1", "true", "yes", "on", "enabled"}


def _bool(value: object, default: bool) -> bool:
    if value is None:
        return default
    text = str(value).strip().lower()
    if not text:
        return default
    return text in _TRUTHY


def _int(value: object, default: int) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def _float(value: object, default: float) -> float:
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return default


def _parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def _read_legacy_profiles(path: Path) -> list[list[object]]:
    """从旧 config.py 里取 LLM_PROFILE_ROWS（只做字面量解析，不执行代码）。"""
    if not path.exists():
        return []
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (SyntaxError, OSError):
        logger.warning("旧 config.py 解析失败，模型表按默认处理：%s", path)
        return []
    for node in tree.body:
        target = ""
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            target = node.target.id
        elif isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(
            node.targets[0], ast.Name
        ):
            target = node.targets[0].id
        if target != "LLM_PROFILE_ROWS":
            continue
        try:
            rows = ast.literal_eval(node.value)
        except ValueError:
            logger.warning("LLM_PROFILE_ROWS 不是字面量，已跳过：%s", path)
            return []
        result = []
        for row in rows if isinstance(rows, list) else []:
            if isinstance(row, (list, tuple)) and len(row) >= 7:
                result.append(list(row))
        return result
    return []


def _catalog_from_text(text: str) -> list[dict]:
    """把 IMAGE_GEN_MODELS 那种「模型ID|倍率|说明;...」拆成结构化列表。"""
    models: list[dict] = []
    for chunk in (text or "").replace("\n", ";").split(";"):
        item = chunk.strip()
        if not item:
            continue
        parts = [part.strip() for part in item.split("|")]
        model = parts[0]
        if not model:
            continue
        rate = 1.0
        desc = ""
        if len(parts) > 1 and parts[1]:
            try:
                value = float(parts[1].rstrip("xX"))
            except ValueError:
                desc = "|".join(parts[1:]).strip()
            else:
                if value > 0:
                    rate = value
                    desc = "|".join(parts[2:]).strip()
                else:
                    desc = "|".join(parts[1:]).strip()
        elif len(parts) > 2:
            desc = "|".join(parts[2:]).strip()
        models.append({"id": model, "rate": rate, "description": desc})
    return models


def legacy_to_v1(directory: Path) -> tuple[dict, dict[str, str]]:
    """把 .env + config.py 读成当前版本（v1）的配置文档，返回（文档, 密钥）。"""
    env = _parse_env_file(directory / ".env")
    legacy_rows = _read_legacy_profiles(directory / "config.py")

    used_env: set[str] = set()

    def pick(*names: str, default: str = "") -> str:
        used_env.update(names)
        for name in names:
            value = env.get(name)
            if value:
                return value
        return default

    secrets: dict[str, str] = {}
    for key, value in env.items():
        if value and SECRET_ENV_RE.search(key):
            secrets[key] = value
    # 旧名字的密钥统一改到新名字下
    if env.get("DEEPSEEK_API_KEY") and not secrets.get("LLM_API_KEY"):
        secrets["LLM_API_KEY"] = env["DEEPSEEK_API_KEY"]
    if env.get("DASHSCOPE_API_KEY") and not secrets.get("ASR_API_KEY"):
        secrets["ASR_API_KEY"] = env["DASHSCOPE_API_KEY"]

    llm_key_env = "LLM_API_KEY"
    profiles: list[dict] = []
    for row in legacy_rows:
        pid, label, base, key_ref, model, rate, thinking = row[:7]
        pid = str(pid or "").strip()
        key_ref = str(key_ref or "").strip()
        if key_ref.startswith("sk-"):
            env_name = (
                "PROFILE_" + re.sub(r"[^A-Za-z0-9]+", "_", pid).upper() + "_API_KEY"
            )
            secrets[env_name] = key_ref
            key_env = env_name
        elif key_ref:
            key_env = key_ref
            if env.get(key_ref) and SECRET_ENV_RE.search(key_ref):
                secrets.setdefault(key_ref, env[key_ref])
        else:
            key_env = llm_key_env
        profiles.append(
            {
                "id": pid,
                "label": str(label or pid),
                "base_url": str(base or ""),
                "api_key_env": key_env,
                "model": str(model or ""),
                "rate": _float(rate, 1.0),
                "thinking": _bool(thinking, True),
            }
        )
    if not profiles:
        profiles.append(
            {
                "id": "default",
                "label": "默认模型",
                "base_url": "",
                "api_key_env": llm_key_env,
                "model": pick("LLM_MODEL", "DEEPSEEK_MODEL", default="deepseek-flash"),
                "rate": 1.0,
                "thinking": True,
            }
        )

    doc = {
        "version": 1,
        "bot": {
            "app_id": pick("QQ_APP_ID"),
            "client_secret_env": "QQ_CLIENT_SECRET",
            "token_url": pick(
                "QQ_TOKEN_URL", default="https://api.bot.qq.com/app/getAppAccessToken"
            ),
            "api_base": pick("QQ_API_BASE", default="https://api.sgroup.qq.com"),
            "intents": _int(pick("QQ_INTENTS", default="50331648"), 50331648),
            "system_prompt": pick("SYSTEM_PROMPT"),
            "max_reply_chars": _int(pick("MAX_REPLY_CHARS", default="500"), 500),
            "log_level": pick("LOG_LEVEL", default="INFO"),
            "request_timeout": _float(pick("REQUEST_TIMEOUT", default="15"), 15.0),
        },
        "llm": {
            "base_url": pick(
                "LLM_BASE_URL", "DEEPSEEK_BASE_URL", default="https://api.deepseek.com"
            ),
            "api_key_env": llm_key_env,
            "model": pick("LLM_MODEL", "DEEPSEEK_MODEL", default="deepseek-flash"),
            "temperature": _float(
                pick("LLM_TEMPERATURE", "DEEPSEEK_TEMPERATURE", default="0.8"), 0.8
            ),
            "thinking": pick("LLM_THINKING", "DEEPSEEK_THINKING", default="enabled"),
            "reasoning_effort": pick(
                "LLM_REASONING_EFFORT", "DEEPSEEK_REASONING_EFFORT", default="low"
            ),
            "tool_max_tokens": _int(
                pick("LLM_TOOL_MAX_TOKENS", "DEEPSEEK_TOOL_MAX_TOKENS", default="4096"),
                4096,
            ),
            "profiles": profiles,
        },
        "output": {
            "default_tokens": _int(
                pick("OUTPUT_DEFAULT_TOKENS", "DEEPSEEK_MAX_TOKENS", default="65536"),
                65536,
            ),
            "max_tokens": _int(
                pick("OUTPUT_MAX_TOKENS", "ADMIN_MAX_TOKENS", default="393216"), 393216
            ),
        },
        "context": {
            "default_tokens": _int(
                pick("CONTEXT_DEFAULT_TOKENS", default="393216"), 393216
            ),
            "max_tokens": _int(
                pick("CONTEXT_MAX_TOKENS", "ADMIN_CONTEXT_TOKENS", default="1048576"),
                1048576,
            ),
            "dir": pick("CONTEXT_DIR", default="data/contexts"),
            "db": pick("CONTEXT_DB", default="data/cxbot.db"),
        },
        "workspace": {
            "dir": pick("WORKSPACE_DIR", default="data/workspaces"),
            "quota_mb": _int(pick("WORKSPACE_QUOTA_MB", default="50"), 50),
            "admin_quota_mb": _int(pick("WORKSPACE_ADMIN_QUOTA_MB", default="1024"), 1024),
            "cleanup_days": _int(pick("WORKSPACE_CLEANUP_DAYS", default="30"), 30),
        },
        "sandbox": {
            "mode": pick("SANDBOX_MODE", default="bwrap"),
            "network": _bool(pick("SANDBOX_NETWORK", default="on"), True),
            "cpu_percent": _int(pick("SANDBOX_CPU_PERCENT", default="10"), 10),
            "memory_mb": _int(pick("SANDBOX_MEMORY_MB", default="256"), 256),
            "total_cpu_percent": _int(
                pick("SANDBOX_TOTAL_CPU_PERCENT", default="50"), 50
            ),
            "total_memory_mb": _int(pick("SANDBOX_TOTAL_MEMORY_MB", default="512"), 512),
            "max_parallel": _int(pick("SANDBOX_MAX_PARALLEL", default="0"), 0),
        },
        "quota": {
            "file": pick("QUOTA_FILE", default="data/quotas.json"),
            "user_daily": _int(pick("QUOTA_USER_DAILY", default="100"), 100),
            "user_weekly": _int(pick("QUOTA_USER_WEEKLY", default="400"), 400),
            "user_monthly": _int(pick("QUOTA_USER_MONTHLY", default="1000"), 1000),
            "global_daily": _int(pick("QUOTA_GLOBAL_DAILY", default="625"), 625),
            "global_weekly": _int(pick("QUOTA_GLOBAL_WEEKLY", default="3750"), 3750),
            "global_monthly": _int(pick("QUOTA_GLOBAL_MONTHLY", default="12500"), 12500),
            "tokens_per_credit": _int(
                pick("QUOTA_TOKENS_PER_CREDIT", default="1000"), 1000
            ),
            "credits_per_mb": _int(pick("QUOTA_CREDITS_PER_MB", default="10"), 10),
            "credits_per_second": _int(pick("QUOTA_CREDITS_PER_SECOND", default="100"), 100),
            "credits_per_mb_network": _int(
                pick("QUOTA_CREDITS_PER_MB_NET", default="1"), 1
            ),
        },
        "files": {
            "settings_file": pick("SETTINGS_FILE", default="data/settings.json"),
            "reset_code_file": pick("RESET_CODE_FILE", default="data/reset_codes.json"),
            "admin_file": pick("ADMIN_FILE", default="data/admins.json"),
            "block_file": pick("BLOCK_FILE", default="data/blocked.json"),
        },
        "attachment": {
            "max_count": _int(pick("ATTACHMENT_MAX_COUNT", default="4"), 4),
            "image_max_mb": _int(pick("IMAGE_MAX_MB", default="20"), 20),
            "image_total_mb": _int(pick("IMAGE_MAX_TOTAL_MB", default="2"), 2),
            "document_max_count": _int(pick("DOCUMENT_MAX_COUNT", default="3"), 3),
            "document_max_mb": _int(pick("DOCUMENT_MAX_MB", default="10"), 10),
            "document_max_chars": _int(pick("DOCUMENT_MAX_CHARS", default="8000"), 8000),
        },
        "voice": {
            "asr_enabled": _bool(pick("ASR_ENABLED", default="off"), False),
            "asr_base_url": pick(
                "ASR_BASE_URL", default="https://maas.qianwenaiapi.com/api/v1"
            ),
            "api_key_env": "ASR_API_KEY",
            "asr_model": pick("ASR_MODEL", default="fun-asr"),
            "asr_language": pick("ASR_LANGUAGE", default="zh"),
            "asr_timeout": _float(pick("ASR_TIMEOUT", default="60"), 60.0),
            "asr_max_chars": _int(pick("ASR_MAX_CHARS", default="2000"), 2000),
            "use_qq_asr_refer": _bool(pick("USE_QQ_ASR_REFER", default="on"), True),
            "max_count": _int(pick("VOICE_MAX_COUNT", default="2"), 2),
            "max_mb": _int(pick("VOICE_MAX_MB", default="10"), 10),
        },
        "console": {
            "enabled": _bool(pick("CONSOLE_ENABLED", default="on"), True),
            "host": pick("CONSOLE_HOST", default="0.0.0.0"),
            "port": _int(pick("CONSOLE_PORT", default="8080"), 8080),
            "file": pick("CONSOLE_FILE", default="data/console.json"),
            "history": _int(pick("CONSOLE_HISTORY", default="200"), 200),
            "session_hours": _float(pick("CONSOLE_SESSION_HOURS", default="12"), 12.0),
            "upload_mb": _int(pick("CONSOLE_UPLOAD_MB", default="20"), 20),
            "cookie_secure": _bool(pick("CONSOLE_COOKIE_SECURE", default="off"), False),
        },
        "auto_update": {
            "enabled": _bool(pick("AUTO_UPDATE_ENABLED", default="off"), False),
            "schedule": pick("AUTO_UPDATE_SCHEDULE", default="1h"),
            "pending_file": pick("UPDATE_PENDING_FILE", default="update/pending"),
            "helper_script": pick(
                "UPDATE_HELPER_SCRIPT", default="/usr/local/lib/cxbot-update.sh"
            ),
        },
        "image_gen": {
            "enabled": _bool(pick("IMAGE_GEN_ENABLED", default="off"), False),
            "base_url": pick("IMAGE_GEN_BASE_URL"),
            "api_key_env": "IMAGE_GEN_API_KEY",
            "models": _catalog_from_text(
                pick(
                    "IMAGE_GEN_MODELS",
                    default=(
                        "gpt-image-2|0.75;gpt-image-2.5|1;gpt-image-2.5-flare|1.25"
                        ";gpt-image-2.5-sunburst|1.5;gpt-image-2.6-flare|1.75"
                        ";gpt-image-2.6-sunburst|2;nano-banana-pro|5"
                    ),
                )
            ),
            "sizes": [
                size.strip()
                for size in pick(
                    "IMAGE_GEN_SIZES", default="1024x1024,1024x1792,1792x1024"
                ).split(",")
                if size.strip()
            ],
            "timeout": _float(pick("IMAGE_GEN_TIMEOUT", default="180"), 180.0),
            "credits": _int(pick("IMAGE_GEN_CREDITS", default="10000"), 10000),
            "max_mb": _int(pick("IMAGE_GEN_MAX_MB", default="20"), 20),
        },
        "web": {
            "search_enabled": _bool(pick("WEB_SEARCH_ENABLED", default="off"), False),
            "fetch_enabled": _bool(pick("WEB_FETCH_ENABLED", default="off"), False),
            "base_url": pick("WEB_SEARCH_BASE_URL", default="https://api.deepseek.com"),
            "api_key_env": "WEB_SEARCH_API_KEY",
            "search_count": _int(pick("WEB_SEARCH_COUNT", default="5"), 5),
            "search_credits": _int(pick("WEB_SEARCH_CREDITS", default="300"), 300),
            "fetch_credits": _int(pick("WEB_FETCH_CREDITS", default="200"), 200),
            "search_max_chars": _int(pick("WEB_SEARCH_MAX_CHARS", default="4000"), 4000),
            "fetch_max_chars": _int(pick("WEB_FETCH_MAX_CHARS", default="6000"), 6000),
            "timeout": _float(pick("WEB_TOOL_TIMEOUT", default="20"), 20.0),
        },
        "group_welcome": {
            "enabled": _bool(pick("GROUP_WELCOME_ENABLED", default="on"), True),
            "prompt": pick("GROUP_WELCOME_PROMPT"),
        },
    }

    for name, value in env.items():
        if not value:
            continue
        if name in used_env or SECRET_ENV_RE.search(name):
            continue
        logger.info("迁移时忽略已弃用或未识别的旧配置项：%s", name)
    return doc, secrets


def _write_config(path: Path, doc: dict) -> None:
    path.write_text(yamlite.dumps(doc), encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _backup(path: Path, stamp: str) -> Path | None:
    if not path.exists():
        return None
    backup = path.with_name(path.name + f".bak-{stamp}")
    shutil.copy2(path, backup)
    return backup


def ensure_config(directory: Path | str, name: str = "config.yml") -> bool:
    """确保配置是当前版本；发生了迁移返回 True。"""
    directory = Path(directory)
    path = directory / name
    stamp = time.strftime("%Y%m%d-%H%M%S")

    if path.exists():
        try:
            doc = yamlite.load(path)
        except yamlite.YamlError as exc:
            raise RuntimeError(f"{path.name} 解析失败：{exc}") from exc
        if not isinstance(doc, dict):
            raise RuntimeError(f"{path.name} 顶层必须是映射")
        version = doc.get("version")
        if not isinstance(version, int):
            raise RuntimeError(f"{path.name} 缺少整数 version 字段")
        if version == CURRENT_VERSION:
            return False
        if version > CURRENT_VERSION:
            raise RuntimeError(
                f"{path.name} 版本 {version} 高于当前程序支持的 {CURRENT_VERSION}，请升级程序"
            )
        backup = _backup(path, stamp)
        while version < CURRENT_VERSION:
            step = MIGRATIONS.get(version)
            if step is None:
                raise RuntimeError(f"缺少 {path.name} 从版本 {version} 开始的迁移步骤")
            doc = step(doc)
            version += 1
            doc["version"] = version
        _write_config(path, doc)
        logger.info("配置已从旧版本迁移到版本 %d，备份：%s", version, backup)
        return True

    # 没有 config.yml：尝试把旧版 .env + config.py 迁移过来
    if (directory / ".env").exists() or (directory / "config.py").exists():
        doc, secrets = legacy_to_v1(directory)
        for legacy in (".env", "config.py"):
            backup = _backup(directory / legacy, stamp)
            if backup is not None:
                logger.info("旧配置已备份：%s", backup)
        _write_config(path, doc)
        if secrets:
            secrets_path = directory / "secrets.env"
            lines = ["# 由迁移器从旧 .env 提取的密钥，请移到环境变量文件（如 /etc/cxbot/env）\n"]
            lines += [f"{key}={value}\n" for key, value in sorted(secrets.items())]
            secrets_path.write_text("".join(lines), encoding="utf-8")
            try:
                os.chmod(secrets_path, 0o600)
            except OSError:
                pass
            logger.info("已提取 %d 个密钥到 %s", len(secrets), secrets_path)
        logger.info("已从旧配置迁移生成 %s", path)
        return True
    return False


# 版本迁移步骤：输入旧版本文档，返回新版本文档（版本号由 ensure_config 写入）
MIGRATIONS: dict[int, object] = {}


def main(argv: list[str] | None = None) -> int:
    import sys

    args = list(sys.argv[1:] if argv is None else argv)
    directory = Path(args[0]) if args else Path(__file__).resolve().parent.parent
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        changed = ensure_config(directory)
    except RuntimeError as exc:
        print(f"迁移失败：{exc}")
        return 1
    print("已迁移" if changed else "配置已是当前版本")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
