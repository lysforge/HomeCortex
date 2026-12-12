import asyncio
import json
import logging
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Optional

try:
    import httpx2
except ImportError:
    import httpx as httpx2
import websockets
from websockets.asyncio.server import ServerConnection

log = logging.getLogger("realtime.tvbox")

TVBOX_LOCAL_URL = os.environ.get("TVBOX_LOCAL_URL", "").strip().rstrip("/")
TVBOX_RPC_TIMEOUT = float(os.environ.get("TVBOX_RPC_TIMEOUT", "18.0"))
TVBOX_HEARTBEAT_TTL = float(os.environ.get("TVBOX_HEARTBEAT_TTL", "50.0"))


@dataclass
class TvBoxSession:
    ws: ServerConnection
    device_id: str
    name: str = "客厅电视"
    model: str = "we60c2"
    version: str = ""
    local_url: str = ""
    connected_at: float = field(default_factory=time.time)
    last_seen: float = field(default_factory=time.time)
    state: dict[str, Any] = field(default_factory=dict)
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    pending: dict[str, asyncio.Future] = field(default_factory=dict)

    async def send_json(self, obj: dict[str, Any]) -> None:
        async with self.send_lock:
            await self.ws.send(json.dumps(obj, ensure_ascii=False))

    async def call_rpc(
        self,
        cmd: str,
        params: dict[str, Any],
        speaker: str = "",
        timeout: float = TVBOX_RPC_TIMEOUT,
    ) -> dict[str, Any]:
        req_id = uuid.uuid4().hex[:12]
        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        self.pending[req_id] = fut
        payload = {
            "type": "tv_cmd",
            "req_id": req_id,
            "cmd": cmd,
            "params": params,
            "speaker": speaker or "",
        }
        try:
            await self.send_json(payload)
            return await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError:
            return {"ok": False, "message": f"电视盒子「{self.name}」响应超时，请稍后再试。"}
        except Exception as e:
            return {"ok": False, "message": f"向电视盒子发送指令失败：{e}"}
        finally:
            self.pending.pop(req_id, None)

    def fail_all_pending(self, reason: str) -> None:
        for fut in list(self.pending.values()):
            if not fut.done():
                fut.set_result({"ok": False, "message": reason})
        self.pending.clear()


_VOD_FILLER_RE = re.compile(r"(相关的?|有关的?|的动画片|动画片|卡通片|动画|动漫|电视剧|连续剧|(?<!大)电影|视频|节目|全集|系列)")
_PREFIX_SEASON_RE = re.compile(r"^(第\s*[一二三四五六七八九十百\d]+\s*[季部])\s*的?\s*(.+)$")


def clean_vod_query(raw_query: str) -> str:
    """Normalize conversational TV search queries before dispatching to TV box / VOD hub."""
    q = re.sub(r"\s+", " ", (raw_query or "").strip())
    if not q:
        return ""
    # Reorder inverted season phrasing: "第五季的汪汪队" -> "汪汪队第五季"
    m = _PREFIX_SEASON_RE.match(q)
    if m and len(m.group(2).strip(" 的")) >= 2:
        q = f"{m.group(2).strip(' 的')}{m.group(1).replace(' ', '')}"
    # Collapse space before season tag: "汪汪队立大功 第五季" -> "汪汪队立大功第五季"
    q = re.sub(r"\s+(第\s*[一二三四五六七八九十百\d]+\s*[季部])", lambda mm: mm.group(1).replace(" ", ""), q)
    stripped = _VOD_FILLER_RE.sub("", q).strip(" 的之：:-")
    return stripped if len(stripped) >= 2 else q


class TvBoxHub:
    """Registry and async RPC dispatcher for HomeCortex TV boxes connected via WSS."""

    def __init__(self) -> None:
        self._sessions: dict[str, TvBoxSession] = {}

    def _evict_stale(self) -> None:
        now = time.time()
        stale_ids = [
            did for did, s in self._sessions.items()
            if (now - s.last_seen) > TVBOX_HEARTBEAT_TTL
        ]
        for did in stale_ids:
            s = self._sessions.pop(did, None)
            if s is not None:
                log.warning("Evicting stale TVBox session %s (%s), last_seen %.0fs ago", s.name, did, now - s.last_seen)
                s.fail_all_pending("电视盒子心跳超时，已离线")
                try:
                    asyncio.create_task(s.ws.close())
                except Exception:
                    pass

    def list_online(self) -> list[dict[str, Any]]:
        self._evict_stale()
        out = []
        for s in self._sessions.values():
            out.append({
                "device_id": s.device_id,
                "name": s.name,
                "model": s.model,
                "version": s.version,
                "local_url": s.local_url,
                "state": s.state,
                "last_seen": int(s.last_seen),
            })
        return out

    def get_session(self, device_name: str = "") -> Optional[TvBoxSession]:
        self._evict_stale()
        if not self._sessions:
            return None
        q = (device_name or "").strip().lower()
        if q:
            for s in self._sessions.values():
                if q in s.name.lower() or q in s.device_id.lower():
                    return s
        # Default to most recently active TV box
        return max(self._sessions.values(), key=lambda s: s.last_seen)

    async def check_online(self, device_name: str = "") -> tuple[bool, Optional[TvBoxSession]]:
        """Actively verify the TV box WebSocket is alive (pings only if quiet > 28s, above 20s heartbeat)."""
        session = self.get_session(device_name)
        if session is None:
            return (False, None)
        if (time.time() - session.last_seen) > 28.0:
            try:
                async with session.send_lock:
                    pong_waiter = await session.ws.ping()
                await asyncio.wait_for(pong_waiter, timeout=5.0)
                session.last_seen = time.time()
            except Exception as e:
                log.warning("TVBox ping failed (%s): %s — marking offline", session.device_id, e)
                if self._sessions.get(session.device_id) is session:
                    self._sessions.pop(session.device_id, None)
                session.fail_all_pending("电视盒子已离线")
                asyncio.create_task(session.ws.close())
                return (False, None)
        return (True, session)

    def prompt_summary(self) -> str:
        self._evict_stale()
        if not self._sessions:
            if TVBOX_LOCAL_URL:
                return f"本地局域网电视盒子已配置（{TVBOX_LOCAL_URL}）"
            return "当前离线（未开机或未联网）。如果用户要操作电视或问电视是否在线，请直接友好提示「客厅电视目前不在线，可能还没开机或者网络断开了」，绝不要假装已操作，也不要擅自在音箱放歌代替。"
        items = []
        for s in self._sessions.values():
            st = s.state or {}
            mode = st.get("mode") or "home"
            title = st.get("title") or st.get("channel") or ""
            status_str = f"正在播放「{title}」" if title and st.get("playing") else f"在线待机({mode})"
            items.append(f"{s.name}({status_str})")
        return "在线：" + "、".join(items)

    async def handle_ws(
        self,
        ws: ServerConnection,
        initial_hello: Optional[dict[str, Any]] = None,
    ) -> None:
        hdrs = ws.request.headers if ws.request else {}
        device_id = (
            str((initial_hello or {}).get("device_id") or hdrs.get("Device-Id") or f"tvbox-{uuid.uuid4().hex[:6]}")
            .strip()
        )
        name = str((initial_hello or {}).get("name") or hdrs.get("Device-Name") or "客厅电视").strip()
        session = TvBoxSession(
            ws=ws,
            device_id=device_id,
            name=name,
            model=str((initial_hello or {}).get("model") or "we60c2"),
            version=str((initial_hello or {}).get("version") or ""),
            local_url=str((initial_hello or {}).get("local_url") or ""),
            state=dict((initial_hello or {}).get("state") or {}),
        )

        old = self._sessions.get(device_id)
        # Register the new live session FIRST so dead old.ws.close() never stalls reconnects for 10s!
        self._sessions[device_id] = session
        if old is not None and old is not session:
            old.fail_all_pending("电视盒子重新连接，旧连接已关闭")
            asyncio.create_task(old.ws.close())
        log.info("TVBox connected: %s (%s) remote=%s", session.name, device_id, ws.remote_address)

        try:
            await session.send_json({
                "type": "hello_ok",
                "role": "tvbox",
                "device_id": session.device_id,
                "server_time": int(time.time()),
            })

            async for raw in ws:
                if not isinstance(raw, str):
                    continue
                try:
                    data = json.loads(raw)
                except Exception:
                    continue

                session.last_seen = time.time()
                mtype = str(data.get("type") or "")

                if mtype == "hello":
                    new_id = str(data.get("device_id") or "").strip()
                    if new_id and new_id != session.device_id:
                        if self._sessions.get(session.device_id) is session:
                            self._sessions.pop(session.device_id, None)
                        prev = self._sessions.get(new_id)
                        session.device_id = new_id
                        self._sessions[new_id] = session
                        if prev is not None and prev is not session:
                            prev.fail_all_pending("电视盒子重新连接，旧连接已关闭")
                            asyncio.create_task(prev.ws.close())
                    if data.get("name"):
                        session.name = str(data["name"]).strip()
                    if data.get("model"):
                        session.model = str(data["model"]).strip()
                    if data.get("version"):
                        session.version = str(data["version"]).strip()
                    if data.get("local_url"):
                        session.local_url = str(data["local_url"]).strip()
                    if isinstance(data.get("state"), dict):
                        session.state = data["state"]
                    log.info("TVBox hello: %s (%s) local=%s", session.name, session.device_id, session.local_url)
                    await session.send_json({
                        "type": "hello_ok",
                        "role": "tvbox",
                        "device_id": session.device_id,
                        "server_time": int(time.time()),
                    })
                elif mtype == "ping":
                    if isinstance(data.get("state"), dict):
                        session.state = data["state"]
                    await session.send_json({"type": "pong", "server_time": int(time.time())})
                elif mtype == "state":
                    if isinstance(data.get("state"), dict):
                        session.state = data["state"]
                elif mtype == "tv_result":
                    req_id = str(data.get("req_id") or "")
                    if isinstance(data.get("state"), dict):
                        session.state = data["state"]
                    fut = session.pending.get(req_id)
                    if fut and not fut.done():
                        fut.set_result(data)
        except websockets.ConnectionClosed as e:
            log.info("TVBox disconnected (%s): code=%s reason=%s", session.device_id, e.code, e.reason)
        except Exception as e:
            log.exception("TVBox handler error (%s): %s", session.device_id, e)
        finally:
            session.fail_all_pending("电视盒子已断开连接")
            if self._sessions.get(session.device_id) is session:
                self._sessions.pop(session.device_id, None)

    async def dispatch(
        self,
        cmd: str,
        params: dict[str, Any],
        device_name: str = "",
        speaker: str = "",
    ) -> dict[str, Any]:
        send_params = dict(params or {})
        if cmd == "play_vod" and send_params.get("query"):
            orig_q = str(send_params["query"])
            cleaned_q = clean_vod_query(orig_q)
            if cleaned_q and cleaned_q != orig_q:
                log.info("Normalized play_vod query: %r -> %r", orig_q, cleaned_q)
                send_params["query"] = cleaned_q
        online, session = await self.check_online(device_name)
        if online and session is not None:
            return await session.call_rpc(cmd, send_params, speaker=speaker)

        if TVBOX_LOCAL_URL:
            try:
                async with httpx2.AsyncClient(timeout=httpx2.Timeout(TVBOX_RPC_TIMEOUT)) as client:
                    resp = await client.post(
                        f"{TVBOX_LOCAL_URL}/api/rpc",
                        json={"cmd": cmd, "params": send_params, "speaker": speaker},
                    )
                    if resp.status_code == 200:
                        return resp.json()
                    return {"ok": False, "offline": True, "message": f"本地电视盒子接口返回 HTTP {resp.status_code}"}
            except Exception as e:
                return {"ok": False, "offline": True, "message": f"客厅电视目前不在线，无法连接（{e}）。"}

        return {
            "ok": False,
            "offline": True,
            "message": "客厅电视目前不在线，可能还没开机或者网络断开了，请先打开电视盒子再试试。",
        }


tvbox_hub = TvBoxHub()
