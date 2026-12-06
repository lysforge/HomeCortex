"""与现有 HomeCortex TV (xiaozhi-realtime 8007) 的安全联动模块。"""

from __future__ import annotations

import logging
from typing import Any

import aiohttp

from .config import HubConfig

log = logging.getLogger("tv_hub.notifier")

# 保留用户自建的私有网盘/NAS 源类型，只替换杂乱的外部采集站
_PRIVATE_VOD_TYPES = {"alist", "emby", "jellyfin", "webdav"}


class BoxNotifier:
    """通过本地 xiaozhi-realtime /tv/api/* 接口查询状态、空闲静默刷新及一键同步稳定源。"""

    def __init__(self, cfg: HubConfig) -> None:
        self.cfg = cfg

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.cfg.xiaozhi_token}",
            "Content-Type": "application/json",
        }

    def is_configured(self) -> bool:
        return bool(self.cfg.xiaozhi_rpc_url and self.cfg.xiaozhi_token)

    async def list_online_devices(self, session: aiohttp.ClientSession) -> list[dict[str, Any]]:
        if not self.is_configured():
            return []
        url = f"{self.cfg.xiaozhi_rpc_url}/tv/api/devices"
        async with session.get(url, headers=self._headers(), timeout=aiohttp.ClientTimeout(total=6)) as resp:
            if resp.status != 200:
                return []
            data = await resp.json(content_type=None)
            return list(data.get("devices") or [])

    async def call_rpc(
        self,
        session: aiohttp.ClientSession,
        cmd: str,
        params: dict[str, Any],
        device_id: str = "",
    ) -> dict[str, Any]:
        if not self.is_configured():
            return {"ok": False, "message": "未配置 XIAOZHI_REALTIME_TOKEN，无法联动盒子"}
        url = f"{self.cfg.xiaozhi_rpc_url}/tv/api/rpc"
        body: dict[str, Any] = {"cmd": cmd, "params": params}
        if device_id:
            body["device_id"] = device_id
        async with session.post(
            url,
            headers=self._headers(),
            json=body,
            timeout=aiohttp.ClientTimeout(total=22),
        ) as resp:
            return await resp.json(content_type=None)

    async def notify_live_refresh_if_idle(self, session: aiohttp.ClientSession) -> dict[str, Any]:
        """仅当盒子在线且未在播放时静默刷新直播源，避免打断家人看电视。"""
        devices = await self.list_online_devices(session)
        refreshed: list[str] = []
        skipped_busy: list[str] = []

        for dev in devices:
            did = str(dev.get("device_id") or "")
            state = dev.get("state") or {}
            if bool(state.get("playing")):
                skipped_busy.append(did)
                continue
            res = await self.call_rpc(session, "refresh_live", {}, device_id=did)
            if res.get("ok"):
                refreshed.append(did)
                log.info("已静默刷新空闲电视盒子直播源: %s", did)
        return {"refreshed": refreshed, "skipped_busy": skipped_busy}

    def build_hub_urls(self, public_base_override: str = "") -> dict[str, str]:
        base = (public_base_override or self.cfg.public_base_url).rstrip("/")
        return {
            "vod_cms_url": f"{base}/tv/vod/{self.cfg.tv_key}/api.php/provide/vod/",
            "live_m3u_url": f"{base}/tv/live/{self.cfg.tv_key}/live.m3u",
        }

    async def sync_box_to_hub(
        self,
        session: aiohttp.ClientSession,
        *,
        device_id: str = "",
        public_base_override: str = "",
        keep_private_vod: bool = True,
    ) -> dict[str, Any]:
        """一键将客厅盒子收口到云端自维护源（保留设备名、DLNA 和用户私有网盘/NAS 源）。"""
        cur = await self.call_rpc(session, "get_config", {}, device_id=device_id)
        if not cur.get("ok") or not isinstance(cur.get("config"), dict):
            return {"ok": False, "message": f"读取盒子当前配置失败: {cur.get('message', '未知错误')}"}

        old_cfg = dict(cur["config"])
        urls = self.build_hub_urls(public_base_override)

        preserved_vod = []
        if keep_private_vod:
            for src in old_cfg.get("vod_sources") or []:
                if isinstance(src, dict) and str(src.get("type") or "").lower() in _PRIVATE_VOD_TYPES:
                    preserved_vod.append(src)

        hub_vod_entry = {
            "name": "云端精选聚合（自动测活去广告）",
            "type": "cms_json",
            "base_url": urls["vod_cms_url"],
            "token": "",
            "username": "",
            "password": "",
            "user_id": "",
            "enabled": True,
        }

        new_cfg = dict(old_cfg)
        # 避免用空串覆盖盒子里保存的云端 WSS 凭证（沿用 tvbox_web.py 的掩码约定）
        new_cfg["cloud_wss_url"] = ""
        new_cfg["cloud_token"] = ""
        new_cfg["live_source_urls"] = [urls["live_m3u_url"]]
        new_cfg["tvbox_config_urls"] = []
        new_cfg["vod_sources"] = [hub_vod_entry, *preserved_vod]

        save_res = await self.call_rpc(session, "save_config", {"config": new_cfg}, device_id=device_id)
        if not save_res.get("ok"):
            return {"ok": False, "message": f"同步配置到盒子失败: {save_res.get('message', '')}", "detail": save_res}

        # 顺手刷新直播列表，让新源立即生效
        refresh_res = await self.call_rpc(session, "refresh_live", {}, device_id=device_id)
        return {
            "ok": True,
            "message": "已将电视盒子切换为云端自维护稳定源并刷新直播列表",
            "vod_cms_url": urls["vod_cms_url"],
            "live_m3u_url": urls["live_m3u_url"],
            "preserved_private_vod_count": len(preserved_vod),
            "refresh_result": refresh_res,
        }
