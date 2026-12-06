"""HomeCortex 本地 SQLite (WAL) 核心存储与独立管理员认证层（零 MySQL 依赖）。"""

from __future__ import annotations

import hashlib
import hmac
import io
import json
import logging
import os
import secrets
import sqlite3
import threading
import time
import uuid
import wave
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator, Optional

import httpx

from security import (
    generate_random_admin_username,
    generate_strong_password,
    is_forbidden_username,
    validate_password_strength,
    validate_username,
)

log = logging.getLogger("realtime.db")

DB_PATH = Path(os.environ.get("HOMECORTEX_DB_PATH", "/data/homecortex.db"))
DEFAULT_AGENT_ID = os.environ.get("DEFAULT_AGENT_ID", "homecortex-main")
ADMIN_CRED_PATH = Path(os.environ.get("HOMECORTEX_ADMIN_CRED_PATH", "/data/admin_credentials.txt"))
SESSION_TTL_SEC = int(os.environ.get("HOMECORTEX_SESSION_TTL_SEC", str(14 * 86400)))

_SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA foreign_keys = ON;
PRAGMA busy_timeout = 5000;

CREATE TABLE IF NOT EXISTS hc_users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    salt TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'admin',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS hc_sessions (
    token TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    username TEXT NOT NULL,
    client_ip TEXT NOT NULL DEFAULT '',
    user_agent TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    last_seen REAL NOT NULL DEFAULT 0,
    expires_at REAL NOT NULL,
    FOREIGN KEY(user_id) REFERENCES hc_users(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_hc_sessions_exp ON hc_sessions(expires_at);

CREATE TABLE IF NOT EXISTS hc_audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    action TEXT NOT NULL,
    username TEXT NOT NULL DEFAULT '',
    client_ip TEXT NOT NULL DEFAULT '',
    user_agent TEXT NOT NULL DEFAULT '',
    ok INTEGER NOT NULL DEFAULT 1,
    detail TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_hc_audit_created ON hc_audit_logs(created_at DESC);

CREATE TABLE IF NOT EXISTS hc_agent (
    id TEXT PRIMARY KEY,
    agent_name TEXT NOT NULL,
    system_prompt TEXT NOT NULL,
    summary_memory TEXT NOT NULL DEFAULT '',
    dashscope_api_key TEXT NOT NULL DEFAULT '',
    deepseek_api_key TEXT NOT NULL DEFAULT '',
    deepseek_base_url TEXT NOT NULL DEFAULT 'https://api.deepseek.com',
    deepseek_model TEXT NOT NULL DEFAULT 'deepseek-chat',
    voice_name TEXT NOT NULL DEFAULT 'Tina',
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS hc_devices (
    device_id TEXT PRIMARY KEY,
    alias TEXT NOT NULL DEFAULT '',
    device_kind TEXT NOT NULL DEFAULT 'speaker',
    board TEXT NOT NULL DEFAULT '',
    app_version TEXT NOT NULL DEFAULT '',
    agent_id TEXT NOT NULL DEFAULT '',
    last_seen REAL NOT NULL DEFAULT 0,
    meta_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS hc_voiceprints (
    id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL,
    source_name TEXT NOT NULL,
    introduce TEXT NOT NULL DEFAULT '',
    audio_id TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_hc_vp_agent ON hc_voiceprints(agent_id, source_name);

CREATE TABLE IF NOT EXISTS hc_chat_audio (
    id TEXT PRIMARY KEY,
    audio BLOB NOT NULL,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS hc_chat_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mac_address TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    chat_type INTEGER NOT NULL,
    content TEXT NOT NULL,
    audio_id TEXT,
    created_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_hc_chat_created ON hc_chat_history(created_at DESC);

CREATE TABLE IF NOT EXISTS hc_memories (
    id TEXT PRIMARY KEY,
    member TEXT NOT NULL DEFAULT 'family',
    category TEXT NOT NULL DEFAULT 'fact',
    content TEXT NOT NULL,
    keywords TEXT NOT NULL DEFAULT '',
    importance INTEGER NOT NULL DEFAULT 3,
    pinned INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'active',
    superseded_by TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'auto',
    embedding BLOB,
    embed_model TEXT NOT NULL DEFAULT '',
    event_date TEXT NOT NULL DEFAULT '',
    recall_count INTEGER NOT NULL DEFAULT 0,
    last_recalled_at REAL NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_hc_mem_status_member ON hc_memories(status, member, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_hc_mem_pinned ON hc_memories(status, pinned DESC, importance DESC, updated_at DESC);
"""

_LOCK = threading.RLock()
_CONN: Optional[sqlite3.Connection] = None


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
    voice_name: str = "Tina"
    voiceprints: list[VoiceprintEntry] = field(default_factory=list)


def _get_conn() -> sqlite3.Connection:
    global _CONN
    with _LOCK:
        if _CONN is None:
            DB_PATH.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(DB_PATH), check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.executescript(_SCHEMA_SQL)
            conn.commit()
            _CONN = conn
            _ensure_bootstrap_rows(conn)
        return _CONN


@contextmanager
def _tx() -> Iterator[sqlite3.Cursor]:
    with _LOCK:
        conn = _get_conn()
        cur = conn.cursor()
        try:
            yield cur
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            cur.close()


def _hash_password(password: str, salt: str) -> str:
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 120_000)
    return dk.hex()


def _ensure_bootstrap_rows(conn: sqlite3.Connection) -> None:
    now = time.time()
    cur = conn.cursor()
    try:
        # 0. 向后兼容升级已有 hc_sessions 表结构
        cols = {str(r[1]) for r in cur.execute("PRAGMA table_info(hc_sessions)").fetchall()}
        if "client_ip" not in cols:
            cur.execute("ALTER TABLE hc_sessions ADD COLUMN client_ip TEXT NOT NULL DEFAULT ''")
        if "user_agent" not in cols:
            cur.execute("ALTER TABLE hc_sessions ADD COLUMN user_agent TEXT NOT NULL DEFAULT ''")
        if "last_seen" not in cols:
            cur.execute("ALTER TABLE hc_sessions ADD COLUMN last_seen REAL NOT NULL DEFAULT 0")

        # 1. 确保默认 Agent 行存在
        row = cur.execute("SELECT id FROM hc_agent LIMIT 1").fetchone()
        if not row:
            cur.execute(
                """
                INSERT INTO hc_agent(
                    id, agent_name, system_prompt, summary_memory,
                    dashscope_api_key, deepseek_api_key, deepseek_base_url,
                    deepseek_model, voice_name, updated_at
                ) VALUES (?, ?, ?, '', ?, ?, ?, ?, ?, ?)
                """,
                (
                    DEFAULT_AGENT_ID,
                    "HomeCortex 家庭语音助手",
                    "你是 HomeCortex 家庭智能语音管家，自然温暖、简洁口语化。",
                    os.environ.get("DASHSCOPE_API_KEY", "").strip(),
                    os.environ.get("DEEPSEEK_API_KEY", "").strip(),
                    os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com").strip(),
                    os.environ.get("DEEPSEEK_MODEL", "deepseek-chat").strip(),
                    os.environ.get("QWEN_REALTIME_VOICE", "Tina").strip() or "Tina",
                    now,
                ),
            )

        # 2. 确保至少有一个管理员账号（严禁默认 admin，自动生成高随机度专属账号与强密码）
        urow = cur.execute("SELECT id FROM hc_users LIMIT 1").fetchone()
        if not urow:
            env_user = os.environ.get("HC_ADMIN_USER", "").strip()
            env_pass = os.environ.get("HC_ADMIN_PASS", "").strip()
            generated = False
            ok_u, _ = validate_username(env_user) if env_user else (False, "")
            if ok_u:
                admin_user = env_user
            else:
                if env_user:
                    log.warning("HC_ADMIN_USER='%s' 不符合安全规范（禁止 admin/root 等默认名），将自动生成随机管理员账号", env_user)
                admin_user = generate_random_admin_username()
                generated = True

            ok_p, _ = validate_password_strength(env_pass, admin_user) if env_pass else (False, "")
            if ok_p:
                admin_pass = env_pass
            else:
                if env_pass:
                    log.warning("HC_ADMIN_PASS 强度不足，将自动生成 16 位高强度随机密码")
                admin_pass = generate_strong_password(16)
                generated = True

            salt = secrets.token_hex(16)
            pw_hash = _hash_password(admin_pass, salt)
            cur.execute(
                """
                INSERT INTO hc_users(username, password_hash, salt, role, created_at, updated_at)
                VALUES (?, ?, ?, 'admin', ?, ?)
                """,
                (admin_user, pw_hash, salt, now, now),
            )
            if generated:
                try:
                    ADMIN_CRED_PATH.parent.mkdir(parents=True, exist_ok=True)
                    ADMIN_CRED_PATH.write_text(
                        f"username={admin_user}\npassword={admin_pass}\n",
                        encoding="utf-8",
                    )
                    os.chmod(ADMIN_CRED_PATH, 0o600)
                    log.warning("已生成初始控制台安全凭证并写入 %s（请及时查看并在后台修改）", ADMIN_CRED_PATH)
                except Exception as exc:
                    log.warning("写入初始管理员凭证文件失败: %s", exc)
        conn.commit()
    finally:
        cur.close()


# -------------------- Admin Auth & Sessions --------------------


_DUMMY_SALT = "0" * 32
_DUMMY_HASH = _hash_password("dummy-timing-guard-password-000", _DUMMY_SALT)


def authenticate_user(
    username: str,
    password: str,
    *,
    client_ip: str = "",
    user_agent: str = "",
) -> Optional[dict[str, Any]]:
    uname = (username or "").strip()
    if not uname or not password:
        return None
    with _LOCK:
        conn = _get_conn()
        row = conn.execute("SELECT * FROM hc_users WHERE username = ?", (uname,)).fetchone()
    if not row:
        # 恒定时间虚拟计算，避免攻击者通过响应耗时枚举存在的用户名
        _hash_password(password, _DUMMY_SALT)
        hmac.compare_digest(_DUMMY_HASH, _DUMMY_HASH)
        return None
    expected = str(row["password_hash"])
    actual = _hash_password(password, str(row["salt"]))
    if not hmac.compare_digest(expected, actual):
        return None
    token = secrets.token_urlsafe(32)
    now = time.time()
    exp = now + SESSION_TTL_SEC
    with _tx() as cur:
        cur.execute("DELETE FROM hc_sessions WHERE expires_at <= ?", (now,))
        cur.execute(
            """
            INSERT INTO hc_sessions(token, user_id, username, client_ip, user_agent, created_at, last_seen, expires_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (token, int(row["id"]), str(row["username"]), (client_ip or "")[:64], (user_agent or "")[:200], now, now, exp),
        )
    return {
        "token": token,
        "username": str(row["username"]),
        "role": str(row["role"]),
        "expires_at": exp,
        "insecure_username": is_forbidden_username(str(row["username"])),
    }


def verify_session_token(token: str) -> Optional[dict[str, Any]]:
    tok = (token or "").strip()
    if not tok:
        return None
    now = time.time()
    with _LOCK:
        conn = _get_conn()
        row = conn.execute(
            "SELECT token, user_id, username, last_seen, expires_at FROM hc_sessions WHERE token = ? AND expires_at > ?",
            (tok, now),
        ).fetchone()
        if not row:
            return None
        last_seen = float(row["last_seen"] or 0.0)
        if now - last_seen > 60.0:
            try:
                conn.execute("UPDATE hc_sessions SET last_seen = ? WHERE token = ?", (now, tok))
                conn.commit()
            except Exception:
                pass
    uname = str(row["username"])
    return {
        "user_id": int(row["user_id"]),
        "username": uname,
        "expires_at": float(row["expires_at"]),
        "insecure_username": is_forbidden_username(uname),
    }


def revoke_session_token(token: str) -> None:
    if not token:
        return
    with _tx() as cur:
        cur.execute("DELETE FROM hc_sessions WHERE token = ?", (token.strip(),))


def update_user_credentials(
    current_username: str,
    old_password: str,
    *,
    new_username: str = "",
    new_password: str = "",
    client_ip: str = "",
    user_agent: str = "",
) -> tuple[bool, str, Optional[dict[str, Any]]]:
    """同时支持修改管理员账号名与密码；修改成功后立即销毁全部历史 Session 并签发新 Session。"""
    cur_uname = (current_username or "").strip()
    target_uname = (new_username or "").strip() or cur_uname
    want_pw_change = bool(new_password)
    want_user_change = target_uname != cur_uname

    if not want_pw_change and not want_user_change:
        return False, "请填写需要修改的新账号名或新密码", None

    # 校验目标账号名合法性（若当前仍在用 admin 等高危名且未修改，强制要求一并更换）
    ok_u, msg_u = validate_username(target_uname)
    if not ok_u:
        if not want_user_change and is_forbidden_username(cur_uname):
            return False, f"当前账号「{cur_uname}」为高危默认名，请一并设置新的专属管理员账号", None
        return False, msg_u, None

    if want_pw_change:
        ok_p, msg_p = validate_password_strength(new_password, target_uname)
        if not ok_p:
            return False, msg_p, None

    with _LOCK:
        conn = _get_conn()
        row = conn.execute("SELECT * FROM hc_users WHERE username = ?", (cur_uname,)).fetchone()
        if not row:
            return False, "当前管理员账号不存在", None
        if not hmac.compare_digest(str(row["password_hash"]), _hash_password(old_password or "", str(row["salt"]))):
            return False, "当前密码不正确", None
        if want_user_change:
            clash = conn.execute(
                "SELECT id FROM hc_users WHERE LOWER(username) = LOWER(?) AND id != ?",
                (target_uname, int(row["id"])),
            ).fetchone()
            if clash:
                return False, "目标账号名已被占用", None

    now = time.time()
    new_salt = secrets.token_hex(16) if want_pw_change else str(row["salt"])
    new_hash = _hash_password(new_password, new_salt) if want_pw_change else str(row["password_hash"])
    new_token = secrets.token_urlsafe(32)
    exp = now + SESSION_TTL_SEC

    with _tx() as cur:
        cur.execute(
            "UPDATE hc_users SET username = ?, password_hash = ?, salt = ?, updated_at = ? WHERE id = ?",
            (target_uname, new_hash, new_salt, now, int(row["id"])),
        )
        # 强制销毁该用户此前全部历史会话，杜绝旧凭证继续访问
        cur.execute("DELETE FROM hc_sessions WHERE user_id = ?", (int(row["id"]),))
        cur.execute(
            """
            INSERT INTO hc_sessions(token, user_id, username, client_ip, user_agent, created_at, last_seen, expires_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (new_token, int(row["id"]), target_uname, (client_ip or "")[:64], (user_agent or "")[:200], now, now, exp),
        )

    return True, "账号安全凭证已更新，所有其他旧登录会话已强制下线", {
        "token": new_token,
        "username": target_uname,
        "role": str(row["role"]),
        "expires_at": exp,
    }


def change_user_password(username: str, old_password: str, new_password: str) -> tuple[bool, str]:
    ok, msg, _ = update_user_credentials(username, old_password, new_password=new_password)
    return ok, msg


def list_active_sessions(username: str, current_token: str = "") -> list[dict[str, Any]]:
    now = time.time()
    with _LOCK:
        conn = _get_conn()
        rows = conn.execute(
            """
            SELECT token, username, client_ip, user_agent, created_at, last_seen, expires_at
            FROM hc_sessions
            WHERE username = ? AND expires_at > ?
            ORDER BY last_seen DESC, created_at DESC
            """,
            ((username or "").strip(), now),
        ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        tok = str(r["token"])
        out.append({
            "id": tok[:10],
            "username": str(r["username"]),
            "client_ip": str(r["client_ip"] or "未知"),
            "user_agent": str(r["user_agent"] or ""),
            "created_at": float(r["created_at"] or 0),
            "last_seen": float(r["last_seen"] or r["created_at"] or 0),
            "expires_at": float(r["expires_at"] or 0),
            "current": bool(current_token) and hmac.compare_digest(tok, current_token),
        })
    return out


def revoke_other_sessions(username: str, keep_token: str) -> int:
    with _tx() as cur:
        cur.execute(
            "DELETE FROM hc_sessions WHERE username = ? AND token != ?",
            ((username or "").strip(), (keep_token or "").strip()),
        )
        return int(cur.rowcount or 0)


def record_audit_log(
    action: str,
    *,
    username: str = "",
    client_ip: str = "",
    user_agent: str = "",
    ok: bool = True,
    detail: str = "",
) -> None:
    now = time.time()
    try:
        with _tx() as cur:
            cur.execute(
                """
                INSERT INTO hc_audit_logs(action, username, client_ip, user_agent, ok, detail, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    (action or "")[:64],
                    (username or "")[:64],
                    (client_ip or "")[:64],
                    (user_agent or "")[:200],
                    1 if ok else 0,
                    (detail or "")[:300],
                    now,
                ),
            )
            # 控制审计表体积，仅保留最近 2000 条
            cur.execute(
                """
                DELETE FROM hc_audit_logs
                WHERE id NOT IN (SELECT id FROM hc_audit_logs ORDER BY id DESC LIMIT 2000)
                """
            )
    except Exception as exc:
        log.debug("写入安全审计日志失败: %s", exc)


def list_audit_logs(limit: int = 80) -> list[dict[str, Any]]:
    lim = max(1, min(int(limit), 300))
    with _LOCK:
        conn = _get_conn()
        rows = conn.execute(
            """
            SELECT id, action, username, client_ip, user_agent, ok, detail, created_at
            FROM hc_audit_logs
            ORDER BY id DESC
            LIMIT ?
            """,
            (lim,),
        ).fetchall()
    return [
        {
            "id": int(r["id"]),
            "action": str(r["action"]),
            "username": str(r["username"]),
            "client_ip": str(r["client_ip"]),
            "user_agent": str(r["user_agent"]),
            "ok": bool(r["ok"]),
            "detail": str(r["detail"]),
            "created_at": float(r["created_at"]),
        }
        for r in rows
    ]


def upsert_admin_user(username: str, password: str) -> None:
    now = time.time()
    salt = secrets.token_hex(16)
    pw_hash = _hash_password(password, salt)
    with _tx() as cur:
        cur.execute(
            """
            INSERT INTO hc_users(username, password_hash, salt, role, created_at, updated_at)
            VALUES (?, ?, ?, 'admin', ?, ?)
            ON CONFLICT(username) DO UPDATE SET
                password_hash = excluded.password_hash,
                salt = excluded.salt,
                updated_at = excluded.updated_at
            """,
            (username.strip(), pw_hash, salt, now, now),
        )


# -------------------- Agent Context & Config --------------------


def load_agent_context(device_id: str = "") -> AgentContext:
    with _LOCK:
        conn = _get_conn()
        agent_id = ""
        if device_id:
            drow = conn.execute(
                "SELECT agent_id FROM hc_devices WHERE LOWER(device_id) = LOWER(?) LIMIT 1",
                (device_id,),
            ).fetchone()
            if drow and drow["agent_id"]:
                agent_id = str(drow["agent_id"])

        agent = None
        if agent_id:
            agent = conn.execute("SELECT * FROM hc_agent WHERE id = ? LIMIT 1", (agent_id,)).fetchone()
        if not agent:
            agent = conn.execute("SELECT * FROM hc_agent ORDER BY updated_at DESC LIMIT 1").fetchone()

        if not agent:
            return AgentContext(
                agent_id=DEFAULT_AGENT_ID,
                agent_name="HomeCortex 家庭语音助手",
                system_prompt="你是 HomeCortex 家庭智能语音管家，自然温暖、简洁口语化。",
                summary_memory="",
                dashscope_api_key=os.environ.get("DASHSCOPE_API_KEY", "").strip(),
            )

        aid = str(agent["id"])
        dash_key = os.environ.get("DASHSCOPE_API_KEY", "").strip() or str(agent["dashscope_api_key"] or "").strip()
        ds_key = os.environ.get("DEEPSEEK_API_KEY", "").strip() or str(agent["deepseek_api_key"] or "").strip()
        ds_url = str(agent["deepseek_base_url"] or "https://api.deepseek.com").strip().rstrip("/")
        ds_model = str(agent["deepseek_model"] or "deepseek-chat").strip()
        voice_name = str(agent["voice_name"] or os.environ.get("QWEN_REALTIME_VOICE", "Tina")).strip() or "Tina"

        vp_rows = conn.execute(
            "SELECT id, source_name, introduce FROM hc_voiceprints WHERE agent_id = ? ORDER BY created_at ASC",
            (aid,),
        ).fetchall()
        vps = [
            VoiceprintEntry(
                id=str(r["id"]),
                name=str(r["source_name"] or "").strip(),
                introduce=str(r["introduce"] or "").strip(),
            )
            for r in vp_rows
            if r["id"]
        ]

        return AgentContext(
            agent_id=aid,
            agent_name=str(agent["agent_name"] or "HomeCortex 家庭语音助手"),
            system_prompt=str(agent["system_prompt"] or "你是 HomeCortex 家庭智能语音管家，自然温暖、简洁口语化。"),
            summary_memory=str(agent["summary_memory"] or ""),
            dashscope_api_key=dash_key,
            deepseek_api_key=ds_key,
            deepseek_base_url=ds_url,
            deepseek_model=ds_model,
            voice_name=voice_name,
            voiceprints=vps,
        )


def update_agent_summary(agent_id: str, summary_memory: str) -> None:
    now = time.time()
    with _tx() as cur:
        cur.execute(
            "UPDATE hc_agent SET summary_memory = ?, updated_at = ? WHERE id = ?",
            ((summary_memory or "")[:2000], now, agent_id),
        )


def update_agent_config(
    agent_id: str,
    *,
    agent_name: Optional[str] = None,
    system_prompt: Optional[str] = None,
    summary_memory: Optional[str] = None,
    dashscope_api_key: Optional[str] = None,
    deepseek_api_key: Optional[str] = None,
    deepseek_base_url: Optional[str] = None,
    deepseek_model: Optional[str] = None,
    voice_name: Optional[str] = None,
) -> AgentContext:
    now = time.time()
    cur_ctx = load_agent_context()
    target_id = agent_id or cur_ctx.agent_id
    with _tx() as cur:
        row = cur.execute("SELECT * FROM hc_agent WHERE id = ?", (target_id,)).fetchone()
        if not row:
            target_id = cur_ctx.agent_id
            row = cur.execute("SELECT * FROM hc_agent WHERE id = ?", (target_id,)).fetchone()
        if row:
            cur.execute(
                """
                UPDATE hc_agent
                SET agent_name = ?, system_prompt = ?, summary_memory = ?,
                    dashscope_api_key = ?, deepseek_api_key = ?,
                    deepseek_base_url = ?, deepseek_model = ?, voice_name = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    agent_name.strip() if agent_name is not None and agent_name.strip() else str(row["agent_name"]),
                    system_prompt if system_prompt is not None else str(row["system_prompt"]),
                    summary_memory if summary_memory is not None else str(row["summary_memory"]),
                    dashscope_api_key.strip() if (dashscope_api_key is not None and dashscope_api_key.strip()) else str(row["dashscope_api_key"]),
                    deepseek_api_key.strip() if (deepseek_api_key is not None and deepseek_api_key.strip()) else str(row["deepseek_api_key"]),
                    deepseek_base_url.strip().rstrip("/") if (deepseek_base_url is not None and deepseek_base_url.strip()) else str(row["deepseek_base_url"]),
                    deepseek_model.strip() if (deepseek_model is not None and deepseek_model.strip()) else str(row["deepseek_model"]),
                    voice_name.strip() if (voice_name is not None and voice_name.strip()) else str(row["voice_name"]),
                    now,
                    target_id,
                ),
            )
    return load_agent_context()


# -------------------- Devices --------------------


def upsert_device(
    device_id: str,
    *,
    alias: str = "",
    device_kind: str = "speaker",
    board: str = "",
    app_version: str = "",
    agent_id: str = "",
    meta: Optional[dict[str, Any]] = None,
) -> None:
    if not device_id:
        return
    now = time.time()
    meta_str = json.dumps(meta or {}, ensure_ascii=False)
    with _tx() as cur:
        cur.execute(
            """
            INSERT INTO hc_devices(device_id, alias, device_kind, board, app_version, agent_id, last_seen, meta_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(device_id) DO UPDATE SET
                alias = CASE WHEN excluded.alias != '' THEN excluded.alias ELSE hc_devices.alias END,
                device_kind = CASE WHEN excluded.device_kind != '' THEN excluded.device_kind ELSE hc_devices.device_kind END,
                board = CASE WHEN excluded.board != '' THEN excluded.board ELSE hc_devices.board END,
                app_version = CASE WHEN excluded.app_version != '' THEN excluded.app_version ELSE hc_devices.app_version END,
                agent_id = CASE WHEN excluded.agent_id != '' THEN excluded.agent_id ELSE hc_devices.agent_id END,
                last_seen = excluded.last_seen,
                meta_json = CASE WHEN excluded.meta_json != '{}' THEN excluded.meta_json ELSE hc_devices.meta_json END
            """,
            (device_id, alias, device_kind, board, app_version, agent_id, now, meta_str),
        )


def list_devices() -> list[dict[str, Any]]:
    with _LOCK:
        conn = _get_conn()
        rows = conn.execute("SELECT * FROM hc_devices ORDER BY last_seen DESC, device_id ASC").fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        try:
            d["meta"] = json.loads(d.pop("meta_json") or "{}")
        except Exception:
            d["meta"] = {}
        out.append(d)
    return out


# -------------------- Voiceprints & Audio --------------------


def pcm16_to_wav(pcm_bytes: bytes, sample_rate: int = 16000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)
    return buf.getvalue()


def find_voiceprint_id_by_name(agent_id: str, speaker_name: str) -> Optional[str]:
    with _LOCK:
        conn = _get_conn()
        row = conn.execute(
            "SELECT id FROM hc_voiceprints WHERE agent_id = ? AND source_name = ? LIMIT 1",
            (agent_id, speaker_name.strip()),
        ).fetchone()
        return str(row["id"]) if row and row["id"] else None


def upsert_voiceprint_record(
    agent_id: str,
    speaker_id: str,
    speaker_name: str,
    introduce: str,
    pcm16_16k: bytes,
) -> VoiceprintEntry:
    audio_id = uuid.uuid4().hex
    wav_bytes = pcm16_to_wav(pcm16_16k, sample_rate=16000)
    name = speaker_name.strip()[:50]
    intro = (introduce or "").strip()[:200]
    now = time.time()
    with _tx() as cur:
        cur.execute(
            "INSERT INTO hc_chat_audio(id, audio, created_at) VALUES (?, ?, ?)",
            (audio_id, sqlite3.Binary(wav_bytes), now),
        )
        cur.execute(
            """
            INSERT INTO hc_voiceprints(id, agent_id, source_name, introduce, audio_id, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                source_name = excluded.source_name,
                introduce = CASE WHEN excluded.introduce != '' THEN excluded.introduce ELSE hc_voiceprints.introduce END,
                audio_id = excluded.audio_id,
                updated_at = excluded.updated_at
            """,
            (speaker_id, agent_id, name, intro, audio_id, now, now),
        )
    log.info("Upserted hc_voiceprints id=%s name=%s audio_id=%s", speaker_id, name, audio_id)
    return VoiceprintEntry(id=speaker_id, name=name, introduce=intro)


def update_voiceprint_meta(agent_id: str, speaker_id: str, name: str, introduce: str) -> bool:
    now = time.time()
    with _tx() as cur:
        cur.execute(
            """
            UPDATE hc_voiceprints
            SET source_name = ?, introduce = ?, updated_at = ?
            WHERE id = ? AND agent_id = ?
            """,
            (name.strip()[:50], (introduce or "").strip()[:200], now, speaker_id, agent_id),
        )
        return cur.rowcount > 0


def delete_voiceprint_record(agent_id: str, speaker_id: str) -> None:
    with _tx() as cur:
        row = cur.execute(
            "SELECT audio_id FROM hc_voiceprints WHERE agent_id = ? AND id = ?",
            (agent_id, speaker_id),
        ).fetchone()
        cur.execute("DELETE FROM hc_voiceprints WHERE agent_id = ? AND id = ?", (agent_id, speaker_id))
        if row and row["audio_id"]:
            cur.execute("DELETE FROM hc_chat_audio WHERE id = ?", (str(row["audio_id"]),))


def load_voiceprints(agent_id: str) -> list[VoiceprintEntry]:
    with _LOCK:
        conn = _get_conn()
        rows = conn.execute(
            "SELECT id, source_name, introduce FROM hc_voiceprints WHERE agent_id = ? ORDER BY created_at ASC",
            (agent_id,),
        ).fetchall()
    return [
        VoiceprintEntry(
            id=str(r["id"]),
            name=str(r["source_name"] or "").strip(),
            introduce=str(r["introduce"] or "").strip(),
        )
        for r in rows
        if r["id"]
    ]


def list_voiceprints_detailed(agent_id: str) -> list[dict[str, Any]]:
    with _LOCK:
        conn = _get_conn()
        rows = conn.execute(
            "SELECT id, agent_id, source_name, introduce, audio_id, created_at, updated_at FROM hc_voiceprints WHERE agent_id = ? ORDER BY created_at ASC",
            (agent_id,),
        ).fetchall()
    return [dict(r) for r in rows]


def get_audio_bytes(audio_id: str) -> Optional[bytes]:
    if not audio_id:
        return None
    with _LOCK:
        conn = _get_conn()
        row = conn.execute("SELECT audio FROM hc_chat_audio WHERE id = ?", (audio_id,)).fetchone()
    return bytes(row["audio"]) if row and row["audio"] else None


# -------------------- Chat History & Summary --------------------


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
    now = time.time()
    try:
        with _tx() as cur:
            if pcm16_audio and len(pcm16_audio) >= 3200:
                audio_id = uuid.uuid4().hex
                wav_bytes = pcm16_to_wav(pcm16_audio, sample_rate=sample_rate)
                cur.execute(
                    "INSERT INTO hc_chat_audio(id, audio, created_at) VALUES (?, ?, ?)",
                    (audio_id, sqlite3.Binary(wav_bytes), now),
                )
            cur.execute(
                """
                INSERT INTO hc_chat_history(mac_address, agent_id, session_id, chat_type, content, audio_id, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (device_id, agent_id, session_id, chat_type, content.strip(), audio_id, now),
            )
            # 定期清理超过 2000 条的旧对话及孤立非声纹音频，防止 SQLite 膨胀
            cur.execute(
                "DELETE FROM hc_chat_history WHERE id NOT IN (SELECT id FROM hc_chat_history ORDER BY id DESC LIMIT 2000)"
            )
            cur.execute(
                """
                DELETE FROM hc_chat_audio
                WHERE id NOT IN (SELECT audio_id FROM hc_voiceprints WHERE audio_id != '')
                  AND id NOT IN (SELECT audio_id FROM hc_chat_history WHERE audio_id IS NOT NULL ORDER BY id DESC LIMIT 120)
                """
            )
        return audio_id
    except Exception as e:
        log.warning("save_chat_record failed: %s", e)
        return None


def list_chat_history(limit: int = 80, offset: int = 0) -> list[dict[str, Any]]:
    cap = max(1, min(300, limit))
    off = max(0, offset)
    with _LOCK:
        conn = _get_conn()
        rows = conn.execute(
            """
            SELECT id, mac_address, agent_id, session_id, chat_type, content, audio_id, created_at
            FROM hc_chat_history
            ORDER BY id DESC
            LIMIT ? OFFSET ?
            """,
            (cap, off),
        ).fetchall()
    return [dict(r) for r in rows]


def clear_chat_history() -> int:
    with _tx() as cur:
        cur.execute("DELETE FROM hc_chat_history")
        deleted = cur.rowcount
        cur.execute(
            "DELETE FROM hc_chat_audio WHERE id NOT IN (SELECT audio_id FROM hc_voiceprints WHERE audio_id != '')"
        )
        return deleted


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
        update_agent_summary(ctx.agent_id, summary)
        log.info("Updated summary_memory (%d chars) for agent %s", len(summary), ctx.agent_id)
    except Exception as e:
        log.warning("update_summary_memory failed: %s", e)
