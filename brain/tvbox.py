import asyncio
import json
import logging
import os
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


class TvBoxHub:
    """Registry and async RPC dispatcher for HomeCortex TV boxes connected via WSS."""

    def __init__(self) -> None:
        self._sessions: dict[str, TvBoxSession] = {}

    def list_online(self) -> list[dict[str, Any]]:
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
        if not self._sessions:
            return None
        q = (device_name or "").strip().lower()
        if q:
            for s in self._sessions.values():
                if q in s.name.lower() or q in s.device_id.lower():
                    return s
        # Default to most recently active TV box
        return max(self._sessions.values(), key=lambda s: s.last_seen)

    def prompt_summary(self) -> str:
        if not self._sessions:
            if TVBOX_LOCAL_URL:
                return f"本地局域网电视盒子已配置（{TVBOX_LOCAL_URL}）"
            return ""
        items = []
        for s in self._sessions.values():
            st = s.state or {}
            mode = st.get("mode") or "home"
            title = st.get("title") or st.get("channel") or ""
            status_str = f"正在播放「{title}」" if title and st.get("playing") else f"状态:{mode}"
            items.append(f"{s.name}({s.device_id}, {status_str})")
        return "、".join(items)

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
        if old is not None and old is not session:
            old.fail_all_pending("电视盒子重新连接，旧连接已关闭")
            try:
                await old.ws.close()
            except Exception:
                pass

        self._sessions[device_id] = session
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
                        session.device_id = new_id
                        self._sessions[new_id] = session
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
        session = self.get_session(device_name)
        if session is not None:
            return await session.call_rpc(cmd, params, speaker=speaker)

        if TVBOX_LOCAL_URL:
            try:
                async with httpx2.AsyncClient(timeout=httpx2.Timeout(TVBOX_RPC_TIMEOUT)) as client:
                    resp = await client.post(
                        f"{TVBOX_LOCAL_URL}/api/rpc",
                        json={"cmd": cmd, "params": params, "speaker": speaker},
                    )
                    if resp.status_code == 200:
                        return resp.json()
                    return {"ok": False, "message": f"本地电视盒子接口返回 HTTP {resp.status_code}"}
            except Exception as e:
                return {"ok": False, "message": f"无法连接本地电视盒子（{TVBOX_LOCAL_URL}）：{e}"}

        return {
            "ok": False,
            "message": "当前没有电视盒子在线，请先确认客厅电视盒子已开机并连上 HomeCortex 云端大脑。",
        }


tvbox_hub = TvBoxHub()
