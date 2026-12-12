import asyncio
import base64
import hashlib
import json
import logging
import os
import random
from pathlib import Path
from typing import Optional

import websockets

log = logging.getLogger("realtime.greetings")

GREETING_DIR = Path(os.environ.get("GREETING_DIR", "/data/greetings"))
REALTIME_MODEL = os.environ.get("QWEN_REALTIME_MODEL", "qwen3.8-omni-flash-realtime")
REALTIME_URL = f"wss://dashscope.aliyuncs.com/api-ws/v1/realtime?model={REALTIME_MODEL}"

GENERIC_GREETINGS = [
    "我在呢！",
    "我在听呢！",
    "怎么啦？",
]

UNKNOWN_SPEAKER_GREETINGS = [
    "我在呢，你是哪位呀？",
    "我在听，请问你是谁呀？",
]


def _member_phrases(speaker_name: str) -> list[str]:
    clean = speaker_name.strip()
    return [
        f"{clean}，我在呢！",
        f"{clean}，怎么啦？",
    ]


class GreetingCache:
    def __init__(self, voice: str, *, backend: str = "realtime", tts_model: str = "cosyvoice-v3-flash"):
        self.voice = voice
        self.backend = backend
        self.tts_model = tts_model
        self.clips: list[tuple[str, bytes]] = []
        self.unknown_clips: list[tuple[str, bytes]] = []
        self.member_clips: dict[str, list[tuple[str, bytes]]] = {}
        self._last_idx: dict[str, int] = {}

    def _safe_voice(self) -> str:
        return "".join(c for c in self.voice if c.isalnum() or c in "_-")

    def _generic_path(self, idx: int) -> Path:
        return GREETING_DIR / f"greeting_{self._safe_voice()}_{idx}.pcm"

    def _unknown_path(self, idx: int) -> Path:
        return GREETING_DIR / f"unknown_{self._safe_voice()}_{idx}.pcm"

    def _member_key(self, speaker_name: str) -> str:
        return hashlib.md5(speaker_name.strip().encode("utf-8")).hexdigest()[:12]

    def _member_path(self, speaker_name: str, idx: int) -> Path:
        return GREETING_DIR / f"member_{self._safe_voice()}_{self._member_key(speaker_name)}_{idx}.pcm"

    async def _synthesize_batch(self, api_key: str, items: list[tuple[Path, str]]) -> list[tuple[Path, str, bytes]]:
        if not api_key or not items:
            return []
        if self.backend in ("cascade", "cosyvoice", "qwen_tts"):
            from cascade import synthesize_cascade_tts_pcm24

            out: list[tuple[Path, str, bytes]] = []
            for path, text in items:
                pcm = await synthesize_cascade_tts_pcm24(
                    text, api_key, model=self.tts_model, voice=self.voice
                )
                if 8000 <= len(pcm) <= 192000:
                    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
                    tmp.write_bytes(pcm)
                    tmp.replace(path)
                    out.append((path, text, pcm))
                    log.info(
                        "Cached Cascade TTS greeting (%r voice=%s): %d bytes (%.2fs)",
                        text, self.voice, len(pcm), len(pcm) / 48000.0,
                    )
                else:
                    log.warning("Rejected Cascade TTS greeting synth for %r (bytes=%d)", text, len(pcm))
            return out

        out = []
        headers = {"Authorization": f"Bearer {api_key}"}
        try:
            async with websockets.connect(REALTIME_URL, additional_headers=headers, open_timeout=10) as ws:
                await asyncio.wait_for(ws.recv(), timeout=8)
                await ws.send(json.dumps({
                    "type": "session.update",
                    "session": {
                        "modalities": ["text", "audio"],
                        "voice": self.voice,
                        "instructions": "你是一个温柔亲切的家庭语音助手。用户每次给你的简短应答词，请严格只原样念出那几个汉字，语气自然轻快，绝对不要念出标点符号、横杠、波浪号或任何多余字。",
                        "input_audio_format": "pcm16",
                        "output_audio_format": "pcm24",
                        "turn_detection": None,
                    },
                }))
                await asyncio.wait_for(ws.recv(), timeout=8)

                for path, text in items:
                    await ws.send(json.dumps({
                        "type": "conversation.item.create",
                        "item": {
                            "type": "message",
                            "role": "user",
                            "content": [{"type": "input_text", "text": f"请只原样温柔轻快地说出这几个字：{text}"}],
                        },
                    }))
                    await ws.send(json.dumps({"type": "response.create"}))
                    pcm = bytearray()
                    transcript = []
                    while True:
                        ev = json.loads(await asyncio.wait_for(ws.recv(), timeout=12))
                        t = ev.get("type")
                        if t == "response.audio.delta" and ev.get("delta"):
                            pcm.extend(base64.b64decode(ev["delta"]))
                        elif t == "response.audio_transcript.delta" and ev.get("delta"):
                            transcript.append(ev["delta"])
                        elif t == "response.done":
                            break
                        elif t == "error":
                            log.warning("Greeting synth error for %r: %s", text, ev)
                            break
                    spoken = "".join(transcript).strip()
                    if len(pcm) % 2 == 1:
                        del pcm[-1]
                    bad_tokens = ("横杠", "破折号", "波浪", "感叹号", "逗号", "好的", "没问题")
                    valid_len = 12000 <= len(pcm) <= 192000  # 0.25s .. 4.0s at 24kHz S16_LE
                    spoken_ok = (not spoken) or (len(spoken) <= len(text) + 8 and not any(b in spoken for b in bad_tokens))
                    if valid_len and spoken_ok:
                        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
                        tmp.write_bytes(bytes(pcm))
                        tmp.replace(path)
                        out.append((path, text, bytes(pcm)))
                        log.info(
                            "Cached greeting (%r -> spoken=%r): %d bytes (%.2fs)",
                            text, spoken, len(pcm), len(pcm) / 48000.0,
                        )
                    else:
                        log.warning("Rejected greeting synth for %r (spoken=%r, bytes=%d)", text, spoken, len(pcm))
        except Exception as e:
            log.warning("Greeting batch synthesis failed: %s", e)
        return out

    async def switch_voice(
        self,
        new_voice: str,
        api_key: str,
        *,
        tts_model: Optional[str] = None,
        member_names: Optional[list[str]] = None,
    ) -> None:
        """Hot-switch cached greeting voice (called when user updates voice in Web Console)."""
        clean_v = (new_voice or "").strip()
        if not clean_v:
            return
        if clean_v == self.voice and (tts_model is None or tts_model == self.tts_model) and self.clips:
            return
        self.voice = clean_v
        if tts_model:
            self.tts_model = tts_model
        self.clips = []
        self.unknown_clips = []
        self.member_clips = {}
        self._last_idx = {}
        await self.ensure_ready(api_key, member_names=member_names)

    async def ensure_ready(self, api_key: str, member_names: Optional[list[str]] = None) -> None:
        GREETING_DIR.mkdir(parents=True, exist_ok=True)
        loaded: list[tuple[str, bytes]] = []
        missing: list[tuple[Path, str]] = []
        for idx, text in enumerate(GENERIC_GREETINGS):
            p = self._generic_path(idx)
            if p.exists() and p.stat().st_size > 4000:
                loaded.append((text, p.read_bytes()))
            else:
                missing.append((p, text))

        if missing:
            synth = await self._synthesize_batch(api_key, missing)
            for _, text, pcm in synth:
                loaded.append((text, pcm))
        self.clips = loaded
        log.info("Generic greetings ready: %d clips (voice=%s)", len(self.clips), self.voice)

        unk_loaded: list[tuple[str, bytes]] = []
        unk_missing: list[tuple[Path, str]] = []
        for idx, text in enumerate(UNKNOWN_SPEAKER_GREETINGS):
            p = self._unknown_path(idx)
            if p.exists() and p.stat().st_size > 4000:
                unk_loaded.append((text, p.read_bytes()))
            else:
                unk_missing.append((p, text))
        if unk_missing:
            synth = await self._synthesize_batch(api_key, unk_missing)
            for _, text, pcm in synth:
                unk_loaded.append((text, pcm))
        self.unknown_clips = unk_loaded
        log.info("Unknown-speaker greetings ready: %d clips (voice=%s)", len(self.unknown_clips), self.voice)

        for name in (member_names or []):
            if name and name.strip():
                await self.ensure_member_greetings(name.strip(), api_key)

    async def ensure_member_greetings(self, speaker_name: str, api_key: str) -> None:
        clean = speaker_name.strip()
        if not clean:
            return
        GREETING_DIR.mkdir(parents=True, exist_ok=True)
        phrases = _member_phrases(clean)
        loaded: list[tuple[str, bytes]] = []
        missing: list[tuple[Path, str]] = []
        for idx, text in enumerate(phrases):
            p = self._member_path(clean, idx)
            if p.exists() and p.stat().st_size > 4000:
                loaded.append((text, p.read_bytes()))
            else:
                missing.append((p, text))

        if missing:
            log.info("Synthesizing %d personalized short greetings for %s...", len(missing), clean)
            synth = await self._synthesize_batch(api_key, missing)
            for _, text, pcm in synth:
                loaded.append((text, pcm))
        if loaded:
            self.member_clips[clean] = loaded

    def delete_member_greetings(self, speaker_name: str) -> None:
        clean = speaker_name.strip()
        self.member_clips.pop(clean, None)
        for idx in range(4):
            p = self._member_path(clean, idx)
            if p.exists():
                try:
                    p.unlink()
                except Exception:
                    pass

    def next_clip(self, speaker_name: Optional[str] = None) -> tuple[str, bytes]:
        key = "_generic"
        pool = self.clips
        if speaker_name:
            clean = speaker_name.strip()
            m_pool = self.member_clips.get(clean)
            if not m_pool:
                loaded = []
                for idx, text in enumerate(_member_phrases(clean)):
                    mp = self._member_path(clean, idx)
                    if mp.exists() and mp.stat().st_size > 4000:
                        loaded.append((text, mp.read_bytes()))
                if loaded:
                    self.member_clips[clean] = loaded
                    m_pool = loaded
            if m_pool:
                key = clean
                pool = m_pool
        if not pool:
            return ("", b"")
        if len(pool) == 1:
            return pool[0]
        last = self._last_idx.get(key, -1)
        choices = [i for i in range(len(pool)) if i != last]
        idx = random.choice(choices)
        self._last_idx[key] = idx
        return pool[idx]

    def next_unknown_clip(self) -> tuple[str, bytes]:
        pool = self.unknown_clips
        if not pool:
            loaded = []
            for idx, text in enumerate(UNKNOWN_SPEAKER_GREETINGS):
                p = self._unknown_path(idx)
                if p.exists() and p.stat().st_size > 4000:
                    loaded.append((text, p.read_bytes()))
            if loaded:
                self.unknown_clips = loaded
                pool = loaded
        if not pool:
            return self.next_clip(None)
        if len(pool) == 1:
            return pool[0]
        last = self._last_idx.get("_unknown", -1)
        choices = [i for i in range(len(pool)) if i != last]
        idx = random.choice(choices)
        self._last_idx["_unknown"] = idx
        return pool[idx]
