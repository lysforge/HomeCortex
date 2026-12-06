"""异步巡检、三级点播探活、直播测速与 ffprobe 画质抽检、防雪崩快照与自愈调度引擎。"""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
import time
from typing import Any, Optional

import aiohttp

from .config import GROUP_PRIORITY, HubConfig
from .crawler import SourceCrawler
from .live import build_live_m3u, write_text_atomic
from .m3u8 import extract_first_segment_url, fetch_and_clean_m3u8
from .net import append_query, safe_fetch_text, safe_probe_stream_head
from .store import HubStore
from .vod import (
    _STD_CAT_PID,
    is_blocked_vod_item,
    map_to_standard_category,
    parse_cms_response,
    parse_play_tracks,
)

log = logging.getLogger("tv_hub.probe")


def _looks_like_playable_stream(content_type: str, prefix: bytes) -> bool:
    if not prefix:
        return False
    # HLS M3U8 文本
    head_text = prefix[:512].decode("utf-8", errors="ignore").lstrip()
    if "#EXTM3U" in head_text or "#EXTINF" in head_text:
        return True
    # MPEG-TS (0x47 sync byte), FLV, MP4/ISO BMFF, WebM/MKV
    if prefix[:1] == b"\x47" and (len(prefix) < 189 or prefix[188:189] == b"\x47"):
        return True
    if prefix.startswith(b"FLV") or b"ftyp" in prefix[:32]:
        return True
    if any(k in content_type for k in ("mpegurl", "video/", "octet-stream", "mp2t", "x-flv")):
        # 排除明显 HTML 报错页
        low = head_text.lower()
        if "<html" in low or "<!doctype" in low:
            return False
        return True
    return False


async def ffprobe_stream_info(url: str, *, timeout_sec: float = 6.0) -> tuple[bool, str]:
    """调用系统 ffprobe 轻量抽检直播流是否含有效视频轨及分辨率。"""
    ffprobe_bin = shutil.which("ffprobe")
    if not ffprobe_bin:
        return True, ""

    cmd = [
        ffprobe_bin,
        "-v",
        "error",
        "-rw_timeout",
        str(int(timeout_sec * 1_000_000)),
        "-analyzeduration",
        "2000000",
        "-probesize",
        "500000",
        "-select_streams",
        "v:0",
        "-show_entries",
        "stream=width,height,codec_name",
        "-of",
        "json",
        url,
    ]
    proc: Optional[asyncio.subprocess.Process] = None
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec + 1.5)
        if proc.returncode != 0 or not stdout:
            return False, ""
        parsed = json.loads(stdout.decode("utf-8", errors="replace"))
        streams = parsed.get("streams") or []
        if not streams:
            return False, ""
        st = streams[0]
        w = int(st.get("width") or 0)
        h = int(st.get("height") or 0)
        if w <= 0 or h <= 0:
            return False, ""
        if h >= 2000 or w >= 3600:
            return True, f"4K({w}x{h})"
        if h >= 1000:
            return True, f"1080P({w}x{h})"
        if h >= 700:
            return True, f"720P({w}x{h})"
        return True, f"{w}x{h}"
    except asyncio.TimeoutError:
        if proc is not None and proc.returncode is None:
            proc.kill()
            await proc.wait()
        return False, ""
    except Exception:
        return False, ""


class HealthProbeEngine:
    """统一调度上游爬取、点播四级探活、分类树索引同步、直播分级测活与防雪崩快照生成。"""

    def __init__(
        self,
        cfg: HubConfig,
        store: HubStore,
        crawler: SourceCrawler,
        notifier: Any = None,
        vod_aggregator: Any = None,
    ) -> None:
        self.cfg = cfg
        self.store = store
        self.crawler = crawler
        self.notifier = notifier
        self.vod_aggregator = vod_aggregator
        self._crawl_lock = asyncio.Lock()
        self._vod_lock = asyncio.Lock()
        self._live_lock = asyncio.Lock()
        self._live_m3u_cache: str = ""
        self._load_existing_snapshot()

    def _load_existing_snapshot(self) -> None:
        if self.cfg.live_output_path.exists():
            try:
                self._live_m3u_cache = self.cfg.live_output_path.read_text(encoding="utf-8")
            except Exception:
                self._live_m3u_cache = ""

    def get_live_m3u_snapshot(self) -> str:
        if self._live_m3u_cache:
            return self._live_m3u_cache
        # 兜底按当前健康或已知流即时构建
        healthy = self.store.list_live_streams(enabled_only=True, healthy_only=True)
        if healthy:
            text, _, _ = build_live_m3u(
                healthy,
                max_per_channel=self.cfg.live_max_per_channel,
                epg_url=self.cfg.live_epg_url,
            )
            self._live_m3u_cache = text
            return text
        return "#EXTM3U\n"

    async def probe_single_vod(self, session: aiohttp.ClientSession, source: dict[str, Any]) -> dict[str, Any]:
        """点播源四级探活：
        1. 拉取分类树 (ac=list) 并同步上游真实 type_id 映射表
        2. 抽样最新详情列表 (ac=detail)
        3. 校验首个 M3U8 清单可读（自动穿透 Master Playlist）
        4. 校验首个真实 .ts 视频分片返回 HTTP 200 且为有效媒体字节
        """
        sid = int(source["id"])
        base_url = str(source["base_url"])
        stype = str(source.get("source_type") or "cms_json")
        t0 = time.monotonic()

        try:
            # 第一级：同步上游分类树（供精准分类筛选）
            try:
                list_url = append_query(base_url, {"ac": "list"})
                l_status, _, _, l_text = await safe_fetch_text(
                    session,
                    list_url,
                    timeout_sec=5.5,
                    max_bytes=1 * 1024 * 1024,
                    allow_private=self.cfg.allow_private_upstream,
                )
                if 200 <= l_status < 300:
                    _, classes = parse_cms_response(l_text, stype)
                    mappings: list[tuple[str, str, int, int]] = []
                    for c in classes:
                        tid = str(c.get("type_id") or "").strip()
                        tname = str(c.get("type_name") or "").strip()
                        if not tid or not tname or is_blocked_vod_item(tname, ""):
                            continue
                        # 跳过模糊的父级容器（如 "电影" / "连续剧"），或将其归到自身标准父 ID，叶子类直接精确映射到子 ID
                        if tname in ("电影", "电影片"):
                            mappings.append((tid, tname, 1, 1))
                        elif tname in ("电视剧", "连续剧"):
                            mappings.append((tid, tname, 2, 2))
                        elif tname in ("动漫", "动漫片", "动画片"):
                            mappings.append((tid, tname, 3, 3))
                        else:
                            std_id = map_to_standard_category(tname, "")
                            parent_id = _STD_CAT_PID.get(std_id, 0) or std_id
                            mappings.append((tid, tname, std_id, parent_id))
                    if mappings:
                        self.store.replace_source_categories(sid, mappings)
            except Exception as exc:
                log.debug("同步点播分类树告警 [%s]: %s", source.get("name"), exc)

            # 第二级：拉取详情抽样
            detail_url = append_query(base_url, {"ac": "detail", "pg": 1})
            status, _, _, text = await safe_fetch_text(
                session,
                detail_url,
                timeout_sec=7.0,
                max_bytes=2 * 1024 * 1024,
                allow_private=self.cfg.allow_private_upstream,
            )
            latency_ms = int((time.monotonic() - t0) * 1000.0)
            if status < 200 or status >= 300:
                raise ValueError(f"详情列表返回 HTTP {status}")

            videos, _ = parse_cms_response(text, stype)
            if not videos:
                raise ValueError("接口返回空片单")

            sample_title = ""
            sample_url = ""
            for v in videos[:15]:
                title = str(v.get("vod_name") or "").strip()
                tname = str(v.get("type_name") or "").strip()
                if not title or is_blocked_vod_item(tname, title, str(v.get("vod_remarks") or "")):
                    continue
                tracks = parse_play_tracks(str(v.get("vod_play_from") or ""), str(v.get("vod_play_url") or ""))
                if tracks and tracks[0][1]:
                    sample_title = title
                    sample_url = tracks[0][1][0][1]
                    break

            if not sample_url:
                raise ValueError("抽样片单未找到可直连播放地址")

            # 第三+四级：若是 M3U8，穿透解析后抽检第 1 个 .ts 分片真实可下；否则探测直链首包
            stream_ok = False
            stream_err = ""
            try:
                if ".m3u8" in sample_url.lower() or "m3u8" in sample_url.lower():
                    cleaned_m3u8, _ = await fetch_and_clean_m3u8(
                        session,
                        sample_url,
                        allow_private=self.cfg.allow_private_upstream,
                        timeout_sec=6.0,
                    )
                    seg_url = extract_first_segment_url(cleaned_m3u8)
                    if not seg_url:
                        stream_err = "M3U8 中未发现有效视频分片"
                    else:
                        ok, st_code, _, ctype, prefix, _ = await safe_probe_stream_head(
                            session,
                            seg_url,
                            timeout_sec=5.5,
                            read_bytes=2048,
                            allow_private=self.cfg.allow_private_upstream,
                        )
                        # 分片可以是 TS/MP4 或 AES 加密分片（排除明显 HTML 错误页即可）
                        head_low = prefix[:256].decode("utf-8", errors="ignore").lower()
                        stream_ok = ok and ("<html" not in head_low and "<!doctype" not in head_low)
                        if not stream_ok:
                            stream_err = f"首个分片不可读(HTTP {st_code})"
                else:
                    ok, st_code, _, ctype, prefix, _ = await safe_probe_stream_head(
                        session,
                        sample_url,
                        timeout_sec=5.5,
                        read_bytes=4096,
                        allow_private=self.cfg.allow_private_upstream,
                    )
                    stream_ok = ok and _looks_like_playable_stream(ctype, prefix)
                    if not stream_ok:
                        stream_err = f"抽样流不可播(HTTP {st_code})"
            except Exception as exc:
                stream_err = f"抽样流探测失败: {exc}"

            self.store.record_vod_probe(
                sid,
                ok=True,
                latency_ms=latency_ms,
                sample_title=sample_title,
                sample_stream_ok=stream_ok,
                error=stream_err,
            )
            return {
                "id": sid,
                "name": source["name"],
                "ok": True,
                "stream_ok": stream_ok,
                "latency_ms": latency_ms,
                "sample_title": sample_title,
                "error": stream_err,
            }
        except Exception as exc:
            latency_ms = int((time.monotonic() - t0) * 1000.0)
            self.store.record_vod_probe(
                sid,
                ok=False,
                latency_ms=latency_ms,
                sample_title="",
                sample_stream_ok=False,
                error=str(exc),
            )
            return {
                "id": sid,
                "name": source["name"],
                "ok": False,
                "stream_ok": False,
                "latency_ms": latency_ms,
                "error": str(exc),
            }

    async def probe_all_vod(self, session: aiohttp.ClientSession) -> dict[str, Any]:
        if self._vod_lock.locked():
            return {"skipped": True, "reason": "点播巡检正在执行中"}
        async with self._vod_lock:
            started = time.time()
            sources = self.store.list_vod_sources(enabled_only=True)
            sem = asyncio.Semaphore(self.cfg.vod_probe_concurrency)

            async def _run(src: dict[str, Any]) -> dict[str, Any]:
                async with sem:
                    return await self.probe_single_vod(session, src)

            results = await asyncio.gather(*(_run(s) for s in sources)) if sources else []
            healthy = sum(1 for r in results if r["ok"] and r["stream_ok"])
            degraded = sum(1 for r in results if r["ok"] and not r["stream_ok"])
            failed = sum(1 for r in results if not r["ok"])
            summary = {
                "total": len(results),
                "healthy": healthy,
                "degraded": degraded,
                "failed": failed,
                "duration_sec": round(time.time() - started, 2),
            }
            self.store.record_probe_run("vod_probe", started, time.time(), healthy > 0, summary)
            log.info("点播巡检完成: %s", summary)
            if healthy > 0 and self.vod_aggregator is not None:
                try:
                    pw = await self.vod_aggregator.prewarm_catalog(session)
                    summary["prewarm"] = pw
                    log.info("片库索引预热完成: %s", pw)
                except Exception as exc:
                    log.warning("片库预热告警: %s", exc)
            return summary

    async def probe_all_live(self, session: aiohttp.ClientSession) -> dict[str, Any]:
        if self._live_lock.locked():
            return {"skipped": True, "reason": "直播巡检正在执行中"}
        async with self._live_lock:
            started = time.time()
            all_streams = self.store.list_live_streams(enabled_only=True)

            def _is_fhd_or_4k(res: str) -> bool:
                r = (res or "").upper()
                return "4K" in r or "2160" in r or "1080" in r

            def _looks_like_4k_candidate(st: dict[str, Any]) -> bool:
                hay = f"{st.get('norm_name') or ''} {st.get('channel_name') or ''} {st.get('url') or ''}".upper()
                return "4K" in hay or "2160" in hay or "UHD" in hay

            # 核心频道优先；已验证 4K/1080P 优先复检，其次优先探索带 4K 标记或普通 unknown 候选以挖掘 4K/1080P，
            # 已验证但仅 720P/标清的保底复检但不阻挡后续高清流探测。
            all_streams.sort(
                key=lambda s: (
                    0 if _looks_like_4k_candidate(s) and s.get("status") != "down" else GROUP_PRIORITY.get(str(s.get("group_name") or "其他频道"), 90),
                    0
                    if (s.get("status") == "healthy" and _is_fhd_or_4k(str(s.get("resolution") or "")))
                    else (
                        1
                        if s.get("status") == "unknown"
                        else (2 if s.get("status") == "healthy" else 3)
                    ),
                    int(s.get("fail_streak") or 0),
                    int(s.get("id") or 0),
                )
            )

            # 核心频道单轮最多探测 10 条候选流（普通频道 6 条），总上限 420 条，兼顾高清挖掘与巡检速度
            per_ch_count: dict[str, int] = {}
            targets: list[dict[str, Any]] = []
            for st in all_streams:
                norm = str(st["norm_name"])
                grp_prio = GROUP_PRIORITY.get(str(st.get("group_name") or "其他频道"), 90)
                ch_cap = 10 if grp_prio <= 20 else 6
                c = per_ch_count.get(norm, 0)
                if c >= ch_cap:
                    continue
                per_ch_count[norm] = c + 1
                targets.append(st)
                if len(targets) >= 420:
                    break

            http_sem = asyncio.Semaphore(self.cfg.live_probe_concurrency)
            ff_sem = asyncio.Semaphore(max(3, self.cfg.ffprobe_concurrency))
            channel_hd_counts: dict[str, int] = {}
            channel_ok_counts: dict[str, int] = {}

            async def _probe_one(st: dict[str, Any]) -> bool:
                sid = int(st["id"])
                url = str(st["url"])
                norm = str(st["norm_name"])
                # 只有该频道已凑够足够多 1080P/4K 高清流（或无 ffprobe 时凑够可用流）才提前跳过剩余候选
                if self.cfg.enable_ffprobe:
                    if channel_hd_counts.get(norm, 0) >= self.cfg.live_max_per_channel:
                        return False
                elif channel_ok_counts.get(norm, 0) >= self.cfg.live_max_per_channel:
                    return False

                async with http_sem:
                    try:
                        ok, code, final_url, ctype, prefix, latency = await safe_probe_stream_head(
                            session,
                            url,
                            timeout_sec=4.0,
                            read_bytes=4096,
                            allow_private=self.cfg.allow_private_upstream,
                        )
                        playable = ok and _looks_like_playable_stream(ctype, prefix)
                        if not playable:
                            self.store.record_live_probe(
                                sid,
                                ok=False,
                                latency_ms=int(latency),
                                error=f"HTTP {code} 非有效视频流",
                            )
                            return False
                    except Exception as exc:
                        self.store.record_live_probe(sid, ok=False, latency_ms=4000, error=str(exc))
                        return False

                # 若启用 ffprobe 且本频道尚未凑够 1080P/4K 数量，抽检分辨率和视频轨
                has_video = True
                resolution = ""
                if self.cfg.enable_ffprobe and channel_hd_counts.get(norm, 0) < self.cfg.live_max_per_channel:
                    async with ff_sem:
                        v_ok, res_str = await ffprobe_stream_info(final_url, timeout_sec=5.5)
                        has_video = v_ok
                        resolution = res_str
                        if not v_ok:
                            self.store.record_live_probe(
                                sid,
                                ok=False,
                                latency_ms=int(latency),
                                has_video=False,
                                error="ffprobe 未检测到有效视频轨",
                            )
                            return False

                self.store.record_live_probe(
                    sid,
                    ok=True,
                    latency_ms=int(latency),
                    resolution=resolution,
                    has_video=has_video,
                    error="",
                )
                channel_ok_counts[norm] = channel_ok_counts.get(norm, 0) + 1
                if _is_fhd_or_4k(resolution):
                    channel_hd_counts[norm] = channel_hd_counts.get(norm, 0) + 1
                return True

            results = await asyncio.gather(*(_probe_one(st) for st in targets)) if targets else []
            ok_count = sum(1 for r in results if r)

            # 清理长期连续死亡的废弃流，防止数据库无限膨胀
            pruned = self.store.prune_stale_dead_live_streams(min_fail_streak=8)

            # 生成快照 + 防雪崩检查
            healthy_streams = self.store.list_live_streams(enabled_only=True, healthy_only=True)
            m3u_text, ch_count, line_count = build_live_m3u(
                healthy_streams,
                max_per_channel=self.cfg.live_max_per_channel,
                epg_url=self.cfg.live_epg_url,
            )

            prev_ch_count = int(self.store.get_meta("live_snapshot_channels", "0") or 0)
            snapshot_updated = False
            avalanche_guarded = False

            if ch_count == 0 and prev_ch_count > 0:
                avalanche_guarded = True
            elif prev_ch_count >= 10 and ch_count < int(prev_ch_count * 0.4):
                avalanche_guarded = True
            elif ch_count > 0:
                write_text_atomic(self.cfg.live_output_path, m3u_text)
                self._live_m3u_cache = m3u_text
                self.store.set_meta("live_snapshot_channels", str(ch_count))
                self.store.set_meta("live_snapshot_lines", str(line_count))
                self.store.set_meta("live_snapshot_updated_at", str(time.time()))
                snapshot_updated = True

            summary = {
                "probed": len(targets),
                "ok_streams": ok_count,
                "snapshot_channels": ch_count,
                "snapshot_lines": line_count,
                "snapshot_updated": snapshot_updated,
                "avalanche_guarded": avalanche_guarded,
                "pruned_dead": pruned,
                "duration_sec": round(time.time() - started, 2),
            }
            self.store.record_probe_run("live_probe", started, time.time(), ch_count > 0, summary)
            log.info("直播巡检完成: %s", summary)

            if snapshot_updated and self.cfg.auto_notify_box and self.notifier is not None:
                try:
                    await self.notifier.notify_live_refresh_if_idle(session)
                except Exception as exc:
                    log.debug("静默通知盒子刷新直播失败: %s", exc)

            return summary

    async def run_full_crawl_and_probe(self, session: aiohttp.ClientSession) -> dict[str, Any]:
        if self._crawl_lock.locked():
            return {"skipped": True, "reason": "全量爬取任务正在执行中"}
        async with self._crawl_lock:
            started = time.time()
            crawl_res = await self.crawler.crawl_all(session)
            self.store.record_probe_run("crawl", started, time.time(), crawl_res["seeds_ok"] > 0, crawl_res)
        vod_res = await self.probe_all_vod(session)
        live_res = await self.probe_all_live(session)
        self.store.cleanup_expired_vod_cache()
        return {"crawl": crawl_res, "vod_probe": vod_res, "live_probe": live_res}
