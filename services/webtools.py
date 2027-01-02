"""DeepSeek 联网搜索与网页抓取工具。

对应 DeepSeek 工具 API：
- 网页搜索 POST /v1/tools/search
- 网页抓取 POST /v1/tools/fetch

两个接口都按成功请求次数计费，失败、无结果不计费。
"""

from __future__ import annotations

import asyncio
import json
import logging
from urllib.parse import urlsplit

import aiohttp

from config import Config

logger = logging.getLogger(__name__)

SEARCH_TOOL = "web_search"
FETCH_TOOL = "web_fetch"
MAX_SEARCH_COUNT = 20
MAX_QUERY_CHARS = 10000
MAX_URL_CHARS = 8192
_RETRY_STATUSES = {408, 429, 500, 502, 503, 504}


class WebToolsError(RuntimeError):
    """联网搜索或网页抓取出错，会作为工具结果返回给模型。"""


def _validate_url(url: str) -> str:
    target = (url or "").strip()
    if not target:
        raise WebToolsError("URL 不能为空")
    if len(target) > MAX_URL_CHARS:
        raise WebToolsError("URL 过长")
    parts = urlsplit(target)
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        raise WebToolsError("URL 必须是 http 或 https 且包含主机名")
    if parts.username or parts.password:
        raise WebToolsError("URL 不能携带用户名或密码")
    return target


class WebTools:
    def __init__(self, config: Config, session: aiohttp.ClientSession) -> None:
        self._config = config
        self._session = session
        self._timeout = aiohttp.ClientTimeout(total=config.web_tool_timeout)

    @property
    def search_enabled(self) -> bool:
        return bool(self._config.web_search_enabled)

    @property
    def fetch_enabled(self) -> bool:
        return bool(self._config.web_fetch_enabled)

    @property
    def search_credits(self) -> int:
        return int(self._config.web_search_credits or 0)

    @property
    def fetch_credits(self) -> int:
        return int(self._config.web_fetch_credits or 0)

    def schemas(self) -> list[dict]:
        tools: list[dict] = []
        if self.search_enabled:
            tools.append(
                {
                    "type": "function",
                    "function": {
                        "name": SEARCH_TOOL,
                        "description": (
                            "联网搜索网页，返回若干结果的标题、链接、摘要与发布时间，"
                            "适用于查询实时信息、新闻和资料线索。需要查看正文时应再调用 web_fetch。"
                        ),
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "query": {
                                    "type": "string",
                                    "description": "搜索关键词；支持 site:github.com、lang:zh、after:2025 等搜索语法。",
                                },
                                "count": {
                                    "type": "integer",
                                    "description": (
                                        f"返回条数，范围 1 至 {MAX_SEARCH_COUNT}，"
                                        f"默认 {self._config.web_search_count}。"
                                    ),
                                },
                            },
                            "required": ["query"],
                        },
                    },
                }
            )
        if self.fetch_enabled:
            tools.append(
                {
                    "type": "function",
                    "function": {
                        "name": FETCH_TOOL,
                        "description": (
                            "抓取指定网页，返回页面标题与 Markdown 正文，仅支持 http 与 https 网址。"
                        ),
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "url": {"type": "string", "description": "要抓取的网页地址。"},
                                "max_chars": {
                                    "type": "integer",
                                    "description": (
                                        "正文最多返回的字符数，"
                                        f"默认 {self._config.web_fetch_max_chars}。"
                                    ),
                                },
                            },
                            "required": ["url"],
                        },
                    },
                }
            )
        return tools

    def parse_search(self, arguments: str) -> tuple[str, int]:
        try:
            args = json.loads(arguments or "{}")
        except ValueError as exc:
            raise WebToolsError("参数不是合法 JSON") from exc
        if not isinstance(args, dict):
            raise WebToolsError("参数必须是 JSON 对象")
        query = str(args.get("query") or "").strip()
        if not query:
            raise WebToolsError("搜索关键词不能为空")
        if len(query) > MAX_QUERY_CHARS:
            raise WebToolsError("搜索关键词过长")
        count = args.get("count")
        if count is None:
            count = self._config.web_search_count
        try:
            count = int(count)
        except (TypeError, ValueError) as exc:
            raise WebToolsError("count 必须是整数") from exc
        count = max(1, min(MAX_SEARCH_COUNT, count))
        return query, count

    def parse_fetch(self, arguments: str) -> tuple[str, int]:
        try:
            args = json.loads(arguments or "{}")
        except ValueError as exc:
            raise WebToolsError("参数不是合法 JSON") from exc
        if not isinstance(args, dict):
            raise WebToolsError("参数必须是 JSON 对象")
        url = _validate_url(str(args.get("url") or ""))
        max_chars = args.get("max_chars")
        if max_chars is None:
            max_chars = self._config.web_fetch_max_chars
        try:
            max_chars = int(max_chars)
        except (TypeError, ValueError) as exc:
            raise WebToolsError("max_chars 必须是整数") from exc
        max_chars = max(300, min(20000, max_chars))
        return url, max_chars

    def _url(self, path: str) -> str:
        return self._config.web_search_base_url.rstrip("/") + path

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._config.web_search_api_key}",
            "Content-Type": "application/json",
        }

    @staticmethod
    def _error_text(status: int, raw: str) -> str:
        detail = ""
        try:
            data = json.loads(raw)
            if isinstance(data, dict):
                err = data.get("error")
                if isinstance(err, dict):
                    detail = str(err.get("message") or "")
                elif err:
                    detail = str(err)
        except ValueError:
            detail = raw.strip()[:200]
        if status == 400:
            return f"请求参数有误：{detail or '服务返回 400'}"
        if status == 401:
            return "搜索密钥无效，请检查 WEB_SEARCH_API_KEY"
        if status == 402:
            return "搜索服务余额不足，请联系管理员充值"
        if status == 403:
            return "网页抓取被安全策略拒绝"
        if status == 404:
            return "未能获取该网页的可读内容"
        if status == 413:
            return "请求内容过大"
        if status == 429:
            return "请求过于频繁，请稍后再试"
        if status >= 500:
            return "联网服务暂时不可用，请稍后再试"
        return f"联网服务返回错误：HTTP {status} {detail}".strip()

    async def _post(self, path: str, payload: dict) -> dict:
        last_error = ""
        for attempt in range(3):
            try:
                async with self._session.post(
                    self._url(path),
                    json=payload,
                    headers=self._headers(),
                    timeout=self._timeout,
                ) as resp:
                    raw = await resp.text()
                    if resp.status == 200:
                        try:
                            data = json.loads(raw)
                        except ValueError as exc:
                            raise WebToolsError("联网服务返回了无法解析的内容") from exc
                        if not isinstance(data, dict):
                            raise WebToolsError("联网服务返回格式异常")
                        return data
                    if resp.status in _RETRY_STATUSES and attempt < 2:
                        last_error = f"HTTP {resp.status}"
                        await asyncio.sleep(0.8 * (attempt + 1))
                        continue
                    raise WebToolsError(self._error_text(resp.status, raw))
            except WebToolsError:
                raise
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                last_error = str(exc)
                if attempt < 2:
                    await asyncio.sleep(0.8 * (attempt + 1))
                    continue
                raise WebToolsError(f"联网请求失败：{last_error}") from exc
        raise WebToolsError(f"联网请求失败：{last_error or '未知错误'}")

    async def search(self, query: str, count: int) -> tuple[str, bool]:
        """返回 (给模型看的文本, 是否计费)。"""
        data = await self._post(
            "/v1/tools/search",
            {
                "type": "text",
                "query": query,
                "count": count,
                "need_content": False,
            },
        )
        results = data.get("results")
        if not isinstance(results, list) or not results:
            return "没有搜索到相关结果。", False
        items: list[dict] = []
        for item in results:
            if not isinstance(item, dict):
                continue
            entry: dict = {}
            title = str(item.get("title") or "").strip()
            url = str(item.get("url") or "").strip()
            summary = str(item.get("summary") or item.get("snippet") or "").strip()
            if title:
                entry["title"] = title
            if url:
                entry["url"] = url
            if summary:
                entry["summary"] = summary
            site = str(item.get("site_name") or "").strip()
            if site:
                entry["site"] = site
            date = str(item.get("date") or "").strip()
            if date:
                entry["date"] = date
            if entry:
                items.append(entry)
        if not items:
            return "没有搜索到相关结果。", False
        text = json.dumps(
            {"query": query, "count": len(items), "results": items},
            ensure_ascii=False,
        )
        cap = self._config.web_search_max_chars
        if len(text) > cap:
            text = text[: cap - 1].rstrip() + "…"
        return text, True

    async def fetch(self, url: str, max_chars: int) -> tuple[str, bool]:
        """返回 (给模型看的文本, 是否计费)。"""
        data = await self._post("/v1/tools/fetch", {"url": url})
        title = str(data.get("title") or "").strip()
        content = str(data.get("content") or "").strip()
        if not content:
            return "该网页没有可提取的正文。", False
        if len(content) > max_chars:
            content = content[:max_chars].rstrip() + "\n…（内容过长已截断）"
        text = f"[标题]{title or '无'}\n[链接]{url}\n\n{content}"
        return text, True
