"""云端虚拟 MacCMS v10 点播聚合网关：智能搜索重排、家庭纯净过滤、多线路合并与去广告包装。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
import xml.etree.ElementTree as ET
from typing import Any, Optional
from urllib.parse import quote

import aiohttp

from .config import (
    CATEGORY_KEYWORDS,
    DEFAULT_BLOCKED_CATEGORY_KEYWORDS,
    DEFAULT_BLOCKED_TITLE_KEYWORDS,
    HubConfig,
    SEARCH_NOISE_PREFIXES,
    SEARCH_NOISE_SUFFIXES,
    STANDARD_CATEGORIES,
)
from .net import append_query, safe_fetch_text, sign_proxy_url
from .store import HubStore

log = logging.getLogger("tv_hub.vod")

_TITLE_CLEAN_RE = re.compile(r"[\s《》〈〉「」【】\[\]()（）:：·\-—_!,，.。?？'\"`]+")
_SEASON_EP_RE = re.compile(r"(第\s*\d+\s*[集期话]|全\d+集|更新至\d+集?)")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_STD_CAT_NAME: dict[int, str] = {int(c["type_id"]): str(c["type_name"]) for c in STANDARD_CATEGORIES}
_STD_CAT_PID: dict[int, int] = {int(c["type_id"]): int(c.get("type_pid", 0)) for c in STANDARD_CATEGORIES}


def map_to_standard_category(raw_type_name: str, title: str = "") -> int:
    """将上游任意分类名映射到标准家庭客厅分类 ID（严格优先按 raw_type_name 匹配，避免被片名误导）。"""
    raw_low = (raw_type_name or "").strip().lower()
    if raw_low:
        for cat_id, keywords in CATEGORY_KEYWORDS:
            if any(kw in raw_low for kw in keywords):
                return cat_id
    title_low = (title or "").strip().lower()
    if title_low:
        for cat_id, keywords in CATEGORY_KEYWORDS:
            if any(kw in title_low for kw in keywords):
                return cat_id
    return 106


def category_matches_filter(item_cat_id: int, filter_cat_id: int) -> bool:
    """支持父分类 ID（如 1=电影, 2=电视剧, 3=动漫）匹配其下全部子分类，也支持子分类精确匹配。"""
    if item_cat_id == filter_cat_id:
        return True
    return _STD_CAT_PID.get(item_cat_id, 0) == filter_cat_id


def is_blocked_vod_item(type_name: str, title: str, remarks: str = "") -> bool:
    """家庭客厅纯净过滤：拦截伦理、福利、成人、解说等不适合电视浏览的内容。"""
    t_low = (type_name or "").lower()
    if any(kw in t_low for kw in DEFAULT_BLOCKED_CATEGORY_KEYWORDS):
        return True
    name_low = f"{title or ''} {remarks or ''}".lower()
    if any(kw in name_low for kw in DEFAULT_BLOCKED_TITLE_KEYWORDS):
        return True
    return False


def normalize_title_key(title: str) -> str:
    """生成用于同名影片归并的紧凑标题键。"""
    s = _TITLE_CLEAN_RE.sub("", (title or "").strip()).lower()
    return s


def build_search_queries(raw_query: str) -> list[str]:
    """智能搜索词清洗：保留原词的同时，剥离“新版/高清/全集/第X集”等口语噪声生成核心主词。"""
    q = re.sub(r"\s+", " ", (raw_query or "").strip())
    if not q:
        return []
    candidates: list[str] = [q]

    cleaned = _SEASON_EP_RE.sub("", q).strip()
    changed = True
    while changed and cleaned:
        changed = False
        for pref in SEARCH_NOISE_PREFIXES:
            if cleaned.startswith(pref) and len(cleaned) - len(pref) >= 2:
                cleaned = cleaned[len(pref) :].strip(" ：:-")
                changed = True
        for suf in SEARCH_NOISE_SUFFIXES:
            if cleaned.endswith(suf) and len(cleaned) - len(suf) >= 2:
                cleaned = cleaned[: -len(suf)].strip(" ：:-")
                changed = True

    if cleaned and cleaned != q and len(cleaned) >= 2:
        candidates.append(cleaned)
    return candidates


def compute_vod_id(merge_key: str) -> int:
    """生成稳定且兼容 Android 32 位有符号整数上限的正整数 vod_id（100000 ~ 2000000000）。"""
    digest = hashlib.sha1(merge_key.encode("utf-8")).digest()
    val = int.from_bytes(digest[:4], "big") % 1_999_000_000
    return val + 100_000


def score_title_relevance(raw_query: str, core_query: str, title: str, *, year: str = "", episodes_count: int = 0) -> float:
    """给搜索结果按相关性打分，彻底解决“新版三国演义播成照相馆的秘密”这类错配问题。"""
    norm_t = normalize_title_key(title)
    norm_raw = normalize_title_key(raw_query)
    norm_core = normalize_title_key(core_query)
    if not norm_t:
        return -100.0

    score = 0.0
    # 精确匹配最高优先级
    if norm_t == norm_raw or (norm_core and norm_t == norm_core):
        score += 120.0
    elif norm_core and (norm_t.startswith(norm_core) or norm_core.startswith(norm_t)):
        # 前缀重合，按长度差适度衰减
        diff = abs(len(norm_t) - len(norm_core))
        score += max(65.0, 98.0 - diff * 4.5)
    elif norm_core and norm_core in norm_t:
        diff = len(norm_t) - len(norm_core)
        score += max(45.0, 82.0 - diff * 3.5)
    elif norm_raw and norm_raw in norm_t:
        score += 75.0
    else:
        # 仅靠字符交集（如搜“新版三国演义”只撞上“新版”两个字）必须大幅降权！
        q_chars = set(norm_core or norm_raw)
        if q_chars:
            overlap = len(q_chars.intersection(set(norm_t))) / len(q_chars)
            score += overlap * 25.0 - 20.0

    # 如果用户明确带了“新版”，给较新年份加分；带“老版/经典版”，给较早年份加分
    y_int = 0
    if year and year.isdigit():
        y_int = int(year)
    if "新版" in raw_query and y_int >= 2008:
        score += 12.0
    elif ("老版" in raw_query or "经典" in raw_query) and 1970 <= y_int <= 2005:
        score += 12.0

    # 有效集数加一点点基础分（避免把 1 集预告片排在 95 集正剧前面）
    if episodes_count > 1:
        score += min(8.0, episodes_count * 0.15)
    return round(score, 2)


def parse_play_tracks(vod_play_from: str, vod_play_url: str) -> list[tuple[str, list[tuple[str, str]]]]:
    """解析苹果 CMS 的 vod_play_from / vod_play_url 字段，只保留可直接播放的流媒体线路。"""
    if not vod_play_url:
        return []
    froms = [f.strip() for f in (vod_play_from or "默认线路").split("$$$")]
    url_groups = [g.strip() for g in vod_play_url.split("$$$")]
    tracks: list[tuple[str, list[tuple[str, str]]]] = []

    for idx, grp in enumerate(url_groups):
        if not grp:
            continue
        fname = froms[idx] if idx < len(froms) and froms[idx] else f"线路{idx + 1}"
        episodes: list[tuple[str, str]] = []
        for ep_idx, raw_ep in enumerate(grp.split("#"), start=1):
            raw_ep = raw_ep.strip()
            if not raw_ep:
                continue
            if "$" in raw_ep:
                ep_name, ep_url = raw_ep.split("$", 1)
            else:
                ep_name, ep_url = f"第{ep_idx}集", raw_ep
            ep_url = ep_url.strip()
            if not ep_url.startswith(("http://", "https://")):
                continue
            episodes.append((ep_name.strip() or f"第{ep_idx}集", ep_url))

        if not episodes:
            continue

        # 严格按 URL 自身判定是否为直连流媒体（不盲信线路名 ffm3u8，彻底过滤 /share/ 网页）
        first_u = episodes[0][1].lower()
        is_webpage = any(k in first_u for k in (".html", ".htm", "/share/", "/vodplay/"))
        is_direct = (
            not is_webpage
            and (
                ".m3u8" in first_u
                or ".mp4" in first_u
                or ".flv" in first_u
                or ".mkv" in first_u
                or "m3u8" in first_u
            )
        )
        if not is_direct:
            continue
        tracks.append((fname, episodes))

    # 让 .m3u8 直连线路排在最前面
    tracks.sort(key=lambda t: (0 if ".m3u8" in t[1][0][1].lower() else 1))
    return tracks


def parse_cms_xml(xml_text: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """解析 MacCMS XML 接口响应为统一 dict 列表。"""
    videos: list[dict[str, Any]] = []
    classes: list[dict[str, Any]] = []
    try:
        root = ET.fromstring(xml_text.strip())
    except Exception:
        return videos, classes

    for ty in root.findall("./class/ty"):
        tid = ty.attrib.get("id", "").strip()
        tname = (ty.text or "").strip()
        if tid.isdigit() and tname:
            classes.append({"type_id": int(tid), "type_name": tname})

    for v in root.findall("./list/video"):
        def _t(tag: str) -> str:
            el = v.find(tag)
            return (el.text or "").strip() if el is not None else ""

        play_froms: list[str] = []
        play_urls: list[str] = []
        for dd in v.findall("./dl/dd"):
            flag = dd.attrib.get("flag", "默认").strip()
            body = (dd.text or "").strip()
            if body:
                play_froms.append(flag)
                play_urls.append(body)

        videos.append({
            "vod_id": _t("id"),
            "vod_name": _t("name"),
            "type_id": _t("tid"),
            "type_name": _t("type"),
            "vod_pic": _t("pic"),
            "vod_remarks": _t("note"),
            "vod_year": _t("year"),
            "vod_area": _t("area"),
            "vod_lang": _t("lang"),
            "vod_actor": _t("actor"),
            "vod_director": _t("director"),
            "vod_content": _t("des"),
            "vod_time": _t("last"),
            "vod_play_from": "$$$".join(play_froms),
            "vod_play_url": "$$$".join(play_urls),
        })
    return videos, classes


def parse_cms_response(text: str, source_type: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """统一解析上游 CMS JSON / XML 响应。"""
    stripped = (text or "").lstrip("\ufeff").strip()
    if not stripped:
        return [], []
    if source_type == "cms_xml" or stripped.startswith("<"):
        return parse_cms_xml(stripped)
    try:
        data = json.loads(stripped)
    except Exception:
        return [], []
    if not isinstance(data, dict):
        return [], []
    raw_list = data.get("list")
    raw_class = data.get("class")
    videos = [v for v in raw_list if isinstance(v, dict)] if isinstance(raw_list, list) else []
    classes = [c for c in raw_class if isinstance(c, dict)] if isinstance(raw_class, list) else []
    return videos, classes


class VodAggregator:
    """云端虚拟 MacCMS v10 聚合引擎。"""

    def __init__(self, cfg: HubConfig, store: HubStore) -> None:
        self.cfg = cfg
        self.store = store
        # 轻量内存 TTL 缓存: cache_key -> (expires_at, response_dict)
        self._cache: dict[str, tuple[float, dict[str, Any]]] = {}

    def clear_cache(self) -> None:
        self._cache.clear()

    def _get_cached(self, key: str) -> Optional[dict[str, Any]]:
        now = time.monotonic()
        entry = self._cache.get(key)
        if entry and entry[0] > now:
            return entry[1]
        if entry:
            self._cache.pop(key, None)
        return None

    def _set_cached(self, key: str, value: dict[str, Any], ttl_sec: float) -> None:
        if len(self._cache) > 256:
            now = time.monotonic()
            expired = [k for k, (exp, _) in self._cache.items() if exp <= now]
            for k in expired:
                self._cache.pop(k, None)
            if len(self._cache) > 256:
                self._cache.clear()
        self._cache[key] = (time.monotonic() + ttl_sec, value)

    def _wrap_play_url(self, raw_url: str, public_base: str) -> str:
        """若启用 M3U8 去广告改写且目标为 m3u8，包装为带 HMAC 签名的轻量文本改写地址。"""
        if not self.cfg.enable_m3u8_proxy:
            return raw_url
        low = raw_url.lower()
        if ".m3u8" not in low and "m3u8" not in low:
            return raw_url
        enc_u, exp, sig = sign_proxy_url(raw_url, self.cfg.hmac_secret, self.cfg.m3u8_proxy_ttl_sec)
        base = (public_base or self.cfg.public_base_url).rstrip("/")
        return f"{base}/tv/m3u8?u={quote(enc_u, safe='')}&exp={exp}&sig={sig}"

    def _active_sources(self, limit: Optional[int] = None) -> list[dict[str, Any]]:
        cap = limit or self.cfg.vod_search_top_n
        healthy = self.store.list_vod_sources(enabled_only=True, healthy_only=True, limit=cap)
        if len(healthy) >= max(2, cap // 2):
            return healthy
        # 若刚启动尚未完成首次全量测活，降级使用启用中的前 N 个非 down 源
        all_enabled = [
            s for s in self.store.list_vod_sources(enabled_only=True)
            if str(s.get("status")) != "down"
        ]
        return all_enabled[:cap]

    async def _query_single_source(
        self,
        session: aiohttp.ClientSession,
        source: dict[str, Any],
        params: dict[str, Any],
        timeout_sec: float,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        url = append_query(str(source["base_url"]), params)
        try:
            status, _, _, text = await safe_fetch_text(
                session,
                url,
                timeout_sec=timeout_sec,
                max_bytes=2 * 1024 * 1024,
                allow_private=self.cfg.allow_private_upstream,
            )
            if status < 200 or status >= 300:
                return source, []
            videos, _ = parse_cms_response(text, str(source.get("source_type") or "cms_json"))
            return source, videos
        except Exception as exc:
            log.debug("上游点播请求失败 [%s]: %s", source.get("name"), exc)
            return source, []

    def _merge_and_build_items(
        self,
        source_results: list[tuple[dict[str, Any], list[dict[str, Any]]]],
        *,
        public_base: str,
        raw_query: str = "",
        core_query: str = "",
        filter_cat_id: Optional[int] = None,
    ) -> list[dict[str, Any]]:
        merged: dict[str, dict[str, Any]] = {}

        for source, videos in source_results:
            src_name = re.sub(r"[^\w\u4e00-\u9fff]+", "", str(source.get("name") or "云源"))[:10] or "云源"
            src_latency = int(source.get("latency_ms") or 1500)
            src_score = float(source.get("score") or 0.0)

            for v in videos:
                title = str(v.get("vod_name") or "").strip()
                if not title:
                    continue
                raw_type_name = str(v.get("type_name") or "").strip()
                remarks = str(v.get("vod_remarks") or "").strip()
                if is_blocked_vod_item(raw_type_name, title, remarks):
                    continue

                std_cat_id = map_to_standard_category(raw_type_name, title)
                if filter_cat_id is not None and not category_matches_filter(std_cat_id, filter_cat_id):
                    continue

                tracks = parse_play_tracks(str(v.get("vod_play_from") or ""), str(v.get("vod_play_url") or ""))
                if not tracks:
                    continue

                norm_key = normalize_title_key(title)
                if not norm_key:
                    continue
                year = str(v.get("vod_year") or "").strip()
                merge_key = f"{norm_key}|{year[:4]}" if year[:4].isdigit() else norm_key

                # 选取该源最干净的 1 条直连线路并包装去广告 URL
                best_fname, best_eps = tracks[0]
                wrapped_eps = "#".join(f"{ep_n}${self._wrap_play_url(ep_u, public_base)}" for ep_n, ep_u in best_eps)
                line_label = f"{src_name}-{best_fname}" if best_fname and best_fname != src_name else src_name

                entry = merged.get(merge_key)
                if entry is None:
                    vod_id = compute_vod_id(merge_key)
                    clean_content = _HTML_TAG_RE.sub("", str(v.get("vod_content") or "")).strip()[:400]
                    entry = {
                        "vod_id": vod_id,
                        "vod_name": title,
                        "type_id": std_cat_id,
                        "type_name": _STD_CAT_NAME.get(std_cat_id, "电影"),
                        "vod_pic": str(v.get("vod_pic") or "").strip(),
                        "vod_remarks": remarks or f"{len(best_eps)}集",
                        "vod_year": year[:4] if year else "",
                        "vod_area": str(v.get("vod_area") or "").strip(),
                        "vod_lang": str(v.get("vod_lang") or "").strip(),
                        "vod_actor": str(v.get("vod_actor") or "").strip(),
                        "vod_director": str(v.get("vod_director") or "").strip(),
                        "vod_content": clean_content,
                        "vod_time": str(v.get("vod_time") or "").strip(),
                        "_merge_key": merge_key,
                        "_lines": [],
                        "_max_eps": len(best_eps),
                        "_best_src_score": src_score,
                    }
                    merged[merge_key] = entry

                # 合并多条健康线路（按源延迟与质量排序，同一源不重复加）
                existing_labels = {ln[2] for ln in entry["_lines"]}
                if line_label not in existing_labels and len(entry["_lines"]) < 6:
                    entry["_lines"].append((src_latency, -src_score, line_label, wrapped_eps))
                if len(best_eps) > entry["_max_eps"]:
                    entry["_max_eps"] = len(best_eps)
                    if remarks:
                        entry["vod_remarks"] = remarks
                if not entry["vod_pic"] and v.get("vod_pic"):
                    entry["vod_pic"] = str(v["vod_pic"]).strip()

        built: list[dict[str, Any]] = []
        for entry in merged.values():
            lines = sorted(entry["_lines"], key=lambda x: (x[0], x[1]))
            entry["vod_play_from"] = "$$$".join(x[2] for x in lines)
            entry["vod_play_url"] = "$$$".join(x[3] for x in lines)
            if raw_query:
                rel = score_title_relevance(
                    raw_query,
                    core_query or raw_query,
                    entry["vod_name"],
                    year=entry.get("vod_year", ""),
                    episodes_count=entry["_max_eps"],
                )
                # 多源都有的热播片额外加分
                entry["_rank"] = rel + min(12.0, len(lines) * 3.0) + entry["_best_src_score"] * 0.05
            else:
                entry["_rank"] = len(lines) * 10.0 + entry["_best_src_score"]
            built.append(entry)

        # 搜索时过滤掉严重无关的垃圾结果（rank < 15 且有更好结果时）
        built.sort(key=lambda x: (-x["_rank"], -x["_max_eps"], x["vod_name"]))
        if raw_query and built and built[0]["_rank"] >= 45.0:
            filtered = [x for x in built if x["_rank"] >= 20.0]
            if filtered:
                built = filtered

        return built[:40]

    async def handle_cms_request(
        self,
        session: aiohttp.ClientSession,
        *,
        ac: str,
        wd: str = "",
        ids: str = "",
        t: str = "",
        pg: str = "1",
        public_base: str = "",
    ) -> dict[str, Any]:
        """处理标准 MacCMS v10 JSON 请求（同时兼容 ac=list / ac=videolist / ac=detail）。"""
        action = (ac or "list").strip().lower()
        try:
            page = max(1, int(pg or "1"))
        except ValueError:
            page = 1

        # 1. 按 ids 查详情（O(1) 命中缓存，毫秒级返回）
        if ids.strip():
            id_list = [int(x) for x in ids.split(",") if x.strip().isdigit()]
            items = self.store.get_vod_items_by_ids(id_list)
            return {
                "code": 1,
                "msg": "数据列表",
                "page": 1,
                "pagecount": 1,
                "limit": str(len(items)),
                "total": len(items),
                "list": items,
                "class": STANDARD_CATEGORIES,
            }

        # 2. 跨源聚合搜索（支持直接 ac=detail&wd=... 和 ac=list&wd=...）
        if wd.strip():
            queries = build_search_queries(wd)
            core_q = queries[-1] if queries else wd.strip()
            cache_key = f"wd:{wd.strip().lower()}:{page}:{public_base}"
            cached = self._get_cached(cache_key)
            if cached is not None:
                return cached

            sources = self._active_sources(self.cfg.vod_search_top_n)
            if not sources:
                return {
                    "code": 1,
                    "msg": "暂无可用点播源，正在后台测活补位",
                    "page": 1,
                    "pagecount": 1,
                    "limit": "20",
                    "total": 0,
                    "list": [],
                    "class": STANDARD_CATEGORIES,
                }

            # 并行检索原词；若清洗后有更干净的核心词（如“新版三国演义” -> “三国演义”），同步并发搜核心词
            tasks = []
            for src in sources:
                tasks.append(
                    self._query_single_source(
                        session,
                        src,
                        {"ac": "detail", "wd": core_q, "pg": page},
                        timeout_sec=self.cfg.vod_search_timeout_sec,
                    )
                )
            if len(queries) > 1 and queries[0] != core_q:
                for src in sources[:3]:
                    tasks.append(
                        self._query_single_source(
                            session,
                            src,
                            {"ac": "detail", "wd": queries[0], "pg": page},
                            timeout_sec=self.cfg.vod_search_timeout_sec,
                        )
                    )

            raw_results = await asyncio.gather(*tasks, return_exceptions=False)
            items = self._merge_and_build_items(
                raw_results,
                public_base=public_base or self.cfg.public_base_url,
                raw_query=wd.strip(),
                core_query=core_q,
            )
            self.store.put_vod_items(items, ttl_sec=86400)
            clean_items = [{k: v for k, v in it.items() if not k.startswith("_")} for it in items]

            resp = {
                "code": 1,
                "msg": "数据列表",
                "page": page,
                "pagecount": 1,
                "limit": "20",
                "total": len(clean_items),
                "list": clean_items,
                "class": STANDARD_CATEGORIES,
            }
            if clean_items:
                self._set_cached(cache_key, resp, ttl_sec=300.0)
            return resp

        # 3. 首页 / 分类浏览（ac=list / ac=videolist / ac=detail + 可选 t=1..6）
        filter_cat_id: Optional[int] = int(t) if t.strip().isdigit() and int(t) in _STD_CAT_NAME else None
        cache_key = f"cat:{filter_cat_id or 0}:{page}:{public_base}"
        cached = self._get_cached(cache_key)
        if cached is not None:
            return cached

        sources = self._active_sources(min(4, self.cfg.vod_search_top_n))
        tasks = [
            self._query_single_source(
                session,
                src,
                {"ac": "detail", "pg": page},
                timeout_sec=self.cfg.vod_search_timeout_sec + 0.8,
            )
            for src in sources
        ]
        raw_results = await asyncio.gather(*tasks, return_exceptions=False) if tasks else []
        items = self._merge_and_build_items(
            raw_results,
            public_base=public_base or self.cfg.public_base_url,
            filter_cat_id=filter_cat_id,
        )
        self.store.put_vod_items(items, ttl_sec=86400)
        clean_items = [{k: v for k, v in it.items() if not k.startswith("_")} for it in items]

        resp = {
            "code": 1,
            "msg": "数据列表",
            "page": page,
            "pagecount": 20 if clean_items else 1,
            "limit": "20",
            "total": len(clean_items) * 20 if clean_items else 0,
            "list": clean_items,
            "class": STANDARD_CATEGORIES,
        }
        if clean_items:
            self._set_cached(cache_key, resp, ttl_sec=600.0)
        return resp
