"""在线语音终端（小米音箱 OH2P 等）的轻量运行时注册表。"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Optional


@dataclass
class SpeakerConnectionInfo:
    device_id: str
    remote: str = ""
    connected_at: float = field(default_factory=time.time)
    last_seen: float = field(default_factory=time.time)
    last_speaker: str = ""
    last_transcript: str = ""
    session_ref: Any = None


class SpeakerRegistry:
    def __init__(self) -> None:
        self._items: dict[str, SpeakerConnectionInfo] = {}

    def register(self, device_id: str, remote: str = "", session_ref: Any = None) -> None:
        now = time.time()
        self._items[device_id] = SpeakerConnectionInfo(
            device_id=device_id,
            remote=remote,
            connected_at=now,
            last_seen=now,
            session_ref=session_ref,
        )

    def touch(self, device_id: str, *, speaker: Optional[str] = None, transcript: Optional[str] = None) -> None:
        item = self._items.get(device_id)
        if not item:
            return
        item.last_seen = time.time()
        if speaker is not None and speaker.strip():
            item.last_speaker = speaker.strip()
        if transcript is not None and transcript.strip():
            item.last_transcript = transcript.strip()[:120]

    def unregister(self, device_id: str, session_ref: Any = None) -> None:
        cur = self._items.get(device_id)
        if cur is None:
            return
        if session_ref is not None and cur.session_ref is not session_ref:
            return
        self._items.pop(device_id, None)

    def list_online(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for it in self._items.values():
            out.append({
                "device_id": it.device_id,
                "remote": it.remote,
                "connected_at": int(it.connected_at),
                "last_seen": int(it.last_seen),
                "last_speaker": it.last_speaker,
                "last_transcript": it.last_transcript,
                "online": True,
            })
        return out

    def reload_all_voiceprints(self) -> int:
        reloaded = 0
        for it in list(self._items.values()):
            sess = it.session_ref
            fn = getattr(sess, "refresh_voiceprints", None)
            if callable(fn):
                try:
                    fn()
                    reloaded += 1
                except Exception:
                    pass
        return reloaded


speaker_registry = SpeakerRegistry()
