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

app = FastAPI(title="HomeCortex Voiceprint API (Multi-Sample ONNX)", version="2.1.0")

_db_lock = threading.Lock()
_extractor_lock = threading.Lock()
_extractor: Optional[sherpa_onnx.SpeakerEmbeddingExtractor] = None


def _init_db() -> None:
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(DB_PATH) as conn:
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
    """Strip leading/trailing silence and low-energy room hum via 20ms RMS frames."""
    frame_len = max(1, int(sample_rate * 0.02))  # 320 samples (20ms)
    n_frames = samples.size // frame_len
    if n_frames < 10:
        return samples

    trimmed_len = n_frames * frame_len
    frames = samples[:trimmed_len].reshape(n_frames, frame_len)
    rms = np.sqrt(np.mean(frames * frames, axis=1) + 1e-12)
    peak = float(np.percentile(rms, 95))
    if peak < 0.006:
        raise ValueError("Audio is silent or too quiet")

    noise_floor = float(np.percentile(rms, 15))
    thr = max(0.010, noise_floor * 2.2, peak * 0.14)
    thr = min(thr, peak * 0.45)

    active = rms >= thr
    if not np.any(active):
        return samples

    # Dilate active speech mask by ±3 frames (±60ms) to keep natural phoneme edges
    pad = 3
    padded = np.zeros_like(active, dtype=bool)
    idx = np.flatnonzero(active)
    for i in idx:
        lo = max(0, i - pad)
        hi = min(n_frames, i + pad + 1)
        padded[lo:hi] = True

    voiced = frames[padded].reshape(-1)
    # Keep trimmed speech if >= 0.30s; otherwise keep original so short wakeups never break
    if voiced.size >= int(sample_rate * 0.30):
        return voiced
    return samples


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
        "SELECT embedding, dim FROM voiceprint_samples WHERE speaker_id = ?",
        (sid,),
    ).fetchall()
    vecs = []
    for blob, dim in rows:
        v = np.frombuffer(blob, dtype=np.float32)
        if v.size == dim:
            vecs.append(v)
    if vecs:
        mean_v = np.mean(np.stack(vecs, axis=0), axis=0).astype(np.float32)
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
    _get_extractor()
    return {"status": "healthy", "version": "2.1.0"}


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
        emb = _extract_embedding(raw)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"声纹提取失败: {e}")

    now = time.time()
    with _db_lock:
        with sqlite3.connect(DB_PATH) as conn:
            if not append:
                conn.execute("DELETE FROM voiceprint_samples WHERE speaker_id = ?", (sid,))
            else:
                # Anti-pollution guard: verify appended sample matches existing speaker embeddings
                req_sim = float(min_consistency) if min_consistency > 0 else (0.36 if clean_tag == "wakeup" else 0.32)
                existing_rows = conn.execute(
                    "SELECT embedding, dim FROM voiceprint_samples WHERE speaker_id = ? "
                    "UNION ALL SELECT embedding, dim FROM voiceprints WHERE speaker_id = ?",
                    (sid, sid),
                ).fetchall()
                sims: list[float] = []
                for blob, dim in existing_rows:
                    if dim == emb.size:
                        v = np.frombuffer(blob, dtype=np.float32)
                        if v.size == emb.size:
                            sims.append(float(np.dot(emb, v)))
                if sims:
                    best_sim = max(sims)
                    if best_sim < req_sim:
                        return {
                            "success": False,
                            "rejected": True,
                            "reason": "speaker_mismatch",
                            "consistency": round(best_sim, 4),
                            "threshold": round(req_sim, 4),
                            "msg": f"拒绝追加：新样本与原声纹相似度仅 {best_sim:.3f} (< {req_sim:.2f})，防止跨人污染",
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
        query_emb = _extract_embedding(raw)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"声纹提取失败: {e}")

    placeholders = ",".join("?" for _ in candidate_ids)
    with _db_lock:
        with sqlite3.connect(DB_PATH) as conn:
            centroid_rows = conn.execute(
                f"SELECT speaker_id, embedding, dim FROM voiceprints WHERE speaker_id IN ({placeholders})",
                candidate_ids,
            ).fetchall()
            sample_rows = conn.execute(
                f"SELECT speaker_id, embedding, dim FROM voiceprint_samples WHERE speaker_id IN ({placeholders})",
                candidate_ids,
            ).fetchall()

    best_by_speaker: dict[str, float] = {}
    for sid, blob, dim in list(centroid_rows) + list(sample_rows):
        if dim != query_emb.size:
            continue
        vec = np.frombuffer(blob, dtype=np.float32)
        if vec.size != query_emb.size:
            continue
        score = float(np.dot(query_emb, vec))
        if sid not in best_by_speaker or score > best_by_speaker[sid]:
            best_by_speaker[sid] = score

    if not best_by_speaker:
        return {"speaker_id": "", "score": 0.0, "second_speaker_id": "", "second_score": 0.0, "margin": 0.0, "scores": {}}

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


@app.delete("/voiceprint/{speaker_id}")
async def delete_voiceprint(
    speaker_id: str,
    _: None = Depends(_check_bearer),
):
    sid = speaker_id.strip()
    with _db_lock:
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute("DELETE FROM voiceprint_samples WHERE speaker_id = ?", (sid,))
            conn.execute("DELETE FROM voiceprints WHERE speaker_id = ?", (sid,))
            conn.commit()
    return {"success": True, "msg": f"已删除: {sid}"}
