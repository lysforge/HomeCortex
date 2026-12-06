"""tv-source-hub 核心单测与端到端集成测试。"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import aiohttp
import pytest
from aiohttp import web

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tv_hub.config import HubConfig
from tv_hub.crawler import extract_from_tvbox_json, parse_relaxed_json
from tv_hub.live import build_live_m3u, normalize_channel, parse_live_playlist
from tv_hub.m3u8 import clean_m3u8_media_playlist, extract_best_variant_url
from tv_hub.net import (
    UnsafeURLError,
    assert_safe_url,
    is_public_ip,
    normalize_cms_base_url,
    sign_proxy_url,
    unwrap_local_proxy_url,
    verify_proxy_url,
)
from tv_hub.server import TvHubApp
from tv_hub.vod import (
    build_search_queries,
    category_matches_filter,
    is_blocked_vod_item,
    map_to_standard_category,
    score_title_relevance,
    vod_quality_rank,
)


def test_ssrf_and_url_helpers() -> None:
    assert is_public_ip("8.8.8.8")
    assert not is_public_ip("127.0.0.1")
    assert not is_public_ip("169.254.169.254")
    assert not is_public_ip("10.0.0.14")
    assert not is_public_ip("192.168.0.102")
    assert not is_public_ip("::ffff:127.0.0.1")

    with pytest.raises(UnsafeURLError):
        asyncio.run(assert_safe_url("http://127.0.0.1:8080/test", allow_private=False))
    with pytest.raises(UnsafeURLError):
        asyncio.run(assert_safe_url("http://169.254.169.254/latest/meta-data/", allow_private=False))
    with pytest.raises(UnsafeURLError):
        asyncio.run(assert_safe_url("file:///etc/passwd", allow_private=False))

    assert normalize_cms_base_url("https://suoniapi.com/api.php/provide/vod/?ac=list") == "https://suoniapi.com/api.php/provide/vod/"
    assert unwrap_local_proxy_url("http://127.0.0.1:9978/proxy?do=live&url=https://x.example.com/a.m3u") == "https://x.example.com/a.m3u"
    assert unwrap_local_proxy_url("http://127.0.0.1:9978/localonly") is None

    enc_u, exp, sig = sign_proxy_url("https://cdn.example.com/v/index.m3u8", "super-secret", 300)
    assert verify_proxy_url(enc_u, str(exp), sig, "super-secret") == "https://cdn.example.com/v/index.m3u8"
    assert verify_proxy_url(enc_u, str(exp), "bad-sig", "super-secret") is None
    assert verify_proxy_url(enc_u, "1000", sig, "super-secret") is None


def test_m3u8_ad_cleaning_and_absolutizing() -> None:
    master = (
        "#EXTM3U\n"
        "#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=1280x720\n"
        "low/index.m3u8\n"
        "#EXT-X-STREAM-INF:BANDWIDTH=3500000,RESOLUTION=1920x1080\n"
        "high/index.m3u8\n"
        "#EXT-X-STREAM-INF:BANDWIDTH=3200000,RESOLUTION=3840x2160\n"
        "uhd4k/index.m3u8\n"
    )
    assert extract_best_variant_url(master, "https://cdn.example.com/play/master.m3u8") == "https://cdn.example.com/play/uhd4k/index.m3u8"

    # 模拟采集站标准正片 + 中间插播 15 秒不同域名赌博广告 + 加密 Key 相对路径
    lines = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:10", '#EXT-X-KEY:METHOD=AES-128,URI="enc.key"']
    for i in range(15):
        lines.append("#EXTINF:10.0,")
        lines.append(f"seg_{i:03d}.ts")
    lines.append("#EXT-X-DISCONTINUITY")
    for i in range(3):
        lines.append("#EXTINF:5.0,")
        lines.append(f"https://ad-cdn.bad.com/promo/ad_{i}.ts")
    lines.append("#EXT-X-DISCONTINUITY")
    for i in range(15, 30):
        lines.append("#EXTINF:10.0,")
        lines.append(f"seg_{i:03d}.ts")
    lines.append("#EXT-X-ENDLIST")

    cleaned, removed = clean_m3u8_media_playlist("\n".join(lines), "https://cdn.example.com/v/2026/index.m3u8")
    assert removed == 3
    assert "ad-cdn.bad.com" not in cleaned
    assert 'URI="https://cdn.example.com/v/2026/enc.key"' in cleaned
    assert "https://cdn.example.com/v/2026/seg_000.ts" in cleaned
    assert "https://cdn.example.com/v/2026/seg_029.ts" in cleaned


def test_live_normalization_and_m3u_generation() -> None:
    assert normalize_channel("CCTV1高清") == ("CCTV-1 综合", "央视频道")
    assert normalize_channel("中央少儿") == ("CCTV-14 少儿", "少儿动画")
    assert normalize_channel("湖南卫视HD") == ("湖南卫视", "卫视频道")

    txt = """
    央视频道,#genre#
    CCTV1 HD,http://1.2.3.4/cctv1.m3u8$高速#http://[2409:8087::1]/cctv1.m3u8
    测试频道,http://1.2.3.4/test.m3u8
    卫视,#genre#
    湖南卫视,http://127.0.0.1:9978/proxy?do=live&url=http://5.6.7.8/hunan.m3u8
    """
    parsed = parse_live_playlist(txt, origin_seed="test")
    assert len(parsed) == 2
    assert parsed[0]["norm_name"] == "CCTV-1 综合"
    assert parsed[0]["url"] == "http://1.2.3.4/cctv1.m3u8"
    assert parsed[1]["norm_name"] == "湖南卫视"
    assert parsed[1]["url"] == "http://5.6.7.8/hunan.m3u8"

    m3u, ch_cnt, line_cnt = build_live_m3u(
        [
            {"norm_name": "CCTV-1 综合", "group_name": "央视频道", "logo": "", "url": "http://slow/1.m3u8", "latency_ms": 900, "has_video": 1, "resolution": "720P"},
            {"norm_name": "CCTV-1 综合", "group_name": "央视频道", "logo": "", "url": "http://fast/1.m3u8", "latency_ms": 120, "has_video": 1, "resolution": "1080P"},
            {"norm_name": "CCTV-1 综合", "group_name": "央视频道", "logo": "", "url": "http://mid/1.m3u8", "latency_ms": 300, "has_video": 1, "resolution": "1080P"},
            {"norm_name": "CCTV-1 综合", "group_name": "央视频道", "logo": "", "url": "http://extra/1.m3u8", "latency_ms": 1500, "has_video": 0, "resolution": ""},
        ],
        max_per_channel=2,
        epg_url="https://epg.example.com/e.xml",
    )
    assert ch_cnt == 1
    assert line_cnt == 2
    assert m3u.index("http://fast/1.m3u8") < m3u.index("http://mid/1.m3u8")
    assert "http://extra/1.m3u8" not in m3u


def test_vod_search_ranking_and_family_filter() -> None:
    qs = build_search_queries("新版三国演义全集")
    assert "三国演义" in qs

    s_good = score_title_relevance("新版三国演义", "三国演义", "三国演义", year="2010", episodes_count=95)
    s_bad = score_title_relevance("新版三国演义", "三国演义", "新版：照相馆的秘密", year="2024", episodes_count=12)
    assert s_good > s_bad + 80

    assert is_blocked_vod_item("伦理片", "某片")
    assert not is_blocked_vod_item("国产剧", "三国演义")

    assert map_to_standard_category("少儿动画", "小猪佩奇") == 301
    assert category_matches_filter(301, 3)
    assert category_matches_filter(301, 301)
    assert not category_matches_filter(101, 2)

    assert vod_quality_rank("4K臻彩")[0] > vod_quality_rank("蓝光1080P")[0]
    assert vod_quality_rank("蓝光1080P")[0] > vod_quality_rank("HD中字")[0]
    assert vod_quality_rank("HD中字")[0] > vod_quality_rank("正片")[0]
    assert vod_quality_rank("正片")[0] > vod_quality_rank("TC抢先版")[0]


def test_tvbox_json_relaxed_parse_and_extract() -> None:
    raw = """
    // 注释测试
    {
      "sites": [
        {"key": "a", "name": "正常源", "type": 1, "api": "https://a.example.com/api.php/provide/vod/?ac=list"},
        {"key": "b", "name": "伦理福利", "type": 1, "api": "https://b.example.com/api.php/provide/vod/"},
        {"key": "c", "name": "爬虫源", "type": 3, "api": "csp_Demo"},
      ],
      "lives": [
        {"name": "主直播", "url": "https://live.example.com/tv.m3u"}
      ]
    }
    """
    doc = parse_relaxed_json(raw)
    vods, lives, _ = extract_from_tvbox_json(doc, origin_seed="unit")
    assert len(vods) == 1
    assert vods[0]["base_url"] == "https://a.example.com/api.php/provide/vod/"
    assert len(lives) == 1
    assert lives[0]["url"] == "https://live.example.com/tv.m3u"


def test_end_to_end_crawl_probe_vod_and_m3u8(tmp_path: Path) -> None:
    async def _run() -> None:
        # 1. 启动一个本地 mock 上游站点（模拟 CMS API + M3U8 带广告切片 + 直播流）
        async def mock_cms(request: web.Request) -> web.Response:
            base = f"http://127.0.0.1:{upstream_port}"
            wd = request.query.get("wd", "")
            items = [
                {
                    "vod_id": 1001,
                    "vod_name": "三国演义",
                    "type_name": "国产剧",
                    "vod_area": "中国大陆",
                    "vod_year": "2010",
                    "vod_remarks": "全95集",
                    "vod_pic": f"{base}/cover.jpg",
                    "vod_play_from": "lz_m3u8",
                    "vod_play_url": f"第01集${base}/media/sgyy.m3u8#第02集${base}/media/sgyy.m3u8",
                },
                {
                    "vod_id": 1002,
                    "vod_name": "新版：照相馆的秘密",
                    "type_name": "国产剧",
                    "vod_year": "2024",
                    "vod_remarks": "全12集",
                    "vod_play_from": "lz_m3u8",
                    "vod_play_url": f"第01集${base}/media/other.m3u8",
                },
                {
                    "vod_id": 1003,
                    "vod_name": "测试不良片",
                    "type_name": "伦理片",
                    "vod_play_from": "lz_m3u8",
                    "vod_play_url": f"正片${base}/media/other.m3u8",
                },
            ]
            if wd and "三国" in wd:
                matched = [items[0], items[2]]
            elif wd and "新版" in wd:
                matched = [items[1]]
            else:
                matched = items
            return web.json_response({
                "code": 1,
                "page": 1,
                "pagecount": 1,
                "class": [
                    {"type_id": 13, "type_name": "国产剧"},
                    {"type_id": 6, "type_name": "动作片"},
                ],
                "list": matched,
            })

        async def mock_ts_segment(request: web.Request) -> web.Response:
            return web.Response(body=b"\x47" + b"\x00" * 187 + b"\x47" + b"\x00" * 187, content_type="video/mp2t")

        async def mock_m3u8(request: web.Request) -> web.Response:
            lines = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:10"]
            for i in range(15):
                lines.append("#EXTINF:10.0,")
                lines.append(f"seg_{i}.ts")
            lines.append("#EXT-X-DISCONTINUITY")
            for i in range(2):
                lines.append("#EXTINF:5.0,")
                lines.append(f"http://ad.example.net/ads/ad_{i}.ts")
            lines.append("#EXT-X-DISCONTINUITY")
            for i in range(15, 28):
                lines.append("#EXTINF:10.0,")
                lines.append(f"seg_{i}.ts")
            lines.append("#EXT-X-ENDLIST")
            return web.Response(text="\n".join(lines), content_type="application/vnd.apple.mpegurl")

        async def mock_live_list(request: web.Request) -> web.Response:
            base = f"http://127.0.0.1:{upstream_port}"
            body = f"#EXTM3U\n#EXTINF:-1 group-title=\"央视\",CCTV1高清\n{base}/media/live_cctv1.m3u8\n"
            return web.Response(text=body, content_type="audio/x-mpegurl")

        async def mock_live_stream(request: web.Request) -> web.Response:
            return web.Response(
                text="#EXTM3U\n#EXTINF:4.0,\nchunk1.ts\n",
                content_type="application/vnd.apple.mpegurl",
            )

        up_app = web.Application()
        up_app.router.add_get("/api.php/provide/vod/", mock_cms)
        up_app.router.add_get("/media/sgyy.m3u8", mock_m3u8)
        up_app.router.add_get("/media/other.m3u8", mock_m3u8)
        up_app.router.add_get("/media/{seg:.+\\.ts}", mock_ts_segment)
        up_app.router.add_get("/live.m3u", mock_live_list)
        up_app.router.add_get("/media/live_cctv1.m3u8", mock_live_stream)

        up_runner = web.AppRunner(up_app)
        await up_runner.setup()
        up_site = web.TCPSite(up_runner, "127.0.0.1", 0)
        await up_site.start()
        upstream_port = up_site._server.sockets[0].getsockname()[1]

        # 2. 启动 tv-source-hub
        seeds_path = tmp_path / "seeds.json"
        seeds_path.write_text(
            json.dumps({
                "seeds": [
                    {"kind": "vod_cms", "name": "Mock站", "url": f"http://127.0.0.1:{upstream_port}/api.php/provide/vod/"},
                    {"kind": "live_m3u", "name": "Mock直播", "url": f"http://127.0.0.1:{upstream_port}/live.m3u"},
                ]
            }),
            encoding="utf-8",
        )

        cfg = HubConfig(
            host="127.0.0.1",
            port=0,
            public_base_url="http://127.0.0.1",
            data_dir=tmp_path / "data",
            db_path=tmp_path / "data" / "hub.db",
            live_output_path=tmp_path / "data" / "live.m3u",
            seeds_file=seeds_path,
            tv_key="test-tv-key",
            hmac_secret="test-hmac-secret",
            admin_token="test-admin-token",
            xiaozhi_rpc_url="",
            xiaozhi_token="",
            enable_m3u8_proxy=True,
            m3u8_proxy_ttl_sec=3600,
            vod_probe_interval_sec=1800,
            live_probe_interval_sec=3600,
            crawl_interval_sec=7200,
            vod_search_top_n=4,
            vod_search_timeout_sec=3.0,
            vod_probe_concurrency=4,
            live_probe_concurrency=4,
            ffprobe_concurrency=1,
            live_max_per_channel=3,
            live_epg_url="",
            enable_ffprobe=False,
            auto_notify_box=False,
            allow_private_upstream=True,
        )

        hub = TvHubApp(cfg)
        app = hub.build_web_app(start_scheduler=False)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        hub_port = site._server.sockets[0].getsockname()[1]
        hub_base = f"http://127.0.0.1:{hub_port}"

        try:
            async with aiohttp.ClientSession() as client:
                admin_h = {"Authorization": "Bearer test-admin-token"}

                # 未鉴权拒绝
                async with client.get(f"{hub_base}/admin/v1/overview") as r:
                    assert r.status == 401

                # 触发爬取 + 测活
                async with client.post(f"{hub_base}/admin/v1/actions/crawl?wait=1", headers=admin_h) as r:
                    assert r.status == 200
                    body = await r.json()
                    assert body["ok"] is True
                    assert body["result"]["vod_probe"]["healthy"] == 1
                    assert body["result"]["live_probe"]["snapshot_channels"] == 1

                # 验证 MacCMS 分类列表 + 搜索“新版三国演义”首条必为《三国演义》，且不良片已拦截
                async with client.get(
                    f"{hub_base}/tv/vod/test-tv-key/api.php/provide/vod/?ac=detail&wd=新版三国演义"
                ) as r:
                    assert r.status == 200
                    data = await r.json()
                    assert len(data["class"]) >= 10
                    assert any(c.get("type_pid") == 1 for c in data["class"])
                    assert len(data["list"]) >= 1
                    first = data["list"][0]
                    assert first["vod_name"] == "三国演义"
                    assert all(it["vod_name"] != "测试不良片" for it in data["list"])
                    vid = first["vod_id"]
                    play_url = first["vod_play_url"].split("#")[0].split("$", 1)[1]
                    assert "/tv/play.m3u8?" in play_url

                # 验证精准分类 + 地区 + 年份筛选（命中 SQLite 片库毫秒返回）
                async with client.get(
                    f"{hub_base}/tv/vod/test-tv-key/api.php/provide/vod/?ac=detail&t=201&area=大陆&year=2010"
                ) as r:
                    assert r.status == 200
                    fdoc = await r.json()
                    assert len(fdoc["list"]) == 1
                    assert fdoc["list"][0]["vod_name"] == "三国演义"

                # 验证不匹配年份返回空而非胡乱返回无关片单
                async with client.get(
                    f"{hub_base}/tv/vod/test-tv-key/api.php/provide/vod/?ac=detail&t=201&year=2026"
                ) as r:
                    assert r.status == 200
                    fdoc2 = await r.json()
                    assert len(fdoc2["list"]) == 0

                # 验证按 ids 查详情 O(1) 命中缓存
                async with client.get(
                    f"{hub_base}/tv/vod/test-tv-key/api.php/provide/vod/?ac=detail&ids={vid}"
                ) as r:
                    assert r.status == 200
                    d2 = await r.json()
                    assert len(d2["list"]) == 1
                    assert d2["list"][0]["vod_name"] == "三国演义"

                # 验证 M3U8 去广告改写代理正常工作，已移除广告分片并转为绝对地址
                async with client.get(play_url) as r:
                    assert r.status == 200
                    assert int(r.headers.get("X-HC-Ad-Removed", "0")) == 2
                    m3u8_body = await r.text()
                    assert "ad.example.net" not in m3u8_body
                    assert f"http://127.0.0.1:{upstream_port}/media/seg_0.ts" in m3u8_body

                # 验证直播 M3U 快照输出归一化标准频道
                async with client.get(f"{hub_base}/tv/live/test-tv-key/live.m3u") as r:
                    assert r.status == 200
                    live_body = await r.text()
                    assert "CCTV-1 综合" in live_body
                    assert f"http://127.0.0.1:{upstream_port}/media/live_cctv1.m3u8" in live_body
        finally:
            await runner.cleanup()
            await up_runner.cleanup()

    asyncio.run(_run())
