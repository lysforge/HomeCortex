import asyncio
import logging
import os
import time
import uuid
from typing import Optional

import httpx

from db import (
    VoiceprintEntry,
    delete_voiceprint_record,
    find_voiceprint_id_by_name,
    pcm16_to_wav,
    upsert_voiceprint_record,
)

log = logging.getLogger("realtime.voiceprint")

VOICEPRINT_URL = os.environ.get("VOICEPRINT_URL", "http://xiaozhi-voiceprint:8005/voiceprint/identify")
VOICEPRINT_BASE = VOICEPRINT_URL.rsplit("/voiceprint/", 1)[0] + "/voiceprint"
VOICEPRINT_API_KEY = os.environ.get("VOICEPRINT_API_KEY", "").strip()
VOICEPRINT_THRESHOLD = float(os.environ.get("VOICEPRINT_THRESHOLD", "0.42"))
WAKEUP_VP_THRESHOLD = float(os.environ.get("WAKEUP_VP_THRESHOLD", "0.40"))
VOICEPRINT_MIN_MARGIN = float(os.environ.get("VOICEPRINT_MIN_MARGIN", "0.06"))


def _auth_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {VOICEPRINT_API_KEY}"} if VOICEPRINT_API_KEY else {}


async def identify_speaker(
    pcm16_16k: bytes,
    candidates: list[VoiceprintEntry],
    threshold: Optional[float] = None,
) -> Optional[tuple[VoiceprintEntry, float]]:
    """Run 3D-Speaker ONNX identification (~36ms). Returns (entry, score) or None."""
    if not candidates or len(pcm16_16k) < 12800:  # < 0.4s
        return None

    th = threshold if threshold is not None else VOICEPRINT_THRESHOLD
    sample_pcm = pcm16_16k[: 16000 * 2 * 6]
    wav_bytes = pcm16_to_wav(sample_pcm, sample_rate=16000)
    speaker_ids = ",".join(c.id for c in candidates)

    t0 = time.monotonic()
    try:
        async with httpx.AsyncClient(timeout=1.5) as client:
            resp = await client.post(
                f"{VOICEPRINT_BASE}/identify",
                headers=_auth_headers(),
                data={"speaker_ids": speaker_ids},
                files={"file": ("utterance.wav", wav_bytes, "audio/wav")},
            )
            if resp.status_code != 200:
                log.warning("voiceprint identify HTTP %d: %s", resp.status_code, resp.text[:160])
                return None
            data = resp.json()
            sid = str(data.get("speaker_id") or "").strip()
            score = float(data.get("score") or 0.0)
            second_sid = str(data.get("second_speaker_id") or "").strip()
            second_score = float(data.get("second_score") or 0.0)
            margin = float(data.get("margin") if data.get("margin") is not None else (score - second_score if second_sid else score))
            elapsed_ms = (time.monotonic() - t0) * 1000
            name_map = {c.id: c.name for c in candidates}
            top_lbl = f"{name_map.get(sid, sid[:8])}({score:.3f})" if sid else "-"
            sec_lbl = f"{name_map.get(second_sid, second_sid[:8])}({second_score:.3f})" if second_sid else "-"
            log.info(
                "voiceprint identify: top=%s second=%s margin=%.3f th=%.2f (%.0fms)",
                top_lbl, sec_lbl, margin, th, elapsed_ms,
            )
            if sid and score >= th:
                # Ambiguity guard: when >= 2 candidates exist and score is moderate, require clear margin
                if second_sid and score < 0.62 and margin < VOICEPRINT_MIN_MARGIN:
                    log.info(
                        "voiceprint identify ambiguous (top=%s second=%s margin=%.3f < %.2f), treating as unknown",
                        top_lbl, sec_lbl, margin, VOICEPRINT_MIN_MARGIN,
                    )
                    return None
                for c in candidates:
                    if c.id == sid:
                        return (c, score)
            return None
    except Exception as e:
        log.warning("voiceprint identify error: %s", e)
        return None


async def append_speaker_sample(
    speaker_id: str,
    pcm16_16k: bytes,
    tag: str = "wakeup",
    min_consistency: float = 0.38,
) -> bool:
    """Self-evolving multi-sample reinforcement with server-side speaker consistency guard."""
    if not speaker_id or len(pcm16_16k) < 16000:
        return False
    wav_bytes = pcm16_to_wav(pcm16_16k[: 16000 * 2 * 4], sample_rate=16000)
    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            resp = await client.post(
                f"{VOICEPRINT_BASE}/register",
                headers=_auth_headers(),
                data={
                    "speaker_id": speaker_id,
                    "append": "true",
                    "tag": tag,
                    "min_consistency": f"{min_consistency:.2f}",
                },
                files={"file": ("sample.wav", wav_bytes, "audio/wav")},
            )
            if resp.status_code == 200:
                body = resp.json()
                if body.get("rejected") or not body.get("success", True):
                    log.info(
                        "Skipped mismatched voiceprint sample for %s tag=%s: %s",
                        speaker_id[:8], tag, body.get("msg") or resp.text.strip(),
                    )
                    return False
                log.info("Reinforced voiceprint %s with tag=%s (%s)", speaker_id[:8], tag, resp.text.strip())
                return True
    except Exception as e:
        log.warning("append_speaker_sample error: %s", e)
    return False


async def register_speaker_voiceprint(
    agent_id: str,
    speaker_name: str,
    introduce: str,
    pcm16_16k: bytes,
    extra_wakeup_pcm: bytes = b"",
    replace_existing: bool = True,
) -> tuple[bool, str, Optional[VoiceprintEntry]]:
    """Register speaker in 3D-Speaker ONNX + SQLite hc_voiceprints (clean slate by default)."""
    name = (speaker_name or "").strip()
    if not name:
        return False, "缺少说话人名字", None
    if len(pcm16_16k) < 19200:  # < 0.6s
        return False, f"录音太短（仅 {len(pcm16_16k)/32000.0:.2f} 秒），需要至少说 1 秒以上清晰的话", None

    sample_pcm = pcm16_16k[: 16000 * 2 * 10]
    wav_bytes = pcm16_to_wav(sample_pcm, sample_rate=16000)

    existing_id = await asyncio.to_thread(find_voiceprint_id_by_name, agent_id, name)
    speaker_id = existing_id or uuid.uuid4().hex
    t0 = time.monotonic()

    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.post(
                f"{VOICEPRINT_BASE}/register",
                headers=_auth_headers(),
                data={
                    "speaker_id": speaker_id,
                    "append": "false" if (replace_existing or not existing_id) else "true",
                    "tag": "enroll",
                },
                files={"file": ("enroll.wav", wav_bytes, "audio/wav")},
            )
            if resp.status_code != 200:
                detail = resp.text[:200]
                log.warning("voiceprint register HTTP %d: %s", resp.status_code, detail)
                return False, f"声纹提取失败：{detail}", None
            body = resp.json()
            if body.get("rejected") or not body.get("success", True):
                return False, str(body.get("msg") or "声纹样本校验未通过"), None
    except Exception as e:
        log.warning("voiceprint register error: %s", e)
        return False, f"声纹服务异常：{e}", None

    # Only attach same-turn wakeup audio if voiceprint server confirms speaker consistency (>= 0.38)
    if extra_wakeup_pcm and len(extra_wakeup_pcm) >= 16000:
        await append_speaker_sample(speaker_id, extra_wakeup_pcm, tag="wakeup", min_consistency=0.38)

    try:
        entry = await asyncio.to_thread(
            upsert_voiceprint_record,
            agent_id,
            speaker_id,
            name,
            introduce,
            sample_pcm,
        )
        elapsed_ms = (time.monotonic() - t0) * 1000
        action = "更新" if existing_id else "录入"
        log.info(
            "Voiceprint %s success: name=%s id=%s dur=%.2fs (%.0fms)",
            action, name, speaker_id, len(sample_pcm) / 32000.0, elapsed_ms,
        )
        return True, f"已成功{action}「{name}」的 3D-Speaker 声纹", entry
    except Exception as e:
        log.warning("voiceprint DB upsert failed: %s", e)
        return False, f"声纹已提取但写库失败：{e}", None


async def delete_speaker_voiceprint(agent_id: str, speaker_name: str) -> tuple[bool, str]:
    name = (speaker_name or "").strip()
    if not name:
        return False, "请告诉我你要删除哪位家庭成员的声纹。"
    sid = await asyncio.to_thread(find_voiceprint_id_by_name, agent_id, name)
    if not sid:
        return False, f"声纹库里目前没有找到「{name}」。"
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            await client.delete(f"{VOICEPRINT_BASE}/{sid}", headers=_auth_headers())
    except Exception as e:
        log.warning("delete_speaker_voiceprint service warn: %s", e)
    await asyncio.to_thread(delete_voiceprint_record, agent_id, sid)
    log.info("Deleted voiceprint name=%s id=%s", name, sid)
    return True, f"已经把「{name}」的声纹删掉啦。"
