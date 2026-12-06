"""HomeCortex 统一后台安全防护核心（纯逻辑模块：账号密码策略、SVG 图形验证码、滑动窗口限流与自动封禁）。"""

from __future__ import annotations

import ipaddress
import math
import re
import secrets
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Optional

# 严禁使用的常见扫描字典高危用户名（全部按小写比对）
FORBIDDEN_USERNAMES: frozenset[str] = frozenset({
    "admin",
    "administrator",
    "root",
    "superuser",
    "superadmin",
    "sysadmin",
    "system",
    "operator",
    "guest",
    "test",
    "user",
    "default",
    "demo",
    "token",
    "homecortex",
    "xiaozhi",
})

COMMON_WEAK_PASSWORDS: frozenset[str] = frozenset({
    "1234567890",
    "123456789a",
    "password123",
    "admin12345",
    "qwerty1234",
    "abc1234567",
    "homecortex1",
})

_USERNAME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_-]{2,31}$")
# 去除易混淆字符 0/O/o, 1/I/l, 2/Z, 5/S
_CAPTCHA_ALPHABET = "346789ABCDEFGHJKLMNPQRTUVWXY"
_RAND_USER_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"

SECURITY_HEADERS: dict[str, str] = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "camera=(), geolocation=(), payment=()",
    "Content-Security-Policy": (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; "
        "media-src 'self' blob:; "
        "connect-src 'self'; "
        "frame-ancestors 'none'; "
        "base-uri 'self'; "
        "form-action 'self'"
    ),
}


def is_forbidden_username(username: str) -> bool:
    return (username or "").strip().lower() in FORBIDDEN_USERNAMES


def validate_username(username: str) -> tuple[bool, str]:
    u = (username or "").strip()
    if not u:
        return False, "账号不能为空"
    if not _USERNAME_RE.match(u):
        return False, "账号需 3–32 位，以字母开头，仅含字母、数字、下划线或连字符"
    if is_forbidden_username(u):
        return False, f"为防止暴力扫描，禁止使用高危默认账号名「{u}」"
    return True, ""


def validate_password_strength(password: str, username: str = "") -> tuple[bool, str]:
    pw = password or ""
    if len(pw) < 10:
        return False, "密码长度至少 10 位"
    if len(pw) > 128:
        return False, "密码长度不能超过 128 位"
    has_letter = any(c.isalpha() for c in pw)
    has_digit = any(c.isdigit() for c in pw)
    if not (has_letter and has_digit):
        return False, "密码必须同时包含字母和数字"
    if pw.lower() in COMMON_WEAK_PASSWORDS:
        return False, "密码过于常见，请换一个更复杂的密码"
    if username and len(username.strip()) >= 3 and username.strip().lower() in pw.lower():
        return False, "密码不能包含账号名"
    return True, ""


def generate_random_admin_username() -> str:
    suffix = "".join(secrets.choice(_RAND_USER_ALPHABET) for _ in range(6))
    return f"hc_{suffix}"


def generate_strong_password(length: int = 16) -> str:
    alphabet = "abcdefghjkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789!@#$%^&*"
    for _ in range(20):
        cand = "".join(secrets.choice(alphabet) for _ in range(max(12, length)))
        if any(c.islower() for c in cand) and any(c.isupper() for c in cand) and any(c.isdigit() for c in cand):
            return cand
    return "Hc" + secrets.token_urlsafe(12) + "9!"


_TRUSTED_PROXY_NETS = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
)


def _is_trusted_proxy_ip(ip_str: str) -> bool:
    try:
        ip = ipaddress.ip_address((ip_str or "").strip())
        if getattr(ip, "ipv4_mapped", None) is not None:
            ip = ip.ipv4_mapped  # type: ignore[assignment]
        return any(ip in net for net in _TRUSTED_PROXY_NETS)
    except ValueError:
        return False


def extract_client_ip(peer_ip: str, headers: dict[str, str] | Any) -> str:
    """仅当连接来自本机或内网反向代理时才信任代理转发头，防止公网直连伪造 X-Forwarded-For 绕过限流。"""
    peer = (peer_ip or "unknown").strip()
    if _is_trusted_proxy_ip(peer):
        real_ip = str(headers.get("X-Real-IP") or "").strip()
        if real_ip:
            return real_ip[:64]
        xff = str(headers.get("X-Forwarded-For") or "").strip()
        if xff:
            first = xff.split(",")[0].strip()
            if first:
                return first[:64]
    return peer[:64]


def _render_captcha_svg(code: str) -> str:
    """纯 Python 生成带旋转扭曲、干扰曲线与噪点的暗色暖金风格 SVG 图形验证码（零第三方图形库依赖）。"""
    width, height = 148, 46
    parts: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}">',
        f'<rect width="{width}" height="{height}" rx="8" fill="#121622"/>',
    ]

    # 背景微弱网格噪点
    for _ in range(28):
        cx = secrets.randbelow(width - 4) + 2
        cy = secrets.randbelow(height - 4) + 2
        r = 1 + (secrets.randbelow(10) / 10.0)
        op = 0.16 + (secrets.randbelow(20) / 100.0)
        color = secrets.choice(["#E5A04B", "#64748B", "#94A3B8"])
        parts.append(f'<circle cx="{cx}" cy="{cy}" r="{r:.1f}" fill="{color}" fill-opacity="{op:.2f}"/>')

    # 干扰贝塞尔曲线
    for _ in range(4):
        x1 = secrets.randbelow(24)
        y1 = secrets.randbelow(height)
        cx1 = 30 + secrets.randbelow(50)
        cy1 = secrets.randbelow(height)
        cx2 = 75 + secrets.randbelow(50)
        cy2 = secrets.randbelow(height)
        x2 = width - secrets.randbelow(20)
        y2 = secrets.randbelow(height)
        color = secrets.choice(["#E5A04B", "#475569", "#94A3B8"])
        sw = 1.1 + (secrets.randbelow(10) / 10.0)
        parts.append(
            f'<path d="M{x1},{y1} C{cx1},{cy1} {cx2},{cy2} {x2},{y2}" '
            f'fill="none" stroke="{color}" stroke-opacity="0.38" stroke-width="{sw:.1f}"/>'
        )

    # 随机倾斜、微移的字符
    palette = ["#F8FAFC", "#F3C677", "#E5A04B", "#E2E8F0"]
    step = (width - 24) // max(1, len(code))
    for i, ch in enumerate(code):
        x = 18 + i * step + secrets.randbelow(6) - 2
        y = 30 + secrets.randbelow(7) - 3
        rot = secrets.randbelow(33) - 16
        size = 22 + secrets.randbelow(5)
        color = secrets.choice(palette)
        parts.append(
            f'<text x="{x}" y="{y}" fill="{color}" font-family="ui-monospace,SFMono-Regular,Menlo,monospace" '
            f'font-size="{size}" font-weight="700" transform="rotate({rot} {x} {y})">{ch}</text>'
        )

    # 前景细横穿线
    ly1 = 10 + secrets.randbelow(26)
    ly2 = 10 + secrets.randbelow(26)
    parts.append(
        f'<line x1="6" y1="{ly1}" x2="{width - 6}" y2="{ly2}" stroke="#E5A04B" stroke-opacity="0.32" stroke-width="1.2"/>'
    )
    parts.append("</svg>")
    return "".join(parts)


@dataclass
class _CaptchaItem:
    answer: str
    expires_at: float
    client_ip: str


class CaptchaStore:
    """一次性图形验证码存储（防重放、带 TTL 与容量上限）。"""

    def __init__(self, ttl_sec: int = 180, max_items: int = 2000) -> None:
        self.ttl_sec = ttl_sec
        self.max_items = max_items
        self._lock = threading.Lock()
        self._items: dict[str, _CaptchaItem] = {}

    def issue(self, client_ip: str = "") -> dict[str, Any]:
        now = time.monotonic()
        code = "".join(secrets.choice(_CAPTCHA_ALPHABET) for _ in range(4))
        cid = secrets.token_urlsafe(18)
        svg = _render_captcha_svg(code)
        with self._lock:
            self._prune_locked(now)
            if len(self._items) >= self.max_items:
                # 淘汰最早插入的项，避免内存无限增长
                oldest_key = next(iter(self._items))
                self._items.pop(oldest_key, None)
            self._items[cid] = _CaptchaItem(answer=code, expires_at=now + self.ttl_sec, client_ip=client_ip)
        return {"captcha_id": cid, "svg": svg, "expires_in": self.ttl_sec}

    def verify_and_consume(self, captcha_id: str, user_code: str) -> tuple[bool, str]:
        cid = (captcha_id or "").strip()
        ans = (user_code or "").strip().upper()
        if not cid or not ans:
            return False, "请输入图形验证码"
        now = time.monotonic()
        with self._lock:
            # 无论验证成功与否，一次性弹出销毁，杜绝同一验证码被重放爆破
            item = self._items.pop(cid, None)
            self._prune_locked(now)
        if item is None or item.expires_at <= now:
            return False, "验证码已过期，请点击刷新"
        if not secrets.compare_digest(item.answer, ans):
            return False, "图形验证码错误"
        return True, ""

    def _prune_locked(self, now: float) -> None:
        expired = [k for k, v in self._items.items() if v.expires_at <= now]
        for k in expired:
            self._items.pop(k, None)


@dataclass
class _LoginFailRecord:
    failures: int = 0
    locked_until: float = 0.0
    last_fail_at: float = 0.0


class SecurityRateLimiter:
    """基于滑动窗口的多级限流与登录失败阶梯封禁控制器。"""

    def __init__(self, max_keys: int = 4000) -> None:
        self.max_keys = max_keys
        self._lock = threading.Lock()
        self._windows: dict[tuple[str, str], deque[float]] = {}
        self._login_fails: dict[str, _LoginFailRecord] = {}

    def allow_request(self, bucket: str, client_ip: str, *, limit: int, window_sec: float) -> tuple[bool, int]:
        """滑动窗口限流。返回 (是否放行, 若被限流需等待秒数)。"""
        now = time.monotonic()
        key = (bucket, client_ip)
        with self._lock:
            if len(self._windows) >= self.max_keys and key not in self._windows:
                self._cleanup_windows_locked(now)
            dq = self._windows.get(key)
            if dq is None:
                dq = deque()
                self._windows[key] = dq
            cutoff = now - window_sec
            while dq and dq[0] <= cutoff:
                dq.popleft()
            if len(dq) >= limit:
                retry = max(1, int(math.ceil(dq[0] + window_sec - now)))
                return False, retry
            dq.append(now)
            return True, 0

    def check_login_locked(self, client_ip: str) -> tuple[bool, int]:
        """检查该 IP 是否处于登录失败封禁期。返回 (是否锁定, 剩余秒数)。"""
        now = time.monotonic()
        with self._lock:
            rec = self._login_fails.get(client_ip)
            if not rec:
                return False, 0
            if rec.locked_until > now:
                return True, max(1, int(math.ceil(rec.locked_until - now)))
            # 距上次失败超过 1 小时自动清零累计
            if now - rec.last_fail_at > 3600.0:
                self._login_fails.pop(client_ip, None)
            return False, 0

    def record_login_failure(self, client_ip: str) -> tuple[int, int]:
        """记录登录失败。返回 (当前连续失败次数, 触发的锁定秒数 0 表示未锁)。"""
        now = time.monotonic()
        with self._lock:
            if len(self._login_fails) >= self.max_keys and client_ip not in self._login_fails:
                self._cleanup_fails_locked(now)
            rec = self._login_fails.get(client_ip)
            if rec is None or (now - rec.last_fail_at > 3600.0 and rec.locked_until <= now):
                rec = _LoginFailRecord()
                self._login_fails[client_ip] = rec
            rec.failures += 1
            rec.last_fail_at = now
            lock_sec = 0
            if rec.failures >= 10:
                lock_sec = 3600
                rec.locked_until = now + lock_sec
            elif rec.failures >= 5:
                lock_sec = 900
                rec.locked_until = now + lock_sec
            return rec.failures, lock_sec

    def clear_login_failure(self, client_ip: str) -> None:
        with self._lock:
            self._login_fails.pop(client_ip, None)

    def snapshot_locked_ips(self) -> list[dict[str, Any]]:
        now = time.monotonic()
        out: list[dict[str, Any]] = []
        with self._lock:
            for ip, rec in list(self._login_fails.items()):
                if rec.locked_until > now:
                    out.append({
                        "ip": ip,
                        "failures": rec.failures,
                        "retry_after_sec": max(1, int(math.ceil(rec.locked_until - now))),
                    })
                elif now - rec.last_fail_at > 3600.0:
                    self._login_fails.pop(ip, None)
        return out

    def _cleanup_windows_locked(self, now: float) -> None:
        stale = [k for k, dq in self._windows.items() if not dq or (now - dq[-1]) > 600.0]
        for k in stale[: len(stale) // 2 + 1]:
            self._windows.pop(k, None)

    def _cleanup_fails_locked(self, now: float) -> None:
        stale = [k for k, rec in self._login_fails.items() if rec.locked_until <= now and (now - rec.last_fail_at) > 3600.0]
        for k in stale:
            self._login_fails.pop(k, None)
