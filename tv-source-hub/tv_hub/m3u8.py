"""M3U8 文本清洗、插播切片广告剔除与相对路径绝对化模块（零视频流中转）。"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import Optional
from urllib.parse import urljoin, urlparse

import aiohttp

from .net import safe_fetch_text

# L3 轻量 M3U8 文本短缓存: target_url -> (expires_at, cleaned_text, removed_count)
_M3U8_CACHE: dict[str, tuple[float, str, int]] = {}
_M3U8_CACHE_TTL = 300.0

_ATTR_URI_RE = re.compile(r'URI="([^"]+)"')
_EXTINF_DUR_RE = re.compile(r"#EXTINF:([0-9]+(?:\.[0-9]+)?)")
_BANDWIDTH_RE = re.compile(r"BANDWIDTH=(\d+)")
_RESOLUTION_RE = re.compile(r"RESOLUTION=(\d+)x(\d+)", re.IGNORECASE)

# 明显广告路径关键词（保守列表，避免误杀正片）
_AD_URL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)(/ad/|/ads/|/advert/|guanggao|ad_ts|adjump|insert_ad)"),
)


@dataclass
class _Segment:
    lines: list[str]
    uri: str
    duration: float


def _rewrite_tag_uri(line: str, base_url: str) -> str:
    def _repl(match: re.Match[str]) -> str:
        raw = match.group(1).strip()
        if not raw:
            return match.group(0)
        return f'URI="{urljoin(base_url, raw)}"'

    return _ATTR_URI_RE.sub(_repl, line)


def extract_best_variant_url(content: str, base_url: str) -> Optional[str]:
    """若是 HLS Master Playlist，按 (分辨率高×宽, 带宽) 综合提取最高画质子播放列表绝对 URL；否则返回 None。"""
    if "#EXT-X-STREAM-INF" not in content:
        return None
    lines = [ln.strip() for ln in content.splitlines() if ln.strip()]
    best_rank: tuple[int, int, int] = (-1, -1, -1)
    best_url: Optional[str] = None
    pending_rank: Optional[tuple[int, int, int]] = None

    for line in lines:
        if line.startswith("#EXT-X-STREAM-INF"):
            mb = _BANDWIDTH_RE.search(line)
            mr = _RESOLUTION_RE.search(line)
            bw = int(mb.group(1)) if mb else 0
            w = int(mr.group(1)) if mr else 0
            h = int(mr.group(2)) if mr else 0
            # 优先高分辨率（4K > 1080P > 720P），同分辨率或未标注分辨率时按最高码率
            pending_rank = (h, w, bw)
            continue
        if pending_rank is not None and not line.startswith("#"):
            abs_url = urljoin(base_url, line)
            if pending_rank > best_rank:
                best_rank = pending_rank
                best_url = abs_url
            pending_rank = None

    return best_url


def _segment_prefix(uri: str) -> tuple[str, str]:
    parsed = urlparse(uri)
    path_parts = [p for p in parsed.path.split("/") if p]
    parent = "/".join(path_parts[:-1])
    return parsed.netloc.lower(), parent


def _is_explicit_ad_uri(uri: str) -> bool:
    return any(pat.search(uri) for pat in _AD_URL_PATTERNS)


def _group_total_duration(group: list[_Segment]) -> float:
    return sum(seg.duration for seg in group)


def clean_m3u8_media_playlist(content: str, base_url: str) -> tuple[str, int]:
    """纯函数：清洗 Media Playlist 的插播广告分段并将所有 URI 重写为绝对 URL。

    返回: (rewritten_m3u8_text, removed_segment_count)
    """
    raw_lines = [ln.rstrip("\r") for ln in content.splitlines()]
    header_lines: list[str] = []
    footer_lines: list[str] = []
    groups: list[list[_Segment]] = [[]]

    pending_tags: list[str] = []
    pending_dur: float = 0.0
    in_segments = False

    for raw in raw_lines:
        line = raw.strip()
        if not line:
            continue
        if line == "#EXT-X-ENDLIST":
            footer_lines.append(line)
            continue
        if line == "#EXT-X-DISCONTINUITY":
            if groups[-1]:
                groups.append([])
            pending_tags.clear()
            pending_dur = 0.0
            in_segments = True
            continue

        if line.startswith("#"):
            rewritten = _rewrite_tag_uri(line, base_url)
            if line.startswith("#EXTINF:"):
                in_segments = True
                m = _EXTINF_DUR_RE.match(line)
                pending_dur = float(m.group(1)) if m else 0.0
                pending_tags.append(rewritten)
            elif in_segments or line.startswith(("#EXT-X-KEY", "#EXT-X-BYTERANGE", "#EXT-X-MAP", "#EXT-X-PROGRAM-DATE-TIME")):
                in_segments = True
                pending_tags.append(rewritten)
            else:
                header_lines.append(rewritten)
        else:
            in_segments = True
            abs_uri = urljoin(base_url, line)
            groups[-1].append(_Segment(lines=list(pending_tags), uri=abs_uri, duration=pending_dur))
            pending_tags.clear()
            pending_dur = 0.0

    groups = [g for g in groups if g]
    if not groups:
        return content, 0

    total_segments = sum(len(g) for g in groups)
    total_duration = sum(_group_total_duration(g) for g in groups)

    # 计算主内容特征（占比最高的 host 与目录前缀）
    prefix_durations: dict[tuple[str, str], float] = {}
    host_durations: dict[str, float] = {}
    for g in groups:
        for seg in g:
            host, parent = _segment_prefix(seg.uri)
            prefix_durations[(host, parent)] = prefix_durations.get((host, parent), 0.0) + max(seg.duration, 0.1)
            host_durations[host] = host_durations.get(host, 0.0) + max(seg.duration, 0.1)

    dominant_host = max(host_durations.items(), key=lambda kv: kv[1])[0] if host_durations else ""
    dominant_prefix = max(prefix_durations.items(), key=lambda kv: kv[1])[0] if prefix_durations else ("", "")

    kept_groups: list[list[_Segment]] = []
    removed_count = 0

    for idx, g in enumerate(groups):
        # 第一步：组内过滤明显广告 URL
        filtered = [s for s in g if not _is_explicit_ad_uri(s.uri)]
        removed_count += len(g) - len(filtered)
        if not filtered:
            continue

        # 第二步：多 DISCONTINUITY 场景下识别采集站常见的短插播广告段
        # 条件：存在 >= 2 段、当前段位于非唯一段、总时长 2~45s 且分片数 <= 18，
        # 并且域名或路径前缀相对主内容发生漂移，或夹在正片中间的极短孤立段
        g_dur = _group_total_duration(filtered)
        is_middle = 0 < idx < len(groups) - 1
        g_hosts = {_segment_prefix(s.uri)[0] for s in filtered}
        g_prefixes = {_segment_prefix(s.uri) for s in filtered}

        host_drifted = bool(dominant_host) and dominant_host not in g_hosts
        prefix_drifted = bool(dominant_prefix[0]) and dominant_prefix not in g_prefixes

        is_suspected_ad_group = (
            len(groups) >= 2
            and len(filtered) <= 18
            and 1.5 <= g_dur <= 45.0
            and total_duration >= 120.0
            and (host_drifted or (is_middle and prefix_drifted))
        )

        if is_suspected_ad_group:
            removed_count += len(filtered)
            continue

        kept_groups.append(filtered)

    # 安全护栏：若清洗掉过多内容（超过 40% 时长或剩余分片过少），回退保留全部分片只做绝对化
    kept_duration = sum(_group_total_duration(g) for g in kept_groups)
    kept_segments = sum(len(g) for g in kept_groups)
    if kept_segments < 2 or (total_duration > 0 and kept_duration < total_duration * 0.6):
        kept_groups = groups
        removed_count = 0

    out_lines: list[str] = []
    if not header_lines or not header_lines[0].startswith("#EXTM3U"):
        out_lines.append("#EXTM3U")
    out_lines.extend(header_lines)

    for g_idx, g in enumerate(kept_groups):
        if g_idx > 0:
            out_lines.append("#EXT-X-DISCONTINUITY")
        for seg in g:
            out_lines.extend(seg.lines)
            out_lines.append(seg.uri)

    out_lines.extend(footer_lines)
    return "\n".join(out_lines) + "\n", removed_count


def extract_first_segment_url(cleaned_m3u8: str) -> Optional[str]:
    """从已绝对化的 Media Playlist 中提取首个视频分片 URL（用于 4 级真流可播探活）。"""
    for raw in cleaned_m3u8.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith(("http://", "https://")):
            return line
    return None


async def fetch_and_clean_m3u8(
    session: aiohttp.ClientSession,
    target_url: str,
    *,
    allow_private: bool = False,
    timeout_sec: float = 8.0,
) -> tuple[str, int]:
    """拉取上游 M3U8 文本（支持最多 3 层 Master Playlist 跳转 + 5 分钟轻量文本缓存），清洗广告并返回重写后的文本。"""
    now = time.monotonic()
    cached = _M3U8_CACHE.get(target_url)
    if cached and cached[0] > now:
        return cached[1], cached[2]

    current_url = target_url
    for _ in range(3):
        status, final_url, _, text = await safe_fetch_text(
            session,
            current_url,
            timeout_sec=timeout_sec,
            max_bytes=2 * 1024 * 1024,
            allow_private=allow_private,
        )
        if status < 200 or status >= 300:
            raise ValueError(f"上游 M3U8 返回状态码 HTTP {status}")
        if "#EXTM3U" not in text[:512]:
            raise ValueError("上游响应不是有效的 M3U8 播放列表")

        variant = extract_best_variant_url(text, final_url)
        if variant:
            current_url = variant
            continue
        cleaned, removed = clean_m3u8_media_playlist(text, final_url)
        if len(_M3U8_CACHE) > 256:
            expired = [k for k, (exp, _, _) in _M3U8_CACHE.items() if exp <= now]
            for k in expired:
                _M3U8_CACHE.pop(k, None)
            if len(_M3U8_CACHE) > 256:
                _M3U8_CACHE.clear()
        _M3U8_CACHE[target_url] = (now + _M3U8_CACHE_TTL, cleaned, removed)
        return cleaned, removed

    raise ValueError("M3U8 嵌套层级过深")
