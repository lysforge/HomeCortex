import asyncio
import contextlib
import io
import os
import sqlite3
import subprocess
import tempfile
import threading
import time
import wave
from pathlib import Path
from typing import Optional

import numpy as np
import sherpa_onnx
from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Query, UploadFile

MODEL_PATH = os.environ.get(
    "VOICEPRINT_MODEL_PATH",
    "/models/3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx",
)
DB_PATH = os.environ.get("VOICEPRINT_DB_PATH", "/data/voiceprints.db")
API_KEY = os.environ.get("VOICEPRINT_API_KEY", "").strip()
NUM_THREADS = int(os.environ.get("VOICEPRINT_THREADS", "2"))
MAX_SAMPLES_PER_TAG = 4

app = FastAPI(title="HomeCortex Voiceprint API (Multi-Sample ONNX)", version="2.2.0")

_db_lock = threading.Lock()
_extractor_lock = threading.Lock()
_extractor: Optional[sherpa_onnx.SpeakerEmbeddingExtractor] = None


def _open_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=5.0)
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def _init_db() -> None:
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    with contextlib.closing(_open_db()) as conn:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS voiceprints (
                speaker_id TEXT PRIMARY KEY,
                embedding BLOB NOT NULL,
                dim INTEGER NOT NULL,
                updated_at REAL NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS voiceprint_samples (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                speaker_id TEXT NOT NULL,
                tag TEXT NOT NULL DEFAULT 'enroll',
                embedding BLOB NOT NULL,
                dim INTEGER NOT NULL,
                created_at REAL NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_vp_samples_spk ON voiceprint_samples(speaker_id)"
        )
        conn.commit()


def _get_extractor() -> sherpa_onnx.SpeakerEmbeddingExtractor:
    global _extractor
    if _extractor is None:
        with _extractor_lock:
            if _extractor is None:
                if not Path(MODEL_PATH).exists():
                    raise RuntimeError(f"3D-Speaker ONNX model missing: {MODEL_PATH}")
                cfg = sherpa_onnx.SpeakerEmbeddingExtractorConfig(
                    model=MODEL_PATH,
                    num_threads=NUM_THREADS,
                    debug=False,
                    provider="cpu",
                )
                _extractor = sherpa_onnx.SpeakerEmbeddingExtractor(cfg)
    return _extractor


def _check_bearer(authorization: Optional[str] = Header(default=None)) -> None:
    if not API_KEY:
        return
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing Bearer token")
    token = authorization[7:].strip()
    if token != API_KEY:
        raise HTTPException(status_code=403, detail="Invalid token")


def _decode_to_16k_mono_float32(raw_bytes: bytes) -> np.ndarray:
    if not raw_bytes:
        raise ValueError("Empty audio data")

    if raw_bytes[:4] == b"RIFF" and raw_bytes[8:12] == b"WAVE":
        try:
            with wave.open(io.BytesIO(raw_bytes), "rb") as wf:
                if (
                    wf.getnchannels() == 1
                    and wf.getsampwidth() == 2
                    and wf.getframerate() == 16000
                ):
                    pcm = wf.readframes(wf.getnframes())
                    if pcm:
                        return np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
        except Exception:
            pass

    with tempfile.NamedTemporaryFile(suffix=".audio", delete=True) as tf:
        tf.write(raw_bytes)
        tf.flush()
        res = subprocess.run(
            [
                "ffmpeg", "-v", "error", "-i", tf.name,
                "-ac", "1", "-ar", "16000", "-f", "s16le", "pipe:1",
            ],
            capture_output=True,
            timeout=15,
        )
        if res.returncode != 0 or not res.stdout:
            raise ValueError(f"ffmpeg decode failed: {res.stderr.decode('utf-8', 'ignore')[:200]}")
        return np.frombuffer(res.stdout, dtype=np.int16).astype(np.float32) / 32768.0


def _trim_silence_vad(samples: np.ndarray, sample_rate: int = 16000) -> np.ndarray:
    """Trim ONLY leading/trailing silence (contiguous slice — zero hard-splice clicks!) and reject silence/flat noise."""
    frame_len = max(1, int(sample_rate * 0.02))  # 320 samples (20ms)
    n_frames = samples.size // frame_len
    if n_frames < 10:
        return samples

    trimmed_len = n_frames * frame_len
    frames = samples[:trimmed_len].reshape(n_frames, frame_len)
    rms = np.sqrt(np.mean(frames * frames, axis=1) + 1e-12)
    peak = float(np.max(rms))
    if peak < 0.006:
        raise ValueError("Audio is silent or too quiet")

    noise_floor = float(np.percentile(rms, 15))
    # Reject flat steady hum/fan noise if long capture has no speech modulation
    if n_frames >= 75 and peak < max(0.012, noise_floor * 1.45):
        raise ValueError("Audio appears to be flat background noise")

    thr = max(0.009, noise_floor * 2.0, peak * 0.12)
    thr = min(thr, peak * 0.45)

    active = rms >= thr
    idx = np.flatnonzero(active)
    if idx.size == 0:
        raise ValueError("No voiced speech frames detected")

    # Require at least 0.24s of active voiced frames (reject single click/pop in silence)
    if idx.size * frame_len < int(sample_rate * 0.24):
        raise ValueError("Voiced speech too short")

    # Contiguous leading/trailing crop with ±4 frames (±80ms) padding -> preserves natural speech continuity!
    pad = 4
    start_f = max(0, int(idx[0]) - pad)
    end_f = min(n_frames, int(idx[-1]) + pad + 1)
    return samples[start_f * frame_len : end_f * frame_len]


def _extract_embedding(raw_bytes: bytes) -> np.ndarray:
    samples = _decode_to_16k_mono_float32(raw_bytes)
    if samples.size == 0:
        raise ValueError("Audio has zero samples")
    samples = samples - float(np.mean(samples))
    if samples.size < 4000:  # < 0.25s
        raise ValueError(f"Audio too short ({samples.size / 16000.0:.2f}s)")

    samples = _trim_silence_vad(samples, 16000)
    if samples.size < 4000:  # < 0.25s
        raise ValueError(f"Voiced speech too short ({samples.size / 16000.0:.2f}s)")

    extractor = _get_extractor()
    stream = extractor.create_stream()
    stream.accept_waveform(16000, samples.tolist())
    stream.input_finished()
    if not extractor.is_ready(stream):
        raise ValueError("Voiceprint extractor not ready (audio too short)")
    emb = np.asarray(extractor.compute(stream), dtype=np.float32)
    norm = float(np.linalg.norm(emb))
    if norm <= 1e-8:
        raise ValueError("Zero-norm embedding")
    return emb / norm


def _recompute_centroid(conn: sqlite3.Connection, sid: str, fallback_emb: np.ndarray) -> None:
    rows = conn.execute(
        "SELECT tag, embedding, dim FROM voiceprint_samples WHERE speaker_id = ?",
        (sid,),
    ).fetchall()
    weighted_sum: Optional[np.ndarray] = None
    total_w = 0.0
    for tag, blob, dim in rows:
        v = np.frombuffer(blob, dtype=np.float32)
        if v.size == dim:
            w = 2.0 if str(tag) == "enroll" else 0.7
            weighted_sum = (v * w) if weighted_sum is None else (weighted_sum + v * w)
            total_w += w
    if weighted_sum is not None and total_w > 0:
        mean_v = (weighted_sum / total_w).astype(np.float32)
        norm = float(np.linalg.norm(mean_v))
        centroid = (mean_v / norm) if norm > 1e-8 else fallback_emb
    else:
        centroid = fallback_emb
    conn.execute(
        """
        INSERT INTO voiceprints (speaker_id, embedding, dim, updated_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(speaker_id) DO UPDATE SET
            embedding=excluded.embedding,
            dim=excluded.dim,
            updated_at=excluded.updated_at
        """,
        (sid, centroid.tobytes(), int(centroid.size), time.time()),
    )


@app.on_event("startup")
def _on_startup() -> None:
    _init_db()
    _get_extractor()


@app.get("/voiceprint/health")
async def health(key: Optional[str] = Query(default=None)):
    if API_KEY and key != API_KEY:
        raise HTTPException(status_code=403, detail="Invalid key")
    await asyncio.to_thread(_get_extractor)
    return {"status": "healthy", "version": "2.2.0"}


def _register_sync(sid: str, append: bool, clean_tag: str, min_consistency: float, raw: bytes) -> dict:
    emb = _extract_embedding(raw)
    now = time.time()
    with _db_lock:
        with contextlib.closing(_open_db()) as conn:
            if not append:
                conn.execute("DELETE FROM voiceprint_samples WHERE speaker_id = ?", (sid,))
            else:
                # Anchor consistency check to enroll samples / centroid (never drifted wakeup samples!)
                enroll_rows = conn.execute(
                    "SELECT embedding, dim FROM voiceprint_samples WHERE speaker_id = ? AND tag = 'enroll' "
                    "UNION ALL SELECT embedding, dim FROM voiceprints WHERE speaker_id = ?",
                    (sid, sid),
                ).fetchall()
                if not enroll_rows:
                    return {
                        "success": False,
                        "rejected": True,
                        "reason": "speaker_not_found",
                        "msg": "目标声纹不存在或已被删除，拒绝复活",
                    }
                req_sim = float(min_consistency) if min_consistency > 0 else (0.38 if clean_tag == "wakeup" else 0.34)
                sims: list[float] = []
                for blob, dim in enroll_rows:
                    if dim == emb.size:
                        v = np.frombuffer(blob, dtype=np.float32)
                        if v.size == emb.size:
                            sims.append(float(np.dot(emb, v)))
                if not sims:
                    return {"success": False, "rejected": True, "reason": "speaker_not_found", "msg": "目标声纹无效"}
                target_sim = max(sims)
                if target_sim < req_sim:
                    return {
                        "success": False,
                        "rejected": True,
                        "reason": "speaker_mismatch",
                        "consistency": round(target_sim, 4),
                        "threshold": round(req_sim, 4),
                        "msg": f"拒绝追加：新样本与原声纹相似度仅 {target_sim:.3f} (< {req_sim:.2f})，防止跨人污染",
                    }
                # Cross-speaker check: reject if another enrolled member matches closer!
                other_rows = conn.execute(
                    "SELECT speaker_id, embedding, dim FROM voiceprints WHERE speaker_id != ?",
                    (sid,),
                ).fetchall()
                for osid, blob, dim in other_rows:
                    if dim == emb.size:
                        ov = np.frombuffer(blob, dtype=np.float32)
                        if ov.size == emb.size:
                            osim = float(np.dot(emb, ov))
                            if osim >= target_sim - 0.05:
                                return {
                                    "success": False,
                                    "rejected": True,
                                    "reason": "closer_to_other_speaker",
                                    "consistency": round(target_sim, 4),
                                    "other_sim": round(osim, 4),
                                    "msg": f"拒绝追加：样本与其他成员更接近 ({osim:.3f} vs {target_sim:.3f})",
                                }

            conn.execute(
                "INSERT INTO voiceprint_samples (speaker_id, tag, embedding, dim, created_at) VALUES (?, ?, ?, ?, ?)",
                (sid, clean_tag, emb.tobytes(), int(emb.size), now),
            )
            old_ids = conn.execute(
                """
                SELECT id FROM voiceprint_samples
                WHERE speaker_id = ? AND tag = ?
                ORDER BY id DESC LIMIT -1 OFFSET ?
                """,
                (sid, clean_tag, MAX_SAMPLES_PER_TAG),
            ).fetchall()
            if old_ids:
                conn.executemany("DELETE FROM voiceprint_samples WHERE id = ?", old_ids)

            _recompute_centroid(conn, sid, emb)
            sample_count = conn.execute(
                "SELECT COUNT(*) FROM voiceprint_samples WHERE speaker_id = ?", (sid,)
            ).fetchone()[0]
            conn.commit()
    return {"success": True, "msg": f"已登记: {sid}", "samples": int(sample_count)}


@app.post("/voiceprint/register")
async def register_voiceprint(
    speaker_id: str = Form(...),
    append: bool = Form(default=False),
    tag: str = Form(default="enroll"),
    min_consistency: float = Form(default=0.0),
    file: UploadFile = File(...),
    _: None = Depends(_check_bearer),
):
    sid = speaker_id.strip()
    if not sid:
        raise HTTPException(status_code=400, detail="speaker_id required")
    clean_tag = (tag or "enroll").strip()[:24] or "enroll"
    raw = await file.read()
    try:
        return await asyncio.to_thread(_register_sync, sid, append, clean_tag, min_consistency, raw)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"声纹提取失败: {e}")


def _identify_sync(candidate_ids: list[str], raw: bytes) -> dict:
    query_emb = _extract_embedding(raw)
    placeholders = ",".join("?" for _ in candidate_ids)
    with _db_lock:
        with contextlib.closing(_open_db()) as conn:
            centroid_rows = conn.execute(
                f"SELECT speaker_id, embedding, dim FROM voiceprints WHERE speaker_id IN ({placeholders})",
                candidate_ids,
            ).fetchall()
            sample_rows = conn.execute(
                f"SELECT speaker_id, embedding, dim FROM voiceprint_samples WHERE speaker_id IN ({placeholders})",
                candidate_ids,
            ).fetchall()

    centroid_scores: dict[str, float] = {}
    for sid, blob, dim in centroid_rows:
        if dim != query_emb.size:
            continue
        vec = np.frombuffer(blob, dtype=np.float32)
        if vec.size == query_emb.size:
            centroid_scores[sid] = float(np.dot(query_emb, vec))

    sample_best: dict[str, float] = {}
    for sid, blob, dim in sample_rows:
        if dim != query_emb.size:
            continue
        vec = np.frombuffer(blob, dtype=np.float32)
        if vec.size == query_emb.size:
            sc = float(np.dot(query_emb, vec))
            if sid not in sample_best or sc > sample_best[sid]:
                sample_best[sid] = sc

    all_sids = set(centroid_scores.keys()) | set(sample_best.keys())
    if not all_sids:
        return {"speaker_id": "", "score": 0.0, "second_speaker_id": "", "second_score": 0.0, "margin": 0.0, "scores": {}}

    best_by_speaker: dict[str, float] = {}
    for sid in all_sids:
        cs = centroid_scores.get(sid)
        sb = sample_best.get(sid)
        if cs is not None and sb is not None:
            # Blend centroid + best sample so multi-sample speakers don't unfairly dominate new members
            best_by_speaker[sid] = 0.55 * cs + 0.45 * sb
        else:
            best_by_speaker[sid] = cs if cs is not None else float(sb or 0.0)

    ranked = sorted(best_by_speaker.items(), key=lambda kv: kv[1], reverse=True)
    best_id, best_score = ranked[0]
    second_id, second_score = ranked[1] if len(ranked) > 1 else ("", 0.0)
    margin = max(0.0, best_score - second_score) if second_id else max(0.0, best_score)
    return {
        "speaker_id": best_id,
        "score": round(max(0.0, best_score), 4),
        "second_speaker_id": second_id,
        "second_score": round(max(0.0, second_score), 4),
        "margin": round(margin, 4),
        "scores": {sid: round(max(0.0, sc), 4) for sid, sc in ranked},
    }


@app.post("/voiceprint/identify")
async def identify_voiceprint(
    speaker_ids: str = Form(default=""),
    file: UploadFile = File(...),
    _: None = Depends(_check_bearer),
):
    candidate_ids = [x.strip() for x in (speaker_ids or "").split(",") if x.strip()]
    if not candidate_ids:
        return {"speaker_id": "", "score": 0.0, "second_speaker_id": "", "second_score": 0.0, "margin": 0.0, "scores": {}}

    raw = await file.read()
    try:
        return await asyncio.to_thread(_identify_sync, candidate_ids, raw)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"声纹提取失败: {e}")


def _delete_sync(sid: str) -> dict:
    with _db_lock:
        with contextlib.closing(_open_db()) as conn:
            conn.execute("DELETE FROM voiceprint_samples WHERE speaker_id = ?", (sid,))
            conn.execute("DELETE FROM voiceprints WHERE speaker_id = ?", (sid,))
            conn.commit()
    return {"success": True, "msg": f"已删除: {sid}"}


@app.delete("/voiceprint/{speaker_id}")
async def delete_voiceprint(
    speaker_id: str,
    _: None = Depends(_check_bearer),
):
    sid = speaker_id.strip()
    return await asyncio.to_thread(_delete_sync, sid)
