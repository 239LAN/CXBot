"""URL 合法性校验：限制只访问 http/https 公网地址，防止 SSRF。"""

from __future__ import annotations

import ipaddress
from urllib.parse import urlsplit


class WebError(RuntimeError):
    """URL 或网络错误，会作为结果返回给模型。"""


def _validate_url(url: str) -> str:
    target = (url or "").strip()
    parts = urlsplit(target)
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        raise WebError("仅支持 http/https 公网 URL")
    host = parts.hostname.lower()
    if host in {"localhost", "127.0.0.1", "0.0.0.0", "::1"} or host.endswith(".local"):
        raise WebError("不允许访问本机或内网地址")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None and (
        ip.is_private
        or ip.is_loopback
        or ip.is_reserved
        or ip.is_link_local
        or ip.is_multicast
    ):
        raise WebError("不允许访问本机或内网地址")
    return target
