import asyncio
import difflib
import html
import json
import logging
import os
import random
import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional
from urllib.parse import quote

import httpx

log = logging.getLogger("realtime.music")

MUSIC_DIR = os.environ.get("MUSIC_DIR", "/music")
MUSIC_DL_BASE = os.environ.get("MUSIC_DL_BASE", "http://172.17.0.1:18080/music").rstrip("/")
MUSIC_DL_SOURCES = ["netease", "qq", "kugou", "kuwo", "migu", "bilibili"]
MUSIC_EXTS = (".mp3", ".wav", ".m4a", ".flac")
LAST_MUSIC_STATE_PATH = Path(os.environ.get("LAST_MUSIC_STATE_PATH", "/data/last_music.json"))

MAX_PLAYLIST_ITEMS = 30
MAX_CONTINUOUS_SECS = 7200  # 2 hours safety cap

DERIVATIVE_KEYWORDS = (
    "演唱会", "伴奏", "instrumental", "remix", "翻唱",
    "dj版", "funky", "纯音乐", "轻音乐", "钢琴版", "吉他版", "古筝",
    "笛子", "器乐", "演奏", "bgm", "电音", "electronic", "串烧", "改编",
    "片段", "剪辑", "伴奏版",
)
_ASCII_DERIV_RE = re.compile(r"(?<![a-z0-9])(live|inst|cover|dj|remix|bgm)(?![a-z0-9])", re.IGNORECASE)


def _has_derivative_keyword(text: str) -> bool:
    low = (text or "").lower()
    return any(dk in low for dk in DERIVATIVE_KEYWORDS) or bool(_ASCII_DERIV_RE.search(low))

SERIES_HINTS = ("故事", "儿歌", "第一季", "第二季", "第三季", "全集", "合集", "系列", "汪汪队", "宝宝巴士", "贝乐虎", "连播", "列表")

_scan_cache: dict[str, Any] = {"files": [], "ts": 0.0}


@dataclass
class MusicPlan:
    tracks: list[tuple[Path, str]]
    index: int = 0
    mode: str = "single"  # "single" | "loop_single" | "playlist"

    @property
    def current_track(self) -> tuple[Path, str]:
        return self.tracks[self.index % len(self.tracks)]

    def advance(self, delta: int = 1) -> tuple[Path, str]:
        self.index = (self.index + delta) % len(self.tracks)
        return self.current_track


def save_last_music_plan(plan: MusicPlan) -> None:
    try:
        LAST_MUSIC_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        # Keep up to 240 tracks centered around current index so episode 61+ is never truncated
        tracks_all = plan.tracks
        if len(tracks_all) > 240:
            start = max(0, min(plan.index - 20, len(tracks_all) - 240))
            sliced = tracks_all[start : start + 240]
            saved_idx = plan.index - start
        else:
            sliced = tracks_all
            saved_idx = plan.index % max(1, len(tracks_all))
        payload = {
            "mode": plan.mode,
            "index": saved_idx,
            "tracks": [[str(p), t] for p, t in sliced],
        }
        tmp = LAST_MUSIC_STATE_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        tmp.replace(LAST_MUSIC_STATE_PATH)
    except Exception as e:
        log.warning("save_last_music_plan failed: %s", e)


def load_last_music_plan() -> Optional[MusicPlan]:
    if not LAST_MUSIC_STATE_PATH.exists():
        return None
    try:
        data = json.loads(LAST_MUSIC_STATE_PATH.read_text(encoding="utf-8"))
        tracks: list[tuple[Path, str]] = []
        for item in data.get("tracks") or []:
            if isinstance(item, list) and len(item) == 2:
                p = Path(item[0])
                if p.exists():
                    tracks.append((p, str(item[1])))
        if not tracks:
            return None
        idx = int(data.get("index") or 0) % len(tracks)
        mode = str(data.get("mode") or "single")
        return MusicPlan(tracks=tracks, index=idx, mode=mode)
    except Exception as e:
        log.warning("load_last_music_plan failed: %s", e)
        return None


def _natural_sort_key(name: str) -> list[Any]:
    parts = re.split(r"(\d+)", name.lower())
    return [int(x) if x.isdigit() else x for x in parts]


def list_local_music(force: bool = False) -> list[str]:
    now = time.time()
    if not force and _scan_cache["files"] and (now - _scan_cache["ts"] < 60.0):
        return _scan_cache["files"]
    root = Path(MUSIC_DIR)
    if not root.exists():
        return []
    files: list[str] = []
    for p in root.rglob("*"):
        if p.is_file() and not p.name.startswith(".") and p.suffix.lower() in MUSIC_EXTS:
            files.append(str(p.relative_to(root)))
    files.sort(key=_natural_sort_key)
    _scan_cache["files"] = files
    _scan_cache["ts"] = now
    return files


def find_best_local_match(query: str, music_files: list[str]) -> Optional[str]:
    q_raw = re.sub(r"[《》〈〉「」【】\[\]()（）,，.。!！?？'\"`]+", " ", (query or "")).strip().lower()
    q = re.sub(r"\s+", " ", q_raw)
    if not q or q in ("random", "随便", "随机", "来首歌", "放首歌", "下一首"):
        return random.choice(music_files) if music_files else None

    wants_deriv = _has_derivative_keyword(q)
    q_core = re.sub(
        r"(的故事|故事|儿歌|歌曲|音乐|全集|专辑|放一首|放首|放一下|听一首|听一下|来一首|来首|一首|播放|循环|单曲循环|连播|列表)",
        " ",
        q,
    ).strip()
    q_core = re.sub(r"^(?:放|播|听)\s+", "", q_core).strip()
    q_split = re.sub(r"(第[一二三四五六七八九十0-9]+[季集])", r" \1 ", q_core or q)
    tokens = [t for t in re.split(r"[\s的之与和&/\-_·]+", q_split) if t]

    candidates: list[tuple[float, str]] = []
    for music_file in music_files:
        stem = os.path.splitext(os.path.basename(music_file))[0].strip().lower()
        rel_searchable = os.path.splitext(music_file)[0].replace("/", " ").strip().lower()
        if not stem:
            continue
        is_deriv = _has_derivative_keyword(stem)
        stem_compact = re.sub(r"[\s\-_·]+", "", stem)
        q_compact = re.sub(r"[\s\-_·]+", "", q_core or q)
        score = 0.0
        if stem == q or stem_compact == q_compact:
            score = 1.0
        elif len(tokens) >= 2 and all(t in rel_searchable for t in tokens):
            score = 0.95
        elif len(q) >= 2 and q in rel_searchable:
            score = 0.88
        elif q_core and len(q_core) >= 2 and q_core in rel_searchable:
            score = 0.84
        elif len(tokens) == 1 and len(tokens[0]) >= 2 and tokens[0] in rel_searchable:
            score = 0.82
        else:
            ratio = difflib.SequenceMatcher(None, q_compact, stem_compact).ratio()
            if ratio >= 0.74:
                score = ratio

        if score <= 0:
            continue
        if is_deriv and not wants_deriv:
            score -= 0.25
        if score >= 0.70:
            candidates.append((score, music_file))

    if not candidates:
        return None
    candidates.sort(key=lambda x: x[0], reverse=True)
    top_score = candidates[0][0]
    top_group = [f for sc, f in candidates if sc >= top_score - 0.02]
    if len(top_group) > 1 and (
        any(w in q for w in ("故事", "儿歌", "第一季", "第二季", "第三季", "全集"))
        or top_score < 0.96
    ):
        return random.choice(top_group)
    return top_group[0]


def _build_playlist_around(matched_rel: str, all_files: list[str], query: str) -> tuple[list[tuple[Path, str]], int, bool]:
    """Build an ordered album/series playlist (or shuffled local fallback). Returns (tracks, start_idx, is_series)."""
    root = Path(MUSIC_DIR)
    matched_path = root / matched_rel
    matched_stem = matched_path.stem
    is_series = False

    # 1. Check exact album/series prefix: "<Album Name> - <Track>"
    if " - " in matched_stem:
        prefix = matched_stem.split(" - ", 1)[0].strip()
        if len(prefix) >= 3:
            peers = [
                f for f in all_files
                if os.path.splitext(os.path.basename(f))[0].startswith(prefix + " - ")
            ]
            if len(peers) >= 3:
                peers.sort(key=lambda f: _natural_sort_key(os.path.basename(f)))
                tracks = [(root / f, Path(f).stem) for f in peers if (root / f).exists()]
                start_idx = 0
                for idx, (p, _) in enumerate(tracks):
                    if p == matched_path:
                        start_idx = idx
                        break
                is_series = True
                return tracks, start_idx, is_series

    # 2. Otherwise start with matched track + up to 25 related/shuffled local tracks so "下一首 / 列表连播" always works
    others = [f for f in all_files if f != matched_rel]
    q_clean = re.sub(r"(播放|放|一首|循环|单曲循环|连播|列表|随机|随便)", "", (query or "").lower()).strip()
    related = [f for f in others if q_clean and len(q_clean) >= 2 and q_clean in f.lower()]
    random.shuffle(related)
    rest = [f for f in others if f not in set(related)]
    random.shuffle(rest)
    picks = (related + rest)[:25]
    tracks = [(matched_path, matched_stem)] + [(root / f, Path(f).stem) for f in picks if (root / f).exists()]
    return tracks, 0, is_series


def _unescape(s: str) -> str:
    if not s:
        return ""
    out = html.unescape(s)
    if "&#" in out or "&amp;" in out:
        out = html.unescape(out)
    return out


def _get_data_attr(attrs: str, key: str) -> str:
    for pat in (rf'\bdata-{re.escape(key)}="([^"]*)"', rf"\bdata-{re.escape(key)}='([^']*)'"):
        m = re.search(pat, attrs)
        if m:
            return _unescape(m.group(1))
    return ""


def _parse_song_cards(page_html: str) -> list[dict[str, Any]]:
    songs: list[dict[str, Any]] = []
    for m in re.finditer(r"<li\b([^>]*\bsong-card\b[^>]*)>", page_html):
        attrs = m.group(1)
        sid = _get_data_attr(attrs, "id")
        source = _get_data_attr(attrs, "source")
        if not sid or not source:
            continue
        extra_raw = _get_data_attr(attrs, "extra")
        extra: dict[str, Any] = {}
        if extra_raw:
            try:
                parsed = json.loads(extra_raw)
                if isinstance(parsed, dict):
                    extra = parsed
            except Exception:
                pass
        try:
            dur = int(float(_get_data_attr(attrs, "duration") or 0))
        except ValueError:
            dur = 0
        songs.append(
            {
                "id": sid,
                "source": source,
                "name": _get_data_attr(attrs, "name") or "",
                "artist": _get_data_attr(attrs, "artist") or "",
                "album": _get_data_attr(attrs, "album") or "",
                "duration": dur,
                "extra": extra,
            }
        )
    return songs


def _sort_songs_by_relevance(songs: list[dict[str, Any]], keyword: str) -> list[dict[str, Any]]:
    kw_raw = re.sub(r"[《》〈〉「」【】\[\]()（）,，.。!！?？'\"`]+", " ", (keyword or "")).strip().lower()
    kw = re.sub(r"\s+", " ", kw_raw)
    if not kw or not songs:
        return []
    wants_deriv = _has_derivative_keyword(kw)
    tokens = [t for t in re.split(r"[\s的之与和&/\-_]+", kw) if len(t) >= 2]
    kw_compact = kw.replace(" ", "")

    def _score(s: dict[str, Any]) -> float:
        name = str(s.get("name") or "").strip().lower()
        artist = str(s.get("artist") or "").strip().lower()
        album = str(s.get("album") or "").strip().lower()
        source = str(s.get("source") or "").strip().lower()
        dur = int(s.get("duration") or 0)
        if not name:
            return -1000.0
        combined = f"{artist} {name}"
        name_compact = name.replace(" ", "")
        combined_compact = combined.replace(" ", "")
        score = 0.0
        kw_artist = bool(artist and len(artist) >= 2 and artist in kw)
        kw_name = bool(name and len(name) >= 2 and name in kw)
        # Require DISTINCT tokens to match artist vs title so "Baby Shark" doesn't double-score "BabyBus - Baby Song"
        artist_toks = {t for t in tokens if t in artist}
        name_toks = {t for t in tokens if t in name}
        distinct_both = bool(artist_toks and name_toks and (len(artist_toks | name_toks) >= 2))
        if (kw_artist and kw_name) or distinct_both:
            score = 1200.0
            if name == kw or combined_compact == kw_compact.replace("的", ""):
                score += 500.0
            elif kw_name:
                score += 300.0
        elif name == kw or name_compact == kw_compact or combined == kw:
            score = 1000.0
        elif kw in name or (len(kw_compact) >= 2 and kw_compact in name_compact):
            score = 500.0
        elif tokens and all(t in name for t in tokens):
            score = 450.0
        elif kw_name:
            score = 260.0
        elif name_toks:
            # Penalize partial English/multi-token misses so "Baby Shark" doesn't blindly accept "Baby"
            coverage = len(name_toks) / max(1, len(tokens))
            score = 240.0 * coverage
        elif kw_artist or artist_toks:
            score = 160.0
        else:
            # No meaningful title/artist match at all -> reject!
            return -500.0

        if not wants_deriv and _has_derivative_keyword(f"{name} {album} {artist}"):
            score -= 400.0
        if source == "bilibili" and not wants_deriv and not kw_artist:
            score -= 140.0
        if 0 < dur < 40:
            score -= 300.0
        elif dur >= 90:
            score += 40.0
        if not re.search(r"[(\（\[\【].*?[)\）\]\】]", name):
            score += 30.0
        score -= len(name) * 0.1
        return score

    scored = [(_score(s), s) for s in songs]
    # Enforce minimum relevance floor so unrelated tracks are never downloaded & played!
    relevant = [(sc, s) for sc, s in scored if sc >= 140.0]
    relevant.sort(key=lambda x: x[0], reverse=True)
    return [s for _, s in relevant]


def _build_download_url(song: dict[str, Any]) -> str:
    extra = song.get("extra") or {}
    parts = [
        f"id={quote(str(song['id']), safe='')}",
        f"source={quote(str(song['source']), safe='')}",
        f"name={quote(str(song.get('name') or ''), safe='')}",
        f"artist={quote(str(song.get('artist') or ''), safe='')}",
        f"album={quote(str(song.get('album') or ''), safe='')}",
    ]
    if extra:
        parts.append(f"extra={quote(json.dumps(extra, ensure_ascii=False), safe='')}")
    return f"{MUSIC_DL_BASE}/download?" + "&".join(parts)


def _safe_filename(name: str, artist: str) -> str:
    raw = f"{name} - {artist}" if artist else name
    clean = re.sub(r'[\\/:*?"<>|\r\n]+', " ", raw).strip()
    clean = re.sub(r"\s+", " ", clean)
    return (clean or "song")[:90]


def _is_valid_mp3(path: Path) -> bool:
    try:
        with path.open("rb") as f:
            head = f.read(16)
        return len(head) >= 4 and (head[:3] == b"ID3" or (head[0] == 0xFF and (head[1] & 0xE0) == 0xE0))
    except Exception:
        return False


def _transcode_to_mp3(src_path: Path, dst_path: Path) -> bool:
    try:
        res = subprocess.run(
            ["ffmpeg", "-v", "error", "-y", "-i", str(src_path), "-vn", "-c:a", "libmp3lame", "-b:a", "192k", str(dst_path)],
            capture_output=True,
            timeout=25,
        )
        return res.returncode == 0 and dst_path.exists() and dst_path.stat().st_size > 50_000
    except Exception:
        return False


async def search_and_download_online(query: str) -> Optional[str]:
    clean_q = re.sub(r"[《》〈〉「」【】\[\]()（）,，.。!！?？'\"`]+", " ", (query or "")).strip()
    if not MUSIC_DL_BASE or not clean_q or clean_q.lower() in ("random", "随便", "随机", "来首歌", "放首歌"):
        return None
    online_dir = Path(MUSIC_DIR) / "online"
    online_dir.mkdir(parents=True, exist_ok=True)
    params = [("q", clean_q), ("type", "song"), ("page", "1")] + [("sources", s) for s in MUSIC_DL_SOURCES]
    total_deadline = time.monotonic() + 20.0
    try:
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=True) as client:
            resp = await client.get(
                f"{MUSIC_DL_BASE}/search",
                params=params,
                headers={"X-Requested-With": "XMLHttpRequest"},
            )
            if resp.status_code != 200:
                return None
            songs = _sort_songs_by_relevance(_parse_song_cards(resp.text), clean_q)
            if not songs:
                log.info("Online search for %r had no relevant candidates", clean_q)
                return None
            for cand in songs[:4]:
                if time.monotonic() >= total_deadline:
                    log.warning("Online music download reached 20s deadline for %r", clean_q)
                    break
                dl_url = _build_download_url(cand)
                base_name = _safe_filename(cand.get("name") or clean_q, cand.get("artist") or "")
                final_mp3 = online_dir / f"{base_name}.mp3"
                if final_mp3.exists() and final_mp3.stat().st_size > 120_000:
                    return str(final_mp3.relative_to(MUSIC_DIR))
                tmp_raw = online_dir / f".tmp_{int(time.time()*1000)}_{random.randint(100,999)}.bin"
                tmp_mp3 = online_dir / f".tmp_{int(time.time()*1000)}_{random.randint(100,999)}.mp3"
                try:
                    rem = max(3.0, total_deadline - time.monotonic())
                    async with client.stream("GET", dl_url, timeout=min(12.0, rem)) as dresp:
                        if dresp.status_code != 200:
                            continue
                        ctype = (dresp.headers.get("content-type") or "").lower()
                        if "text/html" in ctype or "application/json" in ctype:
                            continue
                        written = 0
                        oversized = False
                        with tmp_raw.open("wb") as f:
                            async for chunk in dresp.aiter_bytes(chunk_size=65536):
                                if chunk:
                                    f.write(chunk)
                                    written += len(chunk)
                                    if written > 40 * 1024 * 1024:
                                        oversized = True
                                        break
                    if oversized or written < 120_000:
                        continue
                    if _is_valid_mp3(tmp_raw):
                        tmp_raw.replace(final_mp3)
                    else:
                        ok = await asyncio.to_thread(_transcode_to_mp3, tmp_raw, tmp_mp3)
                        if not ok:
                            continue
                        tmp_mp3.replace(final_mp3)
                    log.info("Online music downloaded: %s (%d KB, src=%s)", final_mp3.name, final_mp3.stat().st_size // 1024, cand.get("source"))
                    await asyncio.to_thread(list_local_music, True)
                    return str(final_mp3.relative_to(MUSIC_DIR))
                except Exception as e:
                    log.warning("Download candidate failed (%s): %s", cand.get("source"), e)
                finally:
                    for p in (tmp_raw, tmp_mp3):
                        try:
                            if p.exists():
                                p.unlink()
                        except Exception:
                            pass
    except Exception as e:
        log.warning("Online music search failed: %s", e)
    return None


async def resolve_music_plan(query: str, play_mode: str = "auto") -> Optional[MusicPlan]:
    """Resolve a song or series into a MusicPlan supporting single, loop_single, and playlist modes."""
    files = await asyncio.to_thread(list_local_music)
    rel = find_best_local_match(query, files)
    if not rel:
        log.info("Local miss for %r; trying go-music-dl...", query)
        rel = await search_and_download_online(query)
        if rel:
            files = await asyncio.to_thread(list_local_music, True)
    if not rel:
        return None
    full_path = Path(MUSIC_DIR) / rel
    if not full_path.exists():
        return None

    tracks, start_idx, is_series = _build_playlist_around(rel, files, query)
    q_low = (query or "").lower()
    if play_mode in ("single", "loop_single", "playlist"):
        mode = play_mode
    else:
        # Auto mode: series/collections/random default to continuous playlist; single pop song defaults to single
        if is_series or q_low in ("random", "随便", "随机") or any(h in q_low for h in SERIES_HINTS):
            mode = "playlist"
        else:
            mode = "single"

    return MusicPlan(tracks=tracks, index=start_idx, mode=mode)


async def stream_audio_file_pcm24(
    audio_path: Path,
    send_chunk: Callable[[bytes], Awaitable[None]],
    cancel_event: asyncio.Event,
) -> bool:
    """Decode audio_path via ffmpeg into paced 24kHz mono S16_LE PCM chunks. Returns True only on valid completion."""
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-v", "error", "-i", str(audio_path),
        "-vn", "-ac", "1", "-ar", "24000", "-f", "s16le", "pipe:1",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    bytes_per_sec = 24000 * 2
    chunk_size = 4800  # 100ms
    prebuffer_sec = 0.5
    sent_bytes = 0
    carry = b""
    t0 = time.monotonic()

    try:
        assert proc.stdout is not None
        while not cancel_event.is_set():
            read_task = asyncio.create_task(proc.stdout.read(chunk_size))
            cancel_task = asyncio.create_task(cancel_event.wait())
            done, pending = await asyncio.wait(
                {read_task, cancel_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for p in pending:
                p.cancel()
            if cancel_event.is_set() or cancel_task in done:
                return False
            chunk = read_task.result()
            if not chunk:
                rc = await proc.wait()
                return (not cancel_event.is_set()) and sent_bytes > 0 and rc == 0
            data = carry + chunk
            if len(data) % 2 == 1:
                carry = data[-1:]
                data = data[:-1]
            else:
                carry = b""
            if not data:
                continue
            await send_chunk(data)
            sent_bytes += len(data)
            audio_sec = sent_bytes / bytes_per_sec
            target_elapsed = audio_sec - prebuffer_sec
            if target_elapsed > 0:
                delay = target_elapsed - (time.monotonic() - t0)
                if delay > 0.01:
                    try:
                        await asyncio.wait_for(cancel_event.wait(), timeout=delay)
                        return False
                    except asyncio.TimeoutError:
                        pass
        return False
    finally:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await proc.wait()


async def _send_paced_silence(
    send_chunk: Callable[[bytes], Awaitable[None]],
    cancel_event: asyncio.Event,
    duration_sec: float = 0.5,
) -> bool:
    chunk = b"\x00" * 4800  # 100ms at 24kHz 16-bit mono
    steps = max(1, int(round(duration_sec / 0.1)))
    for _ in range(steps):
        if cancel_event.is_set():
            return False
        await send_chunk(chunk)
        try:
            await asyncio.wait_for(cancel_event.wait(), timeout=0.09)
            return False
        except asyncio.TimeoutError:
            pass
    return not cancel_event.is_set()


async def stream_music_plan_pcm24(
    plan: MusicPlan,
    send_chunk: Callable[[bytes], Awaitable[None]],
    cancel_event: asyncio.Event,
    on_track_start: Optional[Callable[[int, str], None]] = None,
) -> bool:
    """Stream a MusicPlan supporting single, loop_single, and continuous playlist modes."""
    started_at = time.monotonic()
    played_count = 0

    while not cancel_event.is_set():
        if played_count >= MAX_PLAYLIST_ITEMS or (time.monotonic() - started_at) >= MAX_CONTINUOUS_SECS:
            log.info("Music plan reached safety cap (played=%d)", played_count)
            return True

        track_path, track_title = plan.current_track
        if on_track_start:
            on_track_start(plan.index, track_title)
        await asyncio.to_thread(save_last_music_plan, plan)

        completed = await stream_audio_file_pcm24(track_path, send_chunk, cancel_event)
        if not completed or cancel_event.is_set():
            return False

        played_count += 1
        if plan.mode == "single":
            return True
        elif plan.mode == "loop_single":
            log.info("Looping track #%d: %s", played_count + 1, track_title)
            if not await _send_paced_silence(send_chunk, cancel_event, 0.5):
                return False
        elif plan.mode == "playlist":
            next_path, next_title = plan.advance(1)
            log.info("Playlist advancing -> [%d/%d] %s", plan.index + 1, len(plan.tracks), next_title)
            if not await _send_paced_silence(send_chunk, cancel_event, 0.5):
                return False
        else:
            return True
    return False
