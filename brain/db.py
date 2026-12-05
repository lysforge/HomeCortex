import io
import json
import logging
import os
import uuid
import wave
from dataclasses import dataclass, field
from typing import Optional

import httpx
import pymysql

log = logging.getLogger("realtime.db")

DB_HOST = os.environ.get("MYSQL_HOST", "xiaozhi-esp32-server-db")
DB_PORT = int(os.environ.get("MYSQL_PORT", "3306"))
DB_USER = os.environ.get("MYSQL_USER", "root")
DB_PASS = os.environ.get("MYSQL_ROOT_PASSWORD", "")
DB_NAME = os.environ.get("MYSQL_DATABASE", "xiaozhi_esp32_server")
DEFAULT_AGENT_ID = os.environ.get("DEFAULT_AGENT_ID", "")
DEFAULT_CREATOR_ID = int(os.environ.get("DEFAULT_CREATOR_ID", "1"))


@dataclass
class VoiceprintEntry:
    id: str
    name: str
    introduce: str


@dataclass
class AgentContext:
    agent_id: str
    agent_name: str
    system_prompt: str
    summary_memory: str
    dashscope_api_key: str
    deepseek_api_key: str = ""
    deepseek_base_url: str = "https://api.deepseek.com"
    deepseek_model: str = "deepseek-chat"
    voiceprints: list[VoiceprintEntry] = field(default_factory=list)


def _connect():
    return pymysql.connect(
        host=DB_HOST,
        port=DB_PORT,
        user=DB_USER,
        password=DB_PASS,
        database=DB_NAME,
        charset="utf8mb4",
        autocommit=True,
        connect_timeout=5,
        read_timeout=10,
        write_timeout=10,
        cursorclass=pymysql.cursors.DictCursor,
    )


def load_agent_context(device_id: str = "") -> AgentContext:
    conn = _connect()
    try:
        with conn.cursor() as cur:
            agent_id = DEFAULT_AGENT_ID
            if device_id:
                cur.execute(
                    "SELECT agent_id FROM ai_device WHERE LOWER(mac_address)=LOWER(%s) LIMIT 1",
                    (device_id,),
                )
                row = cur.fetchone()
                if row and row.get("agent_id"):
                    agent_id = row["agent_id"]

            cur.execute(
                "SELECT id, agent_name, system_prompt, summary_memory FROM ai_agent WHERE id=%s LIMIT 1",
                (agent_id,),
            )
            agent = cur.fetchone()
            if not agent:
                cur.execute(
                    "SELECT id, agent_name, system_prompt, summary_memory FROM ai_agent ORDER BY sort ASC LIMIT 1"
                )
                agent = cur.fetchone() or {}
                agent_id = agent.get("id") or DEFAULT_AGENT_ID

            cur.execute(
                "SELECT id, config_json FROM ai_model_config WHERE id IN ('TTS_AliBLStreamTTS', 'VLLM_QwenVLVLLM', 'LLM_DeepSeekLLM')"
            )
            models = {r["id"]: json.loads(r["config_json"] or "{}") for r in cur.fetchall()}

            dash_key = (
                os.environ.get("DASHSCOPE_API_KEY", "").strip()
                or str(models.get("TTS_AliBLStreamTTS", {}).get("api_key", "")).strip()
                or str(models.get("VLLM_QwenVLVLLM", {}).get("api_key", "")).strip()
            )
            ds_cfg = models.get("LLM_DeepSeekLLM", {})
            ds_key = str(ds_cfg.get("api_key", "")).strip()
            ds_url = str(ds_cfg.get("base_url") or ds_cfg.get("url") or "https://api.deepseek.com").rstrip("/")
            ds_model = str(ds_cfg.get("model_name") or "deepseek-chat")

            cur.execute(
                "SELECT id, source_name, introduce FROM ai_agent_voice_print WHERE agent_id=%s",
                (agent_id,),
            )
            vps = [
                VoiceprintEntry(
                    id=str(r["id"]),
                    name=str(r["source_name"] or "").strip(),
                    introduce=str(r["introduce"] or "").strip(),
                )
                for r in cur.fetchall()
                if r.get("id")
            ]

            return AgentContext(
                agent_id=agent_id,
                agent_name=str(agent.get("agent_name") or "HomeCortex 家庭语音助手"),
                system_prompt=str(agent.get("system_prompt") or "你是 HomeCortex 家庭智能语音管家，自然温暖、简洁口语化。"),
                summary_memory=str(agent.get("summary_memory") or ""),
                dashscope_api_key=dash_key,
                deepseek_api_key=ds_key,
                deepseek_base_url=ds_url,
                deepseek_model=ds_model,
                voiceprints=vps,
            )
    finally:
        conn.close()


def pcm16_to_wav(pcm_bytes: bytes, sample_rate: int = 16000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)
    return buf.getvalue()


def find_voiceprint_id_by_name(agent_id: str, speaker_name: str) -> Optional[str]:
    conn = _connect()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id FROM ai_agent_voice_print WHERE agent_id=%s AND source_name=%s LIMIT 1",
                (agent_id, speaker_name.strip()),
            )
            row = cur.fetchone()
            return str(row["id"]) if row and row.get("id") else None
    finally:
        conn.close()


def upsert_voiceprint_record(
    agent_id: str,
    speaker_id: str,
    speaker_name: str,
    introduce: str,
    pcm16_16k: bytes,
) -> VoiceprintEntry:
    """Save clean 16kHz WAV to ai_agent_chat_audio and upsert ai_agent_voice_print for Web Console sync."""
    audio_id = uuid.uuid4().hex
    wav_bytes = pcm16_to_wav(pcm16_16k, sample_rate=16000)
    name = speaker_name.strip()[:50]
    intro = (introduce or "").strip()[:200]
    conn = _connect()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO ai_agent_chat_audio (id, audio) VALUES (%s, %s)",
                (audio_id, wav_bytes),
            )
            cur.execute(
                """
                INSERT INTO ai_agent_voice_print
                    (id, agent_id, source_name, introduce, create_date, creator, update_date, updater, audio_id)
                VALUES (%s, %s, %s, %s, NOW(), %s, NOW(), %s, %s)
                ON DUPLICATE KEY UPDATE
                    source_name = VALUES(source_name),
                    introduce = IF(VALUES(introduce) <> '', VALUES(introduce), introduce),
                    audio_id = VALUES(audio_id),
                    update_date = NOW(),
                    updater = VALUES(updater)
                """,
                (speaker_id, agent_id, name, intro, DEFAULT_CREATOR_ID, DEFAULT_CREATOR_ID, audio_id),
            )
        log.info("Upserted ai_agent_voice_print id=%s name=%s audio_id=%s", speaker_id, name, audio_id)
        return VoiceprintEntry(id=speaker_id, name=name, introduce=intro)
    finally:
        conn.close()


def delete_voiceprint_record(agent_id: str, speaker_id: str) -> None:
    conn = _connect()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT audio_id FROM ai_agent_voice_print WHERE agent_id=%s AND id=%s",
                (agent_id, speaker_id),
            )
            row = cur.fetchone()
            cur.execute(
                "DELETE FROM ai_agent_voice_print WHERE agent_id=%s AND id=%s",
                (agent_id, speaker_id),
            )
            if row and row.get("audio_id"):
                cur.execute("DELETE FROM ai_agent_chat_audio WHERE id=%s", (row["audio_id"],))
    finally:
        conn.close()


def load_voiceprints(agent_id: str) -> list[VoiceprintEntry]:
    conn = _connect()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, source_name, introduce FROM ai_agent_voice_print WHERE agent_id=%s",
                (agent_id,),
            )
            return [
                VoiceprintEntry(
                    id=str(r["id"]),
                    name=str(r["source_name"] or "").strip(),
                    introduce=str(r["introduce"] or "").strip(),
                )
                for r in cur.fetchall()
                if r.get("id")
            ]
    finally:
        conn.close()


def save_chat_record(
    device_id: str,
    agent_id: str,
    session_id: str,
    chat_type: int,
    content: str,
    pcm16_audio: Optional[bytes] = None,
    sample_rate: int = 16000,
) -> Optional[str]:
    if not content or not content.strip():
        return None
    audio_id: Optional[str] = None
    conn = _connect()
    try:
        with conn.cursor() as cur:
            if pcm16_audio and len(pcm16_audio) >= 3200:
                audio_id = uuid.uuid4().hex
                wav_bytes = pcm16_to_wav(pcm16_audio, sample_rate=sample_rate)
                cur.execute(
                    "INSERT INTO ai_agent_chat_audio (id, audio) VALUES (%s, %s)",
                    (audio_id, wav_bytes),
                )
            cur.execute(
                """
                INSERT INTO ai_agent_chat_history
                    (mac_address, agent_id, session_id, chat_type, content, audio_id)
                VALUES (%s, %s, %s, %s, %s, %s)
                """,
                (device_id, agent_id, session_id, chat_type, content.strip(), audio_id),
            )
        return audio_id
    except Exception as e:
        log.warning("save_chat_record failed: %s", e)
        return None
    finally:
        conn.close()


async def update_summary_memory(
    ctx: AgentContext,
    turns: list[tuple[str, str]],
) -> None:
    if not turns or not ctx.deepseek_api_key:
        return
    transcript_lines = []
    for role, text in turns[-20:]:
        label = "用户" if role == "user" else "小爱"
        transcript_lines.append(f"{label}: {text}")
    transcript = "\n".join(transcript_lines)
    if len(transcript) < 20:
        return

    prompt = (
        "请把以下新的家庭语音对话要点合并更新到已有的家庭长期记忆摘要中。"
        "只保留值得跨天记住的事实（家庭成员喜好、孩子喜欢的故事/话题/学习进度、重要约定或计划等），"
        "忽略查天气/调音量/纯寒暄。控制在 350 字以内，纯文本输出，不要 Markdown。\n\n"
        f"【已有记忆】\n{ctx.summary_memory or '无'}\n\n"
        f"【最新对话】\n{transcript}\n\n"
        "【更新后的简洁记忆】"
    )
    url = ctx.deepseek_base_url
    if not url.endswith("/chat/completions"):
        url = f"{url}/v1/chat/completions" if not url.endswith("/v1") else f"{url}/chat/completions"
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(
                url,
                headers={"Authorization": f"Bearer {ctx.deepseek_api_key}"},
                json={
                    "model": ctx.deepseek_model,
                    "messages": [{"role": "user", "content": prompt}],
                    "temperature": 0.2,
                    "max_tokens": 500,
                },
            )
            if resp.status_code != 200:
                log.warning("summary_memory LLM HTTP %d: %s", resp.status_code, resp.text[:200])
                return
            summary = resp.json()["choices"][0]["message"]["content"].strip()
            if not summary:
                return
        conn = _connect()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE ai_agent SET summary_memory=%s, updated_at=NOW() WHERE id=%s",
                    (summary[:2000], ctx.agent_id),
                )
            log.info("Updated summary_memory (%d chars) for agent %s", len(summary), ctx.agent_id)
        finally:
            conn.close()
    except Exception as e:
        log.warning("update_summary_memory failed: %s", e)
