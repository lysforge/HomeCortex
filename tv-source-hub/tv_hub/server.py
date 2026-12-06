"""tv-source-hub HTTP 网关、鉴权与后台调度器模块。"""

from __future__ import annotations

import asyncio
import hmac
import logging
import signal
import time
from typing import Any, Optional

from aiohttp import web

from .config import HubConfig, load_config
from .crawler import SourceCrawler
from .m3u8 import fetch_and_clean_m3u8
from .net import (
    UnsafeURLError,
    create_http_session,
    normalize_cms_base_url,
    verify_proxy_url,
)
from .notifier import BoxNotifier
from .probe import HealthProbeEngine
from .store import HubStore
from .vod import VodAggregator

log = logging.getLogger("tv_hub.server")


class _SimpleRateLimiter:
    """轻量滑动窗口限流器，防公网接口被恶意刷爆。"""

    def __init__(self, max_requests: int = 120, window_sec: float = 60.0) -> None:
        self.max_requests = max_requests
        self.window_sec = window_sec
        self._hits: dict[str, list[float]] = {}

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        cutoff = now - self.window_sec
        bucket = [ts for ts in self._hits.get(key, []) if ts > cutoff]
        if len(bucket) >= self.max_requests:
            self._hits[key] = bucket
            return False
        bucket.append(now)
        self._hits[key] = bucket
        if len(self._hits) > 1024:
            self._hits = {k: v for k, v in self._hits.items() if v and v[-1] > cutoff}
        return True


class TvHubApp:
    """封装全部依赖与生命周期的 tv-source-hub 应用体。"""

    def __init__(self, cfg: HubConfig) -> None:
        self.cfg = cfg
        self.store = HubStore(cfg.db_path)
        self.crawler = SourceCrawler(cfg, self.store)
        self.notifier = BoxNotifier(cfg)
        self.vod = VodAggregator(cfg, self.store)
        self.probe = HealthProbeEngine(cfg, self.store, self.crawler, notifier=self.notifier, vod_aggregator=self.vod)
        self.http_session = None
        self._limiter = _SimpleRateLimiter(max_requests=240, window_sec=60.0)
        self._bg_tasks: list[asyncio.Task[Any]] = []
        self._stop_event = asyncio.Event()
        self._started_at = time.time()

    def _public_base_for_request(self, request: web.Request) -> str:
        # 优先使用显式配置的公网域名，保证反代后面签发的 M3U8 代理地址对电视端可达
        if self.cfg.public_base_url and not self.cfg.public_base_url.startswith("http://127.0.0.1"):
            return self.cfg.public_base_url
        proto = request.headers.get("X-Forwarded-Proto", request.scheme or "http").strip()
        host = request.headers.get("Host", "").strip()
        if host:
            return f"{proto}://{host}"
        return self.cfg.public_base_url

    def _check_tv_key(self, key: str) -> bool:
        return bool(key) and hmac.compare_digest(key, self.cfg.tv_key)

    def _check_admin_auth(self, request: web.Request) -> bool:
        auth = request.headers.get("Authorization", "").strip()
        tok = auth[7:].strip() if auth.lower().startswith("bearer ") else request.query.get("token", "").strip()
        return bool(tok) and hmac.compare_digest(tok, self.cfg.admin_token)

    def _client_ip(self, request: web.Request) -> str:
        fwd = request.headers.get("X-Real-IP") or request.headers.get("X-Forwarded-For") or ""
        if fwd:
            return fwd.split(",")[0].strip()
        return request.remote or "unknown"

    # -------------------- Public / TV Facing --------------------

    async def handle_healthz(self, request: web.Request) -> web.Response:
        stats = self.store.get_overview_stats()
        return web.json_response({
            "status": "ok",
            "uptime_sec": int(time.time() - self._started_at),
            **stats,
        })

    async def handle_tv_vod(self, request: web.Request) -> web.Response:
        key = request.match_info.get("key", "")
        if not self._check_tv_key(key):
            return web.json_response({"code": 403, "msg": "invalid key", "list": []}, status=403)
        if not self._limiter.allow(f"vod:{self._client_ip(request)}"):
            return web.json_response({"code": 429, "msg": "rate limited", "list": []}, status=429)

        ac = request.query.get("ac", "list")
        wd = request.query.get("wd", "")
        ids = request.query.get("ids", "")
        t = request.query.get("t", "")
        pg = request.query.get("pg", "1")
        area = request.query.get("area", "")
        year = request.query.get("year", "")
        public_base = self._public_base_for_request(request)

        assert self.http_session is not None
        payload = await self.vod.handle_cms_request(
            self.http_session,
            ac=ac,
            wd=wd,
            ids=ids,
            t=t,
            pg=pg,
            area=area,
            year=year,
            public_base=public_base,
        )
        return web.json_response(payload)

    async def handle_tv_live(self, request: web.Request) -> web.Response:
        key = request.match_info.get("key", "")
        if not self._check_tv_key(key):
            return web.Response(text="forbidden", status=403)
        if not self._limiter.allow(f"live:{self._client_ip(request)}"):
            return web.Response(text="rate limited", status=429)
        m3u = self.probe.get_live_m3u_snapshot()
        return web.Response(text=m3u, content_type="audio/x-mpegurl", charset="utf-8")

    async def handle_public_live_compat(self, request: web.Request) -> web.Response:
        """兼容旧版 /tv/public-live.m3u 地址，直接输出测活后的健康快照。"""
        if not self._limiter.allow(f"publive:{self._client_ip(request)}"):
            return web.Response(text="rate limited", status=429)
        m3u = self.probe.get_live_m3u_snapshot()
        return web.Response(text=m3u, content_type="audio/x-mpegurl", charset="utf-8")

    async def handle_m3u8_proxy(self, request: web.Request) -> web.Response:
        if not self._limiter.allow(f"m3u8:{self._client_ip(request)}"):
            return web.Response(text="rate limited", status=429)
        u_param = request.query.get("u", "")
        exp_param = request.query.get("exp", "")
        sig_param = request.query.get("sig", "")
        target_url = verify_proxy_url(u_param, exp_param, sig_param, self.cfg.hmac_secret)
        if not target_url:
            return web.Response(text="invalid or expired signature", status=403)

        assert self.http_session is not None
        try:
            cleaned, removed = await fetch_and_clean_m3u8(
                self.http_session,
                target_url,
                allow_private=self.cfg.allow_private_upstream,
                timeout_sec=8.0,
            )
            return web.Response(
                text=cleaned,
                content_type="application/vnd.apple.mpegurl",
                charset="utf-8",
                headers={
                    "Cache-Control": "private, max-age=120",
                    "X-HC-Ad-Removed": str(removed),
                },
            )
        except UnsafeURLError as exc:
            return web.Response(text=f"blocked: {exc}", status=403)
        except Exception as exc:
            log.warning("M3U8 改写代理失败，回退302直连 (%s): %s", target_url[:100], exc)
            raise web.HTTPFound(location=target_url)

    # -------------------- Admin Control API (/admin/v1/*) --------------------

    async def handle_admin_overview(self, request: web.Request) -> web.Response:
        if not self._check_admin_auth(request):
            return web.json_response({"ok": False, "message": "unauthorized"}, status=401)
        stats = self.store.get_overview_stats()
        public_base = self._public_base_for_request(request)
        urls = self.notifier.build_hub_urls(public_base)
        return web.json_response({
            "ok": True,
            "stats": stats,
            "urls": urls,
            "uptime_sec": int(time.time() - self._started_at),
            "running_jobs": {
                "crawl": self.probe._crawl_lock.locked(),
                "vod_probe": self.probe._vod_lock.locked(),
                "live_probe": self.probe._live_lock.locked(),
            },
            "recent_runs": self.store.list_recent_runs(limit=15),
        })

    async def handle_admin_seeds_list(self, request: web.Request) -> web.Response:
        if not self._check_admin_auth(request):
            return web.json_response({"ok": False, "message": "unauthorized"}, status=401)
        kind = request.query.get("kind") or None
        return web.json_response({"ok": True, "seeds": self.store.list_seeds(kind=kind)})

    async def handle_admin_seeds_add(self, request: web.Request) -> web.Response:
        if not self._check_admin_auth(request):
            return web.json_response({"ok": False, "message": "unauthorized"}, status=401)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "message": "请求体必须为 JSON"}, status=400)
        kind = str(body.get("kind") or "").strip()
        url = str(body.get("url") or "").strip()
        name = str(body.get("name") or "").strip() or url
        if kind not in ("tvbox_json", "vod_cms", "live_m3u"):
            return web.json_response({"ok": False, "message": "kind 必须是 tvbox_json / vod_cms / live_m3u"}, status=400)
        if not url.startswith(("http://", "https://")):
            return web.json_response({"ok": False, "message": "url 必须以 http:// 或 https:// 开头"}, status=400)
        sid = self.store.upsert_seed(kind=kind, name=name, url=url, enabled=bool(body.get("enabled", True)))
        return web.json_response({"ok": True, "id": sid, "message": "已添加种子源"})

    async def handle_admin_seeds_patch(self, request: web.Request) -> web.Response:
        if not self._check_admin_auth(request):
            return web.json_response({"ok": False, "message": "unauthorized"}, status=401)
        sid_str = request.match_info.get("id", "")
        if not sid_str.isdigit():
            return web.json_response({"ok": False, "message": "invalid id"}, status=400)
        body = await request.json()
        ok = self.store.set_seed_enabled(int(sid_str), bool(body.get("enabled", True)))
        return web.json_response({"ok": ok})

    async def handle_admin_seeds_delete(self, request: web.Request) -> web.Response:
        if not self._check_admin_auth(request):
            return web.json_response({"ok": False, "message": "unauthorized"}, status=401)
        sid_str = request.match_info.get("id", "")
        if not sid_str.isdigit():
            return web.json_response({"ok": False, "message": "invalid id"}, status=400)
        ok = self.store.delete_seed(int(sid_str))
        return web.json_response({"ok": ok})

    async def handle_admin_vod_list(self, request: web.Request) -> web.Response:
        if not self._check_admin_auth(request):
            return web.json_response({"ok": False, "message": "unauthorized"}, status=401)
        sources = self.store.list_vod_sources()
        return web.json_response({"ok": True, "sources": sources})

    async def handle_admin_vod_add(self, request: web.Request) -> web.Response:
        if not self._check_admin_auth(request):
            return web.json_response({"ok": False, "message": "unauthorized"}, status=401)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "message": "请求体必须为 JSON"}, status=400)
        base_url = normalize_cms_base_url(str(body.get("base_url") or ""))
        if not base_url:
            return web.json_response({"ok": False, "message": "无效的 CMS base_url"}, status=400)
        name = str(body.get("name") or base_url).strip()
        stype = str(body.get("source_type") or "cms_json").strip()
        sid = self.store.upsert_vod_source(
            name=name,
            base_url=base_url,
            source_type=stype,
            origin_seed="manual",
            priority=int(body.get("priority", 70)),
        )
        self.vod.clear_cache()
        return web.json_response({"ok": True, "id": sid, "base_url": base_url})

    async def handle_admin_vod_patch(self, request: web.Request) -> web.Response:
        if not self._check_admin_auth(request):
            return web.json_response({"ok": False, "message": "unauthorized"}, status=401)
        sid_str = request.match_info.get("id", "")
        if not sid_str.isdigit():
            return web.json_response({"ok": False, "message": "invalid id"}, status=400)
        body = await request.json()
        ok = self.store.set_vod_source_enabled(int(sid_str), bool(body.get("enabled", True)))
        self.vod.clear_cache()
        return web.json_response({"ok": ok})

    async def handle_admin_vod_delete(self, request: web.Request) -> web.Response:
        if not self._check_admin_auth(request):
            return web.json_response({"ok": False, "message": "unauthorized"}, status=401)
        sid_str = request.match_info.get("id", "")
        if not sid_str.isdigit():
            return web.json_response({"ok": False, "message": "invalid id"}, status=400)
        ok = self.store.delete_vod_source(int(sid_str))
        self.vod.clear_cache()
        return web.json_response({"ok": ok})

    async def handle_admin_vod_probe_one(self, request: web.Request) -> web.Response:
        if not self._check_admin_auth(request):
            return web.json_response({"ok": False, "message": "unauthorized"}, status=401)
        sid_str = request.match_info.get("id", "")
        if not sid_str.isdigit():
            return web.json_response({"ok": False, "message": "invalid id"}, status=400)
        src = self.store.get_vod_source(int(sid_str))
        if not src:
            return web.json_response({"ok": False, "message": "source not found"}, status=404)
        assert self.http_session is not None
        res = await self.probe.probe_single_vod(self.http_session, src)
        self.vod.clear_cache()
        return web.json_response({"ok": True, "result": res})

    async def handle_admin_live_channels(self, request: web.Request) -> web.Response:
        if not self._check_admin_auth(request):
            return web.json_response({"ok": False, "message": "unauthorized"}, status=401)
        healthy = self.store.list_live_streams(enabled_only=True, healthy_only=True)
        grouped: dict[str, dict[str, Any]] = {}
        for st in healthy:
            norm = str(st["norm_name"])
            item = grouped.get(norm)
            if item is None:
                item = {
                    "name": norm,
                    "group": st["group_name"],
                    "logo": st["logo"],
                    "streams_count": 0,
                    "best_latency_ms": int(st["latency_ms"] or 0),
                    "best_resolution": st["resolution"] or "",
                    "urls": [],
                }
                grouped[norm] = item
            item["streams_count"] += 1
            if int(st["latency_ms"] or 99999) < (item["best_latency_ms"] or 99999):
                item["best_latency_ms"] = int(st["latency_ms"] or 0)
            if st["resolution"] and not item["best_resolution"]:
                item["best_resolution"] = st["resolution"]
            if len(item["urls"]) < self.cfg.live_max_per_channel:
                item["urls"].append({
                    "url": st["url"],
                    "latency_ms": st["latency_ms"],
                    "resolution": st["resolution"],
                })
        return web.json_response({"ok": True, "channels": list(grouped.values())})

    async def handle_admin_action(self, request: web.Request) -> web.Response:
        if not self._check_admin_auth(request):
            return web.json_response({"ok": False, "message": "unauthorized"}, status=401)
        action = request.match_info.get("action", "")
        wait = request.query.get("wait", "0").lower() in ("1", "true", "yes")
        assert self.http_session is not None

        if action == "crawl":
            if wait:
                res = await self.probe.run_full_crawl_and_probe(self.http_session)
                self.vod.clear_cache()
                return web.json_response({"ok": True, "result": res})
            asyncio.create_task(self._safe_bg_run("manual_crawl", self.probe.run_full_crawl_and_probe))
            return web.json_response({"ok": True, "message": "已启动后台全量爬取与测活"})

        if action == "probe-vod":
            if wait:
                res = await self.probe.probe_all_vod(self.http_session)
                self.vod.clear_cache()
                return web.json_response({"ok": True, "result": res})
            asyncio.create_task(self._safe_bg_run("manual_probe_vod", self.probe.probe_all_vod))
            return web.json_response({"ok": True, "message": "已启动点播源全量测活"})

        if action == "probe-live":
            if wait:
                res = await self.probe.probe_all_live(self.http_session)
                return web.json_response({"ok": True, "result": res})
            asyncio.create_task(self._safe_bg_run("manual_probe_live", self.probe.probe_all_live))
            return web.json_response({"ok": True, "message": "已启动直播源全量测活"})

        if action == "sync-box":
            try:
                body = await request.json() if request.can_read_body else {}
            except Exception:
                body = {}
            device_id = str(body.get("device_id") or "").strip()
            public_base = str(body.get("public_base") or "").strip() or self._public_base_for_request(request)
            res = await self.notifier.sync_box_to_hub(
                self.http_session,
                device_id=device_id,
                public_base_override=public_base,
                keep_private_vod=bool(body.get("keep_private_vod", True)),
            )
            return web.json_response(res)

        if action == "clear-cache":
            self.vod.clear_cache()
            return web.json_response({"ok": True, "message": "已清空点播查询缓存"})

        if action == "prewarm-catalog":
            if wait:
                res = await self.vod.prewarm_catalog(self.http_session)
                self.vod.clear_cache()
                return web.json_response({"ok": True, "result": res})
            asyncio.create_task(self._safe_bg_run("manual_prewarm", self.vod.prewarm_catalog))
            return web.json_response({"ok": True, "message": "已启动片库全分类预热"})

        return web.json_response({"ok": False, "message": f"未知动作: {action}"}, status=404)

    async def _safe_bg_run(self, label: str, coro_fn: Any) -> None:
        try:
            assert self.http_session is not None
            await coro_fn(self.http_session)
            self.vod.clear_cache()
        except Exception as exc:
            log.exception("后台任务 %s 执行失败: %s", label, exc)

    # -------------------- Lifecycle & Scheduler --------------------

    async def _scheduler_loop(self) -> None:
        assert self.http_session is not None
        # 启动后若尚无健康源，延时 3 秒自动做首次初始化爬取+测活
        stats = self.store.get_overview_stats()
        if stats["vod_healthy"] == 0 or stats["live_channels_healthy"] == 0:
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=3.0)
                return
            except asyncio.TimeoutError:
                pass
            log.info("首次启动检测到源池为空，开始后台自动爬取与测活...")
            await self._safe_bg_run("boot_init", self.probe.run_full_crawl_and_probe)

        last_crawl = time.monotonic()
        last_vod = time.monotonic()
        last_live = time.monotonic()

        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=60.0)
                break
            except asyncio.TimeoutError:
                pass

            now = time.monotonic()
            if now - last_crawl >= self.cfg.crawl_interval_sec:
                last_crawl = now
                last_vod = now
                last_live = now
                await self._safe_bg_run("sched_full", self.probe.run_full_crawl_and_probe)
                continue

            if now - last_vod >= self.cfg.vod_probe_interval_sec:
                last_vod = now
                await self._safe_bg_run("sched_vod", self.probe.probe_all_vod)

            if now - last_live >= self.cfg.live_probe_interval_sec:
                last_live = now
                await self._safe_bg_run("sched_live", self.probe.probe_all_live)

    def build_web_app(self, *, start_scheduler: bool = True) -> web.Application:
        app = web.Application()
        app.router.add_get("/healthz", self.handle_healthz)
        # 电视端数据面（兼容带/不带末尾斜杠）
        app.router.add_get("/tv/vod/{key}/api.php/provide/vod/", self.handle_tv_vod)
        app.router.add_get("/tv/vod/{key}/api.php/provide/vod", self.handle_tv_vod)
        app.router.add_get("/tv/live/{key}/live.m3u", self.handle_tv_live)
        app.router.add_get("/tv/public-live.m3u", self.handle_public_live_compat)
        app.router.add_get("/tv/play.m3u8", self.handle_m3u8_proxy)
        app.router.add_get("/tv/m3u8", self.handle_m3u8_proxy)

        # 管理控制面 API
        app.router.add_get("/admin/v1/overview", self.handle_admin_overview)
        app.router.add_get("/admin/v1/seeds", self.handle_admin_seeds_list)
        app.router.add_post("/admin/v1/seeds", self.handle_admin_seeds_add)
        app.router.add_patch("/admin/v1/seeds/{id}", self.handle_admin_seeds_patch)
        app.router.add_delete("/admin/v1/seeds/{id}", self.handle_admin_seeds_delete)
        app.router.add_get("/admin/v1/vod-sources", self.handle_admin_vod_list)
        app.router.add_post("/admin/v1/vod-sources", self.handle_admin_vod_add)
        app.router.add_patch("/admin/v1/vod-sources/{id}", self.handle_admin_vod_patch)
        app.router.add_delete("/admin/v1/vod-sources/{id}", self.handle_admin_vod_delete)
        app.router.add_post("/admin/v1/vod-sources/{id}/probe", self.handle_admin_vod_probe_one)
        app.router.add_get("/admin/v1/live-channels", self.handle_admin_live_channels)
        app.router.add_post("/admin/v1/actions/{action}", self.handle_admin_action)

        async def _on_startup(_: web.Application) -> None:
            self.crawler.ensure_default_seeds()
            self.http_session = create_http_session(total_timeout=12.0, limit=64)
            if start_scheduler:
                self._bg_tasks.append(asyncio.create_task(self._scheduler_loop()))

        async def _on_cleanup(_: web.Application) -> None:
            self._stop_event.set()
            for task in self._bg_tasks:
                task.cancel()
            if self._bg_tasks:
                await asyncio.gather(*self._bg_tasks, return_exceptions=True)
            self._bg_tasks.clear()
            if self.http_session is not None:
                await self.http_session.close()
                self.http_session = None
            self.store.close()

        app.on_startup.append(_on_startup)
        app.on_cleanup.append(_on_cleanup)
        return app


async def run_server() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    cfg = load_config()
    hub = TvHubApp(cfg)
    app = hub.build_web_app(start_scheduler=True)

    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, cfg.host, cfg.port)
    await site.start()

    log.info("tv-source-hub listening on http://%s:%d (data=%s)", cfg.host, cfg.port, cfg.data_dir)
    urls = hub.notifier.build_hub_urls()
    log.info("VOD CMS URL: %s", urls["vod_cms_url"])
    log.info("LIVE M3U URL: %s", urls["live_m3u_url"])

    stop_future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, lambda: None if stop_future.done() else stop_future.set_result(None))
        except NotImplementedError:
            pass

    try:
        await stop_future
    finally:
        log.info("收到退出信号，正在优雅停机...")
        await runner.cleanup()
        log.info("tv-source-hub 已安全退出")
