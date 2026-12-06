"""上游种子源爬取与自动发现模块（支持 TVBox 单仓/多仓 JSON、CMS 直连、M3U/TXT 直播源）。"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

import aiohttp

from .config import DEFAULT_BLOCKED_CATEGORY_KEYWORDS, DEFAULT_BLOCKED_TITLE_KEYWORDS, HubConfig
from .live import parse_live_playlist
from .net import (
    UnsafeURLError,
    normalize_cms_base_url,
    safe_fetch_text,
    unwrap_local_proxy_url,
)
from .store import HubStore

log = logging.getLogger("tv_hub.crawler")

_LINE_COMMENT_RE = re.compile(r"(?m)^\s*//.*$")
_TRAILING_COMMA_RE = re.compile(r",(\s*[}\]])")
_BLOCKED_SITE_WORDS = (*DEFAULT_BLOCKED_CATEGORY_KEYWORDS, *DEFAULT_BLOCKED_TITLE_KEYWORDS, "色播", "约炮", "福利", "成人")


def parse_relaxed_json(text: str) -> Optional_Any:
    """解析常见带 // 注释或尾随逗号的 TVBox 配置 JSON。"""
    if not text:
        return None
    cleaned = text.lstrip("\ufeff").strip()
    try:
        return json.loads(cleaned)
    except Exception:
        pass
    no_comments = _LINE_COMMENT_RE.sub("", cleaned)
    no_trailing = _TRAILING_COMMA_RE.sub(r"\1", no_comments)
    try:
        return json.loads(no_trailing)
    except Exception:
        return None


Optional_Any = Any


def _is_blocked_vod_site(name: str, url: str) -> bool:
    combined = f"{name} {url}".lower()
    return any(w in combined for w in _BLOCKED_SITE_WORDS)


def extract_from_tvbox_json(doc: Any, origin_seed: str = "") -> tuple[list[dict[str, str]], list[dict[str, str]], list[str]]:
    """纯函数：从 TVBox 单仓/多仓 JSON 对象中提取：
    - vod_sources: [{"name", "source_type", "base_url", "origin_seed"}]
    - live_seed_urls: [{"name", "url"}]
    - sub_repo_urls: 多仓展开后的子单仓 URL（限量返回）
    """
    vod_out: list[dict[str, str]] = []
    live_seeds: list[dict[str, str]] = []
    sub_repos: list[str] = []
    seen_vod: set[str] = set()
    seen_live: set[str] = set()

    if not isinstance(doc, dict):
        return vod_out, live_seeds, sub_repos

    # 多仓配置: {"urls": [{"name": "...", "url": "..."}]}
    urls_field = doc.get("urls")
    if isinstance(urls_field, list):
        for entry in urls_field[:10]:
            if isinstance(entry, dict):
                u = str(entry.get("url") or "").strip()
                if u.startswith(("http://", "https://")):
                    sub_repos.append(u)

    # 点播站点: sites
    sites = doc.get("sites")
    if isinstance(sites, list):
        for site in sites:
            if not isinstance(site, dict):
                continue
            name = str(site.get("name") or site.get("key") or "").strip()
            api = str(site.get("api") or "").strip()
            raw_type = site.get("type")
            try:
                stype_int = int(raw_type) if raw_type is not None else -1
            except (TypeError, ValueError):
                stype_int = -1

            if not api.startswith(("http://", "https://")):
                continue
            # 只提取标准 CMS 站点 (type 0/1) 或明显是苹果 CMS provide/vod 接口
            if stype_int not in (0, 1) and "provide/vod" not in api.lower():
                continue
            if _is_blocked_vod_site(name, api):
                continue

            norm_url = normalize_cms_base_url(api)
            if not norm_url or norm_url in seen_vod:
                continue
            # 拦截明显本地/内网地址
            if unwrap_local_proxy_url(norm_url) is None:
                continue

            seen_vod.add(norm_url)
            src_type = "cms_xml" if (stype_int == 0 or "/xml" in norm_url.lower()) else "cms_json"
            vod_out.append({
                "name": name or norm_url,
                "source_type": src_type,
                "base_url": norm_url,
                "origin_seed": origin_seed,
            })

    # 直播列表: lives
    lives = doc.get("lives")
    if isinstance(lives, list):
        for lv in lives:
            if not isinstance(lv, dict):
                continue
            lv_name = str(lv.get("name") or "TVBox直播").strip()
            lv_url = str(lv.get("url") or "").strip()
            if lv_url:
                unwrapped = unwrap_local_proxy_url(lv_url)
                if unwrapped and unwrapped not in seen_live:
                    seen_live.add(unwrapped)
                    live_seeds.append({"name": lv_name, "url": unwrapped})
            # 兼容旧版 lives[].channels[].urls[]
            channels = lv.get("channels")
            if isinstance(channels, list):
                for ch in channels:
                    if not isinstance(ch, dict):
                        continue
                    for u in ch.get("urls") or []:
                        raw_u = str(u or "").strip()
                        if raw_u.startswith("proxy://"):
                            continue
                        unwrapped = unwrap_local_proxy_url(raw_u)
                        if unwrapped and unwrapped not in seen_live:
                            seen_live.add(unwrapped)
                            live_seeds.append({"name": lv_name, "url": unwrapped})

    return vod_out, live_seeds, sub_repos


class SourceCrawler:
    """负责从已配置的种子源增量爬取点播源与直播候选流。"""

    def __init__(self, cfg: HubConfig, store: HubStore) -> None:
        self.cfg = cfg
        self.store = store

    def ensure_default_seeds(self) -> int:
        """若种子表为空，从外部配置的 seeds_file 加载初始种子（配置与代码分离）。"""
        if self.store.seed_count() > 0:
            return 0
        if not self.cfg.seeds_file.exists():
            log.warning("初始种子文件不存在: %s", self.cfg.seeds_file)
            return 0
        try:
            raw = json.loads(self.cfg.seeds_file.read_text(encoding="utf-8"))
        except Exception as exc:
            log.error("读取初始种子文件失败: %s", exc)
            return 0

        loaded = 0
        for item in raw.get("seeds", []):
            kind = str(item.get("kind") or "").strip()
            name = str(item.get("name") or "").strip()
            url = str(item.get("url") or "").strip()
            if kind in ("tvbox_json", "vod_cms", "live_m3u") and url:
                self.store.upsert_seed(kind=kind, name=name or url, url=url, enabled=bool(item.get("enabled", True)))
                loaded += 1

        # 允许 seeds_file 中同时预置首批直连 CMS 候选源，方便首次启动立即测活
        for vod in raw.get("initial_vod_sources", []):
            url = normalize_cms_base_url(str(vod.get("base_url") or ""))
            name = str(vod.get("name") or url).strip()
            stype = str(vod.get("source_type") or "cms_json").strip()
            if url and not _is_blocked_vod_site(name, url):
                self.store.upsert_vod_source(
                    name=name,
                    base_url=url,
                    source_type=stype,
                    origin_seed="initial_seeds",
                    priority=int(vod.get("priority", 50)),
                )
        log.info("已加载初始种子 %d 条（文件: %s）", loaded, self.cfg.seeds_file)
        return loaded

    async def crawl_all(self, session: aiohttp.ClientSession) -> dict[str, Any]:
        """遍历全部启用的种子源，抓取点播候选站与直播候选流。"""
        seeds = self.store.list_seeds(enabled_only=True)
        total_vod_added = 0
        total_live_added = 0
        ok_seeds = 0
        failed_seeds = 0
        discovered_live_urls: list[tuple[str, str]] = []

        for seed in seeds:
            sid = int(seed["id"])
            kind = str(seed["kind"])
            url = str(seed["url"]).strip()
            name = str(seed["name"])

            try:
                if kind == "vod_cms":
                    norm = normalize_cms_base_url(url)
                    if not norm:
                        raise ValueError("无效的 CMS URL")
                    self.store.upsert_vod_source(
                        name=name,
                        base_url=norm,
                        source_type="cms_xml" if "/xml" in norm.lower() else "cms_json",
                        origin_seed=url,
                        priority=60,
                    )
                    self.store.update_seed_crawl_result(sid, "ok", 1, "")
                    total_vod_added += 1
                    ok_seeds += 1
                    continue

                if kind == "live_m3u":
                    count = await self._crawl_live_url(session, url, origin_seed=name)
                    self.store.update_seed_crawl_result(sid, "ok", count, "")
                    total_live_added += count
                    ok_seeds += 1
                    continue

                if kind == "tvbox_json":
                    vod_cnt, extra_live = await self._crawl_tvbox_json(session, url, origin_seed=name, depth=0)
                    total_vod_added += vod_cnt
                    discovered_live_urls.extend(extra_live)
                    self.store.update_seed_crawl_result(sid, "ok", vod_cnt + len(extra_live), "")
                    ok_seeds += 1
                    continue

            except Exception as exc:
                failed_seeds += 1
                self.store.update_seed_crawl_result(sid, "error", 0, str(exc))
                log.warning("爬取种子失败 [%s] %s: %s", name, url, exc)

        # 对从 TVBox 单仓里自动发现的直播链接顺带拉取（限量最多 8 条防耗时过长）
        seen_extra: set[str] = {str(s["url"]) for s in seeds}
        fetched_extra = 0
        for lv_name, lv_url in discovered_live_urls:
            if fetched_extra >= 8:
                break
            if lv_url in seen_extra:
                continue
            seen_extra.add(lv_url)
            try:
                cnt = await self._crawl_live_url(session, lv_url, origin_seed=f"tvbox:{lv_name}")
                total_live_added += cnt
                fetched_extra += 1
            except Exception as exc:
                log.debug("拉取单仓内嵌直播源失败 %s: %s", lv_url, exc)

        return {
            "seeds_total": len(seeds),
            "seeds_ok": ok_seeds,
            "seeds_failed": failed_seeds,
            "vod_upserted": total_vod_added,
            "live_upserted": total_live_added,
        }

    async def _crawl_tvbox_json(
        self,
        session: aiohttp.ClientSession,
        url: str,
        *,
        origin_seed: str,
        depth: int,
    ) -> tuple[int, list[tuple[str, str]]]:
        status, _, _, text = await safe_fetch_text(
            session,
            url,
            timeout_sec=12.0,
            max_bytes=5 * 1024 * 1024,
            allow_private=self.cfg.allow_private_upstream,
        )
        if status < 200 or status >= 300:
            raise ValueError(f"HTTP {status}")
        doc = parse_relaxed_json(text)
        if not isinstance(doc, dict):
            raise ValueError("不是有效的 TVBox JSON 对象")

        vod_list, live_seeds, sub_repos = extract_from_tvbox_json(doc, origin_seed=origin_seed)
        vod_count = 0
        for v in vod_list:
            self.store.upsert_vod_source(
                name=v["name"],
                base_url=v["base_url"],
                source_type=v["source_type"],
                origin_seed=v["origin_seed"],
            )
            vod_count += 1

        extra_lives: list[tuple[str, str]] = [(lv["name"], lv["url"]) for lv in live_seeds]

        # 多仓最多展开一层、最多 4 个子单仓
        if depth == 0 and sub_repos:
            for sub_url in sub_repos[:4]:
                try:
                    sub_v, sub_l = await self._crawl_tvbox_json(
                        session,
                        sub_url,
                        origin_seed=f"{origin_seed}/sub",
                        depth=1,
                    )
                    vod_count += sub_v
                    extra_lives.extend(sub_l)
                except Exception as exc:
                    log.debug("展开多仓子链接失败 %s: %s", sub_url, exc)

        return vod_count, extra_lives

    async def _crawl_live_url(
        self,
        session: aiohttp.ClientSession,
        url: str,
        *,
        origin_seed: str,
    ) -> int:
        if self.cfg.allow_private_upstream:
            unwrapped = unwrap_local_proxy_url(url) or (url if url.startswith(("http://", "https://")) else None)
        else:
            unwrapped = unwrap_local_proxy_url(url)
        if not unwrapped:
            raise UnsafeURLError("本地代理或非法直播链接")
        status, _, _, text = await safe_fetch_text(
            session,
            unwrapped,
            timeout_sec=12.0,
            max_bytes=6 * 1024 * 1024,
            allow_private=self.cfg.allow_private_upstream,
        )
        if status < 200 or status >= 300:
            raise ValueError(f"HTTP {status}")
        entries = parse_live_playlist(text, origin_seed=origin_seed, allow_private=self.cfg.allow_private_upstream)
        # 限制单源最多写入 600 条，避免超大杂烩源塞爆探测队列
        if len(entries) > 600:
            # 优先保留央视/卫视/少儿/影视/港澳
            priority_groups = {"央视频道", "卫视频道", "少儿动画", "影视频道", "港澳精选"}
            preferred = [e for e in entries if e["group_name"] in priority_groups]
            others = [e for e in entries if e["group_name"] not in priority_groups]
            entries = (preferred + others)[:600]
        return self.store.upsert_live_streams_bulk(entries)
