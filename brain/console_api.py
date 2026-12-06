"""HomeCortex 统一管理后台 API 与静态前端服务（8007 端口）。"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import time
from pathlib import Path
from typing import Any, Optional

import aiohttp
from aiohttp import ClientSession, ClientTimeout, web

import db as hc_db
from greetings import REALTIME_MODEL
from memory import family_memory
from music import list_local_music, load_last_music_plan
from runtime_state import speaker_registry
from tvbox import tvbox_hub
from voiceprint import VOICEPRINT_API_KEY, VOICEPRINT_BASE

log = logging.getLogger("realtime.console")

CONSOLE_PORT = int(os.environ.get("TVBOX_WEB_PORT", os.environ.get("CONSOLE_PORT", "8007")))
REALTIME_TOKEN = os.environ.get("REALTIME_TOKEN", "").strip()
TV_HUB_BASE = os.environ.get("TV_HUB_BASE", "http://127.0.0.1:8008").strip().rstrip("/")
TV_HUB_ADMIN_TOKEN = os.environ.get("TV_HUB_ADMIN_TOKEN", "").strip()
TV_HUB_SECRETS_FILE = Path(os.environ.get("TV_HUB_SECRETS_FILE", "/opt/tv-source-hub/data/secrets.json"))


def _resolve_console_dir() -> Path:
    env_dir = os.environ.get("HOMECORTEX_CONSOLE_DIR", "").strip()
    candidates = [
        Path(env_dir) if env_dir else None,
        Path("/console"),
        Path(__file__).resolve().parent.parent / "console",
    ]
    for p in candidates:
        if p is not None and (p / "index.html").exists():
            return p
    return Path(__file__).resolve().parent.parent / "console"


def _get_tv_hub_admin_token() -> str:
    if TV_HUB_ADMIN_TOKEN:
        return TV_HUB_ADMIN_TOKEN
    if TV_HUB_SECRETS_FILE.exists():
        try:
            d = json.loads(TV_HUB_SECRETS_FILE.read_text(encoding="utf-8"))
            tok = str(d.get("admin_token") or "").strip()
            if tok:
                return tok
        except Exception:
            pass
    return ""


def _mask_secret(val: str) -> str:
    s = (val or "").strip()
    if not s:
        return ""
    if len(s) <= 10:
        return "*" * len(s)
    return f"{s[:6]}••••••{s[-4:]}"


def _extract_token(request: web.Request) -> str:
    auth = request.headers.get("Authorization", "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    cookie_tok = request.cookies.get("hc_session", "").strip()
    if cookie_tok:
        return cookie_tok
    return request.query.get("token", "").strip()


async def _require_auth(request: web.Request) -> Optional[dict[str, Any]]:
    tok = _extract_token(request)
    if not tok:
        return None
    if REALTIME_TOKEN and hmac.compare_digest(tok, REALTIME_TOKEN):
        return {"username": "admin", "role": "service", "token": tok}
    sess = await asyncio.to_thread(hc_db.verify_session_token, tok)
    if sess:
        return {"username": sess["username"], "role": "admin", "token": tok}
    return None


def _unauth() -> web.Response:
    return web.json_response({"ok": False, "code": 401, "message": "未登录或登录已过期"}, status=401)


# -------------------- Auth Routes --------------------


async def _handle_login(request: web.Request) -> web.Response:
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "message": "请求体必须为 JSON"}, status=400)
    username = str(body.get("username") or "").strip()
    password = str(body.get("password") or "")
    # 也支持直接用 REALTIME_TOKEN 作为管理员免密密钥登录（兼容运维应急）
    if username == "token" and REALTIME_TOKEN and hmac.compare_digest(password.strip(), REALTIME_TOKEN):
        resp = web.json_response({"ok": True, "username": "admin", "token": REALTIME_TOKEN})
        resp.set_cookie("hc_session", REALTIME_TOKEN, httponly=True, samesite="Lax", max_age=14 * 86400, path="/")
        return resp

    res = await asyncio.to_thread(hc_db.authenticate_user, username, password)
    if not res:
        return web.json_response({"ok": False, "message": "用户名或密码错误"}, status=401)
    resp = web.json_response({
        "ok": True,
        "username": res["username"],
        "role": res["role"],
        "token": res["token"],
    })
    resp.set_cookie("hc_session", res["token"], httponly=True, samesite="Lax", max_age=14 * 86400, path="/")
    return resp


async def _handle_logout(request: web.Request) -> web.Response:
    tok = _extract_token(request)
    if tok and tok != REALTIME_TOKEN:
        await asyncio.to_thread(hc_db.revoke_session_token, tok)
    resp = web.json_response({"ok": True})
    resp.del_cookie("hc_session", path="/")
    return resp


async def _handle_me(request: web.Request) -> web.Response:
    auth = await _require_auth(request)
    if not auth:
        return _unauth()
    return web.json_response({"ok": True, "username": auth["username"], "role": auth["role"]})


async def _handle_change_password(request: web.Request) -> web.Response:
    auth = await _require_auth(request)
    if not auth:
        return _unauth()
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "message": "请求体必须为 JSON"}, status=400)
    old_pw = str(body.get("old_password") or "")
    new_pw = str(body.get("new_password") or "")
    ok, msg = await asyncio.to_thread(hc_db.change_user_password, auth["username"], old_pw, new_pw)
    return web.json_response({"ok": ok, "message": msg}, status=200 if ok else 400)


# -------------------- Overview & Brain & Memory --------------------


async def _fetch_tv_hub_overview() -> Optional[dict[str, Any]]:
    tok = _get_tv_hub_admin_token()
    if not TV_HUB_BASE:
        return None
    headers = {"Authorization": f"Bearer {tok}"} if tok else {}
    try:
        async with ClientSession(timeout=ClientTimeout(total=3.5)) as sess:
            async with sess.get(f"{TV_HUB_BASE}/admin/v1/overview", headers=headers) as resp:
                if resp.status == 200:
                    return await resp.json(content_type=None)
    except Exception:
        return None
    return None


async def _handle_overview(request: web.Request) -> web.Response:
    auth = await _require_auth(request)
    if not auth:
        return _unauth()

    ctx = await asyncio.to_thread(hc_db.load_agent_context)
    mem = family_memory.load(ctx.summary_memory)
    devices_db = await asyncio.to_thread(hc_db.list_devices)
    online_speakers = speaker_registry.list_online()
    tv_devices = tvbox_hub.list_online()
    music_files = await asyncio.to_thread(list_local_music)
    tv_hub_info = await _fetch_tv_hub_overview()

    online_ids = {s["device_id"].lower() for s in online_speakers}
    merged_speakers = list(online_speakers)
    for d in devices_db:
        if str(d.get("device_id") or "").lower() not in online_ids:
            merged_speakers.append({
                "device_id": d["device_id"],
                "alias": d.get("alias") or d["device_id"],
                "board": d.get("board") or "",
                "app_version": d.get("app_version") or "",
                "last_seen": int(d.get("last_seen") or 0),
                "online": False,
            })

    return web.json_response({
        "ok": True,
        "server_time": int(time.time()),
        "brain": {
            "agent_id": ctx.agent_id,
            "agent_name": ctx.agent_name,
            "model": REALTIME_MODEL,
            "voice": ctx.voice_name,
            "has_dashscope_key": bool(ctx.dashscope_api_key),
            "has_deepseek_key": bool(ctx.deepseek_api_key),
            "deepseek_model": ctx.deepseek_model,
            "voiceprints_count": len(ctx.voiceprints),
            "memory_members_count": len(mem.get("members") or {}),
            "music_count": len(music_files),
        },
        "speakers": merged_speakers,
        "tv_devices": tv_devices,
        "tv_hub": tv_hub_info,
    })


async def _handle_brain_get(request: web.Request) -> web.Response:
    auth = await _require_auth(request)
    if not auth:
        return _unauth()
    ctx = await asyncio.to_thread(hc_db.load_agent_context)
    return web.json_response({
        "ok": True,
        "config": {
            "agent_id": ctx.agent_id,
            "agent_name": ctx.agent_name,
            "system_prompt": ctx.system_prompt,
            "summary_memory": ctx.summary_memory,
            "voice_name": ctx.voice_name,
            "realtime_model": REALTIME_MODEL,
            "dashscope_api_key_masked": _mask_secret(ctx.dashscope_api_key),
            "deepseek_api_key_masked": _mask_secret(ctx.deepseek_api_key),
            "deepseek_base_url": ctx.deepseek_base_url,
            "deepseek_model": ctx.deepseek_model,
        },
    })


async def _handle_brain_put(request: web.Request) -> web.Response:
    auth = await _require_auth(request)
    if not auth:
        return _unauth()
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "message": "请求体必须为 JSON"}, status=400)

    updated = await asyncio.to_thread(
        hc_db.update_agent_config,
        str(body.get("agent_id") or ""),
        agent_name=body.get("agent_name"),
        system_prompt=body.get("system_prompt"),
        summary_memory=body.get("summary_memory"),
        dashscope_api_key=body.get("dashscope_api_key"),
        deepseek_api_key=body.get("deepseek_api_key"),
        deepseek_base_url=body.get("deepseek_base_url"),
        deepseek_model=body.get("deepseek_model"),
        voice_name=body.get("voice_name"),
    )
    return web.json_response({
        "ok": True,
        "message": "大脑配置已保存（下次对话自动生效）",
        "agent_name": updated.agent_name,
    })


async def _handle_memory_get(request: web.Request) -> web.Response:
    auth = await _require_auth(request)
    if not auth:
        return _unauth()
    ctx = await asyncio.to_thread(hc_db.load_agent_context)
    data = family_memory.load(ctx.summary_memory)
    return web.json_response({"ok": True, "memory": data})


async def _handle_memory_put(request: web.Request) -> web.Response:
    auth = await _require_auth(request)
    if not auth:
        return _unauth()
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "message": "请求体必须为 JSON"}, status=400)
    mem_obj = body.get("memory")
    if not isinstance(mem_obj, dict):
        return web.json_response({"ok": False, "message": "缺少 memory 对象"}, status=400)
    data = family_memory.load()
    if "shared_notes" in mem_obj:
        data["shared_notes"] = str(mem_obj.get("shared_notes") or "")[:1000]
    if isinstance(mem_obj.get("members"), dict):
        data["members"] = mem_obj["members"]
    family_memory.save()
    return web.json_response({"ok": True, "message": "家庭记忆已保存"})


# -------------------- Voiceprints & Chats & Music --------------------


async def _handle_voiceprints_list(request: web.Request) -> web.Response:
    auth = await _require_auth(request)
    if not auth:
        return _unauth()
    ctx = await asyncio.to_thread(hc_db.load_agent_context)
    rows = await asyncio.to_thread(hc_db.list_voiceprints_detailed, ctx.agent_id)
    return web.json_response({"ok": True, "voiceprints": rows})


async def _handle_voiceprint_patch(request: web.Request) -> web.Response:
    auth = await _require_auth(request)
    if not auth:
        return _unauth()
    sid = request.match_info.get("id", "").strip()
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "message": "请求体必须为 JSON"}, status=400)
    name = str(body.get("source_name") or body.get("name") or "").strip()
    intro = str(body.get("introduce") or "").strip()
    if not sid or not name:
        return web.json_response({"ok": False, "message": "缺少声纹 ID 或名称"}, status=400)
    ctx = await asyncio.to_thread(hc_db.load_agent_context)
    ok = await asyncio.to_thread(hc_db.update_voiceprint_meta, ctx.agent_id, sid, name, intro)
    return web.json_response({"ok": ok, "message": "已更新声纹信息" if ok else "未找到该声纹"})


async def _handle_voiceprint_delete(request: web.Request) -> web.Response:
    auth = await _require_auth(request)
    if not auth:
        return _unauth()
    sid = request.match_info.get("id", "").strip()
    if not sid:
        return web.json_response({"ok": False, "message": "缺少声纹 ID"}, status=400)
    ctx = await asyncio.to_thread(hc_db.load_agent_context)
    headers = {"Authorization": f"Bearer {VOICEPRINT_API_KEY}"} if VOICEPRINT_API_KEY else {}
    try:
        async with ClientSession(timeout=ClientTimeout(total=5)) as sess:
            await sess.delete(f"{VOICEPRINT_BASE}/{sid}", headers=headers)
    except Exception as exc:
        log.warning("删除声纹微服务向量告警: %s", exc)
    await asyncio.to_thread(hc_db.delete_voiceprint_record, ctx.agent_id, sid)
    return web.json_response({"ok": True, "message": "已删除声纹"})


async def _handle_audio_download(request: web.Request) -> web.Response:
    auth = await _require_auth(request)
    if not auth:
        return _unauth()
    audio_id = request.match_info.get("audio_id", "").strip()
    raw = await asyncio.to_thread(hc_db.get_audio_bytes, audio_id)
    if not raw:
        return web.Response(text="not found", status=404)
    return web.Response(body=raw, content_type="audio/wav")


async def _handle_chats_list(request: web.Request) -> web.Response:
    auth = await _require_auth(request)
    if not auth:
        return _unauth()
    limit = int(request.query.get("limit", "60") or "60")
    offset = int(request.query.get("offset", "0") or "0")
    rows = await asyncio.to_thread(hc_db.list_chat_history, limit, offset)
    return web.json_response({"ok": True, "chats": rows})


async def _handle_chats_clear(request: web.Request) -> web.Response:
    auth = await _require_auth(request)
    if not auth:
        return _unauth()
    deleted = await asyncio.to_thread(hc_db.clear_chat_history)
    return web.json_response({"ok": True, "deleted": deleted, "message": f"已清空 {deleted} 条历史记录"})


async def _handle_music_list(request: web.Request) -> web.Response:
    auth = await _require_auth(request)
    if not auth:
        return _unauth()
    q = request.query.get("q", "").strip().lower()
    files = await asyncio.to_thread(list_local_music)
    if q:
        files = [f for f in files if q in f.lower()]
    last_plan = await asyncio.to_thread(load_last_music_plan)
    last_info = None
    if last_plan:
        cur_p, cur_title = last_plan.current_track
        last_info = {
            "mode": last_plan.mode,
            "index": last_plan.index,
            "total": len(last_plan.tracks),
            "current_title": cur_title,
            "current_file": cur_p.name,
        }
    return web.json_response({
        "ok": True,
        "total": len(files),
        "tracks": files[:200],
        "last_plan": last_info,
    })


# -------------------- TVBox Legacy-Compatible RPC Routes --------------------


async def _handle_tv_devices(request: web.Request) -> web.Response:
    auth = await _require_auth(request)
    if not auth:
        return _unauth()
    return web.json_response({
        "ok": True,
        "user": auth["username"],
        "devices": tvbox_hub.list_online(),
    })


async def _handle_tv_rpc(request: web.Request) -> web.Response:
    auth = await _require_auth(request)
    if not auth:
        return _unauth()
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "message": "请求体必须为 JSON"}, status=400)

    cmd = str(body.get("cmd") or "").strip()
    params = body.get("params") if isinstance(body.get("params"), dict) else {}
    device_name = str(body.get("device_id") or body.get("device_name") or "").strip()
    if not cmd:
        return web.json_response({"ok": False, "message": "缺少 cmd 参数"}, status=400)

    res = await tvbox_hub.dispatch(
        cmd=cmd,
        params=params,
        device_name=device_name,
        speaker=f"控制台({auth['username']})",
    )
    if isinstance(res.get("config"), dict):
        safe_cfg = dict(res["config"])
        if safe_cfg.get("cloud_wss_url"):
            safe_cfg["cloud_wss_url_masked"] = "已配置（默认保留当前云端连接）"
        safe_cfg["cloud_wss_url"] = ""
        safe_cfg["cloud_token"] = ""
        res = dict(res, config=safe_cfg)
    return web.json_response(res)


# -------------------- Proxy to tv-source-hub (/api/tv-hub/*) --------------------


async def _handle_tv_hub_proxy(request: web.Request) -> web.Response:
    auth = await _require_auth(request)
    if not auth:
        return _unauth()

    tail = request.match_info.get("tail", "").lstrip("/")
    if not tail:
        return web.json_response({"ok": False, "message": "missing path"}, status=400)
    tok = _get_tv_hub_admin_token()
    if not tok:
        return web.json_response({"ok": False, "message": "tv-source-hub 未配置管理密钥"}, status=503)

    qs = request.query_string
    target_url = f"{TV_HUB_BASE}/admin/v1/{tail}" + (f"?{qs}" if qs else "")
    raw_body = await request.read()
    headers = {
        "Authorization": f"Bearer {tok}",
        "Host": request.headers.get("Host", ""),
        "X-Forwarded-Proto": request.headers.get("X-Forwarded-Proto", request.scheme),
    }
    if request.content_type:
        headers["Content-Type"] = request.content_type

    try:
        async with ClientSession(timeout=ClientTimeout(total=45)) as sess:
            async with sess.request(request.method, target_url, data=raw_body or None, headers=headers) as resp:
                body = await resp.read()
                return web.Response(
                    body=body,
                    status=resp.status,
                    content_type=resp.content_type or "application/json",
                )
    except Exception as exc:
        return web.json_response({"ok": False, "message": f"连接 tv-source-hub 失败: {exc}"}, status=502)


# -------------------- Static Console SPA --------------------


async def _handle_spa_index(request: web.Request) -> web.Response:
    cdir = _resolve_console_dir()
    idx = cdir / "index.html"
    if not idx.exists():
        return web.Response(text="HomeCortex Console assets not found", status=404)
    return web.Response(text=idx.read_text(encoding="utf-8"), content_type="text/html", charset="utf-8")


async def _handle_spa_asset(request: web.Request) -> web.Response:
    cdir = _resolve_console_dir().resolve()
    rel = request.match_info.get("path", "").lstrip("/")
    target = (cdir / "assets" / rel).resolve()
    if not str(target).startswith(str(cdir)) or not target.is_file():
        return web.Response(text="not found", status=404)
    ext = target.suffix.lower()
    ctype = {
        ".js": "application/javascript",
        ".css": "text/css",
        ".svg": "image/svg+xml",
        ".png": "image/png",
        ".ico": "image/x-icon",
        ".json": "application/json",
    }.get(ext, "application/octet-stream")
    return web.Response(body=target.read_bytes(), content_type=ctype)


async def start_console_server(host: str = "0.0.0.0", port: int = CONSOLE_PORT) -> web.AppRunner:
    # 启动前初始化 SQLite
    await asyncio.to_thread(hc_db.load_agent_context)
    app = web.Application(client_max_size=10 * 1024 * 1024)

    # 认证
    app.router.add_post("/api/auth/login", _handle_login)
    app.router.add_post("/api/auth/logout", _handle_logout)
    app.router.add_get("/api/auth/me", _handle_me)
    app.router.add_post("/api/auth/password", _handle_change_password)

    # 中枢核心 API
    app.router.add_get("/api/overview", _handle_overview)
    app.router.add_get("/api/brain/config", _handle_brain_get)
    app.router.add_put("/api/brain/config", _handle_brain_put)
    app.router.add_get("/api/memory", _handle_memory_get)
    app.router.add_put("/api/memory", _handle_memory_put)
    app.router.add_get("/api/voiceprints", _handle_voiceprints_list)
    app.router.add_patch("/api/voiceprints/{id}", _handle_voiceprint_patch)
    app.router.add_delete("/api/voiceprints/{id}", _handle_voiceprint_delete)
    app.router.add_get("/api/audio/{audio_id}", _handle_audio_download)
    app.router.add_get("/api/chats", _handle_chats_list)
    app.router.add_delete("/api/chats", _handle_chats_clear)
    app.router.add_get("/api/music", _handle_music_list)

    # 电视远控 API（兼容旧路径）
    app.router.add_get("/tv/api/devices", _handle_tv_devices)
    app.router.add_post("/tv/api/rpc", _handle_tv_rpc)

    # 透传代理 tv-source-hub 管理接口
    app.router.add_route("*", "/api/tv-hub/{tail:.*}", _handle_tv_hub_proxy)

    # 全新统一前端静态资源 & SPA 入口
    app.router.add_get("/assets/{path:.*}", _handle_spa_asset)
    app.router.add_get("/", _handle_spa_index)
    app.router.add_get("/tv", _handle_spa_index)
    app.router.add_get("/tv/", _handle_spa_index)

    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, host, port)
    await site.start()
    log.info("HomeCortex Unified Console listening on http://%s:%d/ (dir=%s)", host, port, _resolve_console_dir())
    return runner
