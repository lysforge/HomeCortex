"""一次性无损迁移脚本：将旧 xiaozhi-esp32-server MySQL 数据导入 HomeCortex SQLite。"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
from pathlib import Path

import pymysql

sys.path.insert(0, str(Path(__file__).resolve().parent))
import db as hc_db  # noqa: E402


def main() -> None:
    mysql_host = os.environ.get("MYSQL_HOST", "127.0.0.1")
    mysql_port = int(os.environ.get("MYSQL_PORT", "3306"))
    mysql_user = os.environ.get("MYSQL_USER", "root")
    mysql_pass = os.environ.get("MYSQL_ROOT_PASSWORD", "")
    mysql_db = os.environ.get("MYSQL_DATABASE", "xiaozhi_esp32_server")

    if not mysql_pass:
        raise SystemExit("缺少 MYSQL_ROOT_PASSWORD 环境变量")

    # 初始化 SQLite 表结构
    hc_db.load_agent_context()
    mconn = pymysql.connect(
        host=mysql_host,
        port=mysql_port,
        user=mysql_user,
        password=mysql_pass,
        database=mysql_db,
        charset="utf8mb4",
        cursorclass=pymysql.cursors.DictCursor,
    )

    now = time.time()
    stats = {"agents": 0, "devices": 0, "voiceprints": 0, "chats": 0, "audios": 0}
    try:
        with mconn.cursor() as mcur:
            # 1. 模型 Key
            mcur.execute(
                "SELECT id, config_json FROM ai_model_config WHERE id IN ('TTS_AliBLStreamTTS', 'VLLM_QwenVLVLLM', 'LLM_DeepSeekLLM')"
            )
            models = {r["id"]: json.loads(r["config_json"] or "{}") for r in mcur.fetchall()}
            dash_key = (
                os.environ.get("DASHSCOPE_API_KEY", "").strip()
                or str(models.get("TTS_AliBLStreamTTS", {}).get("api_key", "")).strip()
                or str(models.get("VLLM_QwenVLVLLM", {}).get("api_key", "")).strip()
            )
            ds_cfg = models.get("LLM_DeepSeekLLM", {})
            ds_key = str(ds_cfg.get("api_key", "")).strip()
            ds_url = str(ds_cfg.get("base_url") or ds_cfg.get("url") or "https://api.deepseek.com").rstrip("/")
            ds_model = str(ds_cfg.get("model_name") or "deepseek-chat")
            voice_name = os.environ.get("QWEN_REALTIME_VOICE", "Tina").strip() or "Tina"

            # 2. Agent
            mcur.execute("SELECT id, agent_name, system_prompt, summary_memory FROM ai_agent ORDER BY sort ASC")
            agents = mcur.fetchall()
            with hc_db._tx() as scur:
                # 清除 bootstrap 占位行（若 MySQL 里有真实 agent）
                if agents:
                    scur.execute("DELETE FROM hc_agent WHERE id = ?", (hc_db.DEFAULT_AGENT_ID,))
                for ag in agents:
                    scur.execute(
                        """
                        INSERT INTO hc_agent(
                            id, agent_name, system_prompt, summary_memory,
                            dashscope_api_key, deepseek_api_key, deepseek_base_url,
                            deepseek_model, voice_name, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(id) DO UPDATE SET
                            agent_name = excluded.agent_name,
                            system_prompt = excluded.system_prompt,
                            summary_memory = excluded.summary_memory,
                            dashscope_api_key = CASE WHEN excluded.dashscope_api_key != '' THEN excluded.dashscope_api_key ELSE hc_agent.dashscope_api_key END,
                            deepseek_api_key = CASE WHEN excluded.deepseek_api_key != '' THEN excluded.deepseek_api_key ELSE hc_agent.deepseek_api_key END,
                            deepseek_base_url = excluded.deepseek_base_url,
                            deepseek_model = excluded.deepseek_model,
                            updated_at = excluded.updated_at
                        """,
                        (
                            str(ag["id"]),
                            str(ag["agent_name"] or "HomeCortex 家庭语音助手"),
                            str(ag["system_prompt"] or ""),
                            str(ag["summary_memory"] or ""),
                            dash_key,
                            ds_key,
                            ds_url,
                            ds_model,
                            voice_name,
                            now,
                        ),
                    )
                    stats["agents"] += 1

            # 3. Devices
            mcur.execute("SELECT mac_address, alias, board, app_version, agent_id FROM ai_device")
            for dev in mcur.fetchall():
                hc_db.upsert_device(
                    str(dev["mac_address"]),
                    alias=str(dev.get("alias") or ""),
                    device_kind="speaker",
                    board=str(dev.get("board") or ""),
                    app_version=str(dev.get("app_version") or ""),
                    agent_id=str(dev.get("agent_id") or ""),
                )
                stats["devices"] += 1

            # 4. Voiceprints + Audio
            mcur.execute("SELECT id, agent_id, source_name, introduce, audio_id FROM ai_agent_voice_print")
            vps = mcur.fetchall()
            audio_ids_needed: set[str] = set()
            with hc_db._tx() as scur:
                for vp in vps:
                    aid = str(vp.get("audio_id") or "")
                    if aid:
                        audio_ids_needed.add(aid)
                    scur.execute(
                        """
                        INSERT INTO hc_voiceprints(id, agent_id, source_name, introduce, audio_id, created_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(id) DO UPDATE SET
                            source_name = excluded.source_name,
                            introduce = excluded.introduce,
                            audio_id = CASE WHEN excluded.audio_id != '' THEN excluded.audio_id ELSE hc_voiceprints.audio_id END,
                            updated_at = excluded.updated_at
                        """,
                        (
                            str(vp["id"]),
                            str(vp["agent_id"]),
                            str(vp.get("source_name") or ""),
                            str(vp.get("introduce") or ""),
                            aid,
                            now,
                            now,
                        ),
                    )
                    stats["voiceprints"] += 1

            # 5. 最近 500 条对话历史
            mcur.execute(
                """
                SELECT mac_address, agent_id, session_id, chat_type, content, audio_id,
                       UNIX_TIMESTAMP(created_at) AS ts
                FROM ai_agent_chat_history
                ORDER BY id DESC
                LIMIT 500
                """
            )
            chats = list(reversed(mcur.fetchall()))
            recent_chat_audio_ids = [str(c["audio_id"]) for c in chats[-50:] if c.get("audio_id")]
            audio_ids_needed.update(recent_chat_audio_ids)

            with hc_db._tx() as scur:
                existing_cnt = int(scur.execute("SELECT COUNT(*) FROM hc_chat_history").fetchone()[0])
                if existing_cnt == 0:
                    for ch in chats:
                        c_aid = str(ch["audio_id"]) if ch.get("audio_id") in audio_ids_needed else None
                        scur.execute(
                            """
                            INSERT INTO hc_chat_history(mac_address, agent_id, session_id, chat_type, content, audio_id, created_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                str(ch.get("mac_address") or ""),
                                str(ch.get("agent_id") or ""),
                                str(ch.get("session_id") or ""),
                                int(ch.get("chat_type") or 1),
                                str(ch.get("content") or ""),
                                c_aid,
                                float(ch.get("ts") or now),
                            ),
                        )
                        stats["chats"] += 1

            # 6. 迁移声纹和近期对话音频
            if audio_ids_needed:
                placeholders = ",".join(["%s"] * len(audio_ids_needed))
                mcur.execute(
                    f"SELECT id, audio FROM ai_agent_chat_audio WHERE id IN ({placeholders})",
                    list(audio_ids_needed),
                )
                with hc_db._tx() as scur:
                    for arow in mcur.fetchall():
                        if not arow.get("audio"):
                            continue
                        scur.execute(
                            """
                            INSERT OR IGNORE INTO hc_chat_audio(id, audio, created_at)
                            VALUES (?, ?, ?)
                            """,
                            (str(arow["id"]), sqlite3.Binary(bytes(arow["audio"])), now),
                        )
                        stats["audios"] += 1

        # 如果传入指定管理员账号密码环境变量，一并设置
        env_user = os.environ.get("HC_ADMIN_USER", "").strip()
        env_pass = os.environ.get("HC_ADMIN_PASS", "").strip()
        if env_user and env_pass:
            hc_db.upsert_admin_user(env_user, env_pass)

        print("MIGRATION_OK", json.dumps(stats, ensure_ascii=False))
    finally:
        mconn.close()


if __name__ == "__main__":
    main()
