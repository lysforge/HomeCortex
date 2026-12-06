"""直播源解析、频道归一化、优选排序与 M3U 原子快照生成模块。"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Optional

from .config import (
    CHANNEL_CANONICAL_RULES,
    DEFAULT_BLOCKED_CATEGORY_KEYWORDS,
    DEFAULT_BLOCKED_TITLE_KEYWORDS,
    GROUP_PRIORITY,
)
from .net import unwrap_local_proxy_url

_EXTINF_GROUP_RE = re.compile(r'group-title="([^"]*)"', re.IGNORECASE)
_EXTINF_LOGO_RE = re.compile(r'tvg-logo="([^"]*)"', re.IGNORECASE)
_NORM_STRIP_RE = re.compile(r"[\s_\-\.\[\]【】()（）|·•/]+")
_QUALITY_SUFFIX_RE = re.compile(r"(?i)(超高清|高清|标清|蓝光|原画|fhd|uhd|hd|sd|1080p|720p|4k|8k|ipv6|ipv4|备用\d*|线路\d*)+$")
_CCTV_NUM_RE = re.compile(r"(?i)^cctv[\-\s]*(\d+\+?)(?:[^\d+].*)?$")

# 预构建别名查表: normalized_alias -> (canonical_name, canonical_group, order_index)
_ALIAS_INDEX: dict[str, tuple[str, str, int]] = {}
_CANONICAL_ORDER: dict[str, int] = {}

for _idx, (_cname, _cgroup, _aliases) in enumerate(CHANNEL_CANONICAL_RULES):
    _CANONICAL_ORDER[_cname] = _idx
    for _alias in (_cname, *_aliases):
        _key = _NORM_STRIP_RE.sub("", _alias).lower()
        if _key and _key not in _ALIAS_INDEX:
            _ALIAS_INDEX[_key] = (_cname, _cgroup, _idx)

_LIVE_BLOCKED_WORDS: tuple[str, ...] = (
    *DEFAULT_BLOCKED_CATEGORY_KEYWORDS,
    *DEFAULT_BLOCKED_TITLE_KEYWORDS,
    "赌场",
    "博彩",
    "美女热舞",
    "深夜",
    "测试频道",
    "公告",
    "微信",
    "公众号",
    "联系",
    "收费",
)


def is_blocked_live_entry(channel_name: str, group_name: str) -> bool:
    combined = f"{channel_name} {group_name}".lower()
    return any(w in combined for w in _LIVE_BLOCKED_WORDS)


def normalize_channel(raw_name: str, raw_group: str = "") -> tuple[str, str]:
    """将五花八门的直播频道名归一化为 (标准频道名, 标准分组)。"""
    name = (raw_name or "").strip()
    group = (raw_group or "").strip()
    if not name:
        return "", "其他频道"

    compact = _NORM_STRIP_RE.sub("", name).lower()
    if compact in _ALIAS_INDEX:
        cname, cgroup, _ = _ALIAS_INDEX[compact]
        return cname, cgroup

    stripped = _QUALITY_SUFFIX_RE.sub("", compact).strip()
    if stripped in _ALIAS_INDEX:
        cname, cgroup, _ = _ALIAS_INDEX[stripped]
        return cname, cgroup

    m_cctv = _CCTV_NUM_RE.match(name.strip())
    if m_cctv:
        num_key = f"cctv{m_cctv.group(1).lower()}"
        if num_key in _ALIAS_INDEX:
            cname, cgroup, _ = _ALIAS_INDEX[num_key]
            return cname, cgroup

    # 归一化分组
    g_lower = f"{name} {group}".lower()
    if "cctv" in g_lower or "央视" in g_lower:
        norm_group = "央视频道"
    elif "卫视" in name:
        norm_group = "卫视频道"
    elif any(k in g_lower for k in ("少儿", "卡通", "动画", "炫动", "卡酷", "金鹰卡通")):
        norm_group = "少儿动画"
    elif any(k in g_lower for k in ("电影", "影院", "影视", "剧场", "chc", "轮播")):
        norm_group = "影视频道"
    elif any(k in g_lower for k in ("凤凰", "翡翠", "明珠", "港", "澳", "台")):
        norm_group = "港澳精选"
    elif any(k in g_lower for k in ("新闻", "综合", "都市", "民生", "公共", "生活", "地方", "省", "市")):
        norm_group = "地方频道"
    else:
        norm_group = "其他频道"

    clean_name = re.sub(r"\s+", " ", name).strip()
    return clean_name, norm_group


def _clean_stream_url(raw_url: str, *, allow_ipv6: bool = False, allow_private: bool = False) -> Optional[str]:
    # 国内 TXT 源常用 "http://a.m3u8$线路1"
    part = (raw_url or "").split("$", 1)[0].strip()
    if not part:
        return None
    if allow_private:
        unwrapped = unwrap_local_proxy_url(part) or (part if part.startswith(("http://", "https://")) else None)
    else:
        unwrapped = unwrap_local_proxy_url(part)
    if not unwrapped:
        return None
    if len(unwrapped) > 1500:
        return None
    # 家庭电视盒子多数仅具备 IPv4 路由，默认过滤纯字面 IPv6 直播流避免占位失效
    if not allow_ipv6 and re.match(r"^https?://\[[0-9a-fA-F:]+\]", unwrapped):
        return None
    return unwrapped


def parse_live_playlist(text: str, origin_seed: str = "", *, allow_private: bool = False) -> list[dict[str, str]]:
    """纯函数：同时兼容解析标准 M3U 和国内 TXT (分组,#genre# / 频道名,URL) 直播订阅文本。"""
    if not text or not text.strip():
        return []

    results: list[dict[str, str]] = []
    seen_urls: set[str] = set()
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]

    is_m3u = any(ln.startswith("#EXTM3U") or ln.startswith("#EXTINF:") for ln in lines[:20])

    if is_m3u:
        cur_name = ""
        cur_group = ""
        cur_logo = ""
        for line in lines:
            if line.startswith("#EXTINF:"):
                mg = _EXTINF_GROUP_RE.search(line)
                ml = _EXTINF_LOGO_RE.search(line)
                cur_group = mg.group(1).strip() if mg else ""
                cur_logo = ml.group(1).strip() if ml else ""
                comma_idx = line.rfind(",")
                cur_name = line[comma_idx + 1 :].strip() if comma_idx != -1 else ""
            elif line.startswith("#"):
                continue
            else:
                url = _clean_stream_url(line, allow_private=allow_private)
                if url and cur_name and url not in seen_urls:
                    if not is_blocked_live_entry(cur_name, cur_group):
                        norm_name, norm_group = normalize_channel(cur_name, cur_group)
                        if norm_name:
                            seen_urls.add(url)
                            results.append({
                                "channel_name": cur_name,
                                "norm_name": norm_name,
                                "group_name": norm_group,
                                "logo": cur_logo,
                                "url": url,
                                "origin_seed": origin_seed,
                            })
                cur_name = ""
                cur_group = ""
                cur_logo = ""
        return results

    # TXT 格式：分组名,#genre# + 频道名,URL1#URL2
    current_group = ""
    for line in lines:
        if line.startswith("#") or line.startswith("//"):
            continue
        if ",#genre#" in line.lower():
            current_group = line.split(",", 1)[0].strip()
            continue
        if "," not in line:
            continue
        raw_name, raw_urls = line.split(",", 1)
        ch_name = raw_name.strip()
        if not ch_name or not raw_urls.strip():
            continue
        if is_blocked_live_entry(ch_name, current_group):
            continue
        norm_name, norm_group = normalize_channel(ch_name, current_group)
        if not norm_name:
            continue
        for candidate in raw_urls.split("#"):
            url = _clean_stream_url(candidate, allow_private=allow_private)
            if not url or url in seen_urls:
                continue
            seen_urls.add(url)
            results.append({
                "channel_name": ch_name,
                "norm_name": norm_name,
                "group_name": norm_group,
                "logo": "",
                "url": url,
                "origin_seed": origin_seed,
            })

    return results


def _resolution_rank(resolution: str) -> int:
    r = (resolution or "").lower()
    if "4k" in r or "2160" in r:
        return 4
    if "1080" in r:
        return 3
    if "720" in r:
        return 2
    if r:
        return 1
    return 0


def build_live_m3u(
    healthy_streams: list[dict[str, Any]],
    *,
    max_per_channel: int = 3,
    epg_url: str = "",
) -> tuple[str, int, int]:
    """根据已测活健康流构建去重排序后的标准 M3U 文本。

    返回: (m3u_text, unique_channel_count, total_line_count)
    """
    by_channel: dict[str, list[dict[str, Any]]] = {}
    for st in healthy_streams:
        norm = str(st.get("norm_name") or "").strip()
        if not norm:
            continue
        by_channel.setdefault(norm, []).append(st)

    def _channel_sort_key(item: tuple[str, list[dict[str, Any]]]) -> tuple[int, int, str]:
        cname, streams = item
        grp = str(streams[0].get("group_name") or "其他频道")
        g_prio = GROUP_PRIORITY.get(grp, 80)
        c_order = _CANONICAL_ORDER.get(cname, 9999)
        return (g_prio, c_order, cname)

    sorted_channels = sorted(by_channel.items(), key=_channel_sort_key)

    header = f'#EXTM3U x-tvg-url="{epg_url}"' if epg_url else "#EXTM3U"
    lines: list[str] = [header]
    total_streams = 0

    for cname, streams in sorted_channels:
        # 同频道按：已验证有视频轨 > 高清晰度 > 低延迟 排序
        ranked = sorted(
            streams,
            key=lambda s: (
                0 if int(s.get("has_video") or 0) else 1,
                -_resolution_rank(str(s.get("resolution") or "")),
                int(s.get("latency_ms") or 99999),
            ),
        )[: max(1, max_per_channel)]

        for st in ranked:
            grp = str(st.get("group_name") or "其他频道").replace('"', "")
            logo = str(st.get("logo") or "").replace('"', "")
            url = str(st.get("url") or "").strip()
            if not url:
                continue
            attrs = [f'tvg-name="{cname}"', f'group-title="{grp}"']
            if logo:
                attrs.append(f'tvg-logo="{logo}"')
            lines.append(f"#EXTINF:-1 {' '.join(attrs)},{cname}")
            lines.append(url)
            total_streams += 1

    return "\n".join(lines) + "\n", len(sorted_channels), total_streams


def write_text_atomic(path: Path, content: str) -> None:
    """原子写入快照文件，防止客户端读到半截内容。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, path)
