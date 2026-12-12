"""HomeCortex 统一管理后台 API 与静态前端服务（8007 端口）。"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import secrets
import time
from pathlib import Path
from typing import Any, Optional

import aiohttp
from aiohttp import ClientSession, ClientTimeout, web

import db as hc_db
from greetings import REALTIME_MODEL
from memory import family_memory
from memory_store import long_term_memory
from music import list_local_music, load_last_music_plan
from narwal import NarwalError, narwal_hub
from runtime_state import speaker_registry
from security import (
    SECURITY_HEADERS,
    CaptchaStore,
    SecurityRateLimiter,
    extract_client_ip,
)
from tvbox import tvbox_hub
from voiceprint import VOICEPRINT_API_KEY, VOICEPRINT_BASE

log = logging.getLogger("realtime.console")

_CAPTCHA = CaptchaStore(ttl_sec=180, max_items=2000)
_LIMITER = SecurityRateLimiter(max_keys=4000)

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


def _client_ip(request: web.Request) -> str:
    return extract_client_ip(request.remote or "unknown", request.headers)


def _client_ua(request: web.Request) -> str:
    return str(request.headers.get("User-Agent") or "").strip()[:200]


def _is_https(request: web.Request) -> bool:
    proto = str(request.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
    return proto == "https" or request.scheme == "https"


def _set_session_cookie(resp: web.StreamResponse, request: web.Request, token: str) -> None:
    resp.set_cookie(
        "hc_session",
        token,
        httponly=True,
        secure=_is_https(request),
        samesite="Strict",
        max_age=hc_db.SESSION_TTL_SEC,
        path="/",
    )


def _extract_token(request: web.Request) -> str:
    # 严禁从 URL Query 读取 token，防止凭证泄漏到访问日志和浏览器历史
    cookie_tok = request.cookies.get("hc_session", "").strip()
    if cookie_tok:
        return cookie_tok
    auth = request.headers.get("Authorization", "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return ""


async def _require_auth(request: web.Request, *, allow_service_token: bool = False) -> Optional[dict[str, Any]]:
    tok = _extract_token(request)
    if not tok:
        return None
    if allow_service_token and REALTIME_TOKEN and hmac.compare_digest(tok, REALTIME_TOKEN):
        return {"username": "service", "role": "service", "token": tok, "insecure_username": False}
    sess = await asyncio.to_thread(hc_db.verify_session_token, tok)
    if sess:
        return {
            "username": sess["username"],
            "role": "admin",
            "token": tok,
            "insecure_username": bool(sess.get("insecure_username")),
        }
    return None


def _unauth() -> web.Response:
    return web.json_response({"ok": False, "code": 401, "message": "未登录或登录已过期"}, status=401)


@web.middleware
async def _security_middleware(request: web.Request, handler: Any) -> web.StreamResponse:
    path = request.path or "/"
    ip = _client_ip(request)

    # 全局 API 速率限制（防高频扫描/CC；每分钟最多 180 次）
    if path.startswith(("/api/", "/tv/api/")):
        allowed, retry = _LIMITER.allow_request("api_global", ip, limit=180, window_sec=60.0)
        if not allowed:
            resp = web.json_response(
                {"ok": False, "code": 429, "message": f"请求过于频繁，请 {retry} 秒后再试", "retry_after": retry},
                status=429,
                headers={"Retry-After": str(retry)},
            )
            for k, v in SECURITY_HEADERS.items():
                resp.headers.setdefault(k, v)
            resp.headers["Cache-Control"] = "no-store"
            return resp

    try:
        resp = await handler(request)
    except web.HTTPException as exc:
        resp = exc

    for k, v in SECURITY_HEADERS.items():
        resp.headers.setdefault(k, v)
    if path.startswith(("/api/", "/tv/api/")):
        resp.headers.setdefault("Cache-Control", "no-store")
    return resp


# -------------------- Auth & Security Audit Routes --------------------


async def _handle_captcha(request: web.Request) -> web.Response:
    ip = _client_ip(request)
    allowed, retry = _LIMITER.allow_request("captcha", ip, limit=24, window_sec=60.0)
    if not allowed:
        return web.json_response(
            {"ok": False, "message": f"验证码获取过于频繁，请 {retry} 秒后再试", "retry_after": retry},
            status=429,
            headers={"Retry-After": str(retry)},
        )
    data = _CAPTCHA.issue(client_ip=ip)
    return web.json_response({"ok": True, **data})


async def _handle_login(request: web.Request) -> web.Response:
    ip = _client_ip(request)
    ua = _client_ua(request)

    # 1. 检查 IP 是否处于失败封禁期
    locked, lock_left = _LIMITER.check_login_locked(ip)
    if locked:
        await asyncio.to_thread(
            hc_db.record_audit_log,
            "login_blocked",
            username="",
            client_ip=ip,
            user_agent=ua,
            ok=False,
            detail=f"IP 处于封禁期，剩余 {lock_left} 秒",
        )
        return web.json_response(
            {"ok": False, "code": 429, "message": f"登录失败次数过多，请 {lock_left} 秒后再试", "retry_after": lock_left},
            status=429,
            headers={"Retry-After": str(lock_left)},
        )

    # 2. 登录接口滑动窗口限流（10 分钟最多 12 次尝试）
    allowed, retry = _LIMITER.allow_request("login_attempt", ip, limit=12, window_sec=600.0)
    if not allowed:
        await asyncio.to_thread(
            hc_db.record_audit_log,
            "login_ratelimited",
            username="",
            client_ip=ip,
            user_agent=ua,
            ok=False,
            detail=f"触发登录限流，等待 {retry} 秒",
        )
        return web.json_response(
            {"ok": False, "code": 429, "message": f"尝试过于频繁，请 {retry} 秒后再试", "retry_after": retry},
            status=429,
            headers={"Retry-After": str(retry)},
        )

    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "message": "请求体必须为 JSON"}, status=400)

    username = str(body.get("username") or "").strip()
    password = str(body.get("password") or "")
    captcha_id = str(body.get("captcha_id") or "").strip()
    captcha_code = str(body.get("captcha_code") or "").strip()

    # 3. 强制一次性图形验证码校验（防重放与自动化撞库）
    cap_ok, cap_msg = _CAPTCHA.verify_and_consume(captcha_id, captcha_code)
    if not cap_ok:
        await asyncio.to_thread(
            hc_db.record_audit_log,
            "login_captcha_failed",
            username=username,
            client_ip=ip,
            user_agent=ua,
            ok=False,
            detail=cap_msg,
        )
        return web.json_response({"ok": False, "message": cap_msg, "refresh_captcha": True}, status=400)

    # 4. 校验独立管理员账号密码（移除旧 token 网页登录口）
    res = await asyncio.to_thread(hc_db.authenticate_user, username, password, client_ip=ip, user_agent=ua)
    if not res:
        fails, lock_sec = _LIMITER.record_login_failure(ip)
        await asyncio.to_thread(
            hc_db.record_audit_log,
            "login_failed",
            username=username,
            client_ip=ip,
            user_agent=ua,
            ok=False,
            detail=f"密码或账号错误（第 {fails} 次失败" + (f"，触发封禁 {lock_sec}s）" if lock_sec else "）"),
        )
        # 随机微延迟防计时探测与慢速暴力猜解
        await asyncio.sleep(0.25 + secrets.randbelow(200) / 1000.0)
        if lock_sec > 0:
            return web.json_response(
                {
                    "ok": False,
                    "code": 429,
                    "message": f"连续失败 {fails} 次，当前 IP 已暂时锁定 {lock_sec // 60} 分钟",
                    "retry_after": lock_sec,
                    "refresh_captcha": True,
                },
                status=429,
                headers={"Retry-After": str(lock_sec)},
            )
        remain = max(0, 5 - fails)
        hint = f"（再错 {remain} 次将临时锁定 15 分钟）" if remain > 0 else ""
        return web.json_response(
            {"ok": False, "message": f"账号或密码错误{hint}", "refresh_captcha": True},
            status=401,
        )

    _LIMITER.clear_login_failure(ip)
    await asyncio.to_thread(
        hc_db.record_audit_log,
        "login_success",
        username=res["username"],
        client_ip=ip,
        user_agent=ua,
        ok=True,
        detail="管理员登录成功",
    )
    resp = web.json_response({
        "ok": True,
        "username": res["username"],
        "role": res["role"],
        "insecure_username": bool(res.get("insecure_username")),
    })
    _set_session_cookie(resp, request, res["token"])
    return resp


async def _handle_logout(request: web.Request) -> web.Response:
    ip = _client_ip(request)
    ua = _client_ua(request)
    tok = _extract_token(request)
    auth = await _require_auth(request)
    if tok:
        await asyncio.to_thread(hc_db.revoke_session_token, tok)
    if auth:
        await asyncio.to_thread(
            hc_db.record_audit_log,
            "logout",
            username=auth["username"],
            client_ip=ip,
            user_agent=ua,
            ok=True,
            detail="主动退出登录",
        )
    resp = web.json_response({"ok": True})
    resp.del_cookie("hc_session", path="/")
    return resp


async def _handle_me(request: web.Request) -> web.Response:
    auth = await _require_auth(request)
    if not auth:
        return _unauth()
    return web.json_response({
        "ok": True,
        "username": auth["username"],
        "role": auth["role"],
        "insecure_username": bool(auth.get("insecure_username")),
    })


async def _handle_update_credentials(request: web.Request) -> web.Response:
    auth = await _require_auth(request)
    if not auth:
        return _unauth()
    ip = _client_ip(request)
    ua = _client_ua(request)

    allowed, retry = _LIMITER.allow_request("cred_update", ip, limit=8, window_sec=600.0)
    if not allowed:
        return web.json_response(
            {"ok": False, "message": f"安全操作过于频繁，请 {retry} 秒后再试"},
            status=429,
        )

    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "message": "请求体必须为 JSON"}, status=400)

    old_pw = str(body.get("old_password") or "")
    new_user = str(body.get("new_username") or "").strip()
    new_pw = str(body.get("new_password") or "")

    ok, msg, new_sess = await asyncio.to_thread(
        hc_db.update_user_credentials,
        auth["username"],
        old_pw,
        new_username=new_user,
        new_password=new_pw,
        client_ip=ip,
        user_agent=ua,
    )
    await asyncio.to_thread(
        hc_db.record_audit_log,
        "credentials_update",
        username=new_sess["username"] if new_sess else auth["username"],
        client_ip=ip,
        user_agent=ua,
        ok=ok,
        detail=(f"账号 {auth['username']} -> {new_sess['username']}" if (ok and new_sess) else msg),
    )
    if not ok or not new_sess:
        return web.json_response({"ok": False, "message": msg}, status=400)

    resp = web.json_response({
        "ok": True,
        "message": msg,
        "username": new_sess["username"],
        "insecure_username": False,
    })
    _set_session_cookie(resp, request, new_sess["token"])
    return resp


async def _handle_security_audit(request: web.Request) -> web.Response:
    auth = await _require_auth(request)
    if not auth:
        return _unauth()
    sessions = await asyncio.to_thread(hc_db.list_active_sessions, auth["username"], auth["token"])
    logs = await asyncio.to_thread(hc_db.list_audit_logs, 80)
    locked_ips = _LIMITER.snapshot_locked_ips()
    return web.json_response({
        "ok": True,
        "username": auth["username"],
        "insecure_username": bool(auth.get("insecure_username")),
        "sessions": sessions,
        "audit_logs": logs,
        "locked_ips": locked_ips,
    })


async def _handle_revoke_other_sessions(request: web.Request) -> web.Response:
    auth = await _require_auth(request)
    if not auth:
        return _unauth()
    ip = _client_ip(request)
    ua = _client_ua(request)
    revoked = await asyncio.to_thread(hc_db.revoke_other_sessions, auth["username"], auth["token"])
    await asyncio.to_thread(
        hc_db.record_audit_log,
        "revoke_other_sessions",
        username=auth["username"],
        client_ip=ip,
        user_agent=ua,
        ok=True,
        detail=f"踢出其他活跃会话 {revoked} 个",
    )
    return web.json_response({"ok": True, "revoked": revoked, "message": f"已强制下线 {revoked} 个其他会话"})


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

    brain_mode = os.environ.get("BRAIN_MODE", "cascade").strip().lower()
    if brain_mode == "cascade":
        from cascade import CASCADE_ASR_MODEL, CASCADE_LLM_MODEL, resolve_cascade_tts_spec
        _, ov_tts_model, ov_voice = resolve_cascade_tts_spec(ctx.voice_name)
        ov_llm = ctx.deepseek_model or CASCADE_LLM_MODEL
        ov_model = f"cascade:{CASCADE_ASR_MODEL}+{ov_llm}+{ov_tts_model}"
    else:
        ov_model = REALTIME_MODEL
        ov_voice = ctx.voice_name

    return web.json_response({
        "ok": True,
        "server_time": int(time.time()),
        "brain": {
            "agent_id": ctx.agent_id,
            "agent_name": ctx.agent_name,
            "mode": brain_mode,
            "model": ov_model,
            "voice": ov_voice,
            "has_dashscope_key": bool(ctx.dashscope_api_key),
            "has_deepseek_key": bool(ctx.deepseek_api_key),
            "deepseek_model": ctx.deepseek_model,
            "voiceprints_count": len(ctx.voiceprints),
            "memory_members_count": len(mem.get("members") or {}),
            "long_term_memories_count": long_term_memory.count_active(),
            "music_count": len(music_files),
        },
        "speakers": merged_speakers,
        "tv_devices": tv_devices,
        "tv_hub": tv_hub_info,
        "narwal": narwal_hub.public_config(),
    })


async def _handle_brain_get(request: web.Request) -> web.Response:
    auth = await _require_auth(request)
    if not auth:
        return _unauth()
    ctx = await asyncio.to_thread(hc_db.load_agent_context)
    brain_mode = os.environ.get("BRAIN_MODE", "cascade").strip().lower()
    if brain_mode not in ("cascade", "realtime"):
        brain_mode = "cascade"
    from cascade import resolve_cascade_tts_spec
    _, resolved_tts_model, resolved_tts_voice = resolve_cascade_tts_spec(ctx.voice_name)
    return web.json_response({
        "ok": True,
        "config": {
            "agent_id": ctx.agent_id,
            "agent_name": ctx.agent_name,
            "system_prompt": ctx.system_prompt,
            "summary_memory": ctx.summary_memory,
            "voice_name": resolved_tts_voice if brain_mode == "cascade" else ctx.voice_name,
            "brain_mode": brain_mode,
            "cascade_asr_model": os.environ.get("CASCADE_ASR_MODEL", "fun-asr-realtime"),
            "cascade_llm_model": ctx.deepseek_model or os.environ.get("CASCADE_LLM_MODEL", "qwen-flash"),
            "cascade_tts_model": resolved_tts_model,
            "cascade_tts_voice": resolved_tts_voice,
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
    # Hot-reload Cascade TTS voice + cached greetings when voice_name is updated from Console!
    if body.get("voice_name"):
        try:
            import sys
            srv_mod = sys.modules.get("__main__") or sys.modules.get("server")
            sync_fn = getattr(srv_mod, "sync_active_cascade_voice", None) if srv_mod is not None else None
            if callable(sync_fn):
                asyncio.create_task(sync_fn(updated))
        except Exception:
            pass
    return web.json_response({
        "ok": True,
        "message": "大脑配置已保存（音色与提示词立即生效）",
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
        old_members = data.get("members") if isinstance(data.get("members"), dict) else {}
        new_members: dict[str, Any] = {}
        for mname, raw_m in mem_obj["members"].items():
            key = str(mname or "").strip()[:24]
            if not key or not isinstance(raw_m, dict):
                continue
            prev_m = old_members.get(key) if isinstance(old_members.get(key), dict) else {}
            merged_m = dict(prev_m)
            if "role" in raw_m:
                merged_m["role"] = str(raw_m.get("role") or "adult").strip()[:20] or "adult"
            for list_key in ("facts", "likes", "dislikes", "recent_events", "last_topics"):
                if list_key in raw_m:
                    val = raw_m.get(list_key)
                    if isinstance(val, list):
                        merged_m[list_key] = [str(x).strip()[:120] for x in val if str(x).strip()][:20]
                    elif isinstance(val, str):
                        merged_m[list_key] = [s.strip()[:120] for s in val.replace("，", ",").split(",") if s.strip()][:20]
            if "last_seen" in raw_m and isinstance(raw_m.get("last_seen"), str):
                merged_m["last_seen"] = raw_m["last_seen"][:32]
            merged_m.setdefault("role", "adult")
            for list_key in ("facts", "likes", "dislikes", "recent_events", "last_topics"):
                merged_m.setdefault(list_key, [])
            new_members[key] = merged_m
        data["members"] = new_members
    family_memory.save()
    return web.json_response({"ok": True, "message": "家庭记忆已保存"})


async def _handle_ltm_list(request: web.Request) -> web.Response:
    auth = await _require_auth(request, allow_service_token=True)
    if not auth:
        return _unauth()
    q = request.query.get("q", "").strip()
    member = request.query.get("member", "").strip()
    category = request.query.get("category", "").strip()
    try:
        limit = max(1, min(200, int(request.query.get("limit", "100"))))
    except Exception:
        limit = 100
    if q:
        ctx = await asyncio.to_thread(hc_db.load_agent_context)
        items = await long_term_memory.search(
            q,
            api_key=ctx.dashscope_api_key,
            member=member,
            category=category,
            top_k=min(limit, 30),
            min_score=0.10,
            touch_recall=False,
        )
    else:
        items = await asyncio.to_thread(
            long_term_memory.list_memories,
            member=member,
            category=category,
            limit=limit,
        )
    return web.json_response({
        "ok": True,
        "total": long_term_memory.count_active(),
        "mode": "semantic_search" if q else "timeline",
        "items": items,
    })


async def _handle_ltm_create(request: web.Request) -> web.Response:
    auth = await _require_auth(request)
    if not auth:
        return _unauth()
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "message": "请求体必须为 JSON"}, status=400)
    content = str(body.get("content") or "").strip()
    if not content:
        return web.json_response({"ok": False, "message": "记忆内容不能为空"}, status=400)
    member = str(body.get("member") or "family").strip() or "family"
    category = str(body.get("category") or "fact").strip().lower()
    importance = int(body.get("importance") or 3)
    pinned = bool(body.get("pinned", False))
    event_date = str(body.get("event_date") or "").strip()
    ctx = await asyncio.to_thread(hc_db.load_agent_context)
    item, op = await long_term_memory.add_memory(
        content=content,
        api_key=ctx.dashscope_api_key,
        member=member,
        category=category,
        importance=importance,
        pinned=pinned,
        source="manual",
        event_date=event_date,
    )
    return web.json_response({"ok": True, "op": op, "message": "已写入长期记忆库" if op == "added" else "已合并更新相似记忆", "item": item})


async def _handle_ltm_patch(request: web.Request) -> web.Response:
    auth = await _require_auth(request)
    if not auth:
        return _unauth()
    mem_id = request.match_info.get("id", "").strip()
    if not mem_id:
        return web.json_response({"ok": False, "message": "缺少记忆 ID"}, status=400)
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "message": "请求体必须为 JSON"}, status=400)
    ctx = await asyncio.to_thread(hc_db.load_agent_context)
    updated = await long_term_memory.update_memory(
        mem_id,
        api_key=ctx.dashscope_api_key,
        content=body.get("content") if "content" in body else None,
        member=body.get("member") if "member" in body else None,
        category=body.get("category") if "category" in body else None,
        importance=int(body["importance"]) if "importance" in body and body["importance"] is not None else None,
        pinned=bool(body["pinned"]) if "pinned" in body else None,
        event_date=body.get("event_date") if "event_date" in body else None,
    )
    if not updated:
        return web.json_response({"ok": False, "message": "未找到该长期记忆"}, status=404)
    return web.json_response({"ok": True, "message": "已更新长期记忆", "item": updated})


async def _handle_ltm_delete(request: web.Request) -> web.Response:
    auth = await _require_auth(request)
    if not auth:
        return _unauth()
    mem_id = request.match_info.get("id", "").strip()
    ok = await asyncio.to_thread(long_term_memory.delete_memory, mem_id)
    if not ok:
        return web.json_response({"ok": False, "message": "未找到该长期记忆"}, status=404)
    return web.json_response({"ok": True, "message": "已删除该条长期记忆"})


async def _handle_ltm_seed(request: web.Request) -> web.Response:
    auth = await _require_auth(request)
    if not auth:
        return _unauth()
    ctx = await asyncio.to_thread(hc_db.load_agent_context)
    prof = family_memory.load(ctx.summary_memory)
    seeded = await long_term_memory.seed_from_family_profile(prof, api_key=ctx.dashscope_api_key)
    backfilled = await long_term_memory.backfill_embeddings(ctx.dashscope_api_key, limit=100)
    return web.json_response({
        "ok": True,
        "seeded": seeded,
        "backfilled": backfilled,
        "total": long_term_memory.count_active(),
        "message": f"已同步档案新增 {seeded} 条记忆，补全向量索引 {backfilled} 条（共 {long_term_memory.count_active()} 条）",
    })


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
    if ok:
        await asyncio.to_thread(speaker_registry.reload_all_voiceprints)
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
    await asyncio.to_thread(speaker_registry.reload_all_voiceprints)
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
    await asyncio.to_thread(
        hc_db.record_audit_log,
        "clear_chats",
        username=auth["username"],
        client_ip=_client_ip(request),
        user_agent=_client_ua(request),
        ok=True,
        detail=f"清空历史对话 {deleted} 条",
    )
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


# -------------------- Narwal (云鲸扫地机器人) --------------------


async def _handle_narwal_get(request: web.Request) -> web.Response:
    auth = await _require_auth(request, allow_service_token=True)
    if not auth:
        return _unauth()
    return web.json_response({"ok": True, **narwal_hub.public_config()})


async def _handle_narwal_put(request: web.Request) -> web.Response:
    auth = await _require_auth(request)
    if not auth:
        return _unauth()
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "message": "无效的 JSON 请求"}, status=400)
    phone = str(body.get("phone") or "").strip()
    password = str(body.get("password") or "")
    area_code = str(body.get("area_code") or "86").strip() or "86"
    country_code = str(body.get("country_code") or "CN").strip().upper() or "CN"
    device_id = str(body.get("device_id") or "").strip()
    ip = _client_ip(request)
    ua = _client_ua(request)
    try:
        info = await narwal_hub.configure_and_bind(
            phone=phone,
            password=password,
            area_code=area_code,
            country_code=country_code,
            device_id=device_id,
        )
        await asyncio.to_thread(
            hc_db.record_audit_log,
            "narwal_bind",
            username=auth["username"],
            client_ip=ip,
            user_agent=ua,
            ok=True,
            detail=f"绑定云鲸设备 {info.get('robot_name') or info.get('product_id')}",
        )
        return web.json_response({"ok": True, "message": f"已成功绑定 {info.get('robot_name') or '云鲸扫地机'}{info.get('sync_note') or ''}", **info})
    except NarwalError as e:
        return web.json_response({"ok": False, "message": str(e)}, status=400)
    except Exception as e:
        log.warning("Narwal bind failed: %s", e)
        return web.json_response({"ok": False, "message": f"绑定失败：{e}"}, status=500)


async def _handle_narwal_delete(request: web.Request) -> web.Response:
    auth = await _require_auth(request)
    if not auth:
        return _unauth()
    narwal_hub.clear_config()
    await asyncio.to_thread(
        hc_db.record_audit_log,
        "narwal_unbind",
        username=auth["username"],
        client_ip=_client_ip(request),
        user_agent=_client_ua(request),
        ok=True,
        detail="已解除云鲸账号绑定",
    )
    return web.json_response({"ok": True, "message": "已解除云鲸扫地机绑定", **narwal_hub.public_config()})


async def _handle_narwal_status(request: web.Request) -> web.Response:
    auth = await _require_auth(request, allow_service_token=True)
    if not auth:
        return _unauth()
    if not narwal_hub.is_configured:
        return web.json_response({"ok": True, "configured": False, **narwal_hub.public_config()})
    inc_cons = request.query.get("consumables", "0") in ("1", "true", "yes")
    try:
        st = await narwal_hub.get_status(include_consumables=inc_cons)
        return web.json_response({"ok": True, "status": st, **narwal_hub.public_config()})
    except NarwalError as e:
        return web.json_response({"ok": False, "message": str(e), **narwal_hub.public_config()}, status=400)
    except Exception as e:
        return web.json_response({"ok": False, "message": f"获取状态失败：{e}"}, status=500)


async def _handle_narwal_action(request: web.Request) -> web.Response:
    auth = await _require_auth(request, allow_service_token=True)
    if not auth:
        return _unauth()
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "message": "无效的 JSON 请求"}, status=400)
    action = str(body.get("action") or "status").strip()
    raw_rooms = body.get("rooms")
    rooms = [str(r).strip() for r in raw_rooms if str(r).strip()] if isinstance(raw_rooms, list) else None
    mode = str(body.get("mode") or "smart").strip()
    suction = str(body.get("suction") or "normal").strip()
    humidity = str(body.get("humidity") or "normal").strip()
    cycles = int(body.get("cycles") or 1)
    try:
        res = await narwal_hub.execute_action(
            action,
            rooms=rooms,
            mode=mode,
            suction=suction,
            humidity=humidity,
            cycles=cycles,
        )
        return web.json_response(res)
    except NarwalError as e:
        return web.json_response({"ok": False, "message": str(e)}, status=400)
    except Exception as e:
        log.warning("Narwal action %s failed: %s", action, e)
        return web.json_response({"ok": False, "message": f"执行失败：{e}"}, status=500)


# -------------------- TVBox Legacy-Compatible RPC Routes --------------------


async def _handle_tv_devices(request: web.Request) -> web.Response:
    auth = await _require_auth(request, allow_service_token=True)
    if not auth:
        return _unauth()
    return web.json_response({
        "ok": True,
        "user": auth["username"],
        "devices": tvbox_hub.list_online(),
    })


async def _handle_tv_rpc(request: web.Request) -> web.Response:
    auth = await _require_auth(request, allow_service_token=True)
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
    assets_dir = (_resolve_console_dir() / "assets").resolve()
    rel = request.match_info.get("path", "").lstrip("/")
    target = (assets_dir / rel).resolve()
    if not target.is_relative_to(assets_dir) or not target.is_file():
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
    app = web.Application(
        client_max_size=10 * 1024 * 1024,
        middlewares=[_security_middleware],
    )

    # 认证与安全审计
    app.router.add_get("/api/auth/captcha", _handle_captcha)
    app.router.add_post("/api/auth/login", _handle_login)
    app.router.add_post("/api/auth/logout", _handle_logout)
    app.router.add_get("/api/auth/me", _handle_me)
    app.router.add_post("/api/auth/password", _handle_update_credentials)
    app.router.add_post("/api/auth/credentials", _handle_update_credentials)
    app.router.add_get("/api/security/audit", _handle_security_audit)
    app.router.add_post("/api/security/sessions/revoke-others", _handle_revoke_other_sessions)

    # 中枢核心 API
    app.router.add_get("/api/overview", _handle_overview)
    app.router.add_get("/api/brain/config", _handle_brain_get)
    app.router.add_put("/api/brain/config", _handle_brain_put)
    app.router.add_get("/api/memory", _handle_memory_get)
    app.router.add_put("/api/memory", _handle_memory_put)
    app.router.add_get("/api/memories", _handle_ltm_list)
    app.router.add_post("/api/memories", _handle_ltm_create)
    app.router.add_patch("/api/memories/{id}", _handle_ltm_patch)
    app.router.add_delete("/api/memories/{id}", _handle_ltm_delete)
    app.router.add_post("/api/memories/seed", _handle_ltm_seed)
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

    # 云鲸扫地机器人 API
    app.router.add_get("/api/narwal/config", _handle_narwal_get)
    app.router.add_put("/api/narwal/config", _handle_narwal_put)
    app.router.add_delete("/api/narwal/config", _handle_narwal_delete)
    app.router.add_get("/api/narwal/status", _handle_narwal_status)
    app.router.add_post("/api/narwal/action", _handle_narwal_action)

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
