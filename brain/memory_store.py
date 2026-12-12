"""HomeCortex Three-Tier Hybrid Long-Term Family Memory Engine (SQLite + Vector + Lexical).

Architecture (zero extra containers, zero heavy dependencies):
- L0: Raw voice transcripts archived in SQLite `hc_chat_history`.
- L1: Atomic long-term facts/events/preferences/health/todos in SQLite `hc_memories`,
      indexed with DashScope `text-embedding-v3` (512-dim float32 BLOB) + CJK bigram tokens,
      retrieved via 4-signal hybrid reranking (semantic cosine + lexical overlap + time decay +
      importance/pinned/member affinity), and maintained with Mem0-style ADD/UPDATE/DELETE
      conflict resolution via DeepSeek.
- L2/L3: Compact core family & per-member profile (`family_memory.json`) + pinned/critical
      L1 facts injected into Qwen Realtime's system prompt for zero-latency personalization.
"""

from __future__ import annotations

import asyncio
import datetime
import json
import logging
import math
import os
import re
import sqlite3
import threading
import time
import uuid
from array import array
from pathlib import Path
from typing import Any, Optional

log = logging.getLogger("realtime.memory_store")

EMBED_URL = os.environ.get(
    "HOMECORTEX_EMBED_URL",
    "https://dashscope.aliyuncs.com/compatible-mode/v1/embeddings",
).strip()
EMBED_MODEL = os.environ.get("HOMECORTEX_EMBED_MODEL", "text-embedding-v3").strip()
EMBED_DIMS = int(os.environ.get("HOMECORTEX_EMBED_DIMS", "512"))

VALID_CATEGORIES = ("preference", "event", "learning", "health", "todo", "home", "fact")

CATEGORY_LABELS_ZH: dict[str, str] = {
    "preference": "喜好偏好",
    "event": "生活成长",
    "learning": "学习进度",
    "health": "健康禁忌",
    "todo": "提醒待办",
    "home": "家庭信息",
    "fact": "日常事实",
}

_STOP_CHARS = set("的了是在我有和也就都不人一个上也很到说要去你会着没有看好好吧呢呀啊嘛哦嗯这那它他她")


# ==================== Vector & Hybrid Lexical Helpers ====================


def pack_vector(vec: list[float]) -> bytes:
    """L2-normalize and pack a float vector into compact little-endian float32 bytes."""
    norm = math.sqrt(sum(x * x for x in vec))
    if norm > 1e-12:
        vec = [x / norm for x in vec]
    arr = array("f", vec)
    return arr.tobytes()


def unpack_vector(blob: Optional[bytes]) -> Optional[array]:
    if not blob or len(blob) % 4 != 0:
        return None
    arr = array("f")
    arr.frombytes(blob)
    return arr


def cosine_similarity(a: array, b: array) -> float:
    if len(a) != len(b) or not a:
        return 0.0
    # Vectors are L2-normalized at pack time, so dot product == cosine similarity
    dot = sum(x * y for x, y in zip(a, b))
    return max(-1.0, min(1.0, float(dot)))


def tokenize_hybrid(text: str) -> set[str]:
    """Extract English words/numbers + CJK unigrams & overlapping bigrams for fast Chinese search."""
    s = (text or "").strip().lower()
    if not s:
        return set()
    tokens: set[str] = set()
    for w in re.findall(r"[a-z0-9_+#.-]{2,}", s):
        tokens.add(w)
    for seg in re.findall(r"[\u4e00-\u9fff]+", s):
        n = len(seg)
        if n == 1:
            if seg not in _STOP_CHARS:
                tokens.add(seg)
        else:
            for i in range(n - 1):
                tokens.add(seg[i : i + 2])
            if n <= 4:
                tokens.add(seg)
            for ch in seg:
                if ch not in _STOP_CHARS:
                    tokens.add(ch)
    return tokens


def lexical_score(query: str, content: str, keywords: str = "") -> float:
    """Compute a 0..1 lexical relevance score combining exact substring and CJK bigram overlap."""
    q_clean = re.sub(r"[\s，。！？、,.!?：:“”\"'（）()]+", "", (query or "").lower())
    c_clean = re.sub(r"[\s，。！？、,.!?：:“”\"'（）()]+", "", (content or "").lower())
    if not q_clean or not c_clean:
        return 0.0

    # Strong boost when a meaningful phrase appears verbatim
    substr_bonus = 0.0
    if len(q_clean) >= 2 and q_clean in c_clean:
        substr_bonus = 0.55

    q_toks = tokenize_hybrid(query)
    if not q_toks:
        return min(1.0, substr_bonus)
    c_toks = tokenize_hybrid(f"{content} {keywords}")
    if not c_toks:
        return min(1.0, substr_bonus)

    # Weight bigrams / multi-char words higher than single CJK chars
    hit_w = 0.0
    total_w = 0.0
    for t in q_toks:
        w = 2.0 if len(t) >= 2 else 0.7
        total_w += w
        if t in c_toks:
            hit_w += w
    overlap = hit_w / total_w if total_w > 0 else 0.0
    return min(1.0, max(overlap, overlap * 0.65 + substr_bonus))


async def embed_texts(texts: list[str], api_key: str) -> list[Optional[bytes]]:
    """Batch-embed texts with DashScope OpenAI-compatible `text-embedding-v3` (graceful fallback)."""
    clean = [t.strip()[:1200] for t in texts]
    if not api_key or not clean:
        return [None] * len(clean)
    try:
        import httpx

        # DashScope text-embedding-v3 caps input batch size at 10 items per call
        batch_size = max(1, min(10, int(os.environ.get("MEMORY_EMBED_BATCH_SIZE", "10") or 10)))
        results: list[Optional[bytes]] = [None] * len(clean)
        async with httpx.AsyncClient(timeout=8.0) as client:
            for offset in range(0, len(clean), batch_size):
                chunk = clean[offset : offset + batch_size]
                payload: dict[str, Any] = {
                    "model": EMBED_MODEL,
                    "input": chunk,
                }
                if EMBED_DIMS > 0:
                    payload["dimensions"] = EMBED_DIMS
                resp = await client.post(
                    EMBED_URL,
                    headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                    json=payload,
                )
                if resp.status_code != 200:
                    log.warning("Embedding API HTTP %d: %s", resp.status_code, resp.text[:160])
                    continue
                body = resp.json()
                data = body.get("data") or []
                for item in data:
                    if isinstance(item, dict) and isinstance(item.get("embedding"), list):
                        idx = int(item.get("index", 0))
                        if 0 <= idx < len(chunk):
                            results[offset + idx] = pack_vector([float(v) for v in item["embedding"]])
        return results
    except Exception as e:
        log.debug("Embedding fallback to lexical-only: %s", e)
        return [None] * len(clean)


# ==================== SQLite Long-Term Memory Store ====================


_MEM_SCHEMA_SQL = """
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


class LongTermMemoryStore:
    """Thread-safe SQLite-backed hybrid long-term memory vault."""

    def __init__(self, db_path: Optional[Path] = None) -> None:
        self._custom_db_path = db_path
        self._custom_conn: Optional[sqlite3.Connection] = None
        self._custom_lock = threading.RLock()
        self._schema_ready = False

    def _connect(self) -> sqlite3.Connection:
        if self._custom_db_path is not None:
            if self._custom_conn is None:
                self._custom_db_path.parent.mkdir(parents=True, exist_ok=True)
                conn = sqlite3.connect(str(self._custom_db_path), check_same_thread=False)
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA journal_mode = WAL")
                conn.executescript(_MEM_SCHEMA_SQL)
                conn.commit()
                self._custom_conn = conn
            return self._custom_conn
        import db as hc_db

        conn = hc_db._get_conn()
        if not self._schema_ready:
            conn.executescript(_MEM_SCHEMA_SQL)
            self._schema_ready = True
        return conn

    def _lock(self):
        if self._custom_db_path is not None:
            return self._custom_lock
        import db as hc_db

        return hc_db._LOCK

    @staticmethod
    def _row_to_dict(row: sqlite3.Row, score: Optional[float] = None) -> dict[str, Any]:
        cat = str(row["category"] or "fact")
        out: dict[str, Any] = {
            "id": str(row["id"]),
            "member": str(row["member"] or "family"),
            "category": cat,
            "category_label": CATEGORY_LABELS_ZH.get(cat, "日常事实"),
            "content": str(row["content"]),
            "importance": int(row["importance"] or 3),
            "pinned": bool(row["pinned"]),
            "status": str(row["status"] or "active"),
            "source": str(row["source"] or "auto"),
            "has_embedding": row["embedding"] is not None,
            "event_date": str(row["event_date"] or ""),
            "recall_count": int(row["recall_count"] or 0),
            "last_recalled_at": float(row["last_recalled_at"] or 0.0),
            "created_at": float(row["created_at"] or 0.0),
            "updated_at": float(row["updated_at"] or 0.0),
        }
        if score is not None:
            out["score"] = round(float(score), 4)
        return out

    def count_active(self) -> int:
        with self._lock():
            conn = self._connect()
            row = conn.execute("SELECT COUNT(*) FROM hc_memories WHERE status = 'active'").fetchone()
            return int(row[0]) if row else 0

    def list_memories(
        self,
        *,
        member: str = "",
        category: str = "",
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses = ["status = 'active'"]
        params: list[Any] = []
        if member and member != "all":
            clauses.append("member = ?")
            params.append(member.strip())
        if category and category != "all":
            clauses.append("category = ?")
            params.append(category.strip())
        sql = (
            "SELECT * FROM hc_memories WHERE "
            + " AND ".join(clauses)
            + " ORDER BY pinned DESC, importance DESC, updated_at DESC LIMIT ?"
        )
        params.append(max(1, min(500, int(limit))))
        with self._lock():
            conn = self._connect()
            rows = conn.execute(sql, params).fetchall()
            return [self._row_to_dict(r) for r in rows]

    def get_pinned_prompt_block(self, limit: int = 8) -> str:
        """Build a compact prompt section of pinned/critical memories + vault capability hint."""
        total = self.count_active()
        with self._lock():
            conn = self._connect()
            rows = conn.execute(
                """
                SELECT id, member, category, content, event_date, pinned, importance
                FROM hc_memories
                WHERE status = 'active' AND (pinned = 1 OR importance >= 5)
                ORDER BY pinned DESC, importance DESC, updated_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        lines: list[str] = []
        if rows:
            lines.append("[置顶与重要长期记忆]")
            for r in rows:
                who = "全家" if r["member"] in ("", "family") else r["member"]
                date_tag = f"（{r['event_date']}）" if r["event_date"] else ""
                lines.append(f"- [{who}] {r['content']}{date_tag}")
        lines.append(
            f"[长期记忆库说明] 当前长期记忆库共收录 {total} 条家庭长期记忆。"
            "当家人问到过去聊过的事、之前托你记住的提醒/物品/健康禁忌/成长记录或当前档案里没有的信息时，必须调用 recall_memory 工具检索回忆；"
            "当家人明确说「记住……」「帮我记一下……」「别忘了……」或要忘掉/删除某条记忆时，必须立刻调用 save_memory 工具写入或遗忘。"
        )
        return "\n".join(lines)

    def _insert_or_dedup_sync(
        self,
        *,
        content: str,
        member: str = "family",
        category: str = "fact",
        importance: int = 3,
        pinned: bool = False,
        source: str = "auto",
        event_date: str = "",
        embedding: Optional[bytes] = None,
        embed_model: str = "",
        supersede_id: str = "",
    ) -> tuple[dict[str, Any], str]:
        clean = content.strip()[:500]
        if not clean:
            raise ValueError("记忆内容不能为空")
        mem_who = (member or "family").strip() or "family"
        cat = category if category in VALID_CATEGORIES else "fact"
        imp = max(1, min(5, int(importance)))
        pin = 1 if pinned else 0
        kw = " ".join(sorted(tokenize_hybrid(clean)))[:800]
        now = time.time()
        new_vec = unpack_vector(embedding)

        with self._lock():
            conn = self._connect()
            # 1. Exact or near-duplicate check against active memories for same member
            existing_rows = conn.execute(
                "SELECT * FROM hc_memories WHERE status = 'active' AND member = ? ORDER BY updated_at DESC LIMIT 300",
                (mem_who,),
            ).fetchall()
            norm_new = re.sub(r"[\s，。！？,.!?]+", "", clean.lower())
            for r in existing_rows:
                if supersede_id and str(r["id"]) == supersede_id:
                    continue
                norm_old = re.sub(r"[\s，。！？,.!?]+", "", str(r["content"]).lower())
                is_dup = norm_new == norm_old
                if not is_dup and new_vec is not None and r["embedding"] is not None:
                    old_vec = unpack_vector(r["embedding"])
                    if old_vec is not None and cosine_similarity(new_vec, old_vec) >= 0.93:
                        is_dup = True
                if is_dup:
                    ev_d = (event_date or "").strip()[:20]
                    conn.execute(
                        """
                        UPDATE hc_memories
                        SET content = ?, category = ?, keywords = ?,
                            importance = MAX(importance, ?), pinned = MAX(pinned, ?),
                            event_date = CASE WHEN ? != '' THEN ? ELSE event_date END,
                            embedding = COALESCE(?, embedding),
                            embed_model = CASE WHEN ? != '' THEN ? ELSE embed_model END,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            clean, cat, kw, imp, pin,
                            ev_d, ev_d,
                            embedding, embed_model, embed_model,
                            now, r["id"],
                        ),
                    )
                    if supersede_id and str(r["id"]) != supersede_id:
                        conn.execute(
                            "UPDATE hc_memories SET status = 'superseded', superseded_by = ?, updated_at = ? WHERE id = ? AND status = 'active'",
                            (r["id"], now, supersede_id),
                        )
                    conn.commit()
                    updated = conn.execute("SELECT * FROM hc_memories WHERE id = ?", (r["id"],)).fetchone()
                    return self._row_to_dict(updated), "updated"

            new_id = uuid.uuid4().hex[:16]
            if supersede_id:
                conn.execute(
                    "UPDATE hc_memories SET status = 'superseded', superseded_by = ?, updated_at = ? WHERE id = ? AND status = 'active'",
                    (new_id, now, supersede_id),
                )
            conn.execute(
                """
                INSERT INTO hc_memories(
                    id, member, category, content, keywords, importance, pinned,
                    status, superseded_by, source, embedding, embed_model, event_date,
                    recall_count, last_recalled_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'active', '', ?, ?, ?, ?, 0, 0, ?, ?)
                """,
                (
                    new_id, mem_who, cat, clean, kw, imp, pin,
                    source, embedding, embed_model if embedding else "", event_date.strip()[:20],
                    now, now,
                ),
            )
            conn.commit()
            created = conn.execute("SELECT * FROM hc_memories WHERE id = ?", (new_id,)).fetchone()
            return self._row_to_dict(created), ("superseded" if supersede_id else "added")

    async def add_memory(
        self,
        *,
        content: str,
        api_key: str = "",
        member: str = "family",
        category: str = "fact",
        importance: int = 3,
        pinned: bool = False,
        source: str = "auto",
        event_date: str = "",
        supersede_id: str = "",
    ) -> tuple[dict[str, Any], str]:
        vecs = await embed_texts([content], api_key) if api_key else [None]
        emb = vecs[0] if vecs else None
        return await asyncio.to_thread(
            self._insert_or_dedup_sync,
            content=content,
            member=member,
            category=category,
            importance=importance,
            pinned=pinned,
            source=source,
            event_date=event_date,
            embedding=emb,
            embed_model=EMBED_MODEL if emb else "",
            supersede_id=supersede_id,
        )

    async def update_memory(
        self,
        mem_id: str,
        *,
        api_key: str = "",
        content: Optional[str] = None,
        member: Optional[str] = None,
        category: Optional[str] = None,
        importance: Optional[int] = None,
        pinned: Optional[bool] = None,
        event_date: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        emb: Optional[bytes] = None
        if content is not None and content.strip() and api_key:
            vecs = await embed_texts([content.strip()], api_key)
            emb = vecs[0] if vecs else None

        def _upd() -> Optional[dict[str, Any]]:
            with self._lock():
                conn = self._connect()
                row = conn.execute("SELECT * FROM hc_memories WHERE id = ? AND status = 'active'", (mem_id,)).fetchone()
                if not row:
                    return None
                new_content = content.strip()[:500] if content is not None and content.strip() else str(row["content"])
                new_member = member.strip() if member is not None and member.strip() else str(row["member"])
                new_cat = category if category in VALID_CATEGORIES else str(row["category"])
                new_imp = max(1, min(5, int(importance))) if importance is not None else int(row["importance"])
                new_pin = (1 if pinned else 0) if pinned is not None else int(row["pinned"])
                new_ed = event_date.strip()[:20] if event_date is not None else str(row["event_date"])
                new_kw = " ".join(sorted(tokenize_hybrid(new_content)))[:800]
                content_changed = new_content != str(row["content"])
                now = time.time()
                if content_changed and emb is None:
                    # Never retain stale embedding from old content when offline; let backfill recompute it
                    conn.execute(
                        """
                        UPDATE hc_memories
                        SET content = ?, member = ?, category = ?, keywords = ?,
                            importance = ?, pinned = ?, event_date = ?,
                            embedding = NULL, embed_model = '',
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            new_content, new_member, new_cat, new_kw,
                            new_imp, new_pin, new_ed,
                            now, mem_id,
                        ),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE hc_memories
                        SET content = ?, member = ?, category = ?, keywords = ?,
                            importance = ?, pinned = ?, event_date = ?,
                            embedding = COALESCE(?, embedding),
                            embed_model = CASE WHEN ? != '' THEN ? ELSE embed_model END,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            new_content, new_member, new_cat, new_kw,
                            new_imp, new_pin, new_ed,
                            emb, EMBED_MODEL if emb else "", EMBED_MODEL if emb else "",
                            now, mem_id,
                        ),
                    )
                conn.commit()
                updated = conn.execute("SELECT * FROM hc_memories WHERE id = ?", (mem_id,)).fetchone()
                return self._row_to_dict(updated) if updated else None

        return await asyncio.to_thread(_upd)

    def delete_memory(self, mem_id: str) -> bool:
        with self._lock():
            conn = self._connect()
            cur = conn.execute(
                "UPDATE hc_memories SET status = 'deleted', updated_at = ? WHERE id = ? AND status = 'active'",
                (time.time(), mem_id),
            )
            conn.commit()
            return cur.rowcount > 0

    async def search(
        self,
        query: str,
        *,
        api_key: str = "",
        member: str = "",
        category: str = "",
        top_k: int = 6,
        min_score: float = 0.14,
        touch_recall: bool = True,
    ) -> list[dict[str, Any]]:
        """4-signal hybrid retrieval: semantic cosine + CJK bigram lexical + time decay + importance/member."""
        q = (query or "").strip()
        if not q:
            return self.list_memories(member=member, category=category, limit=top_k)

        q_vecs = await embed_texts([q], api_key) if api_key else [None]
        q_vec = unpack_vector(q_vecs[0]) if q_vecs and q_vecs[0] else None

        def _score_all() -> list[dict[str, Any]]:
            clauses = ["status = 'active'"]
            params: list[Any] = []
            if category and category != "all":
                clauses.append("category = ?")
                params.append(category.strip())
            if member == "family":
                clauses.append("member = 'family'")
            elif member and member != "all":
                # Always include both the specific member AND shared 'family' facts
                clauses.append("(member = ? OR member = 'family')")
                params.append(member.strip())

            with self._lock():
                conn = self._connect()
                rows = conn.execute(
                    "SELECT * FROM hc_memories WHERE " + " AND ".join(clauses) + " ORDER BY updated_at DESC LIMIT 1500",
                    params,
                ).fetchall()

            now = time.time()
            scored: list[tuple[float, sqlite3.Row]] = []
            for r in rows:
                lex = lexical_score(q, str(r["content"]), str(r["keywords"] or ""))
                vec_sim = 0.0
                has_vec = False
                if q_vec is not None and r["embedding"] is not None:
                    rv = unpack_vector(r["embedding"])
                    if rv is not None:
                        vec_sim = max(0.0, cosine_similarity(q_vec, rv))
                        has_vec = True

                # Require at least minimal semantic or lexical signal so unrelated items don't pollute top_k
                if has_vec:
                    if vec_sim < 0.28 and lex < 0.15:
                        continue
                else:
                    if lex < 0.12:
                        continue

                age_days = max(0.0, (now - float(r["updated_at"] or now)) / 86400.0)
                imp = int(r["importance"] or 3)
                half_life = 365.0 if (r["pinned"] or imp >= 4) else 90.0
                recency = math.exp(-age_days / half_life)
                imp_norm = (imp / 5.0) + (0.15 if r["pinned"] else 0.0)
                member_boost = 0.06 if (member and str(r["member"]) == member) else 0.0

                if has_vec:
                    total = 0.56 * vec_sim + 0.26 * lex + 0.09 * recency + 0.09 * min(1.0, imp_norm) + member_boost
                else:
                    total = 0.76 * lex + 0.12 * recency + 0.12 * min(1.0, imp_norm) + member_boost

                if total >= min_score:
                    scored.append((total, r))

            scored.sort(key=lambda x: x[0], reverse=True)
            top = scored[: max(1, min(30, int(top_k)))]

            if touch_recall and top:
                try:
                    with self._lock():
                        conn = self._connect()
                        for _, r in top:
                            conn.execute(
                                "UPDATE hc_memories SET recall_count = recall_count + 1, last_recalled_at = ? WHERE id = ?",
                                (now, r["id"]),
                            )
                        conn.commit()
                except Exception:
                    pass

            return [self._row_to_dict(r, score=sc) for sc, r in top]

        return await asyncio.to_thread(_score_all)

    async def forget_by_query(self, query: str, *, api_key: str = "", member: str = "") -> list[dict[str, Any]]:
        """Find matching memories by query and soft-delete the top high-confidence match(es)."""
        hits = await self.search(query, api_key=api_key, member=member, top_k=3, min_score=0.35, touch_recall=False)
        deleted: list[dict[str, Any]] = []
        for h in hits:
            if h.get("score", 0) >= 0.42 or (len(deleted) == 0 and h.get("score", 0) >= 0.35):
                if self.delete_memory(h["id"]):
                    deleted.append(h)
        return deleted

    async def seed_from_family_profile(self, profile: dict[str, Any], api_key: str = "") -> int:
        """Seed initial atomic long-term memories from legacy `family_memory.json` when vault is empty."""
        if not isinstance(profile, dict):
            return 0
        candidates: list[dict[str, Any]] = []
        members = profile.get("members") or {}
        for mname, mval in members.items():
            if not isinstance(mval, dict):
                continue
            intro = str(mval.get("introduce") or "").strip()
            if intro:
                candidates.append({"member": mname, "category": "fact", "content": f"{mname}是{intro}。", "importance": 4, "pinned": True})
            likes = [str(x).strip() for x in (mval.get("likes") or []) if str(x).strip()]
            if likes:
                candidates.append({"member": mname, "category": "preference", "content": f"{mname}喜欢：{'、'.join(likes)}。", "importance": 4})
            dislikes = [str(x).strip() for x in (mval.get("dislikes") or []) if str(x).strip()]
            if dislikes:
                candidates.append({"member": mname, "category": "preference", "content": f"{mname}不喜欢：{'、'.join(dislikes)}。", "importance": 4, "pinned": True})
            learning = mval.get("learning") or {}
            words = [str(x).strip() for x in (learning.get("learned_words") or []) if str(x).strip()]
            if words:
                candidates.append({"member": mname, "category": "learning", "content": f"{mname}学过的英语单词：{'、'.join(words)}。", "importance": 3})
            for topic in (mval.get("recent_topics") or [])[:4]:
                ts = str(topic).strip()
                if ts and not any(bad in ts for bad in ("点播", "播放", "切到", "关机")):
                    candidates.append({"member": mname, "category": "event", "content": f"{mname}：{ts}。", "importance": 3})

        if not candidates:
            return 0

        vecs = await embed_texts([c["content"] for c in candidates], api_key) if api_key else [None] * len(candidates)
        added = 0
        for c, emb in zip(candidates, vecs):
            _, op = await asyncio.to_thread(
                self._insert_or_dedup_sync,
                content=c["content"],
                member=c["member"],
                category=c["category"],
                importance=c["importance"],
                pinned=bool(c.get("pinned", False)),
                source="migrated",
                embedding=emb,
                embed_model=EMBED_MODEL if emb else "",
            )
            if op == "added":
                added += 1
        return added

    async def backfill_embeddings(self, api_key: str, limit: int = 50) -> int:
        """Compute missing vectors for any active memories saved while offline."""
        if not api_key:
            return 0

        def _fetch_missing() -> list[tuple[str, str]]:
            with self._lock():
                conn = self._connect()
                rows = conn.execute(
                    "SELECT id, content FROM hc_memories WHERE status = 'active' AND embedding IS NULL LIMIT ?",
                    (limit,),
                ).fetchall()
                return [(str(r["id"]), str(r["content"])) for r in rows]

        missing = await asyncio.to_thread(_fetch_missing)
        if not missing:
            return 0
        vecs = await embed_texts([c for _, c in missing], api_key)
        updated = 0
        with self._lock():
            conn = self._connect()
            for (mid, _), emb in zip(missing, vecs):
                if emb is not None:
                    conn.execute(
                        "UPDATE hc_memories SET embedding = ?, embed_model = ? WHERE id = ?",
                        (emb, EMBED_MODEL, mid),
                    )
                    updated += 1
            conn.commit()
        return updated

    async def consolidate_session(
        self,
        *,
        deepseek_api_key: str,
        deepseek_base_url: str,
        deepseek_model: str,
        dashscope_api_key: str,
        transcript: str,
        default_member: str = "family",
    ) -> dict[str, int]:
        """Mem0-style post-session atomic fact extraction + ADD/UPDATE/DELETE conflict resolution."""
        stats = {"added": 0, "updated": 0, "deleted": 0}
        if not deepseek_api_key or len(transcript.strip()) < 24:
            return stats

        # Pull top existing related memories so DeepSeek can UPDATE/DELETE instead of duplicating
        related = await self.search(
            transcript[:500],
            api_key=dashscope_api_key,
            member=default_member if default_member != "family" else "",
            top_k=10,
            min_score=0.12,
            touch_recall=False,
        )
        existing_block = "\n".join(
            f"- id={m['id']} member={m['member']} cat={m['category']} content={m['content']}"
            for m in related
        ) or "（暂无相关已有记忆）"

        today = datetime.date.today().isoformat()
        prompt = (
            f"今天是 {today}。请作为家庭长期记忆整理引擎，从下面的家庭语音对话中提取值得长期记住的**原子事实**，并与已有记忆做去重和冲突消解。\n"
            "严格遵守以下规则：\n"
            "1. 只提取真正有长期价值的信息：家庭成员喜好/忌讳、生活成长事件（去哪玩/里程碑）、学习新单词/绘本、健康过敏/用药、待办提醒、家庭重要信息。\n"
            "2. **严禁提取**一次性设备指令或闲聊废话（如查天气、调音量、开关电视、播放某首歌/动画片、让扫地机扫地/回充/停止、纯打招呼/拜拜）。如果没有值得长期记住的新事实，直接返回 `{\"ops\": []}`！\n"
            "3. 每条记忆必须精简、完整、独立（10~60字），带归属成员名（明确属于某人填名字，全家通用填 \"family\"）和分类（preference/event/learning/health/todo/home/fact）。\n"
            "4. 若新事实更新或推翻了已有记忆（例如口味变了、提醒改期了），用 UPDATE 并填原 id；若明确取消/作废，用 DELETE；若已存在相同事实则不要重复输出。\n"
            "5. 严格只输出一个合法 JSON 对象：\n"
            '{"ops":[{"op":"ADD|UPDATE|DELETE","id":"仅UPDATE/DELETE填原id","member":"family或成员名","category":"preference|event|learning|health|todo|home|fact","content":"原子记忆内容","importance":1到5,"pinned":false,"event_date":"可选YYYY-MM-DD"}]}\n\n'
            f"【相关已有记忆】\n{existing_block}\n\n"
            f"【本轮对话】\n{transcript}\n"
        )

        url = deepseek_base_url
        if not url.endswith("/chat/completions"):
            url = f"{url}/v1/chat/completions" if not url.endswith("/v1") else f"{url}/chat/completions"

        try:
            import httpx

            async with httpx.AsyncClient(timeout=22.0) as client:
                resp = await client.post(
                    url,
                    headers={"Authorization": f"Bearer {deepseek_api_key}"},
                    json={
                        "model": deepseek_model,
                        "messages": [{"role": "user", "content": prompt}],
                        "temperature": 0.1,
                        "max_tokens": 1200,
                        "response_format": {"type": "json_object"},
                    },
                )
                if resp.status_code != 200:
                    log.warning("Memory consolidation LLM HTTP %d", resp.status_code)
                    return stats
                raw = resp.json()["choices"][0]["message"]["content"].strip()
                parsed = json.loads(raw)
        except Exception as e:
            log.warning("Memory consolidation failed: %s", e)
            return stats

        ops = parsed.get("ops") if isinstance(parsed, dict) else None
        if not isinstance(ops, list):
            return stats

        for item in ops[:8]:
            if not isinstance(item, dict):
                continue
            op = str(item.get("op") or "").strip().upper()
            target_id = str(item.get("id") or "").strip()
            content = str(item.get("content") or "").strip()
            member = str(item.get("member") or default_member or "family").strip()
            category = str(item.get("category") or "fact").strip().lower()
            importance = int(item.get("importance") or 3)
            pinned = bool(item.get("pinned", False)) or (category == "health" and importance >= 4)
            event_date = str(item.get("event_date") or "").strip()

            if op == "DELETE" and target_id:
                if self.delete_memory(target_id):
                    stats["deleted"] += 1
            elif op == "UPDATE" and content:
                _, res_op = await self.add_memory(
                    content=content,
                    api_key=dashscope_api_key,
                    member=member,
                    category=category,
                    importance=importance,
                    pinned=pinned,
                    source="auto_extract",
                    event_date=event_date,
                    supersede_id=target_id,
                )
                stats["updated" if res_op in ("updated", "superseded") else "added"] += 1
            elif op == "ADD" and content:
                _, res_op = await self.add_memory(
                    content=content,
                    api_key=dashscope_api_key,
                    member=member,
                    category=category,
                    importance=importance,
                    pinned=pinned,
                    source="auto_extract",
                    event_date=event_date,
                )
                stats["updated" if res_op == "updated" else "added"] += 1

        if any(stats.values()):
            log.info("Long-term memory consolidated: %s", stats)
        return stats


long_term_memory = LongTermMemoryStore()
