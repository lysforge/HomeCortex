"""SQLite (WAL) 存储层：管理种子池、点播源池、直播流池、聚合缓存与巡检日志。"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Optional


SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA foreign_keys = ON;
PRAGMA busy_timeout = 5000;

CREATE TABLE IF NOT EXISTS seeds (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL CHECK(kind IN ('tvbox_json', 'vod_cms', 'live_m3u')),
    name TEXT NOT NULL,
    url TEXT NOT NULL UNIQUE,
    enabled INTEGER NOT NULL DEFAULT 1,
    last_crawled_at REAL NOT NULL DEFAULT 0,
    last_status TEXT NOT NULL DEFAULT 'pending',
    last_error TEXT NOT NULL DEFAULT '',
    discovered_count INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS vod_sources (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    source_type TEXT NOT NULL CHECK(source_type IN ('cms_json', 'cms_xml')) DEFAULT 'cms_json',
    base_url TEXT NOT NULL UNIQUE,
    origin_seed TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    priority INTEGER NOT NULL DEFAULT 50,
    status TEXT NOT NULL DEFAULT 'unknown',
    score REAL NOT NULL DEFAULT 0,
    latency_ms INTEGER NOT NULL DEFAULT 0,
    fail_streak INTEGER NOT NULL DEFAULT 0,
    success_count INTEGER NOT NULL DEFAULT 0,
    fail_count INTEGER NOT NULL DEFAULT 0,
    sample_title TEXT NOT NULL DEFAULT '',
    sample_stream_ok INTEGER NOT NULL DEFAULT 0,
    last_probed_at REAL NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_vod_sources_rank
    ON vod_sources(enabled, status, score DESC, latency_ms ASC);

CREATE TABLE IF NOT EXISTS live_streams (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel_name TEXT NOT NULL,
    norm_name TEXT NOT NULL,
    group_name TEXT NOT NULL,
    logo TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL UNIQUE,
    origin_seed TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'unknown',
    latency_ms INTEGER NOT NULL DEFAULT 0,
    resolution TEXT NOT NULL DEFAULT '',
    has_video INTEGER NOT NULL DEFAULT 0,
    fail_streak INTEGER NOT NULL DEFAULT 0,
    last_probed_at REAL NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_live_streams_norm
    ON live_streams(enabled, status, norm_name, latency_ms ASC);

CREATE TABLE IF NOT EXISTS vod_source_categories (
    source_id INTEGER NOT NULL,
    upstream_type_id TEXT NOT NULL,
    upstream_type_name TEXT NOT NULL,
    std_cat_id INTEGER NOT NULL,
    parent_cat_id INTEGER NOT NULL,
    PRIMARY KEY (source_id, upstream_type_id),
    FOREIGN KEY (source_id) REFERENCES vod_sources(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_vod_src_cat_std
    ON vod_source_categories(std_cat_id, parent_cat_id, source_id);

CREATE TABLE IF NOT EXISTS vod_catalog (
    vod_id INTEGER PRIMARY KEY,
    merge_key TEXT NOT NULL,
    vod_name TEXT NOT NULL,
    std_cat_id INTEGER NOT NULL,
    parent_cat_id INTEGER NOT NULL,
    area TEXT NOT NULL DEFAULT '',
    year TEXT NOT NULL DEFAULT '',
    remarks TEXT NOT NULL DEFAULT '',
    lines_count INTEGER NOT NULL DEFAULT 1,
    rank_score REAL NOT NULL DEFAULT 0,
    payload_json TEXT NOT NULL,
    updated_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_vod_catalog_browse
    ON vod_catalog(parent_cat_id, std_cat_id, updated_at DESC, rank_score DESC);

CREATE INDEX IF NOT EXISTS idx_vod_catalog_year
    ON vod_catalog(year, updated_at DESC);

CREATE TABLE IF NOT EXISTS vod_item_cache (
    vod_id INTEGER PRIMARY KEY,
    merge_key TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    updated_at REAL NOT NULL,
    expires_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_vod_item_cache_exp
    ON vod_item_cache(expires_at);

CREATE TABLE IF NOT EXISTS probe_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_type TEXT NOT NULL,
    started_at REAL NOT NULL,
    finished_at REAL NOT NULL,
    ok INTEGER NOT NULL,
    summary_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS kv_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at REAL NOT NULL
);
"""


class HubStore:
    """线程安全的轻量 SQLite 存储封装。"""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._tx() as cur:
            cur.executescript(SCHEMA_SQL)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Cursor]:
        with self._lock:
            cur = self._conn.cursor()
            try:
                yield cur
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
            finally:
                cur.close()

    # -------------------- KV Meta --------------------

    def get_meta(self, key: str, default: str = "") -> str:
        with self._lock:
            row = self._conn.execute("SELECT value FROM kv_meta WHERE key = ?", (key,)).fetchone()
            return str(row["value"]) if row else default

    def set_meta(self, key: str, value: str) -> None:
        now = time.time()
        with self._tx() as cur:
            cur.execute(
                """
                INSERT INTO kv_meta(key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
                """,
                (key, value, now),
            )

    # -------------------- Seeds --------------------

    def list_seeds(self, kind: Optional[str] = None, enabled_only: bool = False) -> list[dict[str, Any]]:
        sql = "SELECT * FROM seeds WHERE 1=1"
        args: list[Any] = []
        if kind:
            sql += " AND kind = ?"
            args.append(kind)
        if enabled_only:
            sql += " AND enabled = 1"
        sql += " ORDER BY kind ASC, id ASC"
        with self._lock:
            rows = self._conn.execute(sql, args).fetchall()
            return [dict(r) for r in rows]

    def upsert_seed(self, kind: str, name: str, url: str, enabled: bool = True) -> int:
        now = time.time()
        with self._tx() as cur:
            cur.execute(
                """
                INSERT INTO seeds(kind, name, url, enabled, created_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(url) DO UPDATE SET
                    kind = excluded.kind,
                    name = CASE WHEN excluded.name != '' THEN excluded.name ELSE seeds.name END
                """,
                (kind, name.strip() or url, url.strip(), 1 if enabled else 0, now),
            )
            row = cur.execute("SELECT id FROM seeds WHERE url = ?", (url.strip(),)).fetchone()
            return int(row["id"])

    def seed_count(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) AS c FROM seeds").fetchone()
            return int(row["c"]) if row else 0

    def delete_seed(self, seed_id: int) -> bool:
        with self._tx() as cur:
            cur.execute("DELETE FROM seeds WHERE id = ?", (seed_id,))
            return cur.rowcount > 0

    def set_seed_enabled(self, seed_id: int, enabled: bool) -> bool:
        with self._tx() as cur:
            cur.execute("UPDATE seeds SET enabled = ? WHERE id = ?", (1 if enabled else 0, seed_id))
            return cur.rowcount > 0

    def update_seed_crawl_result(self, seed_id: int, status: str, discovered_count: int, error: str = "") -> None:
        now = time.time()
        with self._tx() as cur:
            cur.execute(
                """
                UPDATE seeds
                SET last_crawled_at = ?, last_status = ?, discovered_count = ?, last_error = ?
                WHERE id = ?
                """,
                (now, status, discovered_count, error[:300], seed_id),
            )

    # -------------------- VOD Sources --------------------

    def upsert_vod_source(
        self,
        *,
        name: str,
        base_url: str,
        source_type: str = "cms_json",
        origin_seed: str = "",
        priority: int = 50,
    ) -> int:
        now = time.time()
        stype = "cms_xml" if source_type == "cms_xml" else "cms_json"
        with self._tx() as cur:
            cur.execute(
                """
                INSERT INTO vod_sources(name, source_type, base_url, origin_seed, priority, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(base_url) DO UPDATE SET
                    name = CASE WHEN vod_sources.name = '' THEN excluded.name ELSE vod_sources.name END,
                    source_type = excluded.source_type
                """,
                (name.strip() or base_url, stype, base_url.strip(), origin_seed, priority, now),
            )
            row = cur.execute("SELECT id FROM vod_sources WHERE base_url = ?", (base_url.strip(),)).fetchone()
            return int(row["id"])

    def list_vod_sources(
        self,
        *,
        enabled_only: bool = False,
        healthy_only: bool = False,
        limit: Optional[int] = None,
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM vod_sources WHERE 1=1"
        args: list[Any] = []
        if enabled_only:
            sql += " AND enabled = 1"
        if healthy_only:
            sql += " AND status = 'healthy'"
        sql += " ORDER BY CASE status WHEN 'healthy' THEN 0 WHEN 'degraded' THEN 1 WHEN 'unknown' THEN 2 ELSE 3 END, score DESC, latency_ms ASC, id ASC"
        if limit is not None and limit > 0:
            sql += " LIMIT ?"
            args.append(limit)
        with self._lock:
            rows = self._conn.execute(sql, args).fetchall()
            return [dict(r) for r in rows]

    def get_vod_source(self, source_id: int) -> Optional[dict[str, Any]]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM vod_sources WHERE id = ?", (source_id,)).fetchone()
            return dict(row) if row else None

    def set_vod_source_enabled(self, source_id: int, enabled: bool) -> bool:
        with self._tx() as cur:
            cur.execute("UPDATE vod_sources SET enabled = ? WHERE id = ?", (1 if enabled else 0, source_id))
            return cur.rowcount > 0

    def delete_vod_source(self, source_id: int) -> bool:
        with self._tx() as cur:
            cur.execute("DELETE FROM vod_sources WHERE id = ?", (source_id,))
            return cur.rowcount > 0

    def record_vod_probe(
        self,
        source_id: int,
        *,
        ok: bool,
        latency_ms: int,
        sample_title: str = "",
        sample_stream_ok: bool = False,
        error: str = "",
    ) -> None:
        now = time.time()
        with self._tx() as cur:
            row = cur.execute(
                "SELECT fail_streak, success_count, fail_count, priority FROM vod_sources WHERE id = ?",
                (source_id,),
            ).fetchone()
            if not row:
                return
            fail_streak = int(row["fail_streak"])
            success_count = int(row["success_count"])
            fail_count = int(row["fail_count"])
            priority = int(row["priority"])

            if ok:
                fail_streak = 0
                success_count += 1
                status = "healthy" if sample_stream_ok else "degraded"
                # 综合得分: 基础分 + 延迟加分 + 真实流可播加分 + 历史稳定度
                speed_bonus = max(0.0, 40.0 - (latency_ms / 100.0))
                stream_bonus = 35.0 if sample_stream_ok else 5.0
                total_runs = success_count + fail_count
                reliability = (success_count / total_runs) * 20.0 if total_runs > 0 else 10.0
                score = round(speed_bonus + stream_bonus + reliability + (priority - 50) * 0.2, 2)
            else:
                fail_streak += 1
                fail_count += 1
                status = "down" if fail_streak >= 3 else "degraded"
                score = max(0.0, round(10.0 - fail_streak * 4.0, 2))

            cur.execute(
                """
                UPDATE vod_sources
                SET status = ?, score = ?, latency_ms = ?, fail_streak = ?,
                    success_count = ?, fail_count = ?, sample_title = ?,
                    sample_stream_ok = ?, last_probed_at = ?, last_error = ?
                WHERE id = ?
                """,
                (
                    status,
                    score,
                    max(0, int(latency_ms)),
                    fail_streak,
                    success_count,
                    fail_count,
                    sample_title[:120],
                    1 if sample_stream_ok else 0,
                    now,
                    error[:300],
                    source_id,
                ),
            )

    # -------------------- Live Streams --------------------

    def upsert_live_streams_bulk(self, items: list[dict[str, str]]) -> int:
        if not items:
            return 0
        now = time.time()
        inserted_or_updated = 0
        with self._tx() as cur:
            for item in items:
                url = item["url"].strip()
                if not url:
                    continue
                cur.execute(
                    """
                    INSERT INTO live_streams(
                        channel_name, norm_name, group_name, logo, url, origin_seed, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(url) DO UPDATE SET
                        norm_name = excluded.norm_name,
                        group_name = excluded.group_name,
                        logo = CASE WHEN live_streams.logo = '' THEN excluded.logo ELSE live_streams.logo END
                    """,
                    (
                        item["channel_name"][:120],
                        item["norm_name"][:120],
                        item["group_name"][:60],
                        item.get("logo", "")[:300],
                        url,
                        item.get("origin_seed", "")[:200],
                        now,
                    ),
                )
                inserted_or_updated += 1
        return inserted_or_updated

    def list_live_streams(
        self,
        *,
        enabled_only: bool = True,
        healthy_only: bool = False,
        group_name: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM live_streams WHERE 1=1"
        args: list[Any] = []
        if enabled_only:
            sql += " AND enabled = 1"
        if healthy_only:
            sql += " AND status = 'healthy'"
        if group_name:
            sql += " AND group_name = ?"
            args.append(group_name)
        sql += " ORDER BY norm_name ASC, has_video DESC, latency_ms ASC, id ASC"
        with self._lock:
            rows = self._conn.execute(sql, args).fetchall()
            return [dict(r) for r in rows]

    def record_live_probe(
        self,
        stream_id: int,
        *,
        ok: bool,
        latency_ms: int,
        resolution: str = "",
        has_video: bool = False,
        error: str = "",
    ) -> None:
        now = time.time()
        with self._tx() as cur:
            row = cur.execute("SELECT fail_streak FROM live_streams WHERE id = ?", (stream_id,)).fetchone()
            if not row:
                return
            fail_streak = 0 if ok else int(row["fail_streak"]) + 1
            status = "healthy" if ok else ("down" if fail_streak >= 2 else "degraded")
            cur.execute(
                """
                UPDATE live_streams
                SET status = ?, latency_ms = ?, resolution = ?, has_video = ?,
                    fail_streak = ?, last_probed_at = ?, last_error = ?
                WHERE id = ?
                """,
                (
                    status,
                    max(0, int(latency_ms)),
                    resolution[:32],
                    1 if has_video else 0,
                    fail_streak,
                    now,
                    error[:300],
                    stream_id,
                ),
            )

    def prune_stale_dead_live_streams(self, min_fail_streak: int = 8) -> int:
        with self._tx() as cur:
            cur.execute(
                "DELETE FROM live_streams WHERE status = 'down' AND fail_streak >= ?",
                (min_fail_streak,),
            )
            return cur.rowcount

    # -------------------- VOD Source Categories & Catalog Index --------------------

    def replace_source_categories(self, source_id: int, mappings: list[tuple[str, str, int, int]]) -> None:
        with self._tx() as cur:
            cur.execute("DELETE FROM vod_source_categories WHERE source_id = ?", (source_id,))
            for up_tid, up_name, std_id, parent_id in mappings:
                cur.execute(
                    """
                    INSERT OR REPLACE INTO vod_source_categories(
                        source_id, upstream_type_id, upstream_type_name, std_cat_id, parent_cat_id
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    (source_id, str(up_tid), up_name[:60], int(std_id), int(parent_id)),
                )

    def get_upstream_type_ids(self, source_id: int, filter_cat_id: int) -> list[str]:
        """将标准分类 ID（父分类如 1/2/3 或子分类如 101/201/301）映射为该上游站点的真实 type_id 列表。"""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT upstream_type_id
                FROM vod_source_categories
                WHERE source_id = ? AND (std_cat_id = ? OR parent_cat_id = ?)
                ORDER BY CASE WHEN std_cat_id = ? THEN 0 ELSE 1 END, upstream_type_id ASC
                LIMIT 6
                """,
                (source_id, filter_cat_id, filter_cat_id, filter_cat_id),
            ).fetchall()
        return [str(r["upstream_type_id"]) for r in rows]

    def upsert_vod_catalog_items(self, items: list[dict[str, Any]], parent_map: dict[int, int]) -> int:
        """将聚合好的多线路影片写入持久化片库索引（支持按分类/地区/年份毫秒级筛选）。"""
        if not items:
            return 0
        now = time.time()
        count = 0
        with self._tx() as cur:
            for item in items:
                vod_id = int(item["vod_id"])
                merge_key = str(item.get("_merge_key") or item.get("vod_name") or vod_id)
                std_cat_id = int(item.get("type_id") or 106)
                parent_cat_id = int(parent_map.get(std_cat_id, 0) or std_cat_id)
                lines_cnt = len(str(item.get("vod_play_from") or "").split("$$$")) if item.get("vod_play_from") else 1
                rank_score = float(item.get("_rank") or lines_cnt * 10.0)
                clean_item = {k: v for k, v in item.items() if not k.startswith("_")}
                cur.execute(
                    """
                    INSERT INTO vod_catalog(
                        vod_id, merge_key, vod_name, std_cat_id, parent_cat_id,
                        area, year, remarks, lines_count, rank_score, payload_json, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(vod_id) DO UPDATE SET
                        vod_name = excluded.vod_name,
                        std_cat_id = excluded.std_cat_id,
                        parent_cat_id = excluded.parent_cat_id,
                        area = CASE WHEN excluded.area != '' THEN excluded.area ELSE vod_catalog.area END,
                        year = CASE WHEN excluded.year != '' THEN excluded.year ELSE vod_catalog.year END,
                        remarks = CASE WHEN excluded.remarks != '' THEN excluded.remarks ELSE vod_catalog.remarks END,
                        lines_count = MAX(vod_catalog.lines_count, excluded.lines_count),
                        rank_score = MAX(vod_catalog.rank_score, excluded.rank_score),
                        payload_json = CASE
                            WHEN excluded.lines_count >= vod_catalog.lines_count THEN excluded.payload_json
                            ELSE vod_catalog.payload_json
                        END,
                        updated_at = excluded.updated_at
                    """,
                    (
                        vod_id,
                        merge_key,
                        str(item.get("vod_name") or "")[:160],
                        std_cat_id,
                        parent_cat_id,
                        str(item.get("vod_area") or "")[:60],
                        str(item.get("vod_year") or "")[:8],
                        str(item.get("vod_remarks") or "")[:80],
                        lines_cnt,
                        rank_score,
                        json.dumps(clean_item, ensure_ascii=False),
                        now,
                    ),
                )
                count += 1
            # 维持片库上限 6000 部最新热片，防止无限膨胀
            cur.execute(
                "DELETE FROM vod_catalog WHERE vod_id NOT IN (SELECT vod_id FROM vod_catalog ORDER BY updated_at DESC LIMIT 6000)"
            )
        return count

    def query_vod_catalog(
        self,
        *,
        cat_id: Optional[int] = None,
        area_terms: Optional[list[str]] = None,
        year: str = "",
        page: int = 1,
        page_size: int = 24,
    ) -> tuple[list[dict[str, Any]], int]:
        """从持久化 SQLite 片库按分类/地区/年份毫秒级分页查询。"""
        where = ["1=1"]
        args: list[Any] = []
        if cat_id is not None and cat_id > 0:
            where.append("(std_cat_id = ? OR parent_cat_id = ?)")
            args.extend([cat_id, cat_id])
        if area_terms:
            or_parts = []
            for term in area_terms:
                or_parts.append("LOWER(area) LIKE ?")
                args.append(f"%{term.lower()}%")
            where.append("(" + " OR ".join(or_parts) + ")")
        if year and year not in ("全部", "全部年份"):
            if year == "更早":
                where.append("(CAST(SUBSTR(year, 1, 4) AS INTEGER) BETWEEN 1950 AND 2020)")
            else:
                where.append("year LIKE ?")
                args.append(f"{year[:4]}%")

        where_sql = " AND ".join(where)
        offset = max(0, (page - 1) * page_size)
        with self._lock:
            total = int(self._conn.execute(f"SELECT COUNT(*) FROM vod_catalog WHERE {where_sql}", args).fetchone()[0])
            rows = self._conn.execute(
                f"""
                SELECT payload_json
                FROM vod_catalog
                WHERE {where_sql}
                ORDER BY lines_count DESC, updated_at DESC, rank_score DESC
                LIMIT ? OFFSET ?
                """,
                [*args, page_size, offset],
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            try:
                out.append(json.loads(r["payload_json"]))
            except Exception:
                continue
        return out, total

    def vod_catalog_count(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) FROM vod_catalog").fetchone()
            return int(row[0]) if row else 0

    def search_vod_catalog(self, keyword: str, limit: int = 40) -> list[dict[str, Any]]:
        """毫秒级本地 SQLite 片库检索（避免语音搜索冷启动等待慢速上游超时）。"""
        kw = (keyword or "").strip().lower()
        if len(kw) < 2:
            return []
        like_pat = f"%{kw}%"
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT payload_json
                FROM vod_catalog
                WHERE LOWER(vod_name) LIKE ? OR LOWER(merge_key) LIKE ?
                ORDER BY lines_count DESC, updated_at DESC, rank_score DESC
                LIMIT ?
                """,
                (like_pat, like_pat, max(1, min(80, int(limit)))),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            try:
                item = json.loads(r["payload_json"])
                if isinstance(item, dict) and item.get("vod_play_url"):
                    out.append(item)
            except Exception:
                continue
        return out

    # -------------------- VOD Item Cache --------------------

    def put_vod_items(self, items: list[dict[str, Any]], ttl_sec: int = 86400) -> None:
        if not items:
            return
        now = time.time()
        exp = now + ttl_sec
        with self._tx() as cur:
            for item in items:
                vod_id = int(item["vod_id"])
                merge_key = str(item.get("_merge_key") or item.get("vod_name") or vod_id)
                clean_item = {k: v for k, v in item.items() if not k.startswith("_")}
                cur.execute(
                    """
                    INSERT INTO vod_item_cache(vod_id, merge_key, payload_json, updated_at, expires_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(vod_id) DO UPDATE SET
                        merge_key = excluded.merge_key,
                        payload_json = excluded.payload_json,
                        updated_at = excluded.updated_at,
                        expires_at = excluded.expires_at
                    """,
                    (vod_id, merge_key, json.dumps(clean_item, ensure_ascii=False), now, exp),
                )

    def get_vod_items_by_ids(self, vod_ids: list[int]) -> list[dict[str, Any]]:
        if not vod_ids:
            return []
        now = time.time()
        placeholders = ",".join("?" for _ in vod_ids)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT vod_id, payload_json FROM vod_item_cache WHERE vod_id IN ({placeholders}) AND expires_at > ?",
                [*vod_ids, now],
            ).fetchall()
        by_id: dict[int, dict[str, Any]] = {}
        for row in rows:
            try:
                by_id[int(row["vod_id"])] = json.loads(row["payload_json"])
            except Exception:
                continue
        return [by_id[vid] for vid in vod_ids if vid in by_id]

    def cleanup_expired_vod_cache(self) -> int:
        now = time.time()
        with self._tx() as cur:
            cur.execute("DELETE FROM vod_item_cache WHERE expires_at <= ?", (now,))
            return cur.rowcount

    # -------------------- Probe Runs & Stats --------------------

    def record_probe_run(
        self,
        run_type: str,
        started_at: float,
        finished_at: float,
        ok: bool,
        summary: dict[str, Any],
    ) -> None:
        with self._tx() as cur:
            cur.execute(
                """
                INSERT INTO probe_runs(run_type, started_at, finished_at, ok, summary_json)
                VALUES (?, ?, ?, ?, ?)
                """,
                (run_type, started_at, finished_at, 1 if ok else 0, json.dumps(summary, ensure_ascii=False)),
            )
            # 仅保留最近 100 条巡检历史
            cur.execute(
                "DELETE FROM probe_runs WHERE id NOT IN (SELECT id FROM probe_runs ORDER BY id DESC LIMIT 100)"
            )

    def list_recent_runs(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM probe_runs ORDER BY id DESC LIMIT ?",
                (max(1, min(100, limit)),),
            ).fetchall()
        result: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            try:
                d["summary"] = json.loads(d.pop("summary_json"))
            except Exception:
                d["summary"] = {}
            result.append(d)
        return result

    def get_overview_stats(self) -> dict[str, Any]:
        with self._lock:
            vod_total = int(self._conn.execute("SELECT COUNT(*) FROM vod_sources").fetchone()[0])
            vod_enabled = int(self._conn.execute("SELECT COUNT(*) FROM vod_sources WHERE enabled=1").fetchone()[0])
            vod_healthy = int(
                self._conn.execute("SELECT COUNT(*) FROM vod_sources WHERE enabled=1 AND status='healthy'").fetchone()[0]
            )
            vod_degraded = int(
                self._conn.execute("SELECT COUNT(*) FROM vod_sources WHERE enabled=1 AND status='degraded'").fetchone()[0]
            )
            live_total = int(self._conn.execute("SELECT COUNT(*) FROM live_streams").fetchone()[0])
            live_healthy = int(
                self._conn.execute("SELECT COUNT(*) FROM live_streams WHERE enabled=1 AND status='healthy'").fetchone()[0]
            )
            live_channels = int(
                self._conn.execute(
                    "SELECT COUNT(DISTINCT norm_name) FROM live_streams WHERE enabled=1 AND status='healthy'"
                ).fetchone()[0]
            )
            seeds_total = int(self._conn.execute("SELECT COUNT(*) FROM seeds WHERE enabled=1").fetchone()[0])
        return {
            "seeds_enabled": seeds_total,
            "vod_total": vod_total,
            "vod_enabled": vod_enabled,
            "vod_healthy": vod_healthy,
            "vod_degraded": vod_degraded,
            "live_streams_total": live_total,
            "live_streams_healthy": live_healthy,
            "live_channels_healthy": live_channels,
            "live_snapshot_channels": int(self.get_meta("live_snapshot_channels", "0") or 0),
            "live_snapshot_updated_at": float(self.get_meta("live_snapshot_updated_at", "0") or 0.0),
            "vod_catalog_total": self.vod_catalog_count(),
        }
