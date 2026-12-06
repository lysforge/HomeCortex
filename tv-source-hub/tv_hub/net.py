"""安全网络请求、SSRF 防护、URL 规范化与 HMAC 签名模块。"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import ipaddress
import socket
import time
from typing import Any, Optional
from urllib.parse import parse_qs, urlencode, urljoin, urlparse, urlunparse

import aiohttp

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

MAX_REDIRECTS = 5
_DNS_CACHE: dict[str, tuple[list[str], float]] = {}
_DNS_TTL_SEC = 120.0


class UnsafeURLError(ValueError):
    """目标 URL 未通过协议或 SSRF 安全校验。"""


def is_public_ip(ip_str: str) -> bool:
    """检查单个 IP 是否为公网可路由地址（拦截私网/环回/元数据/保留段）。"""
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return not (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    )


def validate_url_syntax(url: str) -> str:
    """基础 URL 语法校验，仅允许 http/https。"""
    cleaned = (url or "").strip()
    if not cleaned or len(cleaned) > 2048:
        raise UnsafeURLError("URL 为空或超出长度限制")
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in ("http", "https"):
        raise UnsafeURLError(f"不支持的协议: {parsed.scheme}")
    if not parsed.hostname:
        raise UnsafeURLError("URL 缺少主机名")
    return cleaned


async def resolve_host_ips(hostname: str) -> list[str]:
    """异步解析主机名并缓存短时结果。"""
    host = hostname.strip().lower().rstrip(".")
    try:
        ipaddress.ip_address(host)
        return [host]
    except ValueError:
        pass

    now = time.monotonic()
    cached = _DNS_CACHE.get(host)
    if cached and cached[1] > now:
        return cached[0]

    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    ips = sorted({str(info[4][0]) for info in infos if info[4]})
    if not ips:
        raise UnsafeURLError(f"无法解析主机名: {host}")
    _DNS_CACHE[host] = (ips, now + _DNS_TTL_SEC)
    return ips


async def assert_safe_url(url: str, *, allow_private: bool = False) -> str:
    """校验 URL 协议与解析后的目标 IP，防止 SSRF 攻击。"""
    cleaned = validate_url_syntax(url)
    parsed = urlparse(cleaned)
    host = (parsed.hostname or "").lower()

    if not allow_private:
        if host in ("localhost", "localhost.localdomain") or host.endswith(".local") or host.endswith(".internal"):
            raise UnsafeURLError(f"禁止访问本地或内网主机: {host}")
        try:
            ips = await resolve_host_ips(host)
        except OSError as exc:
            raise UnsafeURLError(f"域名解析失败: {host} ({exc})") from exc
        for ip_str in ips:
            if not is_public_ip(ip_str):
                raise UnsafeURLError(f"禁止访问非公网 IP: {host} -> {ip_str}")
    return cleaned


def normalize_cms_base_url(raw_url: str) -> str:
    """规范化 MacCMS 采集接口 URL，去掉多余的 ?ac=list 等查询参数。"""
    url = (raw_url or "").strip()
    if not url:
        return ""
    parsed = urlparse(url)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        return ""
    # 去掉末尾多余查询参数（如 ?ac=list / ?ac=videolist），保留非 ac 参数
    qs = parse_qs(parsed.query, keep_blank_values=False)
    filtered_qs = {k: v for k, v in qs.items() if k.lower() not in ("ac", "pg", "t", "wd", "ids")}
    new_query = urlencode(filtered_qs, doseq=True) if filtered_qs else ""
    path = parsed.path or "/"
    normalized = urlunparse((
        parsed.scheme.lower(),
        parsed.netloc,
        path,
        "",
        new_query,
        "",
    ))
    return normalized


def unwrap_local_proxy_url(raw_url: str) -> Optional[str]:
    """清理 TVBox 本地代理前缀（如 127.0.0.1:9978/proxy?do=live&url=https://...）。

    若内层是合法公网 http(s) 地址则返回内层地址；若是无法解包的本地地址则返回 None。
    """
    url = (raw_url or "").strip()
    if not url:
        return None
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if host in ("127.0.0.1", "localhost", "::1") or host.startswith("192.168.") or host.startswith("10."):
        qs = parse_qs(parsed.query)
        for key in ("url", "u", "src"):
            vals = qs.get(key)
            if vals and vals[0].startswith(("http://", "https://")):
                inner = vals[0].strip()
                inner_host = (urlparse(inner).hostname or "").lower()
                if inner_host not in ("127.0.0.1", "localhost", "::1"):
                    return inner
        return None
    if parsed.scheme.lower() not in ("http", "https") or not host:
        return None
    return url


def sign_proxy_url(target_url: str, secret: str, ttl_sec: int) -> tuple[str, int, str]:
    """生成带过期时间的 HMAC-SHA256 代理参数 (encoded_u, exp, sig)。"""
    exp = int(time.time()) + max(60, ttl_sec)
    encoded_u = base64.urlsafe_b64encode(target_url.encode("utf-8")).decode("ascii").rstrip("=")
    msg = f"{encoded_u}.{exp}".encode("ascii")
    sig = hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()[:32]
    return encoded_u, exp, sig


def verify_proxy_url(encoded_u: str, exp_raw: str, sig: str, secret: str) -> Optional[str]:
    """校验 HMAC 签名与有效期，通过后还原目标 URL。"""
    if not encoded_u or not exp_raw or not sig:
        return None
    try:
        exp = int(exp_raw)
    except ValueError:
        return None
    if exp < int(time.time()):
        return None
    msg = f"{encoded_u}.{exp}".encode("ascii")
    expected = hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()[:32]
    if not hmac.compare_digest(expected, sig):
        return None
    pad = "=" * ((4 - len(encoded_u) % 4) % 4)
    try:
        decoded = base64.urlsafe_b64decode((encoded_u + pad).encode("ascii")).decode("utf-8")
    except Exception:
        return None
    try:
        return validate_url_syntax(decoded)
    except UnsafeURLError:
        return None


def create_http_session(*, total_timeout: float = 10.0, limit: int = 64) -> aiohttp.ClientSession:
    """创建统一的异步 HTTP 客户端会话（调用方负责关闭）。"""
    connector = aiohttp.TCPConnector(
        limit=limit,
        limit_per_host=8,
        ttl_dns_cache=120,
        ssl=False,
    )
    timeout = aiohttp.ClientTimeout(total=total_timeout, connect=min(4.0, total_timeout))
    headers = {
        "User-Agent": DEFAULT_UA,
        "Accept": "*/*",
    }
    return aiohttp.ClientSession(connector=connector, timeout=timeout, headers=headers)


async def safe_fetch_bytes(
    session: aiohttp.ClientSession,
    url: str,
    *,
    timeout_sec: float = 8.0,
    max_bytes: int = 2 * 1024 * 1024,
    headers: Optional[dict[str, str]] = None,
    allow_private: bool = False,
) -> tuple[int, str, dict[str, str], bytes]:
    """逐跳校验 SSRF 后安全抓取响应字节，限制最大读取体积。

    返回: (status_code, final_url, lower_headers, body_bytes)
    """
    current_url = await assert_safe_url(url, allow_private=allow_private)
    req_timeout = aiohttp.ClientTimeout(total=timeout_sec, connect=min(3.5, timeout_sec))

    for _ in range(MAX_REDIRECTS + 1):
        async with session.get(
            current_url,
            headers=headers,
            timeout=req_timeout,
            allow_redirects=False,
        ) as resp:
            if resp.status in (301, 302, 303, 307, 308):
                loc = resp.headers.get("Location", "").strip()
                if not loc:
                    return resp.status, current_url, {k.lower(): v for k, v in resp.headers.items()}, b""
                next_url = urljoin(current_url, loc)
                current_url = await assert_safe_url(next_url, allow_private=allow_private)
                continue

            chunks: list[bytes] = []
            total = 0
            async for chunk in resp.content.iter_chunked(16384):
                total += len(chunk)
                if total > max_bytes:
                    raise ValueError(f"响应体积超出上限 {max_bytes} 字节")
                chunks.append(chunk)
            lower_headers = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status, current_url, lower_headers, b"".join(chunks)

    raise ValueError("重定向次数超过限制")


async def safe_fetch_text(
    session: aiohttp.ClientSession,
    url: str,
    *,
    timeout_sec: float = 8.0,
    max_bytes: int = 2 * 1024 * 1024,
    headers: Optional[dict[str, str]] = None,
    allow_private: bool = False,
) -> tuple[int, str, dict[str, str], str]:
    """安全获取文本内容并自动兼容 UTF-8 / GB18030 解码。"""
    status, final_url, resp_headers, raw = await safe_fetch_bytes(
        session,
        url,
        timeout_sec=timeout_sec,
        max_bytes=max_bytes,
        headers=headers,
        allow_private=allow_private,
    )
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = raw.decode("gb18030", errors="replace")
    return status, final_url, resp_headers, text


async def safe_probe_stream_head(
    session: aiohttp.ClientSession,
    url: str,
    *,
    timeout_sec: float = 4.5,
    read_bytes: int = 4096,
    allow_private: bool = False,
) -> tuple[bool, int, str, str, bytes, float]:
    """探测视频流/M3U8首包连通性与耗时（只读取前几 KB，不下载整段视频）。

    返回: (ok, status, final_url, content_type, prefix_bytes, latency_ms)
    """
    t0 = time.monotonic()
    current_url = await assert_safe_url(url, allow_private=allow_private)
    req_timeout = aiohttp.ClientTimeout(total=timeout_sec, connect=min(3.0, timeout_sec))

    for _ in range(MAX_REDIRECTS + 1):
        async with session.get(current_url, timeout=req_timeout, allow_redirects=False) as resp:
            if resp.status in (301, 302, 303, 307, 308):
                loc = resp.headers.get("Location", "").strip()
                if not loc:
                    elapsed = (time.monotonic() - t0) * 1000.0
                    return False, resp.status, current_url, "", b"", elapsed
                next_url = urljoin(current_url, loc)
                current_url = await assert_safe_url(next_url, allow_private=allow_private)
                continue

            ctype = resp.headers.get("Content-Type", "").lower()
            prefix = await resp.content.read(read_bytes)
            elapsed = (time.monotonic() - t0) * 1000.0
            ok = 200 <= resp.status < 300 and len(prefix) > 0
            return ok, resp.status, current_url, ctype, prefix, elapsed

    elapsed = (time.monotonic() - t0) * 1000.0
    return False, 0, current_url, "", b"", elapsed


def append_query(base_url: str, params: dict[str, Any]) -> str:
    """安全拼接查询参数到已有 URL（保留 base_url 已有查询参数）。"""
    parsed = urlparse(base_url)
    existing = parse_qs(parsed.query, keep_blank_values=True)
    for k, v in params.items():
        if v is None or v == "":
            continue
        existing[str(k)] = [str(v)]
    new_query = urlencode(existing, doseq=True)
    return urlunparse((
        parsed.scheme,
        parsed.netloc,
        parsed.path or "/",
        parsed.params,
        new_query,
        "",
    ))
