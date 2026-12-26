"""跨消息续传：保存因长度上限被截断的剩余文本，供 /继续 分块取出。

v1.2.0 起续传内容落进 SQLite（ContextStore），重启后仍能 /继续；
没有传入 store 时退回内存实现（测试与单独使用场景）。
"""

from __future__ import annotations

import time

from services.markdown import split_markdown

CONTINUE_TTL = 3600.0  # 1 小时（仅内存实现使用）


def split_at_limit(text: str, limit: int) -> tuple[str, str]:
    """在 limit 附近优先按换行/句末切开，保证两段首尾相接、不重复不缺失。"""
    if limit <= 0:
        return "", text
    if len(text) <= limit:
        return text, ""

    cut = limit
    floor = max(1, limit // 2)
    for mark in ("\n", "。", "！", "？", "；", "，", ".", "!", "?", ";", ","):
        pos = text.rfind(mark, floor, limit)
        if pos >= floor:
            cut = pos + 1
            break
    return text[:cut], text[cut:]


class ContinuationStore:
    """按会话保存待续传文本；有 store 时写进数据库，重启不丢。"""

    def __init__(self, store=None) -> None:
        self._store = store
        self._items: dict[str, tuple[str, float]] = {}

    def put(self, key: str, text: str, *, task_id: str = "") -> None:
        if self._store is not None:
            self._store.put_continuation(key, text, task_id=task_id)
            return
        text = text or ""
        if not text:
            self._items.pop(key, None)
            return
        now = time.monotonic()
        if len(self._items) > 64:
            self._items = {
                item_key: item
                for item_key, item in self._items.items()
                if now - item[1] <= CONTINUE_TTL
            }
        self._items[key] = (text, now)

    def take(
        self, key: str, limit: int, markdown: bool = True
    ) -> tuple[str, str] | None:
        """取出下一段。返回 (本次内容, 剩余内容)；没有可续传内容时返回 None。"""
        if self._store is not None:
            return self._store.take_continuation(key, limit, markdown=markdown)
        item = self._items.get(key)
        if item is None:
            return None
        text, updated_at = item
        if time.monotonic() - updated_at > CONTINUE_TTL:
            self._items.pop(key, None)
            return None

        chunk, rest = split_markdown(text, limit) if markdown else split_at_limit(text, limit)
        if rest:
            self._items[key] = (rest, time.monotonic())
        else:
            self._items.pop(key, None)
        return chunk, rest

    def clear(self, key: str) -> None:
        if self._store is not None:
            self._store.clear_continuation(key)
            return
        self._items.pop(key, None)
