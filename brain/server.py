import array
import asyncio
import base64
import collections
import datetime
import json
import logging
import math
import os
import re
import sys
import time
import uuid
from typing import Any, Optional

import websockets
from websockets.asyncio.server import ServerConnection, serve
from websockets.datastructures import Headers
from websockets.http11 import Response

from db import (
    AgentContext,
    load_agent_context,
    load_voiceprints,
    save_chat_record,
    upsert_device,
)
from cascade import (
    CASCADE_ASR_MODEL,
    CASCADE_LLM_MODEL,
    CASCADE_TTS_MODEL,
    CASCADE_TTS_VOICE,
    StreamingASRSession,
    StreamingTTSSession,
    clean_speech_text,
    convert_tools_to_openai,
    resolve_cascade_tts_spec,
    stream_llm_turn,
)
from greetings import GreetingCache, REALTIME_MODEL, REALTIME_URL
from vad import SileroVadDetector, pcm16_rms
from memory import family_memory
from memory_store import long_term_memory
from music import (
    MusicPlan,
    load_last_music_plan,
    resolve_music_plan,
    save_last_music_plan,
    stream_music_plan_pcm24,
)
from runtime_state import speaker_registry
from narwal import narwal_hub
from tools import TOOL_SCHEMAS, execute_tool, get_morning_weather_hint
from tvbox import tvbox_hub
from tvbox_web import start_tvbox_admin_server
from voiceprint import (
    WAKEUP_VP_THRESHOLD,
    append_speaker_sample,
    delete_speaker_voiceprint,
    identify_speaker,
    identify_speaker_detailed,
    register_speaker_voiceprint,
)

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
log = logging.getLogger("realtime.server")
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpx2").setLevel(logging.WARNING)

LISTEN_HOST = os.environ.get("LISTEN_HOST", "0.0.0.0")
LISTEN_PORT = int(os.environ.get("LISTEN_PORT", "8006"))
REALTIME_TOKEN = os.environ.get("REALTIME_TOKEN", "").strip()
BRAIN_MODE = os.environ.get("BRAIN_MODE", "cascade").strip().lower()
if BRAIN_MODE not in ("cascade", "realtime"):
    BRAIN_MODE = "cascade"
VOICE_NAME = os.environ.get("QWEN_REALTIME_VOICE", "Tina").strip() or "Tina"
ACTIVE_VOICE_NAME = CASCADE_TTS_VOICE if BRAIN_MODE == "cascade" else VOICE_NAME
ACTIVE_MODEL_NAME = (
    f"cascade:{CASCADE_ASR_MODEL}+deepseek/{CASCADE_LLM_MODEL}+{CASCADE_TTS_MODEL}"
    if BRAIN_MODE == "cascade"
    else REALTIME_MODEL
)
USE_LOCAL_VAD = os.environ.get("USE_LOCAL_VAD", "1").strip().lower() not in ("0", "false", "no")
VAD_THRESHOLD = float(os.environ.get("VAD_THRESHOLD", "0.5"))
VAD_SILENCE_MS = int(os.environ.get("VAD_SILENCE_MS", "850"))
LOCAL_VAD_PRE_ROLL_BYTES = 16000 * 2 * 600 // 1000  # 600ms pre-speech ring buffer
LOCAL_VAD_LEAD_SILENCE = b"\x00" * (16000 * 2 * 160 // 1000)  # 160ms clean digital silence
LOCAL_VAD_TRAIL_SILENCE = b"\x00" * (16000 * 2 * 200 // 1000)  # 200ms trailing silence on early audio_end
DEFAULT_DEVICE_ID = os.environ.get("DEFAULT_DEVICE_ID", "02:00:00:00:00:01")
UNKNOWN_ASK_COOLDOWN_SECS = int(os.environ.get("UNKNOWN_ASK_COOLDOWN_SECS", "600"))
OPENAI_TOOLS = convert_tools_to_openai(TOOL_SCHEMAS)

greeting_cache = (
    GreetingCache(CASCADE_TTS_VOICE, backend="cascade", tts_model=CASCADE_TTS_MODEL)
    if BRAIN_MODE == "cascade"
    else GreetingCache(VOICE_NAME, backend="realtime")
)


async def sync_active_cascade_voice(ctx: AgentContext) -> tuple[str, str]:
    """Sync live TTS voice + GreetingCache from DB voice_name (supports hot-switching via Web Console)."""
    global ACTIVE_VOICE_NAME, ACTIVE_MODEL_NAME
    if BRAIN_MODE != "cascade":
        return (REALTIME_MODEL, VOICE_NAME)
    _, tts_model, tts_voice = resolve_cascade_tts_spec(ctx.voice_name)
    ACTIVE_VOICE_NAME = tts_voice
    ACTIVE_MODEL_NAME = f"cascade:{CASCADE_ASR_MODEL}+deepseek/{CASCADE_LLM_MODEL}+{tts_model}"
    await greeting_cache.switch_voice(
        tts_voice,
        ctx.dashscope_api_key,
        tts_model=tts_model,
        member_names=[vp.name for vp in ctx.voiceprints],
    )
    return (tts_model, tts_voice)


def _pcm16_rms(chunk: bytes) -> float:
    """Fast stdlib RMS for 16-bit little-endian mono PCM."""
    n = len(chunk) // 2
    if n <= 0:
        return 0.0
    samples = array.array("h")
    samples.frombytes(chunk[: n * 2])
    if sys.byteorder != "little":
        samples.byteswap()
    total = sum(s * s for s in samples)
    return math.sqrt(total / n)


def _build_instructions(ctx: AgentContext, extra_note: str = "") -> str:
    now = datetime.datetime.now()
    weekdays = ["星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日"]
    parts = [ctx.system_prompt.strip()]
    parts.append(
        f"[当前实时时间] {now.strftime('%Y年%m月%d日 %H:%M')} {weekdays[now.weekday()]}（本地时间）。"
    )
    mem_data = family_memory.load(ctx.summary_memory)
    shared = str(mem_data.get("shared_notes") or ctx.summary_memory or "").strip()
    if shared:
        parts.append(f"[家庭共享记忆]\n{shared}")
    ltm_block = long_term_memory.get_pinned_prompt_block(limit=8)
    if ltm_block:
        parts.append(ltm_block)
    if ctx.voiceprints:
        names = "、".join(
            f"{vp.name}({vp.introduce})" if vp.introduce else vp.name
            for vp in ctx.voiceprints
        )
        parts.append(f"[已登记 3D-Speaker 声纹家庭成员] {names}")
    tv_summary = tvbox_hub.prompt_summary()
    if tv_summary:
        parts.append(f"[客厅电视状态] {tv_summary}")
    vac_summary = narwal_hub.prompt_summary()
    if vac_summary:
        parts.append(f"[云鲸扫地机状态] {vac_summary}")
    parts.append(
        "[核心能力规则]\n"
        "- 声纹识人与录入铁律：只有下方系统明确给出 [当前说话人声纹已确认：XXX] 时才算认出对方；若出现 [必须执行的打招呼规则]，回复的第一句话必须先亲切叫出对方名字主动打招呼！若下方为 [当前说话人声纹未识别]，严禁根据家庭共享记忆瞎猜对方是谁！只有当用户明确要求「记住我的声音/录声纹/查看记住谁了/删除声纹」或在你刚问过「你是家里哪位」后回答「我是XX」时，才能调用 enroll_voiceprint 工具（本人说用 use_next_turn=false；转述让下一个人来说用 use_next_turn=true），严禁在普通闲聊或听不清的杂音中擅自录声纹！\n"
        "- 音箱自身 vs 客厅电视严格区分：控制小爱音箱音乐/音箱音量时调用 play_music / control_speaker；凡是提到「电视/客厅电视/频道/央视/卫视/剧/电影/动画片/换台/电视声音/电视音量/投屏/关电视」或当前客厅电视正在播放且用户说「声音大一点/小一点/静音/暂停/继续/快进/下一集」时，必须调用 play_tv 或 control_tv 工具，严禁调用 play_music！\n"
        "- 云鲸扫地机器人控制：凡是用户提到「云鲸/扫地机/扫地机器人/扫地/拖地/打扫/清扫/鲸灵托管/回充/回基站/洗拖布/烘干/找扫地机/扫地机电量/耗材」时，必须调用 control_vacuum 工具；支持指定具体房间（如「去扫一下客厅和餐厅」）和模式（鲸灵托管/单扫/单拖/扫拖同时/先扫后拖），严禁只嘴上答应不调工具！\n"
        "- 投放设备不明确时先反问：如果用户只说「播放XX / 放一下XX」，既没说「电视/看/频道/电影/电视剧/动画片」，也没说「音箱/听/歌/儿歌/故事/音乐」，请先简短亲切地反问一句「请问是在电视上放，还是在音箱里放呀？」，等用户回答后再调用对应工具！\n"
        "- 严禁擅自放歌：除非用户明确说出想听歌/儿歌/故事或具体歌名，绝不能因为家庭记忆里写着喜欢周杰伦/贝乐虎，就在听到模糊短句、杂音或电视指令时擅自调用 play_music！\n"
        "- 实时信息必须调用工具：查询天气（get_weather）、农历/节气/节日（get_date_lunar）、火车票（query_trains）、新闻（search_news）、地点/路线（search_place_or_route）时必须先调用对应工具获取实时数据，严禁凭空编造气温、天气或车次！\n"
        "- 长期记忆读写：凡是用户说「记住/记一下/别忘了/帮我记着/删掉XX记忆/忘掉XX」时，必须调用 save_memory 工具写入或遗忘；问及过去发生过的事、家庭约定或物品位置时调用 recall_memory。\n"
        "- 铁律：严禁在没有实际调用工具的情况下口头声称「已经调大音量」「已经切到CCTV-1」「已经开始播放」「这就给你播XX」「已记下」——必须先调用对应工具，拿到返回结果后再简短确认；如果用户只说了「电视播放」没说看什么，请反问想看什么，绝不要瞎猜并不调工具假装已播。\n"
        "- 防误触发：如果听到的内容断断续续、毫无逻辑、明显是电视里的台词或环境背景杂音，或家人在互相聊天而非对你说话，或用户说「没人叫你/没叫你/没事了/别说话」，直接调用 end_conversation 静默结束对话。\n"
        "- 简洁收尾铁律：完成天气、日期时间、百科、车次、路线或设备控制等回答后，直接简洁给出结果即可，严禁在末尾加多余的反问句（如「还有什么需要帮忙吗？」「你觉得怎么样？」「在修什么呀？」）。\n"
        "- 语音播报自然温暖、有情绪起伏、简洁口语化，严禁输出任何星号/井号/列表/括号动作。"
    )
    if extra_note:
        parts.append(extra_note)
    return "\n\n".join(parts)


class DeviceSession:
    def __init__(self, ws: ServerConnection, device_id: str):
        self.ws = ws
        self.device_id = device_id or DEFAULT_DEVICE_ID
        self.session_id = uuid.uuid4().hex[:24]
        self.ctx: AgentContext = load_agent_context(self.device_id)
        self.send_lock = asyncio.Lock()

        self.qwen_ws: Optional[Any] = None
        self.qwen_reader_task: Optional[asyncio.Task] = None
        self.qwen_ready = asyncio.Event()
        self.qwen_lock = asyncio.Lock()

        self.current_turn_id: int = 0
        self.turn_active: bool = False
        self.turn_activation: str = "wakeup"
        self.turn_pcm = bytearray()
        self.turn_speech_started: bool = False
        self.turn_committed: bool = False
        self.turn_buffer_committed: bool = False
        # Brain-side adaptive RMS VAD state (eliminates Qwen server_vad front/back clipping!)
        self.vad_noise_floor: float = 140.0
        self.vad_pre_roll: collections.deque[bytes] = collections.deque()
        self.vad_pre_roll_bytes: int = 0
        self.vad_speech_chunks: int = 0
        self.vad_speech_bytes: int = 0
        self.vad_silence_bytes: int = 0
        self.vad_peak_rms: float = 0.0
        # Cascade mode state (Silero VAD ONNX + Fun-ASR + Qwen/DeepSeek LLM + CosyVoice TTS)
        self.silero_vad: Optional[SileroVadDetector] = None
        self.cascade_asr: Optional[StreamingASRSession] = None
        self.cascade_turn_task: Optional[asyncio.Task] = None
        self.cascade_cancel_ev: Optional[asyncio.Event] = None
        self.cascade_messages: list[dict[str, Any]] = []
        self.response_in_flight: bool = False
        self.active_response_kind: str = "speech"  # "speech" | "greeting"
        self.audio_started_for_resp: bool = False
        self.resp_had_tool_call: bool = False
        self.turn_called_tv_tool: bool = False
        self.turn_called_music_tool: bool = False
        self.turn_called_vacuum_tool: bool = False
        self.turn_allow_followup: bool = False
        self.turn_completed_tool: bool = False
        self.followup_turn_count: int = 0
        self.last_vacuum_turn_ts: float = 0.0
        self.consecutive_noise_turns: int = 0
        self.turn_asr_ready = asyncio.Event()
        self.turn_user_text: str = ""
        self.resp_transcript: list[str] = []

        self.last_user_pcm: bytes = b""
        self.last_wakeup_pcm: bytes = b""
        self.last_wakeup_pcm_ts: float = 0.0
        self.last_wakeup_turn_id: int = -1
        self.last_wakeup_pcm_used: bool = False
        self.current_speaker_name: str = ""
        self.announced_speaker_name: str = ""
        self.last_speaker_confirmed_ts: float = 0.0
        self.unknown_speaker_prompted: bool = False
        self.last_unknown_prompt_ts: float = 0.0
        self.reinforced_wakeup_this_session: bool = False
        self._session_updated_ev = asyncio.Event()
        self.should_end: bool = False

        # Voice-based next-turn voiceprint enrollment state
        self.pending_voiceprint: Optional[dict[str, Any]] = None
        # Pending TV vs speaker clarification recovery state
        self.pending_clarify_play: Optional[dict[str, Any]] = None

        # Music playback state (last_music_plan survives abort/wakeups!)
        self.pending_music_plan: Optional[MusicPlan] = None
        self.last_music_plan: Optional[MusicPlan] = load_last_music_plan()
        self.music_task: Optional[asyncio.Task] = None
        self.music_cancel: Optional[asyncio.Event] = None
        self.active_tool_tasks: set[asyncio.Task] = set()

        # Per-session structured transcript & played songs for memory engine
        self.speaker_turns: list[tuple[str, str, str]] = []
        self.played_songs: list[tuple[str, str]] = []
        self.last_activity = time.monotonic()

    async def send_json(self, obj: dict[str, Any]) -> None:
        async with self.send_lock:
            await self.ws.send(json.dumps(obj, ensure_ascii=False))

    async def send_bytes(self, data: bytes) -> None:
        async with self.send_lock:
            await self.ws.send(data)

    async def stop_music(self) -> None:
        self.pending_music_plan = None
        task = self.music_task
        cancel_ev = self.music_cancel
        self.music_task = None
        self.music_cancel = None
        if cancel_ev is not None:
            cancel_ev.set()
        if task is not None and not task.done():
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=2.0)
            except Exception:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    def _cancel_tool_tasks(self) -> None:
        for t in list(self.active_tool_tasks):
            if not t.done():
                t.cancel()
        self.active_tool_tasks.clear()

    def _cancel_cascade_turn(self) -> None:
        if self.cascade_cancel_ev is not None:
            self.cascade_cancel_ev.set()
            self.cascade_cancel_ev = None
        if self.cascade_asr is not None:
            self.cascade_asr.cancel()
            self.cascade_asr = None
        if self.cascade_turn_task is not None and not self.cascade_turn_task.done():
            if self.cascade_turn_task is not asyncio.current_task():
                self.cascade_turn_task.cancel()
        self.cascade_turn_task = None

    async def ensure_silero_vad(self) -> SileroVadDetector:
        if self.silero_vad is None:
            self.silero_vad = await asyncio.to_thread(SileroVadDetector, silence_ms=750)
            log.info(
                "Silero VAD initialized for device=%s (neural=%s)",
                self.device_id, self.silero_vad.uses_neural,
            )
        return self.silero_vad

    async def close_upstream(self, save_memory: bool = True, expected_ws: Optional[Any] = None) -> None:
        async with self.qwen_lock:
            if expected_ws is not None and self.qwen_ws is not expected_ws:
                return
            self._cancel_tool_tasks()
            self._cancel_cascade_turn()
            self.cascade_messages.clear()
            self.pending_voiceprint = None
            self.pending_clarify_play = None
            self.current_speaker_name = ""
            self.announced_speaker_name = ""
            self.last_speaker_confirmed_ts = 0.0
            self.unknown_speaker_prompted = False
            self.reinforced_wakeup_this_session = False
            if self.qwen_reader_task and not self.qwen_reader_task.done():
                if self.qwen_reader_task is not asyncio.current_task():
                    self.qwen_reader_task.cancel()
                    try:
                        await self.qwen_reader_task
                    except BaseException:
                        pass
            self.qwen_reader_task = None
            if self.qwen_ws is not None:
                try:
                    await self.qwen_ws.close()
                except Exception:
                    pass
                self.qwen_ws = None
            self.qwen_ready.clear()
            self.response_in_flight = False

        if save_memory and (len(self.speaker_turns) >= 2 or self.played_songs):
            turns_copy = list(self.speaker_turns)
            songs_copy = list(self.played_songs)
            ctx_copy = self.ctx
            self.speaker_turns.clear()
            self.played_songs.clear()
            asyncio.create_task(family_memory.update_after_session(ctx_copy, turns_copy, songs_copy))

    def refresh_voiceprints(self) -> None:
        """Immediately reload voiceprints from DB (called after Web Console edit/delete)."""
        try:
            fresh = load_agent_context(self.device_id)
        except Exception as e:
            log.warning("refresh_voiceprints load failed: %s", e)
            return
        self.ctx.voiceprints = fresh.voiceprints
        if self.current_speaker_id:
            match = next((v for v in fresh.voiceprints if v.id == self.current_speaker_id), None)
            if match is None:
                self.current_speaker_id = ""
                self.current_speaker_name = ""
                self.current_speaker_intro = ""
                self.speaker_confirmed_at = 0.0
            else:
                self.current_speaker_name = match.source_name
                self.current_speaker_intro = match.introduce
        log.info("Live voiceprints reloaded for device=%s (vps=%d)", self.device_id, len(self.ctx.voiceprints))

    async def ensure_upstream(self) -> bool:
        if self.qwen_ws is not None and self.qwen_ready.is_set():
            return True
        async with self.qwen_lock:
            if self.qwen_ws is not None and self.qwen_ready.is_set():
                return True
            self.session_id = uuid.uuid4().hex[:24]
            self.qwen_ready.clear()
            self._session_updated_ev.clear()
            try:
                self.ctx = await asyncio.to_thread(load_agent_context, self.device_id)
            except Exception as e:
                log.warning("Reload agent context failed, using cached: %s", e)
            if not self.ctx.dashscope_api_key:
                log.error("Missing DashScope API key in DB/env!")
                return False

            self.pending_voiceprint = None
            headers = {"Authorization": f"Bearer {self.ctx.dashscope_api_key}"}
            t0 = time.monotonic()
            try:
                ws = await websockets.connect(
                    REALTIME_URL,
                    additional_headers=headers,
                    open_timeout=10,
                    ping_interval=20,
                    ping_timeout=20,
                    max_size=8 * 1024 * 1024,
                )
                created = json.loads(await asyncio.wait_for(ws.recv(), timeout=8))
                log.info(
                    "Qwen upstream connected (%.0fms) sess=%s",
                    (time.monotonic() - t0) * 1000,
                    (created.get("session") or {}).get("id"),
                )
                turn_detection_cfg: Any = (
                    None
                    if USE_LOCAL_VAD
                    else {
                        "type": "server_vad",
                        "threshold": VAD_THRESHOLD,
                        "prefix_padding_ms": 300,
                        "silence_duration_ms": VAD_SILENCE_MS,
                        "create_response": False,
                    }
                )
                await ws.send(json.dumps({
                    "type": "session.update",
                    "session": {
                        "modalities": ["text", "audio"],
                        "voice": VOICE_NAME,
                        "instructions": _build_instructions(self.ctx),
                        "input_audio_format": "pcm16",
                        "output_audio_format": "pcm24",
                        "turn_detection": turn_detection_cfg,
                        "tools": TOOL_SCHEMAS,
                    },
                }))
                upd = json.loads(await asyncio.wait_for(ws.recv(), timeout=8))
                if upd.get("type") == "error":
                    log.error("Qwen session.update error: %s", upd)
                    await ws.close()
                    return False
                self.qwen_ws = ws
                self.qwen_ready.set()
                self.qwen_reader_task = asyncio.create_task(self._qwen_read_loop(ws))
                log.info(
                    "Qwen session ready (%.0fms) voice=%s tools=%d vps=%d",
                    (time.monotonic() - t0) * 1000,
                    VOICE_NAME,
                    len(TOOL_SCHEMAS),
                    len(self.ctx.voiceprints),
                )
                return True
            except Exception as e:
                log.error("Failed to connect Qwen upstream: %s", e)
                return False

    async def _update_qwen_note(self, note: str) -> None:
        if self.qwen_ws is None:
            return
        try:
            self._session_updated_ev.clear()
            await self.qwen_ws.send(json.dumps({
                "type": "session.update",
                "session": {"instructions": _build_instructions(self.ctx, note)},
            }))
            try:
                await asyncio.wait_for(self._session_updated_ev.wait(), timeout=0.35)
            except asyncio.TimeoutError:
                pass
        except Exception as e:
            log.warning("session.update note failed: %s", e)

    async def _trigger_turn_response(self) -> None:
        if self.qwen_ws is None or self.response_in_flight:
            return
        self.response_in_flight = True
        self.active_response_kind = "speech"
        self.audio_started_for_resp = False
        self.resp_had_tool_call = False
        self.turn_called_tv_tool = False
        self.turn_called_music_tool = False
        self.turn_called_vacuum_tool = False
        # Do NOT wipe turn_user_text / turn_asr_ready here — already reset in handle_turn_start (avoids racing early ASR!)
        self.resp_transcript = []
        self.last_user_pcm = bytes(self.turn_pcm)

        # Case 1: Pending next-turn voiceprint enrollment
        if self.pending_voiceprint is not None:
            pv = self.pending_voiceprint
            ok, msg, entry = await register_speaker_voiceprint(
                self.ctx.agent_id,
                pv["name"],
                pv["introduce"],
                self.last_user_pcm,
                replace_existing=True,
            )
            if ok and entry is not None:
                self.pending_voiceprint = None
                self.ctx.voiceprints = await asyncio.to_thread(load_voiceprints, self.ctx.agent_id)
                family_memory.ensure_member(entry.name, entry.introduce)
                family_memory.mark_seen(entry.name)
                self.current_speaker_name = entry.name
                self.announced_speaker_name = entry.name
                self.last_speaker_confirmed_ts = time.monotonic()
                self.unknown_speaker_prompted = False
                # Background synthesize personalized 10ms short greetings for this member
                asyncio.create_task(
                    greeting_cache.ensure_member_greetings(entry.name, self.ctx.dashscope_api_key)
                )
                note = (
                    f"[系统通知：刚刚已经用 3D-Speaker 成功录入了「{entry.name}」的声纹！]"
                    f"请自然回应「{entry.name}」刚刚说的话，并开心亲切地叫一声「{entry.name}」告诉他已经记住他的声音啦。"
                )
                await self._update_qwen_note(note)
            else:
                pv["retries"] = int(pv.get("retries", 1)) - 1
                if pv["retries"] <= 0:
                    self.pending_voiceprint = None
                    await self._update_qwen_note(
                        f"[系统通知：未能录入「{pv['name']}」的声纹（{msg}）。请温柔提醒下次大声完整说一句 2 秒以上的话再录。]"
                    )
                else:
                    await self._update_qwen_note(
                        f"[系统提示：刚才采集「{pv['name']}」的声音太短还没录上（{msg}），请温柔再哄「{pv['name']}」多说一句 2 秒以上完整的话，下一句系统会继续自动录入。]"
                    )

        # Case 2: Standard 36ms 3D-Speaker voiceprint identification + unknown-speaker handling + Turn-1 greeting
        elif len(self.last_user_pcm) >= 12800:
            now_m = time.monotonic()
            fresh_wakeup = (
                bool(self.last_wakeup_pcm)
                and (now_m - self.last_wakeup_pcm_ts) <= 12.0
                and not self.last_wakeup_pcm_used
            )
            vp = None
            top_raw_score = 0.0
            if self.ctx.voiceprints:
                try:
                    # On short Turn-1 One-Shot, combine same-turn wakeup + speech PCM for higher accuracy
                    probe_pcm = self.last_user_pcm
                    if (
                        self.turn_activation == "wakeup"
                        and fresh_wakeup
                        and len(self.last_wakeup_pcm) >= 12800
                        and len(self.last_user_pcm) < 64000
                    ):
                        probe_pcm = self.last_wakeup_pcm + self.last_user_pcm

                    vp, top_raw_score = await asyncio.wait_for(
                        identify_speaker_detailed(probe_pcm, self.ctx.voiceprints),
                        timeout=0.45,
                    )
                except Exception as e:
                    log.warning("Voiceprint pre-response check skipped: %s", e)

            if vp is not None:
                entry, score = vp
                family_memory.mark_seen(entry.name)

                # Self-evolving voiceprint: ONLY reinforce with fresh wakeup PCM when server verifies enroll-consistency + cross-speaker separation!
                if (
                    score >= 0.48
                    and fresh_wakeup
                    and len(self.last_wakeup_pcm) >= 16000
                    and (self.turn_activation == "wakeup" or (self.last_wakeup_turn_id >= 0 and self.current_turn_id <= self.last_wakeup_turn_id + 1))
                    and not self.reinforced_wakeup_this_session
                ):
                    self.reinforced_wakeup_this_session = True
                    asyncio.create_task(
                        append_speaker_sample(
                            entry.id,
                            self.last_wakeup_pcm,
                            tag="wakeup",
                            min_consistency=0.38,
                        )
                    )

                need_address = self.announced_speaker_name != entry.name
                changed = self.current_speaker_name != entry.name
                self.current_speaker_name = entry.name
                self.last_speaker_confirmed_ts = now_m
                self.unknown_speaker_prompted = False
                if need_address:
                    self.announced_speaker_name = entry.name

                if need_address or changed:
                    note = family_memory.build_member_context(
                        entry.name, entry.introduce, need_address_name=need_address
                    )
                    await self._update_qwen_note(note)
                    log.info(
                        "Speaker confirmed: %s (score=%.3f address=%s)",
                        entry.name, score, need_address,
                    )
                else:
                    note = family_memory.build_member_context(
                        entry.name, entry.introduce, need_address_name=False
                    )
                    await self._update_qwen_note(note)
            else:
                # Unrecognized utterance: keep confirmed speaker on borderline dips (0.22~0.41) or short commands,
                # ONLY clear if clearly a different person (score < 0.22 on >=2.5s incl. trailing silence) or quiet > 60s!
                recently_confirmed = (
                    bool(self.current_speaker_name)
                    and (now_m - self.last_speaker_confirmed_ts) <= 60.0
                )
                clearly_different = (len(self.last_user_pcm) >= 80000 and top_raw_score < 0.22)
                should_clear = (
                    (not recently_confirmed)
                    or (self.turn_activation == "wakeup" and top_raw_score < 0.26)
                    or clearly_different
                )
                if should_clear:
                    if self.current_speaker_name:
                        log.info(
                            "Cleared stale speaker %s (top_score=%.3f len=%dB activation=%s)",
                            self.current_speaker_name, top_raw_score, len(self.last_user_pcm), self.turn_activation,
                        )
                    self.current_speaker_name = ""
                    self.announced_speaker_name = ""

                if not self.current_speaker_name:
                    already_asked = self.unknown_speaker_prompted
                    # Only proactively ask identity when genuinely unrecognized (no voiceprints OR score < 0.26)
                    truly_unknown = (not self.ctx.voiceprints) or (top_raw_score < 0.26)
                    should_ask = (
                        (not already_asked)
                        and truly_unknown
                        and (len(self.last_user_pcm) >= 25600)
                        and ((now_m - self.last_unknown_prompt_ts) >= UNKNOWN_ASK_COOLDOWN_SECS)
                    )
                    if should_ask:
                        self.unknown_speaker_prompted = True
                        self.last_unknown_prompt_ts = now_m
                    note = family_memory.build_unknown_speaker_context(
                        should_ask_identity=should_ask,
                        already_asked=already_asked,
                        has_enrolled_members=bool(self.ctx.voiceprints),
                    )
                    await self._update_qwen_note(note)

            self.last_wakeup_pcm_used = True

        try:
            await self.qwen_ws.send(json.dumps({"type": "response.create"}))
        except Exception as e:
            log.warning("Failed to send response.create: %s", e)
            self.response_in_flight = False

    async def _handle_voiceprint_tool(
        self, action: str, speaker_name: str, introduce: str, use_next_turn: bool
    ) -> str:
        if action == "list":
            vps = await asyncio.to_thread(load_voiceprints, self.ctx.agent_id)
            self.ctx.voiceprints = vps
            if not vps:
                return "目前声纹库里还没有录入任何家庭成员的声音，随时可以对我说「我是XX，记住我的声音」来录入。"
            names = "、".join(f"{v.name}" for v in vps)
            return f"目前已经记住声音的家庭成员有：{names}（共 {len(vps)} 位）。"

        if action == "delete":
            ok, msg = await delete_speaker_voiceprint(self.ctx.agent_id, speaker_name)
            if ok:
                self.ctx.voiceprints = await asyncio.to_thread(load_voiceprints, self.ctx.agent_id)
                greeting_cache.delete_member_greetings(speaker_name)
                if self.current_speaker_name == speaker_name.strip():
                    self.current_speaker_name = ""
                    self.announced_speaker_name = ""
            return msg

        # Default: action == "enroll"
        name = speaker_name.strip()
        if not name:
            return "请先问清楚要记住谁的声纹。"

        if use_next_turn or len(self.last_user_pcm) < 19200:
            self.pending_voiceprint = {"name": name, "introduce": introduce, "retries": 2}
            log.info(
                "Armed next-turn voiceprint enrollment for speaker=%s (use_next=%s pcm=%dB)",
                name, use_next_turn, len(self.last_user_pcm),
            )
            return json.dumps(
                {
                    "ok": True,
                    "status": "armed_next_turn",
                    "speaker_name": name,
                    "instruction": f"已开启下一句声纹采集。请温柔引导「{name}」对着音箱清晰说一句 2 秒以上的话（比如打个招呼或说说喜欢什么），下一句说完系统就会自动把声纹永久存下来。",
                },
                ensure_ascii=False,
            )

        # Only attach extra_wakeup_pcm if it came from THIS immediate wakeup (<= 20s and turn_id <= wakeup+1)
        # AND voiceprint server will still enforce speaker consistency (>= 0.36)
        same_turn_wakeup = (
            self.last_wakeup_pcm
            if (
                self.last_wakeup_pcm
                and (time.monotonic() - self.last_wakeup_pcm_ts) <= 20.0
                and (
                    self.turn_activation == "wakeup"
                    or (self.last_wakeup_turn_id >= 0 and self.current_turn_id <= self.last_wakeup_turn_id + 1)
                )
            )
            else b""
        )
        ok, msg, entry = await register_speaker_voiceprint(
            self.ctx.agent_id,
            name,
            introduce,
            self.last_user_pcm,
            extra_wakeup_pcm=same_turn_wakeup,
            replace_existing=True,
        )
        if ok and entry is not None:
            self.ctx.voiceprints = await asyncio.to_thread(load_voiceprints, self.ctx.agent_id)
            family_memory.ensure_member(entry.name, entry.introduce)
            family_memory.mark_seen(entry.name)
            self.current_speaker_name = entry.name
            self.announced_speaker_name = entry.name
            self.last_speaker_confirmed_ts = time.monotonic()
            self.unknown_speaker_prompted = False
            asyncio.create_task(
                greeting_cache.ensure_member_greetings(entry.name, self.ctx.dashscope_api_key)
            )
            return json.dumps(
                {
                    "ok": True,
                    "status": "enrolled",
                    "speaker_name": entry.name,
                    "message": msg,
                    "instruction": f"已经成功用 3D-Speaker 录入「{entry.name}」的声纹并同步到后台！请开心简短地叫一声「{entry.name}」告诉对方已经记住声音了。",
                },
                ensure_ascii=False,
            )

        self.pending_voiceprint = {"name": name, "introduce": introduce, "retries": 2}
        return json.dumps(
            {
                "ok": False,
                "status": "retry_next_turn",
                "reason": msg,
                "instruction": f"刚才这句话太短或不够清晰（{msg}），已自动准备好用下一句话补录。请温柔请「{name}」再对着音箱说一句 2 秒以上完整的话。",
            },
            ensure_ascii=False,
        )

    async def _handle_music_control_tool(self, action: str) -> str:
        plan = self.last_music_plan or load_last_music_plan()
        if plan is None or not plan.tracks:
            if action in ("next_track", "play_playlist"):
                plan = await resolve_music_plan("random", play_mode="playlist")
            if plan is None:
                return "当前还没有最近播放的歌曲，请先告诉我要放什么歌或故事。"

        new_plan = MusicPlan(tracks=list(plan.tracks), index=plan.index, mode=plan.mode)
        if action == "loop_single":
            new_plan.mode = "loop_single"
            _, title = new_plan.current_track
            self.pending_music_plan = new_plan
            self.last_music_plan = new_plan
            return json.dumps(
                {
                    "ok": True,
                    "action": "loop_single",
                    "title": title,
                    "instruction": f"已设置为单曲循环《{title}》，马上就会开始循环播放。请用简短亲切的一句话告诉用户。",
                },
                ensure_ascii=False,
            )
        elif action == "play_playlist":
            new_plan.mode = "playlist"
            _, title = new_plan.current_track
            self.pending_music_plan = new_plan
            self.last_music_plan = new_plan
            return json.dumps(
                {
                    "ok": True,
                    "action": "playlist",
                    "title": title,
                    "count": len(new_plan.tracks),
                    "instruction": f"已切换为列表连播模式（共 {len(new_plan.tracks)} 首），从《{title}》继续顺序连播。请简短回复。",
                },
                ensure_ascii=False,
            )
        elif action == "next_track":
            _, title = new_plan.advance(1)
            if new_plan.mode == "single":
                new_plan.mode = "playlist"
            self.pending_music_plan = new_plan
            self.last_music_plan = new_plan
            return json.dumps(
                {
                    "ok": True,
                    "action": "next_track",
                    "title": title,
                    "instruction": f"已切到下一首《{title}》，马上开始播放。请用简短亲切的一句话报一下歌名/集名。",
                },
                ensure_ascii=False,
            )
        elif action == "prev_track":
            _, title = new_plan.advance(-1)
            self.pending_music_plan = new_plan
            self.last_music_plan = new_plan
            return json.dumps(
                {
                    "ok": True,
                    "action": "prev_track",
                    "title": title,
                    "instruction": f"已切回上一首《{title}》，马上开始播放。请用简短亲切的一句话报一下歌名/集名。",
                },
                ensure_ascii=False,
            )
        return "不支持的播放控制指令。"

    async def _qwen_read_loop(self, ws: Any) -> None:
        try:
            async for raw in ws:
                if not isinstance(raw, str):
                    continue
                ev = json.loads(raw)
                etype = ev.get("type", "")

                if etype == "session.updated":
                    self._session_updated_ev.set()

                elif etype == "input_audio_buffer.speech_started":
                    self.turn_speech_started = True
                    self.last_activity = time.monotonic()
                    await self.send_json({
                        "type": "vad",
                        "state": "speech_started",
                        "turn_id": self.current_turn_id,
                    })

                elif etype == "input_audio_buffer.committed":
                    self.turn_buffer_committed = True

                elif etype == "input_audio_buffer.speech_stopped":
                    self.last_activity = time.monotonic()
                    if self.turn_active and not self.turn_committed:
                        self.turn_committed = True
                        self.turn_active = False
                        await self.send_json({
                            "type": "vad",
                            "state": "speech_stopped",
                            "turn_id": self.current_turn_id,
                        })
                        asyncio.create_task(self._trigger_turn_response())

                elif etype == "conversation.item.input_audio_transcription.completed":
                    user_text = str(ev.get("transcript") or "").strip()
                    if user_text:
                        self.turn_user_text = user_text
                        self.turn_asr_ready.set()
                        if re.search(r"(云鲸|小鲸|小云|扫地|拖地|基站|洗拖布|烘干|清扫|打扫)", user_text):
                            self.last_vacuum_turn_ts = time.monotonic()
                        spk = self.current_speaker_name or ""
                        log.info("USER_ASR (turn=%d speaker=%s): %s", self.current_turn_id, spk or "?", user_text)
                        self.speaker_turns.append(("user", spk, user_text))
                        pcm_copy = self.last_user_pcm
                        asyncio.create_task(
                            asyncio.to_thread(
                                save_chat_record,
                                self.device_id,
                                self.ctx.agent_id,
                                self.session_id,
                                1,
                                user_text,
                                pcm_copy,
                                16000,
                            )
                        )
                    else:
                        self.turn_asr_ready.set()

                elif etype == "response.audio.delta":
                    delta = ev.get("delta")
                    if delta and self.response_in_flight:
                        if not self.audio_started_for_resp:
                            self.audio_started_for_resp = True
                            await self.send_json({
                                "type": "audio_start",
                                "kind": self.active_response_kind,
                                "turn_id": self.current_turn_id,
                                "sample_rate": 24000,
                            })
                        await self.send_bytes(base64.b64decode(delta))

                elif etype == "response.audio_transcript.delta":
                    delta = ev.get("delta")
                    if delta:
                        self.resp_transcript.append(delta)

                elif etype == "response.function_call_arguments.done":
                    self.resp_had_tool_call = True
                    fn_name = str(ev.get("name") or "")
                    call_id = str(ev.get("call_id") or "")
                    raw_args = str(ev.get("arguments") or "{}")
                    try:
                        parsed_args = json.loads(raw_args) if raw_args else {}
                    except Exception:
                        parsed_args = {}
                    tid_snap = self.current_turn_id
                    t_tool = asyncio.create_task(self._run_tool_and_reply(ws, fn_name, call_id, parsed_args, tid_snap))
                    self.active_tool_tasks.add(t_tool)
                    t_tool.add_done_callback(self.active_tool_tasks.discard)

                elif etype == "response.done":
                    status = (ev.get("response") or {}).get("status", "")
                    if self.resp_had_tool_call:
                        self.resp_had_tool_call = False
                        continue

                    resp_kind = self.active_response_kind
                    was_audio = self.audio_started_for_resp
                    self.response_in_flight = False
                    self.audio_started_for_resp = False
                    self.active_response_kind = "speech"
                    reply_text = "".join(self.resp_transcript).strip()
                    self.resp_transcript = []

                    if reply_text:
                        log.info("ASSISTANT_REPLY (turn=%d kind=%s): %s", self.current_turn_id, resp_kind, reply_text)
                        self.speaker_turns.append(("assistant", self.current_speaker_name, reply_text))
                        # Anti-hallucination safety net 1: TV playback claimed without calling play_tv
                        if resp_kind == "speech" and not self.turn_called_tv_tool and not self.turn_called_music_tool:
                            recovered = self._detect_missed_tv_play(
                                self.turn_user_text,
                                reply_text,
                                pending_clarify=self.pending_clarify_play,
                            )
                            if recovered is not None:
                                r_cmd, r_params = recovered
                                log.warning(
                                    "Recovered missed TV tool call (turn=%d): %s %s (user=%r reply=%r)",
                                    self.current_turn_id, r_cmd, r_params, self.turn_user_text, reply_text,
                                )
                                self.turn_called_tv_tool = True
                                self.pending_clarify_play = None
                                self.should_end = True
                                asyncio.create_task(
                                    tvbox_hub.dispatch(
                                        cmd=r_cmd,
                                        params=r_params,
                                        speaker=self.current_speaker_name or "",
                                    )
                                )
                        # Anti-hallucination safety net 1b: Music playback claimed without calling play_music
                        if (
                            resp_kind == "speech"
                            and not self.turn_called_music_tool
                            and not self.turn_called_tv_tool
                            and self.pending_music_plan is None
                        ):
                            rec_song = self._detect_missed_music_play(
                                self.turn_user_text,
                                reply_text,
                                pending_clarify=self.pending_clarify_play,
                            )
                            if rec_song:
                                log.warning(
                                    "Recovered missed play_music call (turn=%d): song=%r (user=%r reply=%r)",
                                    self.current_turn_id, rec_song, self.turn_user_text, reply_text,
                                )
                                self.pending_clarify_play = None
                                try:
                                    rec_plan = await resolve_music_plan(rec_song, play_mode="auto")
                                    if rec_plan is not None:
                                        self.turn_called_music_tool = True
                                        self.pending_music_plan = rec_plan
                                        self.last_music_plan = rec_plan
                                        _, r_title = rec_plan.current_track
                                        self.played_songs.append((self.current_speaker_name, r_title))
                                except Exception as e:
                                    log.warning("Recovered play_music failed for %r: %s", rec_song, e)
                        # Anti-hallucination safety net 2: Vacuum action claimed without calling control_vacuum
                        if resp_kind == "speech" and not self.turn_called_vacuum_tool:
                            vac_rec = self._detect_missed_vacuum_call(
                                self.turn_user_text,
                                reply_text,
                                self.speaker_turns[:-1],
                            )
                            if vac_rec is not None:
                                v_action, v_kwargs = vac_rec
                                log.warning(
                                    "Recovered missed vacuum tool call (turn=%d): action=%s kwargs=%s (user=%r reply=%r)",
                                    self.current_turn_id, v_action, v_kwargs, self.turn_user_text, reply_text,
                                )
                                self.turn_called_vacuum_tool = True
                                self.last_vacuum_turn_ts = time.monotonic()
                                self.should_end = True
                                asyncio.create_task(narwal_hub.execute_action(v_action, **v_kwargs))
                        # Auto-end when user clearly dismisses ("没人叫你呀" / "没叫你") or Qwen says farewell
                        if resp_kind == "speech" and not self.should_end and (
                            self._is_dismissal_utterance(self.turn_user_text)
                            or self._is_farewell_reply(reply_text)
                        ):
                            log.info("Auto-ending session on farewell/dismissal (turn=%d)", self.current_turn_id)
                            self.should_end = True
                        # Break follow-up noise echo loops immediately on Turn 1 ("嗯，我在听。" / empty ASR)
                        if resp_kind == "speech" and self.turn_activation == "followup" and not self.turn_called_tv_tool and not self.turn_called_vacuum_tool:
                            if (not self.turn_user_text.strip()) or self._is_followup_noise_reply(self.turn_user_text, reply_text):
                                log.info("Auto-ending session on followup empty/noise reply (turn=%d)", self.current_turn_id)
                                self.should_end = True
                        asyncio.create_task(
                            asyncio.to_thread(
                                save_chat_record,
                                self.device_id,
                                self.ctx.agent_id,
                                self.session_id,
                                2,
                                reply_text,
                                None,
                                24000,
                            )
                        )

                    if status == "cancelled":
                        if was_audio:
                            await self.send_json({
                                "type": "audio_end",
                                "kind": resp_kind,
                                "turn_id": self.current_turn_id,
                                "continue_dialog": False,
                            })
                        continue

                    if self.pending_music_plan is not None:
                        plan = self.pending_music_plan
                        self.pending_music_plan = None
                        self.last_music_plan = plan
                        if was_audio:
                            await self.send_json({
                                "type": "audio_end",
                                "kind": resp_kind,
                                "turn_id": self.current_turn_id,
                                "continue_dialog": False,
                            })
                        await self._start_music_plan(plan)
                        asyncio.create_task(self.close_upstream(save_memory=True, expected_ws=ws))
                        return
                    else:
                        cont = self._should_continue_dialog(
                            resp_kind=resp_kind,
                            should_end=self.should_end,
                            turn_activation=self.turn_activation,
                            user_text=self.turn_user_text,
                            reply_text=reply_text,
                            pending_voiceprint=self.pending_voiceprint is not None,
                            pending_clarify_play=self.pending_clarify_play is not None,
                            turn_allow_followup=self.turn_allow_followup,
                            turn_completed_tool=self.turn_completed_tool,
                            followup_turn_count=self.followup_turn_count,
                        )
                        await self.send_json({
                            "type": "audio_end",
                            "kind": resp_kind,
                            "turn_id": self.current_turn_id,
                            "continue_dialog": cont,
                        })
                        self.should_end = False
                        if not cont:
                            asyncio.create_task(self.close_upstream(save_memory=True, expected_ws=ws))
                            return
                            asyncio.create_task(self.close_upstream(save_memory=True, expected_ws=ws))
                            return

                elif etype == "error":
                    log.warning("Qwen error event: %s", ev)
                    err_code = (ev.get("error") or {}).get("code", "")
                    if self.response_in_flight and err_code not in ("response_cancel_not_active",):
                        resp_kind = self.active_response_kind
                        self.response_in_flight = False
                        self.active_response_kind = "speech"
                        await self.send_json({
                            "type": "audio_end",
                            "kind": resp_kind,
                            "turn_id": self.current_turn_id,
                            "continue_dialog": False,
                        })

        except asyncio.CancelledError:
            pass
        except websockets.ConnectionClosed as e:
            log.info("Qwen upstream closed: code=%s reason=%s", e.code, e.reason)
            if self.response_in_flight:
                self.response_in_flight = False
                try:
                    await self.send_json({
                        "type": "audio_end",
                        "kind": self.active_response_kind,
                        "turn_id": self.current_turn_id,
                        "continue_dialog": False,
                    })
                except Exception:
                    pass
        except Exception as e:
            log.exception("Qwen reader error: %s", e)
        finally:
            if self.qwen_ws is ws:
                self.qwen_ws = None
                self.qwen_ready.clear()

    @staticmethod
    def _detect_missed_tv_play(
        user_text: str,
        reply_text: str,
        pending_clarify: Optional[dict[str, Any]] = None,
    ) -> Optional[tuple[str, dict[str, Any]]]:
        """Catch Qwen Realtime speech hallucinations where it claims to start TV playback without calling play_tv."""
        if not tvbox_hub.list_online():
            return None
        u = (user_text or "").strip()
        r = (reply_text or "").strip()
        if not u or not r:
            return None
        if re.search(r"(不播放|别放|不要放|别播|不要播|停止播放)", u):
            return None
        # Must be an affirmative claim of starting/switching TV playback, not a clarifying question
        if re.search(r"(想看什么|看哪|播什么|哪部|吗[？?]?$|[？?]$)", r):
            return None

        # 0. Follow-up answer after TV-vs-speaker clarification
        if (
            pending_clarify
            and (time.monotonic() - float(pending_clarify.get("ts") or 0.0)) <= 45.0
            and re.search(r"(电视|大屏)", u + r)
            and not re.search(r"(音箱|音响)", u)
        ):
            q = str(pending_clarify.get("query") or "").strip()
            if q:
                return ("play_vod", {"query": q, "category_hint": str(pending_clarify.get("category_hint") or "any")})

        # Only recover when the user actually expressed a TV / playback request (ignore ambient chatter)
        if not re.search(r"(电视|播放|放一|播一|想看|看个|切到|换台|频道|央视|卫视|cctv|第[一二三四五六七八九十\d]+[季集])", u, re.IGNORECASE):
            return None
        if not re.search(r"(电视|播|切到|切换)", r):
            return None

        # 1. Live TV channel (CCTV / 卫视 / 少儿频道)
        live_pat = (
            r"(CCTV[-－\s]?\d+\+?|央视[一二三四五六七八九十\d]+套?|"
            r"(?:湖南|浙江|江苏|东方|北京|广东|深圳|安徽|山东|河南|河北|湖北|四川|辽宁|重庆|天津|东南|黑龙江|吉林|云南|贵州|江西|广西|陕西|山西|甘肃|宁夏|青海|新疆|西藏|内蒙古|海南|旅游|凤凰)卫视|"
            r"少儿频道)"
        )
        m_live = re.search(live_pat, r, re.IGNORECASE) or re.search(live_pat, u, re.IGNORECASE)
        if m_live:
            return ("play_live", {"query": m_live.group(1).strip()})

        # 2. VOD show title in 《...》 from reply (e.g. "好呀，这就给客厅电视播《汪汪队立大功》。")
        m_vod = re.search(r"《([^》]{1,24})》", r) or re.search(r"《([^》]{1,24})》", u)
        if m_vod:
            title = m_vod.group(1).strip()
            hint = "kids" if any(k in title for k in ("汪汪队", "佩奇", "熊出没", "奥特曼", "宝宝巴士", "动画", "猫和老鼠")) else "any"
            return ("play_vod", {"query": title, "category_hint": hint})
        return None

    @staticmethod
    def _detect_missed_music_play(
        user_text: str,
        reply_text: str,
        pending_clarify: Optional[dict[str, Any]] = None,
    ) -> Optional[str]:
        """Catch Qwen Realtime hallucinations where it says '这就给你在音箱里放XX' without calling play_music."""
        u = (user_text or "").strip()
        r = (reply_text or "").strip()
        if not u or not r:
            return None
        if re.search(r"(不播放|别放|不要放|别播|不要播|停止播放)", u):
            return None
        if re.search(r"(吗[？?]?$|哪[首里个]|还是|[？?]$|没找到|离线|不在线)", r):
            return None
        # Do not steal explicit TV replies
        if "电视" in r and "音箱" not in r and "音响" not in r:
            return None

        # Case 1: User answered a pending TV-vs-speaker clarification choosing speaker
        if pending_clarify and (time.monotonic() - float(pending_clarify.get("ts") or 0.0)) <= 45.0:
            q = str(pending_clarify.get("query") or "").strip()
            if q and (
                re.search(r"(音箱|音响|家里|这里|小爱)", u)
                or re.search(r"(音箱|音响).*(放|播)|这就给你(播|放)", r)
            ):
                return q

        # Case 2: Reply explicitly promises speaker music playback without calling play_music
        promises_play = bool(
            (
                re.search(r"(这就|马上|现在|好嘞|行，那就在音箱).*(给你|为您|帮您|在音箱里?)?(播|放)", r)
                or re.search(r"(咱们就|那就|来)听听?《[^》]{1,28}》", r)
            )
            and (
                re.search(r"(听|歌|放|播|音乐|儿歌|故事|abc|baby|finger)", u, re.IGNORECASE)
                or re.search(r"(音箱|音响)", r)
            )
        )
        if not promises_play:
            return None

        m_book = re.search(r"《([^》]{1,28})》", r)
        if m_book:
            return m_book.group(1).strip()
        m_tail = re.search(r"(?:播放|给你放|放一首|放首|播一首)\s*([A-Za-z0-9\u4e00-\u9fff\s]{2,24}?)[。！!~]?$", r)
        if m_tail:
            cand = m_tail.group(1).strip()
            if cand and cand not in ("歌", "音乐", "儿歌", "故事"):
                return cand
        # Fall back to user's raw song phrase (e.g. "Baby singer.")
        u_clean = re.sub(r"^(?:请|帮我|给我)?(?:播放|放一下|放一首|放首|来一首|来首|听一下|听一首|放|播|听)\s*", "", u)
        u_clean = re.sub(r"[，。！？、,.!?\s]+$", "", u_clean).strip()
        if 2 <= len(u_clean) <= 28:
            return u_clean
        return None

    @staticmethod
    def _song_matches_user_text(user_text: str, song_name: str) -> bool:
        """Check whether the requested song_name genuinely overlaps with what the user said."""
        u_norm = re.sub(r"[\s，。！？、,.!?《》「」\"'·\-_]+", "", (user_text or "").lower())
        s_norm = re.sub(r"[\s，。！？、,.!?《》「」\"'·\-_]+", "", (song_name or "").lower())
        if not u_norm or not s_norm:
            return False
        if len(s_norm) >= 2 and s_norm in u_norm:
            return True
        if len(u_norm) >= 2 and u_norm in s_norm:
            return True
        # Check any English word >= 3 chars or CJK bigram overlap
        en_words = re.findall(r"[a-z]{3,}", (song_name or "").lower())
        if any(w in u_norm for w in en_words):
            return True
        cjk = "".join(re.findall(r"[\u4e00-\u9fff]", s_norm))
        if len(cjk) >= 2:
            for i in range(len(cjk) - 1):
                if cjk[i : i + 2] in u_norm:
                    return True
        return False

    @staticmethod
    def _is_blocked_music_call(
        user_text: str,
        song_name: str = "",
        *,
        recent_clarify: bool = False,
    ) -> Optional[str]:
        """Prevent Qwen from randomly playing music on ambient chatter, stop commands, or TV requests."""
        u = (user_text or "").strip()
        if not u:
            return None
        # 0. Explicit negative / stop command must NEVER start music!
        if re.search(r"(不播放|别放|不要放|别播|不要播|停止播放|别唱|不用放|别听)", u):
            return "用户说的是停止/不要播放，禁止调用 play_music！请停止播放或简短回应「好的，不放啦」。"
        # 1. Explicit TV intent must NEVER trigger speaker music
        if re.search(r"(电视|央视|卫视|频道|换台|电视剧|电影|动画片|投屏|cctv|第[一二三四五六七八九十\d]+[季集])", u, re.IGNORECASE) and not re.search(r"(音箱|音响|儿歌|唱歌|音乐|首|听)", u):
            return "用户说的是电视播放/控制，禁止调用 play_music 在音箱放歌！请改调用 play_tv 或反问想在电视看什么。"
        # 2. Allow speaker confirmation right after a TV-vs-speaker clarification
        if recent_clarify and re.search(r"(音箱|音响|家里|这里|小爱|好的|行|可以|是的|对)", u):
            return None
        # 3. Allow if requested song_name directly matches what the user said (e.g. "青花瓷。", "放finger family。")
        if song_name and DeviceSession._song_matches_user_text(u, song_name):
            return None
        # 4. Otherwise require at least one genuine music/audio/story/play keyword
        music_kw = re.search(
            r"(听|歌|曲|音乐|儿歌|故事|唱|放|播|来一|来首|来个|下一首|上一首|循环|连播|"
            r"周杰伦|稻香|青花瓷|贝乐虎|苹果香|极速赛车|赛车|警车|小兔子|宝宝巴士|恐龙|汪汪队|"
            r"英文|英语|abc|finger|baby|shark|song|music|睡前|摇篮曲|凤凰传奇|民族风)",
            u,
            re.IGNORECASE,
        )
        if not music_kw:
            return "刚才听到的内容不是点歌指令（疑似环境杂音或未听清），禁止播放音乐！请直接调用 end_conversation 结束对话或简短礼貌确认。"
        return None

    @staticmethod
    def _is_blocked_tv_control(user_text: str, action: str) -> Optional[str]:
        """Prevent ambient chatter like '现在钱有点多' from randomly mutating TV volume/channel."""
        u = (user_text or "").strip()
        if not u or action == "status":
            return None
        tv_ctrl_kw = re.search(
            r"(电视|声音|音量|大一点|小一点|大声|小声|调大|调小|静音|暂停|继续|停|退出|关闭|关机|关电视|"
            r"快进|快退|下一集|上一集|换台|下个台|上个台|下一个|上一个|主页|首页|返回|投屏|息屏|亮屏|打开|看|播|需要|好的|行|是的|对)",
            u,
            re.IGNORECASE,
        )
        if not tv_ctrl_kw:
            return "刚才听到的内容不是电视遥控指令（疑似环境杂音），禁止操控电视！请直接调用 end_conversation 静默结束对话。"
        return None

    @staticmethod
    def _is_farewell_reply(reply_text: str) -> bool:
        r = (reply_text or "").strip()
        if not r or r.endswith(("？", "?")):
            return False
        return bool(re.search(
            r"(拜拜|再见|路上小心|这就去睡觉|去睡觉啦|晚安|有需要随时叫我|先这样[啦吧]?|我先退下|我先休息|下次见|待会儿见)",
            r,
        ))

    @staticmethod
    def _is_followup_noise_reply(user_text: str, reply_text: str) -> bool:
        u = re.sub(r"[，。！？、,.!?\s]+", "", user_text or "")
        r = (reply_text or "").strip()
        if len(u) <= 3 and re.search(r"(我在呢|我在听|怎么啦|有什么需要|没听清)", r):
            return True
        return False

    @staticmethod
    def _detect_missed_vacuum_call(
        user_text: str,
        reply_text: str,
        prior_turns: list[tuple[str, str, str]],
    ) -> Optional[tuple[str, dict[str, Any]]]:
        """Catch Qwen Realtime hallucinations where it claims to start/stop/dock Narwal without calling control_vacuum."""
        if not narwal_hub.is_configured:
            return None
        u = (user_text or "").strip()
        r = (reply_text or "").strip()
        if not u or not r:
            return None
        # Never fire on clarifying questions
        if re.search(r"(吗[？?]?$|哪[个里]|什么模式|[？?]$)", r):
            return None
        # Reply must explicitly assert a vacuum/robot action
        robot_name = narwal_hub.device_label()
        vac_mentioned_in_reply = (
            (robot_name and robot_name in r)
            or bool(re.search(r"(小鲸灵|云鲸|扫地机|扫地机器人)", r))
        )
        if not vac_mentioned_in_reply:
            return None

        last_asst = next((t for role, _, t in reversed(prior_turns[-4:]) if role == "assistant"), "")
        user_confirmed = bool(re.match(r"^(好|好的|好嘞|行|可以|去吧|来吧|是的|对|嗯)[。！!~]?$", u))
        user_vac_intent = bool(re.search(
            r"(云鲸|小鲸|小云|扫地|拖地|打扫|清扫|出来|回去|回家|回来|回充|基站|暂停|继续|停|洗拖布|烘干)",
            u,
        )) or (user_confirmed and bool(re.search(r"(扫地|扫个地|拖地|清扫|回基站|回充|洗拖布)", last_asst)))
        if not user_vac_intent:
            return None

        if re.search(r"(回基站|回去充电|返回基站|回充)", r) and (re.search(r"(回|充|基站|归位)", u) or user_confirmed):
            return ("return_dock", {})
        if re.search(r"(停止工作|停止洗|结束.*任务|已经停)", r) and (re.search(r"(停|别洗|别扫|结束|关)", u) or user_confirmed):
            return ("stop", {})
        if re.search(r"(已暂停|暂停了)", r) and re.search(r"暂停", u):
            return ("pause", {})
        if re.search(r"(洗.*拖布|烘干拖布)", r) and re.search(r"(洗|烘)", u):
            return ("wash_and_dry", {})
        if re.search(r"(开始|出发|这就让|这就去|去).*(扫地|扫个地|扫一下|拖地|拖个地|拖一下|清扫|托管|扫拖|单扫|只扫|单拖|只拖)", r):
            mode = "smart"
            if re.search(r"(先扫后拖)", u + r):
                mode = "sweep_then_mop"
            elif re.search(r"(扫拖同时|又扫又拖)", u + r):
                mode = "sweep_and_mop"
            elif re.search(r"(只扫|单扫|光扫)", u + r):
                mode = "sweep"
            elif re.search(r"(只拖|单拖|光拖)", u + r):
                mode = "mop"
            known_rooms = [str(rm.get("name") or "") for rm in (narwal_hub.public_config().get("rooms") or []) if rm.get("name")]
            picked_rooms = [rn for rn in known_rooms if rn and (rn in u or rn in r)]
            kwargs: dict[str, Any] = {"mode": mode}
            if picked_rooms and "全屋" not in u and "全屋" not in r:
                kwargs["rooms"] = picked_rooms
            return ("start_clean", kwargs)
        return None

    @staticmethod
    def _is_blocked_vacuum_call(user_text: str, action: str, recent_vacuum_context: bool = False) -> Optional[str]:
        """Prevent ambient chatter or TV dialogue from accidentally starting/stopping the Narwal vacuum."""
        u = (user_text or "").strip()
        if not u:
            return None
        vac_kw = re.search(
            r"(云鲸|小鲸|小云|扫地|拖地|扫拖|打扫|清扫|清理|托管|鲸灵|机器人|吸尘|回充|基站|充电|洗拖布|烘干|拖布|耗材|尘盒|"
            r"回去|回家|回来|归位|回站|出来|暂停|继续|停|别扫|别拖|别洗|结束|在哪|找到|呼叫|电量|状态|房间|地图|"
            r"客厅|餐厅|厨房|卧室|主卧|次卧|卫生间|书房|阳台)",
            u,
            re.IGNORECASE,
        )
        if vac_kw:
            return None
        if recent_vacuum_context and re.search(r"^(好|好的|行|可以|去吧|来吧|是的|对|嗯|算了|不用|别去了)", u):
            return None
        return "刚才听到的内容不是扫地机器人控制指令（疑似环境杂音），禁止操作云鲸扫地机！请直接调用 end_conversation 结束对话。"

    @staticmethod
    def _should_continue_dialog(
        *,
        resp_kind: str,
        should_end: bool,
        turn_activation: str,
        user_text: str,
        reply_text: str,
        pending_voiceprint: bool,
        pending_clarify_play: bool,
        turn_allow_followup: bool,
        turn_completed_tool: bool,
        followup_turn_count: int,
    ) -> bool:
        """Close the mic cleanly after completed answers so the speaker never eavesdrops or talks to itself."""
        if should_end:
            return False
        if resp_kind == "greeting":
            return True
        if pending_voiceprint or pending_clarify_play:
            return True
        r = (reply_text or "").strip()
        # If the assistant just proactively asked an unknown speaker who they are,
        # keep the mic open for 1 turn so they can reply ("我是妈妈") without re-waking!
        if (
            followup_turn_count <= 2
            and r.endswith(("？", "?"))
            and re.search(r"(你是家里哪位|请问你是谁|你是哪位)", r)
        ):
            return True
        if turn_allow_followup and followup_turn_count <= 2:
            return True
        if turn_completed_tool:
            return False
        u = (user_text or "").strip()
        if turn_activation == "followup" and ((not u) or DeviceSession._is_followup_noise_reply(u, r)):
            return False
        if DeviceSession._is_dismissal_utterance(u) or DeviceSession._is_farewell_reply(r):
            return False
        # Only keep mic open on a genuine clarifying question (and cap consecutive follow-ups at 2!)
        if r.endswith(("？", "?")) and followup_turn_count < 2:
            return True
        return False

    @staticmethod
    def _is_dismissal_utterance(user_text: str) -> bool:
        u = (user_text or "").strip()
        if not u:
            return False
        return bool(re.search(r"(没人叫你|没叫你|没喊你|闭嘴|别说话|不用你|不要你管|退下|下去吧|别搭话|没事了|不要吵|吵着我|安静|不用了|行了别说)", u))

    @staticmethod
    def _is_blocked_voiceprint_call(
        user_text: str,
        action: str,
        *,
        recent_unknown_prompt: bool = False,
        prior_turns: Optional[list[tuple[str, str, str]]] = None,
    ) -> Optional[str]:
        """Prevent Qwen Realtime hallucinations from enrolling random speech as a family member's voiceprint."""
        act = (action or "enroll").strip().lower()
        if act == "list":
            return None
        u = (user_text or "").strip()
        if not u:
            return "未获取到有效语音文本，禁止修改声纹库！"
        clean = re.sub(r"[，。！？、,.!?\s]+", "", u)
        if len(clean) <= 2:
            return "刚才听到的内容太短（疑似环境杂音），禁止修改声纹！"

        if act == "delete":
            if re.search(r"(删除|删掉|清除|清空|忘掉|取消).*(声纹|声音)|(声纹|声音).*(删除|删掉|清除|清空|忘掉)", u):
                return None
            return "用户没有要求删除声纹，禁止调用 enroll_voiceprint(delete)！"

        # action == "enroll":
        # 1. Explicit voiceprint/remember-my-voice request
        if re.search(
            r"(记住|记一下|录|登记|更新|重录|重新录|认识一下|识别).*(声音|声纹)|"
            r"(声音|声纹).*(记住|录|登记|更新|重录)|"
            r"录.*声纹|声纹.*录",
            u,
        ):
            return None

        # 2. User answered our proactive "请问你是家里哪位呀？" prompt with self-introduction
        #    Accept BOTH "我是XX" AND direct short name/role replies like "宝宝，爸爸。" / "爸爸" / "妈妈"!
        last_asst = ""
        if prior_turns:
            last_asst = next((t for role, _, t in reversed(prior_turns[-4:]) if role == "assistant"), "")
        asked_identity = recent_unknown_prompt or bool(
            re.search(r"(你是家里哪位|你是哪位|请问你是谁|告诉我.*名字|记住你的声音|录.*声纹)", last_asst)
        )
        if asked_identity and (
            re.search(
                r"(我是|我叫|叫我|爸爸|妈妈|爷爷|奶奶|外公|外婆|姥姥|姥爷|哥哥|姐姐|弟弟|妹妹|宝宝|小朋友|叔叔|阿姨|姑姑|舅舅)",
                u,
            )
            and not re.search(r"(天气|几点|几号|播放|放一|电视|扫地|拖地|新闻|火车|路线|音乐|歌)", u)
        ):
            return None

        return "用户刚才并没有要求录入声纹（也不是在回答身份询问），禁止擅自调用 enroll_voiceprint！请忽略声纹操作，直接自然回应用户刚才说的话。"

    @staticmethod
    def _is_blocked_memory_save(user_text: str) -> Optional[str]:
        """Ensure ambient noise never triggers unwanted save_memory writes."""
        u = (user_text or "").strip()
        if not u:
            return None
        if len(re.sub(r"[，。！？、,.!?\s]+", "", u)) <= 2:
            return "刚才听到的内容太短（疑似环境杂音），禁止写入记忆！"
        mem_kw = re.search(
            r"(记住|记一下|记下来|记着|别忘|提醒|备忘|过敏|喜欢|不喜欢|讨厌|爱吃|不爱吃|生日|密码|放在|在哪|药|疫苗|医院|体检|学会|单词|去过|去了|忘掉|删掉|删除|取消)",
            u,
        )
        if not mem_kw:
            return "刚才听到的内容不包含明确记忆或遗忘意图（疑似环境杂音），禁止修改长期记忆！"
        return None

    def _needs_playback_target_clarification(self, user_text: str, fn_name: str, parsed_args: dict[str, Any]) -> bool:
        """Only ask TV vs speaker when genuinely ambiguous (e.g. bare '播放汪汪队'); never block explicit seasons/songs."""
        if not tvbox_hub.list_online():
            return False
        u = (user_text or "").strip()
        if not u:
            return False
        # Never clarify on stop/negative commands
        if re.search(r"(不播放|别放|不要放|别播|不要播|停止|停下|关掉)", u):
            return False
        # Skip if we already have a pending clarification or the previous assistant turn already asked
        if self.pending_clarify_play and (time.monotonic() - float(self.pending_clarify_play.get("ts") or 0.0)) <= 45.0:
            return False
        last_asst = next((t for role, _, t in reversed(self.speaker_turns[-4:]) if role == "assistant"), "")
        if "电视" in last_asst and ("音箱" in last_asst or "音响" in last_asst):
            return False
        # Skip live TV channels (CCTV / 卫视 / 频道 are obviously TV)
        if fn_name == "play_tv" and str(parsed_args.get("content_type") or "") == "live":
            return False
        # Explicit TV/video intent (including "第五季", "第3集", "动画片", "电影", "电视剧") -> play TV directly!
        explicit_tv = bool(re.search(
            r"(电视|大屏|投屏|频道|央视|卫视|cctv|电影|电视剧|连续剧|动画片|动画|卡通|动漫|综艺|纪录片|看|"
            r"第[一二三四五六七八九十\d]+[季集部]|全集)",
            u,
            re.IGNORECASE,
        ))
        # Explicit speaker/song intent (including English nursery rhymes / songs) -> play speaker directly!
        explicit_spk = bool(re.search(
            r"(音箱|音响|听|歌|曲|儿歌|音乐|故事|唱|首|摇篮曲|睡前|音频|循环|连播|"
            r"英文|英语|abc|singer|song|music|baby|finger|shark|"
            r"周杰伦|青花瓷|稻香|苹果香|最炫民族风|贝乐虎|宝宝巴士)",
            u,
            re.IGNORECASE,
        ))
        if explicit_tv or explicit_spk:
            return False
        # Only clarify truly cross-medium franchises (TV cartoons that also have audio stories) when user only said "播放XX"
        query_txt = f"{u} {parsed_args.get('song_name') or parsed_args.get('query') or ''}"
        cross_medium = bool(re.search(
            r"(汪汪队|小猪佩奇|熊出没|奥特曼|猫和老鼠|超级飞侠|猪猪侠|葫芦娃|西游记|三国演义|水浒传|睡前故事)",
            query_txt,
        ))
        return cross_medium and bool(re.search(r"(播|放)", u))

    async def _abort_hallucinated_tool_silently(self, ws: Any, fn_name: str, parsed_args: dict[str, Any]) -> None:
        """Silently drop ambient-noise hallucinated tool calls without letting Qwen speak lies out loud."""
        log.warning("Silently dropped hallucinated %s on noise (user=%r args=%s)", fn_name, self.turn_user_text, parsed_args)
        self.response_in_flight = False
        self.resp_had_tool_call = False
        self.audio_started_for_resp = False
        self.should_end = False
        self.resp_transcript = []
        try:
            await self.send_json({
                "type": "audio_end",
                "kind": "speech",
                "turn_id": self.current_turn_id,
                "continue_dialog": False,
            })
        except Exception:
            pass
        if self.qwen_ws is ws:
            asyncio.create_task(self.close_upstream(save_memory=False, expected_ws=ws))

    async def _run_tool_and_reply(
        self,
        ws: Any,
        fn_name: str,
        call_id: str,
        parsed_args: dict[str, Any],
        turn_id: int = 0,
    ) -> None:
        # Wait briefly for async ASR transcription so intent guards never race with empty turn_user_text
        if not self.turn_user_text and not self.turn_asr_ready.is_set():
            try:
                await asyncio.wait_for(self.turn_asr_ready.wait(), timeout=0.35)
            except asyncio.TimeoutError:
                pass

        # Hard server-side intent guards against Qwen Realtime hallucinations on ambient audio / TV requests
        if fn_name == "play_music":
            recent_clarify = bool(
                self.pending_clarify_play
                and (time.monotonic() - float(self.pending_clarify_play.get("ts") or 0.0)) <= 45.0
            )
            block_reason = self._is_blocked_music_call(
                self.turn_user_text,
                song_name=str(parsed_args.get("song_name") or ""),
                recent_clarify=recent_clarify,
            )
            if block_reason:
                if "环境杂音" in block_reason:
                    await self._abort_hallucinated_tool_silently(ws, fn_name, parsed_args)
                    return
                log.warning("Blocked/redirected play_music (user=%r args=%s reason=%s)", self.turn_user_text, parsed_args, block_reason)
                if self.qwen_ws is ws:
                    self.audio_started_for_resp = False
                    self.resp_transcript = []
                    await ws.send(json.dumps({
                        "type": "conversation.item.create",
                        "item": {"type": "function_call_output", "call_id": call_id, "output": json.dumps({"ok": False, "error": block_reason}, ensure_ascii=False)},
                    }))
                    await ws.send(json.dumps({"type": "response.create"}))
                return
        elif fn_name == "play_tv":
            if re.search(r"(不播放|别放|不要放|别播|不要播|停止播放)", self.turn_user_text or ""):
                log.warning("Blocked play_tv on stop command (user=%r args=%s)", self.turn_user_text, parsed_args)
                if self.qwen_ws is ws:
                    self.audio_started_for_resp = False
                    self.resp_transcript = []
                    await ws.send(json.dumps({
                        "type": "conversation.item.create",
                        "item": {"type": "function_call_output", "call_id": call_id, "output": json.dumps({"ok": False, "error": "用户要求不要播放，禁止调用 play_tv！请简短回复好的。"}, ensure_ascii=False)},
                    }))
                    await ws.send(json.dumps({"type": "response.create"}))
                return
        if fn_name in ("play_music", "play_tv") and self._needs_playback_target_clarification(self.turn_user_text, fn_name, parsed_args):
            q_pending = str(parsed_args.get("query") or parsed_args.get("song_name") or "").strip()
            self.pending_clarify_play = {
                "query": q_pending,
                "category_hint": str(parsed_args.get("category_hint") or "any"),
                "orig_fn": fn_name,
                "ts": time.monotonic(),
            }
            log.info("Clarifying TV vs speaker target before %s (user=%r query=%r)", fn_name, self.turn_user_text, q_pending)
            if self.qwen_ws is ws:
                self.audio_started_for_resp = False
                self.resp_transcript = []
                await ws.send(json.dumps({
                    "type": "conversation.item.create",
                    "item": {
                        "type": "function_call_output",
                        "call_id": call_id,
                        "output": json.dumps({
                            "ok": False,
                            "need_clarification": True,
                            "instruction": "用户没有说明是在电视上播放还是在音箱里播放，请先用简短自然的一句话反问：请问是在电视上放，还是在音箱里放呀？等用户回答后再执行播放。",
                        }, ensure_ascii=False),
                    },
                }))
                await ws.send(json.dumps({"type": "response.create"}))
            return
        elif fn_name == "control_tv":
            act = str(parsed_args.get("action") or "").strip().lower()
            block_reason = self._is_blocked_tv_control(self.turn_user_text, act)
            if block_reason:
                await self._abort_hallucinated_tool_silently(ws, fn_name, parsed_args)
                return
        elif fn_name == "control_vacuum":
            act = str(parsed_args.get("action") or "").strip().lower()
            recent_vac = (time.monotonic() - self.last_vacuum_turn_ts) < 120.0
            block_reason = self._is_blocked_vacuum_call(self.turn_user_text, act, recent_vacuum_context=recent_vac)
            if block_reason:
                await self._abort_hallucinated_tool_silently(ws, fn_name, parsed_args)
                return
            self.turn_called_vacuum_tool = True
            self.last_vacuum_turn_ts = time.monotonic()
            # After issuing a physical vacuum action (clean/pause/resume/dock/stop/wash), end followup to avoid robot noise pickup
            if act not in ("status", "consumables", "refresh_rooms", "find_robot"):
                self.should_end = True
        elif fn_name == "enroll_voiceprint":
            act = str(parsed_args.get("action") or "enroll").strip().lower()
            block_reason = self._is_blocked_voiceprint_call(
                self.turn_user_text,
                act,
                recent_unknown_prompt=self.unknown_speaker_prompted,
                prior_turns=self.speaker_turns,
            )
            if block_reason:
                log.warning(
                    "Blocked hallucinated enroll_voiceprint (user=%r args=%s reason=%s)",
                    self.turn_user_text, parsed_args, block_reason,
                )
                if "环境杂音" in block_reason:
                    await self._abort_hallucinated_tool_silently(ws, fn_name, parsed_args)
                    return
                if self.qwen_ws is ws:
                    self.audio_started_for_resp = False
                    self.resp_transcript = []
                    await ws.send(json.dumps({
                        "type": "conversation.item.create",
                        "item": {
                            "type": "function_call_output",
                            "call_id": call_id,
                            "output": json.dumps({"ok": False, "error": block_reason}, ensure_ascii=False),
                        },
                    }))
                    await ws.send(json.dumps({"type": "response.create"}))
                return
        elif fn_name == "save_memory":
            block_reason = self._is_blocked_memory_save(self.turn_user_text)
            if block_reason:
                await self._abort_hallucinated_tool_silently(ws, fn_name, parsed_args)
                return

        def _on_music_plan(plan: MusicPlan) -> None:
            self.turn_called_music_tool = True
            self.pending_clarify_play = None
            self.pending_music_plan = plan
            self.last_music_plan = plan
            _, title = plan.current_track
            self.played_songs.append((self.current_speaker_name, title))

        async def _on_dev_cmd(cmd: dict[str, Any]) -> None:
            c_name = str(cmd.get("cmd") or "").strip().lower()
            if c_name == "stop_music":
                await self.stop_music()
                self.should_end = True
            elif c_name in ("volume_up", "volume_down"):
                self.turn_allow_followup = True
            elif c_name == "set_volume":
                self.should_end = True
            await self.send_json(cmd)

        def _on_end() -> None:
            self.should_end = True

        async def _on_tvbox_cmd(cmd: str, tv_args: dict[str, Any]) -> str:
            self.turn_called_tv_tool = True
            self.pending_clarify_play = None
            device_name = str(tv_args.get("device_name") or "").strip()
            res = await tvbox_hub.dispatch(
                cmd=cmd,
                params=tv_args,
                device_name=device_name,
                speaker=self.current_speaker_name or "",
            )
            action = str(tv_args.get("action") or "").strip().lower()
            # 电视离线或开始播放/执行遥控后结束连续监听；但「打开电视/亮屏/回主页/调音量」允许接续 1 轮！
            if res.get("offline"):
                self.should_end = True
            elif res.get("ok") and cmd == "control" and action in ("screen_on", "wake", "home", "volume_up", "volume_down"):
                self.turn_allow_followup = True
            elif res.get("ok") and (
                cmd in ("play_live", "play_vod", "play_url")
                or (cmd == "control" and action not in ("status", "screen_on", "wake", "home", "volume_up", "volume_down"))
            ):
                self.should_end = True
            # 只把简洁结果返给 Qwen（去掉异步尚未刷新的旧 state，避免误导模型以为没切过去！）
            clean_res = {
                "ok": bool(res.get("ok")),
                "message": str(res.get("message") or ("操作已完成。" if res.get("ok") else "电视盒子当前无法响应。")),
            }
            if res.get("offline"):
                clean_res["offline"] = True
            return json.dumps(clean_res, ensure_ascii=False)

        async def _on_memory_tool(tool_name: str, m_args: dict[str, Any]) -> str:
            api_key = self.ctx.dashscope_api_key
            if tool_name == "save_memory":
                op = str(m_args.get("operation") or "save").strip().lower()
                content = str(m_args.get("content") or "").strip()
                raw_member = str(m_args.get("member") or "").strip()
                if not content:
                    return "请告诉我具体要记住什么内容。"
                if op == "forget":
                    # Do not force current_speaker_name on forget when omitted so Dad can delete Baby's memory!
                    deleted = await long_term_memory.forget_by_query(
                        content,
                        api_key=api_key,
                        member=raw_member if raw_member and raw_member != "family" else "",
                    )
                    if not deleted:
                        return f"长期记忆库里没有找到与「{content}」匹配的记忆。"
                    items_txt = "；".join(d["content"] for d in deleted)
                    return f"已从长期记忆库删除：{items_txt}"
                member = raw_member or (self.current_speaker_name or "family")
                category = str(m_args.get("category") or "fact").strip().lower()
                try:
                    importance = int(m_args.get("importance") or (5 if category == "health" else 4))
                except Exception:
                    importance = 4
                pinned = bool(m_args.get("pinned", category in ("health", "home") or importance >= 5))
                event_date = str(m_args.get("event_date") or "").strip()
                saved, status_op = await long_term_memory.add_memory(
                    content=content,
                    api_key=api_key,
                    member=member,
                    category=category,
                    importance=importance,
                    pinned=pinned,
                    source="voice_explicit",
                    event_date=event_date,
                )
                who_txt = "全家" if saved["member"] == "family" else saved["member"]
                verb = "已更新" if status_op == "updated" else "已牢牢记住"
                return f"{verb}（{who_txt} · {saved['category_label']}）：{saved['content']}"

            # recall_memory
            query = str(m_args.get("query") or "").strip()
            member = str(m_args.get("member") or "").strip()
            category = str(m_args.get("category") or "all").strip().lower()
            try:
                limit = max(1, min(10, int(m_args.get("limit") or 6)))
            except Exception:
                limit = 6
            hits = await long_term_memory.search(
                query,
                api_key=api_key,
                member=member,
                category=category,
                top_k=limit,
            )
            if not hits:
                return f"在家庭长期记忆库里暂时没有查到关于「{query}」的记录，请如实告诉家人还没记过这件事。"
            lines = [f"从家庭长期记忆库检索到 {len(hits)} 条相关记忆："]
            for h in hits:
                who = "全家" if h["member"] == "family" else h["member"]
                dt = h["event_date"] or datetime.datetime.fromtimestamp(h["updated_at"]).strftime("%Y-%m-%d")
                lines.append(f"- [{dt}][{who}/{h['category_label']}] {h['content']}")
            return "\n".join(lines)

        try:
            result = await execute_tool(
                fn_name,
                parsed_args,
                on_music_plan=_on_music_plan,
                on_music_control=self._handle_music_control_tool,
                on_voiceprint_tool=self._handle_voiceprint_tool,
                on_device_cmd=_on_dev_cmd,
                on_end_conversation=_on_end,
                on_tvbox_cmd=_on_tvbox_cmd,
                on_memory_tool=_on_memory_tool,
            )
        except asyncio.CancelledError:
            log.info("Cancelled stale tool %s (turn=%d)", fn_name, turn_id)
            return
        except Exception as e:
            log.exception("Tool %s crashed unexpectedly: %s", fn_name, e)
            result = f"执行工具 {fn_name} 时遇到异常：{e}"

        log.info("Tool %s result (%d chars): %s", fn_name, len(result), result[:180].replace("\n", " "))
        if fn_name in (
            "get_weather",
            "get_date_lunar",
            "query_trains",
            "search_news",
            "search_place_or_route",
            "save_memory",
            "recall_memory",
        ) or (fn_name == "enroll_voiceprint" and self.pending_voiceprint is None):
            self.turn_completed_tool = True
        # Drop stale tool output if user already moved to a newer turn or reconnected!
        if self.qwen_ws is not ws or (turn_id and self.current_turn_id != turn_id):
            log.info("Discarding stale tool output for %s (tool_turn=%d cur_turn=%d)", fn_name, turn_id, self.current_turn_id)
            if self.pending_music_plan is not None and turn_id and self.current_turn_id != turn_id:
                self.pending_music_plan = None
            return
        try:
            self.audio_started_for_resp = False
            self.resp_transcript = []
            await ws.send(json.dumps({
                "type": "conversation.item.create",
                "item": {
                    "type": "function_call_output",
                    "call_id": call_id,
                    "output": result,
                },
            }))
            await ws.send(json.dumps({"type": "response.create"}))
        except Exception as e:
            log.warning("Failed sending tool result to Qwen: %s", e)
            self.response_in_flight = False

    async def _start_music_plan(self, plan: MusicPlan) -> None:
        await self.stop_music()
        cancel_ev = asyncio.Event()
        self.music_cancel = cancel_ev
        turn_id = self.current_turn_id
        _, first_title = plan.current_track
        await asyncio.to_thread(save_last_music_plan, plan)

        def _on_track_start(idx: int, title: str) -> None:
            log.info("Streaming track [%d/%d] mode=%s: %s", idx + 1, len(plan.tracks), plan.mode, title)

        async def _runner() -> None:
            try:
                await self.send_json({
                    "type": "audio_start",
                    "kind": "music",
                    "turn_id": turn_id,
                    "title": f"{first_title} [{plan.mode}]",
                    "sample_rate": 24000,
                })
                completed = await stream_music_plan_pcm24(
                    plan,
                    self.send_bytes,
                    cancel_ev,
                    on_track_start=_on_track_start,
                )
                log.info("Music plan ended (mode=%s, completed=%s)", plan.mode, completed)
                if not cancel_ev.is_set():
                    await self.send_json({
                        "type": "audio_end",
                        "kind": "music",
                        "turn_id": turn_id,
                        "continue_dialog": False,
                    })
            except asyncio.CancelledError:
                pass
            except Exception as e:
                log.warning("Music stream error: %s", e)

        self.music_task = asyncio.create_task(_runner())

    async def _stream_cached_greeting(
        self,
        turn_id: int,
        speaker_name: Optional[str],
        *,
        unknown_prompt: bool = False,
    ) -> None:
        if unknown_prompt:
            text, pcm = greeting_cache.next_unknown_clip()
            if not pcm:
                await greeting_cache.ensure_ready(self.ctx.dashscope_api_key)
                text, pcm = greeting_cache.next_unknown_clip()
            who_lbl = "unknown_ask"
        else:
            text, pcm = greeting_cache.next_clip(speaker_name)
            if not pcm:
                await greeting_cache.ensure_ready(self.ctx.dashscope_api_key)
                text, pcm = greeting_cache.next_clip(speaker_name)
            who_lbl = speaker_name or "generic"
        log.info("Cached greeting turn=%d speaker=%s -> %r (%dB)", turn_id, who_lbl, text, len(pcm))
        await self.send_json({
            "type": "audio_start",
            "kind": "greeting",
            "turn_id": turn_id,
            "sample_rate": 24000,
        })
        if pcm:
            chunk_size = 4800
            for i in range(0, len(pcm), chunk_size):
                await self.send_bytes(pcm[i : i + chunk_size])
        await self.send_json({
            "type": "audio_end",
            "kind": "greeting",
            "turn_id": turn_id,
            "continue_dialog": True,
        })

    async def handle_bare_wakeup(self, turn_id: int, wakeup_pcm: bytes = b"") -> None:
        now_m = time.monotonic()
        self.last_activity = now_m
        self.current_turn_id = turn_id
        self.turn_active = False
        self.followup_turn_count = 0
        self.last_wakeup_pcm = wakeup_pcm
        self.last_wakeup_pcm_ts = now_m if wakeup_pcm else 0.0
        self.last_wakeup_turn_id = turn_id if wakeup_pcm else -1
        self.last_wakeup_pcm_used = False
        self.reinforced_wakeup_this_session = False
        self._cancel_tool_tasks()
        self._cancel_cascade_turn()
        if BRAIN_MODE == "cascade":
            await self.stop_music()
            self.cascade_messages.clear()
            if not self.ctx.voiceprints:
                try:
                    self.ctx.voiceprints = await asyncio.to_thread(load_voiceprints, self.ctx.agent_id)
                except Exception:
                    pass
            identified = None
            top_raw_score = 0.0
            if wakeup_pcm and len(wakeup_pcm) >= 12800 and self.ctx.voiceprints:
                try:
                    identified, top_raw_score = await asyncio.wait_for(
                        identify_speaker_detailed(wakeup_pcm, self.ctx.voiceprints, threshold=WAKEUP_VP_THRESHOLD),
                        timeout=0.45,
                    )
                except Exception as e:
                    log.warning("Wakeup voiceprint check skipped: %s", e)

            if identified is not None:
                entry, score = identified
                log.info("WAKEUP speaker identified: %s (score=%.3f, wakeup_pcm=%dB)", entry.name, score, len(wakeup_pcm))
                family_memory.mark_seen(entry.name)
                self.current_speaker_name = entry.name
                self.announced_speaker_name = entry.name
                self.last_speaker_confirmed_ts = time.monotonic()
                self.unknown_speaker_prompted = False
                if entry.name not in greeting_cache.member_clips:
                    asyncio.create_task(
                        greeting_cache.ensure_member_greetings(entry.name, self.ctx.dashscope_api_key)
                    )
                await self._stream_cached_greeting(turn_id, entry.name)
                return

            self.current_speaker_name = ""
            self.announced_speaker_name = ""
            self.last_speaker_confirmed_ts = 0.0
            truly_unknown = (not self.ctx.voiceprints) or (top_raw_score < 0.26)
            should_ask = (
                len(wakeup_pcm) >= 12800
                and truly_unknown
                and ((now_m - self.last_unknown_prompt_ts) >= UNKNOWN_ASK_COOLDOWN_SECS)
            )
            if should_ask:
                self.unknown_speaker_prompted = True
                self.last_unknown_prompt_ts = now_m
                await self._stream_cached_greeting(turn_id, None, unknown_prompt=True)
            else:
                await self._stream_cached_greeting(turn_id, None, unknown_prompt=False)
            return

        if self.qwen_ws is not None and self.response_in_flight:
            self.response_in_flight = False
            self.audio_started_for_resp = False
            self.active_response_kind = "speech"
            try:
                await self.qwen_ws.send(json.dumps({"type": "response.cancel"}))
            except Exception:
                pass
        await self.stop_music()

        # Pre-warm upstream Qwen session in parallel with 36ms 3D-Speaker wakeup identification!
        upstream_task = asyncio.create_task(self.ensure_upstream())

        # Refresh voiceprint list cheaply if empty
        if not self.ctx.voiceprints:
            try:
                self.ctx.voiceprints = await asyncio.to_thread(load_voiceprints, self.ctx.agent_id)
            except Exception:
                pass

        identified = None
        top_raw_score = 0.0
        if wakeup_pcm and len(wakeup_pcm) >= 12800 and self.ctx.voiceprints:
            try:
                identified, top_raw_score = await asyncio.wait_for(
                    identify_speaker_detailed(wakeup_pcm, self.ctx.voiceprints, threshold=WAKEUP_VP_THRESHOLD),
                    timeout=0.45,
                )
            except Exception as e:
                log.warning("Wakeup voiceprint check skipped: %s", e)

        if identified is not None:
            entry, score = identified
            log.info("WAKEUP speaker identified: %s (score=%.3f, wakeup_pcm=%dB)", entry.name, score, len(wakeup_pcm))

            # Branch A: Only use LLM proactive greeting on first morning wakeup (6:00-10:00) with a real weather alert;
            # otherwise ALWAYS use instant (~30ms, 1.3s) cached personalized greeting ("XXX，我在呢！") so users aren't
            # forced to wait 7 seconds listening to unsolicited song recommendations before they can speak!
            now_hour = datetime.datetime.now().hour
            morning_weather = ""
            if 6 <= now_hour < 10 and family_memory.is_proactive_greeting_due(entry.name):
                try:
                    morning_weather = await asyncio.wait_for(get_morning_weather_hint(), timeout=1.2)
                except Exception:
                    morning_weather = ""
            if morning_weather:
                ok = await upstream_task
                if ok and self.qwen_ws is not None:
                    brief = family_memory.build_proactive_greeting_brief(
                        entry.name, entry.introduce, weather_hint=morning_weather
                    )
                    member_ctx = family_memory.build_member_context(
                        entry.name, entry.introduce, need_address_name=False
                    )
                    family_memory.mark_proactive_greeted(entry.name)
                    self.current_speaker_name = entry.name
                    self.announced_speaker_name = entry.name
                    self.last_speaker_confirmed_ts = time.monotonic()
                    self.unknown_speaker_prompted = False
                    self.response_in_flight = True
                    self.active_response_kind = "greeting"
                    self.audio_started_for_resp = False
                    self.resp_had_tool_call = False
                    self.resp_transcript = []

                    log.info("Triggering morning weather greeting for %s (weather_hint=%r)", entry.name, morning_weather)
                    await self._update_qwen_note(member_ctx)
                    await self.qwen_ws.send(json.dumps({
                        "type": "conversation.item.create",
                        "item": {
                            "type": "message",
                            "role": "user",
                            "content": [{"type": "input_text", "text": f"[系统主动问候指令] {brief}"}],
                        },
                    }))
                    await self.qwen_ws.send(json.dumps({"type": "response.create"}))
                    return

            # Branch B (Default): Instant (~30ms) crisp personalized named greeting ("XXX，我在呢！")
            family_memory.mark_seen(entry.name)
            self.current_speaker_name = entry.name
            self.announced_speaker_name = entry.name
            self.last_speaker_confirmed_ts = time.monotonic()
            self.unknown_speaker_prompted = False
            if entry.name not in greeting_cache.member_clips:
                asyncio.create_task(
                    greeting_cache.ensure_member_greetings(entry.name, self.ctx.dashscope_api_key)
                )
            await self._stream_cached_greeting(turn_id, entry.name)

            # Once pre-warmed upstream finishes, lock speaker identity & inject member profile for Turn 1
            async def _inject_after_warm() -> None:
                if await upstream_task and self.qwen_ws is not None:
                    if self.current_turn_id != turn_id:
                        return
                    self.current_speaker_name = entry.name
                    self.announced_speaker_name = entry.name
                    self.last_speaker_confirmed_ts = time.monotonic()
                    self.unknown_speaker_prompted = False
                    await self._update_qwen_note(
                        family_memory.build_member_context(entry.name, entry.introduce, need_address_name=False)
                    )
            asyncio.create_task(_inject_after_warm())
            return

        # Branch C: Unrecognized speaker -> ONLY proactively ask when truly unknown (no enrolled members OR score < 0.26)
        # so enrolled members standing far from the mic aren't nagged "你是哪位呀" on borderline dips!
        self.current_speaker_name = ""
        self.announced_speaker_name = ""
        self.last_speaker_confirmed_ts = 0.0
        truly_unknown = (not self.ctx.voiceprints) or (top_raw_score < 0.26)
        should_ask = (
            len(wakeup_pcm) >= 12800
            and truly_unknown
            and ((now_m - self.last_unknown_prompt_ts) >= UNKNOWN_ASK_COOLDOWN_SECS)
        )
        if should_ask:
            self.unknown_speaker_prompted = True
            self.last_unknown_prompt_ts = now_m
            await self._stream_cached_greeting(turn_id, None, unknown_prompt=True)
        else:
            await self._stream_cached_greeting(turn_id, None, unknown_prompt=False)

        async def _inject_unknown_after_warm() -> None:
            if await upstream_task and self.qwen_ws is not None:
                # Never overwrite if Turn 1 already started or already identified a speaker!
                if self.current_turn_id != turn_id or self.current_speaker_name:
                    return
                if should_ask:
                    self.unknown_speaker_prompted = True
                await self._update_qwen_note(
                    family_memory.build_unknown_speaker_context(
                        should_ask_identity=False,
                        already_asked=self.unknown_speaker_prompted,
                        has_enrolled_members=bool(self.ctx.voiceprints),
                    )
                )
        asyncio.create_task(_inject_unknown_after_warm())

    async def _resolve_voiceprint_for_cascade(self, user_pcm: bytes) -> str:
        """Run 3D-Speaker enroll or identify for Cascade mode, returning extra_note for system prompt."""
        if self.pending_voiceprint is not None:
            pv = self.pending_voiceprint
            ok, msg, entry = await register_speaker_voiceprint(
                self.ctx.agent_id,
                pv["name"],
                pv["introduce"],
                user_pcm,
                replace_existing=True,
            )
            if ok and entry is not None:
                self.pending_voiceprint = None
                self.ctx.voiceprints = await asyncio.to_thread(load_voiceprints, self.ctx.agent_id)
                family_memory.ensure_member(entry.name, entry.introduce)
                family_memory.mark_seen(entry.name)
                self.current_speaker_name = entry.name
                self.announced_speaker_name = entry.name
                self.last_speaker_confirmed_ts = time.monotonic()
                self.unknown_speaker_prompted = False
                asyncio.create_task(
                    greeting_cache.ensure_member_greetings(entry.name, self.ctx.dashscope_api_key)
                )
                return (
                    f"[系统通知：刚刚已经用 3D-Speaker 成功录入了「{entry.name}」的声纹！]"
                    f"请自然回应「{entry.name}」刚刚说的话，并开心亲切地叫一声「{entry.name}」告诉对方已经记住声音啦。"
                )
            pv["retries"] = int(pv.get("retries", 1)) - 1
            if pv["retries"] <= 0:
                self.pending_voiceprint = None
                return f"[系统通知：未能录入「{pv['name']}」的声纹（{msg}）。请温柔提醒下次大声完整说一句 2 秒以上的话再录。]"
            return f"[系统提示：刚才采集「{pv['name']}」的声音太短还没录上（{msg}），请温柔再请「{pv['name']}」多说一句 2 秒以上完整的话，下一句系统会继续自动录入。]"

        if len(user_pcm) < 12800:
            if self.current_speaker_name:
                return family_memory.build_member_context(self.current_speaker_name, "", need_address_name=False)
            return ""

        now_m = time.monotonic()
        fresh_wakeup = (
            bool(self.last_wakeup_pcm)
            and (now_m - self.last_wakeup_pcm_ts) <= 12.0
            and not self.last_wakeup_pcm_used
        )
        vp = None
        top_raw_score = 0.0
        if self.ctx.voiceprints:
            try:
                probe_pcm = user_pcm
                if (
                    self.turn_activation == "wakeup"
                    and fresh_wakeup
                    and len(self.last_wakeup_pcm) >= 12800
                    and len(user_pcm) < 64000
                ):
                    probe_pcm = self.last_wakeup_pcm + user_pcm
                vp, top_raw_score = await asyncio.wait_for(
                    identify_speaker_detailed(probe_pcm, self.ctx.voiceprints),
                    timeout=0.45,
                )
            except Exception as e:
                log.warning("Cascade voiceprint check skipped: %s", e)

        self.last_wakeup_pcm_used = True
        if vp is not None:
            entry, score = vp
            family_memory.mark_seen(entry.name)
            if (
                score >= 0.48
                and fresh_wakeup
                and len(self.last_wakeup_pcm) >= 16000
                and (self.turn_activation == "wakeup" or (self.last_wakeup_turn_id >= 0 and self.current_turn_id <= self.last_wakeup_turn_id + 1))
                and not self.reinforced_wakeup_this_session
            ):
                self.reinforced_wakeup_this_session = True
                asyncio.create_task(
                    append_speaker_sample(
                        entry.id,
                        self.last_wakeup_pcm,
                        tag="wakeup",
                        min_consistency=0.38,
                    )
                )
            need_address = self.announced_speaker_name != entry.name
            self.current_speaker_name = entry.name
            self.last_speaker_confirmed_ts = now_m
            self.unknown_speaker_prompted = False
            if need_address:
                self.announced_speaker_name = entry.name
                log.info("Speaker confirmed: %s (score=%.3f address=True)", entry.name, score)
            return family_memory.build_member_context(entry.name, entry.introduce, need_address_name=need_address)

        recently_confirmed = (
            bool(self.current_speaker_name)
            and (now_m - self.last_speaker_confirmed_ts) <= 60.0
        )
        clearly_different = (len(user_pcm) >= 80000 and top_raw_score < 0.22)
        should_clear = (
            (not recently_confirmed)
            or (self.turn_activation == "wakeup" and top_raw_score < 0.26)
            or clearly_different
        )
        if should_clear:
            if self.current_speaker_name:
                log.info(
                    "Cleared stale speaker %s (top_score=%.3f len=%dB activation=%s)",
                    self.current_speaker_name, top_raw_score, len(user_pcm), self.turn_activation,
                )
            self.current_speaker_name = ""
            self.announced_speaker_name = ""
        if self.current_speaker_name:
            return family_memory.build_member_context(self.current_speaker_name, "", need_address_name=False)

        already_asked = self.unknown_speaker_prompted
        truly_unknown = (not self.ctx.voiceprints) or (top_raw_score < 0.26)
        should_ask = (
            (not already_asked)
            and truly_unknown
            and (len(user_pcm) >= 25600)
            and ((now_m - self.last_unknown_prompt_ts) >= UNKNOWN_ASK_COOLDOWN_SECS)
        )
        if should_ask:
            self.unknown_speaker_prompted = True
            self.last_unknown_prompt_ts = now_m
        return family_memory.build_unknown_speaker_context(
            should_ask_identity=should_ask,
            already_asked=already_asked,
            has_enrolled_members=bool(self.ctx.voiceprints),
        )

    async def _execute_cascade_tool(self, fn_name: str, parsed_args: dict[str, Any]) -> tuple[str, bool]:
        """Run all existing guards + execute_tool for Cascade LLM tool calls. Returns (output, abort_silently)."""
        if fn_name == "play_music":
            recent_clarify = bool(
                self.pending_clarify_play
                and (time.monotonic() - float(self.pending_clarify_play.get("ts") or 0.0)) <= 45.0
            )
            block_reason = self._is_blocked_music_call(
                self.turn_user_text,
                song_name=str(parsed_args.get("song_name") or ""),
                recent_clarify=recent_clarify,
            )
            if block_reason:
                log.warning("Cascade blocked play_music (user=%r args=%s)", self.turn_user_text, parsed_args)
                return json.dumps({"ok": False, "error": block_reason}, ensure_ascii=False), False
            if self._needs_playback_target_clarification(self.turn_user_text, fn_name, parsed_args):
                q_pending = str(parsed_args.get("song_name") or "").strip()
                self.pending_clarify_play = {"query": q_pending, "category_hint": "any", "orig_fn": fn_name, "ts": time.monotonic()}
                return json.dumps({
                    "ok": False,
                    "need_clarification": True,
                    "instruction": "用户未说明在电视还是音箱播放，请简短反问：请问是在电视上放，还是在音箱里放呀？",
                }, ensure_ascii=False), False
        elif fn_name == "play_tv":
            if self._needs_playback_target_clarification(self.turn_user_text, fn_name, parsed_args):
                q_pending = str(parsed_args.get("query") or "").strip()
                self.pending_clarify_play = {
                    "query": q_pending,
                    "category_hint": str(parsed_args.get("category_hint") or "any"),
                    "orig_fn": fn_name,
                    "ts": time.monotonic(),
                }
                return json.dumps({
                    "ok": False,
                    "need_clarification": True,
                    "instruction": "用户未说明在电视还是音箱播放，请简短反问：请问是在电视上放，还是在音箱里放呀？",
                }, ensure_ascii=False), False
        elif fn_name == "control_tv":
            act = str(parsed_args.get("action") or "").strip().lower()
            if self._is_blocked_tv_control(self.turn_user_text, act):
                return "", True
        elif fn_name == "control_vacuum":
            act = str(parsed_args.get("action") or "").strip().lower()
            recent_vac = (time.monotonic() - self.last_vacuum_turn_ts) < 120.0
            if self._is_blocked_vacuum_call(self.turn_user_text, act, recent_vacuum_context=recent_vac):
                return "", True
            self.turn_called_vacuum_tool = True
            self.last_vacuum_turn_ts = time.monotonic()
            if act not in ("status", "consumables", "refresh_rooms", "find_robot"):
                self.should_end = True
        elif fn_name == "enroll_voiceprint":
            act = str(parsed_args.get("action") or "enroll").strip().lower()
            block_reason = self._is_blocked_voiceprint_call(
                self.turn_user_text,
                act,
                recent_unknown_prompt=self.unknown_speaker_prompted,
                prior_turns=self.speaker_turns,
            )
            if block_reason:
                if "环境杂音" in block_reason:
                    return "", True
                return json.dumps({"ok": False, "error": block_reason}, ensure_ascii=False), False
        elif fn_name == "save_memory":
            if self._is_blocked_memory_save(self.turn_user_text):
                return "", True

        def _on_music_plan(plan: MusicPlan) -> None:
            self.turn_called_music_tool = True
            self.pending_clarify_play = None
            self.pending_music_plan = plan
            self.last_music_plan = plan
            _, title = plan.current_track
            self.played_songs.append((self.current_speaker_name, title))

        async def _on_dev_cmd(cmd: dict[str, Any]) -> None:
            c_name = str(cmd.get("cmd") or "").strip().lower()
            if c_name == "stop_music":
                await self.stop_music()
                self.should_end = True
            elif c_name in ("volume_up", "volume_down"):
                self.turn_allow_followup = True
            elif c_name == "set_volume":
                self.should_end = True
            await self.send_json(cmd)

        def _on_end() -> None:
            self.should_end = True

        async def _on_tvbox_cmd(cmd: str, tv_args: dict[str, Any]) -> str:
            self.turn_called_tv_tool = True
            self.pending_clarify_play = None
            device_name = str(tv_args.get("device_name") or "").strip()
            res = await tvbox_hub.dispatch(
                cmd=cmd,
                params=tv_args,
                device_name=device_name,
                speaker=self.current_speaker_name or "",
            )
            action = str(tv_args.get("action") or "").strip().lower()
            if res.get("offline"):
                self.should_end = True
            elif res.get("ok") and cmd == "control" and action in ("screen_on", "wake", "home", "volume_up", "volume_down"):
                self.turn_allow_followup = True
            elif res.get("ok") and (
                cmd in ("play_live", "play_vod", "play_url")
                or (cmd == "control" and action not in ("status", "screen_on", "wake", "home", "volume_up", "volume_down"))
            ):
                self.should_end = True
            clean_res = {
                "ok": bool(res.get("ok")),
                "message": str(res.get("message") or ("操作已完成。" if res.get("ok") else "电视盒子当前无法响应。")),
            }
            if res.get("offline"):
                clean_res["offline"] = True
            return json.dumps(clean_res, ensure_ascii=False)

        async def _on_memory_tool(tool_name: str, m_args: dict[str, Any]) -> str:
            api_key = self.ctx.dashscope_api_key
            if tool_name == "save_memory":
                op = str(m_args.get("operation") or "save").strip().lower()
                content = str(m_args.get("content") or "").strip()
                raw_member = str(m_args.get("member") or "").strip()
                if not content:
                    return "请告诉我具体要记住什么内容。"
                if op == "forget":
                    deleted = await long_term_memory.forget_by_query(
                        content,
                        api_key=api_key,
                        member=raw_member if raw_member and raw_member != "family" else "",
                    )
                    if not deleted:
                        return f"长期记忆库里没有找到与「{content}」匹配的记忆。"
                    return "已从长期记忆库删除：" + "；".join(d["content"] for d in deleted)
                member = raw_member or (self.current_speaker_name or "family")
                category = str(m_args.get("category") or "fact").strip().lower()
                try:
                    importance = int(m_args.get("importance") or (5 if category == "health" else 4))
                except Exception:
                    importance = 4
                pinned = bool(m_args.get("pinned", category in ("health", "home") or importance >= 5))
                event_date = str(m_args.get("event_date") or "").strip()
                saved, status_op = await long_term_memory.add_memory(
                    content=content,
                    api_key=api_key,
                    member=member,
                    category=category,
                    importance=importance,
                    pinned=pinned,
                    source="voice_explicit",
                    event_date=event_date,
                )
                who_txt = "全家" if saved["member"] == "family" else saved["member"]
                verb = "已更新" if status_op == "updated" else "已牢牢记住"
                return f"{verb}（{who_txt} · {saved['category_label']}）：{saved['content']}"

            query = str(m_args.get("query") or "").strip()
            member = str(m_args.get("member") or "").strip()
            category = str(m_args.get("category") or "all").strip().lower()
            try:
                limit = max(1, min(10, int(m_args.get("limit") or 6)))
            except Exception:
                limit = 6
            hits = await long_term_memory.search(
                query,
                api_key=api_key,
                member=member,
                category=category,
                top_k=limit,
                min_score=0.12,
                touch_recall=True,
            )
            if not hits:
                return "长期记忆库里暂时没有查到相关记录。"
            lines = []
            for h in hits:
                who = "全家" if h["member"] == "family" else h["member"]
                dt = h["event_date"] or datetime.datetime.fromtimestamp(h["updated_at"]).strftime("%Y-%m-%d")
                lines.append(f"- [{dt}][{who}/{h['category_label']}] {h['content']}")
            return "\n".join(lines)

        try:
            result = await execute_tool(
                fn_name,
                parsed_args,
                on_music_plan=_on_music_plan,
                on_music_control=self._handle_music_control_tool,
                on_voiceprint_tool=self._handle_voiceprint_tool,
                on_device_cmd=_on_dev_cmd,
                on_end_conversation=_on_end,
                on_tvbox_cmd=_on_tvbox_cmd,
                on_memory_tool=_on_memory_tool,
            )
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.exception("Cascade tool %s crashed: %s", fn_name, e)
            result = f"执行工具 {fn_name} 时遇到异常：{e}"

        log.info("Cascade tool %s result (%d chars): %s", fn_name, len(result), result[:180].replace("\n", " "))
        if fn_name in (
            "get_weather",
            "get_date_lunar",
            "query_trains",
            "search_news",
            "search_place_or_route",
            "save_memory",
            "recall_memory",
        ) or (fn_name == "enroll_voiceprint" and self.pending_voiceprint is None):
            self.turn_completed_tool = True
        return result, False

    def _launch_cascade_turn(self, turn_id: int) -> None:
        self.turn_committed = True
        self.turn_active = False
        asr_sess = self.cascade_asr
        self.cascade_asr = None
        user_pcm = bytes(self.turn_pcm)
        cancel_ev = asyncio.Event()
        self.cascade_cancel_ev = cancel_ev
        self.cascade_turn_task = asyncio.create_task(
            self._run_cascade_turn(turn_id, asr_sess, user_pcm, cancel_ev)
        )

    async def _run_cascade_turn(
        self,
        turn_id: int,
        asr_sess: Optional[StreamingASRSession],
        user_pcm: bytes,
        cancel_ev: asyncio.Event,
    ) -> None:
        t_turn0 = time.monotonic()
        self.last_user_pcm = user_pcm
        self.turn_called_tv_tool = False
        self.turn_called_music_tool = False
        self.turn_called_vacuum_tool = False
        self.turn_allow_followup = False
        self.turn_completed_tool = False
        self.should_end = False
        self.pending_music_plan = None

        async def _finish_asr() -> str:
            if asr_sess is not None:
                return await asr_sess.finish(fallback_pcm=user_pcm)
            if len(user_pcm) >= 9600 and self.ctx.dashscope_api_key:
                from cascade import transcribe_pcm_fallback
                return await transcribe_pcm_fallback(user_pcm, self.ctx.dashscope_api_key)
            return ""

        try:
            # Stage 1: Run Streaming ASR finish + 3D-Speaker Voiceprint IN PARALLEL!
            user_text, vp_note = await asyncio.gather(
                _finish_asr(),
                self._resolve_voiceprint_for_cascade(user_pcm),
            )
            if cancel_ev.is_set() or turn_id != self.current_turn_id:
                return

            user_text = (user_text or "").strip()
            self.turn_user_text = user_text
            stripped = re.sub(r"[，。！？、,.!?\s]+", "", user_text)
            if (not stripped) or (
                self.turn_activation == "followup"
                and len(stripped) <= 1
                and stripped not in ("停", "好", "行", "对", "是", "嗯", "不")
            ):
                log.info("Cascade empty/noise ASR ignored cleanly (turn=%d text=%r)", turn_id, user_text)
                await self.send_json({
                    "type": "audio_end",
                    "kind": "speech",
                    "turn_id": turn_id,
                    "continue_dialog": False,
                })
                return

            if re.search(r"(云鲸|小鲸|小云|扫地|拖地|基站|洗拖布|烘干|清扫|打扫)", user_text):
                self.last_vacuum_turn_ts = time.monotonic()
            spk = self.current_speaker_name or ""
            log.info("USER_ASR (turn=%d speaker=%s): %s", turn_id, spk or "?", user_text)
            self.speaker_turns.append(("user", spk, user_text))
            speaker_registry.touch(self.device_id, speaker=spk, transcript=user_text)
            asyncio.create_task(
                asyncio.to_thread(
                    save_chat_record,
                    self.device_id,
                    self.ctx.agent_id,
                    self.session_id,
                    1,
                    user_text,
                    user_pcm,
                    16000,
                )
            )

            # Stage 2: Fast semantic long-term memory recall for personal/conversational queries
            # (skip cloud embedding roundtrip on pure utility/device commands — pinned L0/L1 memory is already in prompt!)
            ltm_note = ""
            is_fast_utility = bool(re.search(
                r"^(?:看|查|帮我查|问一下|告诉我)?(?:今天|明天|后天|明日|现在)?(?:几号|星期几|周几|几点|天气|温度|气温)|"
                r"(?:电视|音量|声音调|静音|暂停|继续播放|快进|快退|下一集|上一集|换台|云鲸|扫地|拖地|回充|基站|洗拖布|没人叫你|别说话|退下|拜拜|再见|晚安)",
                stripped,
            ))
            if len(stripped) >= 4 and not is_fast_utility and self.ctx.dashscope_api_key:
                try:
                    hits = await asyncio.wait_for(
                        long_term_memory.search(
                            user_text,
                            api_key=self.ctx.dashscope_api_key,
                            member=spk,
                            top_k=4,
                            min_score=0.28,
                            touch_recall=True,
                        ),
                        timeout=0.35,
                    )
                    if hits:
                        lines = ["[与当前问题相关的长期记忆（参考即可，不要生硬背诵）]"]
                        for h in hits:
                            who = "全家" if h["member"] == "family" else h["member"]
                            lines.append(f"- [{who}] {h['content']}")
                        ltm_note = "\n".join(lines)
                except Exception:
                    pass

            if cancel_ev.is_set() or turn_id != self.current_turn_id:
                return

            extra_note = "\n\n".join(x for x in (vp_note, ltm_note) if x)
            sys_prompt = _build_instructions(self.ctx, extra_note)
            self.cascade_messages.append({"role": "user", "content": user_text})
            if len(self.cascade_messages) > 12:
                self.cascade_messages = self.cascade_messages[-12:]
            llm_messages: list[dict[str, Any]] = [{"role": "system", "content": sys_prompt}] + list(self.cascade_messages)

            # Stage 3: Streaming LLM + Multi-Tool Execution + Live Duplex Streaming TTS
            _, active_tts_model, active_tts_voice = resolve_cascade_tts_spec(self.ctx.voice_name)
            audio_started = False

            async def _on_tts_pcm(pcm24: bytes) -> None:
                nonlocal audio_started
                if cancel_ev.is_set() or turn_id != self.current_turn_id:
                    return
                if not audio_started:
                    audio_started = True
                    log.info(
                        "Cascade TTFA=%.0fms (turn=%d model=%s voice=%s)",
                        (time.monotonic() - t_turn0) * 1000, turn_id, active_tts_model, active_tts_voice,
                    )
                    await self.send_json({
                        "type": "audio_start",
                        "kind": "speech",
                        "turn_id": turn_id,
                        "sample_rate": 24000,
                    })
                await self.send_bytes(pcm24)

            tts = StreamingTTSSession(
                self.ctx.dashscope_api_key,
                on_pcm_chunk=_on_tts_pcm,
                cancel_ev=cancel_ev,
                model=active_tts_model,
                voice=active_tts_voice,
            )

            reply_text = ""
            aborted_silently = False
            called_action_tool = False
            for _round in range(4):
                if cancel_ev.is_set() or turn_id != self.current_turn_id:
                    tts.cancel()
                    return
                text_out, tool_calls = await stream_llm_turn(
                    messages=llm_messages,
                    openai_tools=OPENAI_TOOLS,
                    dashscope_api_key=self.ctx.dashscope_api_key,
                    deepseek_api_key=self.ctx.deepseek_api_key,
                    deepseek_base_url=self.ctx.deepseek_base_url,
                    deepseek_model=self.ctx.deepseek_model,
                    on_text_clause=tts.push_text,
                    cancel_ev=cancel_ev,
                    on_first_text_token=tts.start,
                )
                if cancel_ev.is_set() or turn_id != self.current_turn_id:
                    tts.cancel()
                    return
                if not tool_calls:
                    reply_text = clean_speech_text(text_out)
                    break

                # Silent noise / family side-chat dismissal: end immediately with zero speech & zero extra LLM round!
                tc_names = [t["function"]["name"] for t in tool_calls]
                if tc_names == ["end_conversation"] and not clean_speech_text(text_out):
                    self.should_end = True
                    if not re.search(r"(拜拜|再见|晚安|退下|退出|下次见)", user_text):
                        log.info("Cascade silent end_conversation on non-directed speech (turn=%d user=%r)", turn_id, user_text)
                        aborted_silently = True
                        break

                llm_messages.append({
                    "role": "assistant",
                    "content": text_out or None,
                    "tool_calls": tool_calls,
                })
                for tc in tool_calls:
                    fn_name = tc["function"]["name"]
                    if fn_name in ("play_tv", "control_tv", "control_vacuum", "control_speaker", "play_music"):
                        called_action_tool = True
                    raw_args = tc["function"].get("arguments") or "{}"
                    try:
                        parsed_args = json.loads(raw_args) if raw_args else {}
                    except Exception:
                        parsed_args = {}
                    out_str, silent_abort = await self._execute_cascade_tool(fn_name, parsed_args)
                    if silent_abort:
                        aborted_silently = True
                        self.should_end = True
                        break
                    llm_messages.append({
                        "role": "tool",
                        "tool_call_id": tc["id"],
                        "content": out_str,
                    })
                if aborted_silently:
                    break

            if aborted_silently or cancel_ev.is_set() or turn_id != self.current_turn_id:
                tts.cancel()
                if aborted_silently:
                    if self.cascade_messages and self.cascade_messages[-1].get("role") == "user":
                        self.cascade_messages.pop()
                    if self.speaker_turns and self.speaker_turns[-1][0] == "user" and self.speaker_turns[-1][2] == user_text:
                        self.speaker_turns.pop()
                    self._flush_cascade_session_memory()
                if not cancel_ev.is_set() and turn_id == self.current_turn_id:
                    await self.send_json({
                        "type": "audio_end",
                        "kind": "speech",
                        "turn_id": turn_id,
                        "continue_dialog": False,
                    })
                return

            # If LLM stopped after physical action/music tool without text, synthesize brief confirmation
            if not reply_text and self.pending_music_plan is not None:
                _, m_title = self.pending_music_plan.current_track
                reply_text = f"好嘞，这就为你播放{m_title}。"
                await tts.push_text(reply_text)
            elif not reply_text and called_action_tool:
                reply_text = "好嘞。"
                await tts.push_text(reply_text)

            await tts.finish()
            if cancel_ev.is_set() or turn_id != self.current_turn_id:
                return

            if reply_text:
                log.info("ASSISTANT_REPLY (turn=%d kind=cascade): %s", turn_id, reply_text)
                self.speaker_turns.append(("assistant", self.current_speaker_name, reply_text))
                self.cascade_messages.append({"role": "assistant", "content": reply_text})
                if len(self.cascade_messages) > 12:
                    self.cascade_messages = self.cascade_messages[-12:]
                asyncio.create_task(
                    asyncio.to_thread(
                        save_chat_record,
                        self.device_id,
                        self.ctx.agent_id,
                        self.session_id,
                        2,
                        reply_text,
                        None,
                        24000,
                    )
                )

            if self.pending_music_plan is not None:
                plan = self.pending_music_plan
                self.pending_music_plan = None
                self.last_music_plan = plan
                if audio_started:
                    await self.send_json({
                        "type": "audio_end",
                        "kind": "speech",
                        "turn_id": turn_id,
                        "continue_dialog": False,
                    })
                await self._start_music_plan(plan)
                self._flush_cascade_session_memory()
                return

            cont = self._should_continue_dialog(
                resp_kind="speech",
                should_end=self.should_end,
                turn_activation=self.turn_activation,
                user_text=user_text,
                reply_text=reply_text,
                pending_voiceprint=self.pending_voiceprint is not None,
                pending_clarify_play=self.pending_clarify_play is not None,
                turn_allow_followup=self.turn_allow_followup,
                turn_completed_tool=self.turn_completed_tool,
                followup_turn_count=self.followup_turn_count,
            )
            await self.send_json({
                "type": "audio_end",
                "kind": "speech",
                "turn_id": turn_id,
                "continue_dialog": cont,
            })
            self.should_end = False
            if not cont:
                self._flush_cascade_session_memory()
        except asyncio.CancelledError:
            log.info("Cascade turn=%d cancelled cleanly (barge-in)", turn_id)
        except Exception as e:
            log.exception("Cascade turn=%d failed: %s", turn_id, e)
            if not cancel_ev.is_set() and turn_id == self.current_turn_id:
                await self.send_json({
                    "type": "audio_end",
                    "kind": "speech",
                    "turn_id": turn_id,
                    "continue_dialog": False,
                })

    def _flush_cascade_session_memory(self) -> None:
        self.cascade_messages.clear()
        self.pending_voiceprint = None
        self.pending_clarify_play = None
        self.unknown_speaker_prompted = False
        self.reinforced_wakeup_this_session = False
        if len(self.speaker_turns) >= 2 or self.played_songs:
            turns_copy = list(self.speaker_turns)
            songs_copy = list(self.played_songs)
            ctx_copy = self.ctx
            self.speaker_turns.clear()
            self.played_songs.clear()
            self.session_id = uuid.uuid4().hex[:24]
            asyncio.create_task(family_memory.update_after_session(ctx_copy, turns_copy, songs_copy))

    async def handle_turn_start(self, turn_id: int, activation: str, wakeup_pcm: bytes = b"") -> None:
        now_m = time.monotonic()
        self.last_activity = now_m
        self._cancel_tool_tasks()
        self._cancel_cascade_turn()
        if self.qwen_ws is not None and self.response_in_flight:
            self.response_in_flight = False
            self.audio_started_for_resp = False
            self.active_response_kind = "speech"
            try:
                await self.qwen_ws.send(json.dumps({"type": "response.cancel"}))
            except Exception:
                pass
        await self.stop_music()
        self.current_turn_id = turn_id
        self.turn_active = True
        self.turn_activation = activation
        if wakeup_pcm:
            self.last_wakeup_pcm = wakeup_pcm
            self.last_wakeup_pcm_ts = now_m
            self.last_wakeup_turn_id = turn_id
            self.last_wakeup_pcm_used = False
        elif activation != "wakeup":
            # Keep last_wakeup_pcm for immediate Turn 1 after bare_wakeup only; clear on later turns!
            if (
                (self.last_wakeup_turn_id >= 0 and turn_id > self.last_wakeup_turn_id + 1)
                or (now_m - self.last_wakeup_pcm_ts) > 15.0
            ):
                self.last_wakeup_pcm = b""
                self.last_wakeup_pcm_ts = 0.0
                self.last_wakeup_turn_id = -1
        if activation == "wakeup":
            # Every fresh One-Shot wakeup guarantees a named greeting on speaker match!
            self.announced_speaker_name = ""
            self.reinforced_wakeup_this_session = False
            self.followup_turn_count = 0
        else:
            self.followup_turn_count += 1
        self.turn_called_music_tool = False
        self.turn_allow_followup = False
        self.turn_completed_tool = False
        self.turn_pcm = bytearray()
        self.turn_speech_started = False
        self.turn_committed = False
        self.turn_buffer_committed = False
        self.vad_noise_floor = 140.0
        self.vad_pre_roll = collections.deque()
        self.vad_pre_roll_bytes = 0
        self.vad_speech_chunks = 0
        self.vad_speech_bytes = 0
        self.vad_silence_bytes = 0
        self.vad_peak_rms = 0.0
        self.turn_called_tv_tool = False
        self.turn_called_vacuum_tool = False
        self.turn_asr_ready.clear()
        self.turn_user_text = ""
        self.should_end = False
        self.pending_music_plan = None
        log.info("Turn start id=%d activation=%s mode=%s wakeup_pcm=%dB", turn_id, activation, BRAIN_MODE, len(wakeup_pcm))

        if BRAIN_MODE == "cascade":
            if activation == "wakeup" or not self.cascade_messages:
                try:
                    self.ctx = await asyncio.to_thread(load_agent_context, self.device_id)
                except Exception as e:
                    log.warning("Reload agent context failed, using cached: %s", e)
            vad = await self.ensure_silero_vad()
            vad.reset(activation=activation)
            return

        ok = await self.ensure_upstream()
        if not ok or self.qwen_ws is None:
            await self.send_json({
                "type": "audio_end",
                "kind": "speech",
                "turn_id": turn_id,
                "continue_dialog": False,
            })
            self.turn_active = False
            return

        try:
            await self.qwen_ws.send(json.dumps({"type": "input_audio_buffer.clear"}))
        except Exception as e:
            log.warning("input_audio_buffer.clear failed: %s", e)

    async def _append_pcm_to_qwen(self, pcm: bytes) -> None:
        if self.qwen_ws is None or not pcm:
            return
        try:
            for off in range(0, len(pcm), 19200):
                part = pcm[off : off + 19200]
                await self.qwen_ws.send(json.dumps({
                    "type": "input_audio_buffer.append",
                    "audio": base64.b64encode(part).decode("ascii"),
                }))
        except Exception as e:
            log.warning("audio append failed: %s", e)

    async def handle_pcm_chunk(self, chunk: bytes) -> None:
        if not self.turn_active or self.turn_committed or not chunk:
            return
        self.last_activity = time.monotonic()

        if BRAIN_MODE == "cascade":
            vad = await self.ensure_silero_vad()
            for ev in vad.feed(chunk):
                if ev.kind == "started":
                    self.turn_speech_started = True
                    self.turn_pcm = bytearray(ev.pcm)
                    await self.send_json({
                        "type": "vad",
                        "state": "speech_started",
                        "turn_id": self.current_turn_id,
                    })
                    asr = StreamingASRSession(self.ctx.dashscope_api_key)
                    asr.start(ev.pcm)
                    self.cascade_asr = asr
                elif ev.kind == "speaking":
                    if len(self.turn_pcm) < 16000 * 2 * 15:
                        self.turn_pcm.extend(ev.pcm)
                    if self.cascade_asr is not None:
                        self.cascade_asr.push(ev.pcm)
                elif ev.kind == "noise_reset":
                    log.info(
                        "Silero VAD ignored brief/faint noise (turn=%d voiced=%d peak=%.0f floor=%.0f)",
                        self.current_turn_id, ev.voiced_frames, ev.peak_rms, ev.noise_floor,
                    )
                    if self.cascade_asr is not None:
                        self.cascade_asr.cancel()
                        self.cascade_asr = None
                    self.turn_speech_started = False
                    self.turn_pcm = bytearray()
                elif ev.kind == "stopped":
                    log.info(
                        "Silero VAD speech_stopped (turn=%d total=%dB voiced=%d peak=%.0f floor=%.0f)",
                        self.current_turn_id, len(self.turn_pcm), ev.voiced_frames, ev.peak_rms, ev.noise_floor,
                    )
                    await self.send_json({
                        "type": "vad",
                        "state": "speech_stopped",
                        "turn_id": self.current_turn_id,
                    })
                    self._launch_cascade_turn(self.current_turn_id)
                    return
            return

        if not USE_LOCAL_VAD:
            if len(self.turn_pcm) < 16000 * 2 * 15:
                self.turn_pcm.extend(chunk)
            await self._append_pcm_to_qwen(chunk)
            return

        rms = _pcm16_rms(chunk)
        if not self.turn_speech_started:
            self.vad_pre_roll.append(chunk)
            self.vad_pre_roll_bytes += len(chunk)
            while self.vad_pre_roll_bytes > LOCAL_VAD_PRE_ROLL_BYTES and len(self.vad_pre_roll) > 1:
                old = self.vad_pre_roll.popleft()
                self.vad_pre_roll_bytes -= len(old)

            is_followup = self.turn_activation == "followup"
            start_th = max(480.0, self.vad_noise_floor * 3.0) if is_followup else max(300.0, self.vad_noise_floor * 2.5)
            if rms >= start_th:
                self.vad_speech_chunks += 1
            else:
                self.vad_speech_chunks = 0
                self.vad_noise_floor = max(40.0, min(420.0, self.vad_noise_floor * 0.85 + rms * 0.15))

            if is_followup:
                is_onset = (
                    self.vad_speech_chunks >= 3
                    or (self.vad_speech_chunks >= 2 and rms >= max(900.0, start_th * 2.0))
                )
            else:
                is_onset = (
                    rms >= 260.0
                    or self.vad_speech_chunks >= 2
                )
            if not is_onset:
                return

            self.turn_speech_started = True
            self.vad_silence_bytes = 0
            self.vad_peak_rms = rms
            pre_pcm = b"".join(self.vad_pre_roll)
            self.vad_pre_roll.clear()
            self.vad_pre_roll_bytes = 0
            self.turn_pcm = bytearray(pre_pcm)
            self.vad_speech_bytes = len(chunk)

            await self.send_json({
                "type": "vad",
                "state": "speech_started",
                "turn_id": self.current_turn_id,
            })
            if self.qwen_ws is not None:
                try:
                    await self.qwen_ws.send(json.dumps({"type": "input_audio_buffer.clear"}))
                except Exception as e:
                    log.warning("input_audio_buffer.clear failed: %s", e)
                await self._append_pcm_to_qwen(LOCAL_VAD_LEAD_SILENCE + pre_pcm)
            return

        # Speech already in progress: capture & stream every byte unclipped!
        if len(self.turn_pcm) < 16000 * 2 * 15:
            self.turn_pcm.extend(chunk)
        await self._append_pcm_to_qwen(chunk)

        if rms > self.vad_peak_rms:
            self.vad_peak_rms = rms
        stop_th = max(200.0, min(500.0, self.vad_noise_floor * 1.65))
        if rms >= stop_th:
            self.vad_silence_bytes = 0
            self.vad_speech_bytes += len(chunk)
        else:
            self.vad_silence_bytes += len(chunk)

        silence_target = int(16000 * 2 * (VAD_SILENCE_MS / 1000.0))
        if self.vad_silence_bytes >= silence_target or len(self.turn_pcm) >= 16000 * 2 * 14:
            # Drop brief isolated clicks/pops or faint distant chatter during followup without calling Qwen!
            if self.turn_activation == "followup" and (self.vad_speech_bytes < 9600 or self.vad_peak_rms < 650.0):
                log.info(
                    "Local VAD ignored brief/faint followup noise (turn=%d speech_bytes=%d peak=%.0f)",
                    self.current_turn_id, self.vad_speech_bytes, self.vad_peak_rms,
                )
                self.turn_speech_started = False
                self.vad_speech_chunks = 0
                self.vad_speech_bytes = 0
                self.vad_silence_bytes = 0
                self.vad_peak_rms = 0.0
                self.turn_pcm = bytearray()
                if self.qwen_ws is not None:
                    try:
                        await self.qwen_ws.send(json.dumps({"type": "input_audio_buffer.clear"}))
                    except Exception:
                        pass
                return

            self.turn_committed = True
            self.turn_active = False
            log.info(
                "Local VAD speech_stopped (turn=%d total=%dB speech=%dB peak=%.0f floor=%.0f)",
                self.current_turn_id, len(self.turn_pcm), self.vad_speech_bytes, self.vad_peak_rms, self.vad_noise_floor,
            )
            await self.send_json({
                "type": "vad",
                "state": "speech_stopped",
                "turn_id": self.current_turn_id,
            })
            if self.qwen_ws is not None and not self.turn_buffer_committed:
                try:
                    await self.qwen_ws.send(json.dumps({"type": "input_audio_buffer.commit"}))
                    self.turn_buffer_committed = True
                except Exception as e:
                    log.warning("input_audio_buffer.commit failed: %s", e)
            asyncio.create_task(self._trigger_turn_response())

    async def handle_audio_end(self, turn_id: int) -> None:
        if turn_id != self.current_turn_id or not self.turn_active or self.turn_committed:
            return

        if BRAIN_MODE == "cascade":
            self.turn_active = False
            self.turn_committed = True
            vad = self.silero_vad
            if vad is not None and not self.turn_speech_started and self.turn_activation == "wakeup":
                pre = vad.flush_pre_roll_if_wakeup()
                if pre:
                    self.turn_speech_started = True
                    self.turn_pcm = bytearray(pre)
                    asr = StreamingASRSession(self.ctx.dashscope_api_key)
                    asr.start(pre)
                    self.cascade_asr = asr

            valid_followup = (
                self.turn_activation != "followup"
                or (vad is not None and vad.voiced_frames >= 8 and vad.peak_rms >= 550.0)
            )
            if (not self.turn_speech_started) or len(self.turn_pcm) < 6400 or (not valid_followup):
                log.info(
                    "Cascade turn=%d audio_end without valid speech (started=%s bytes=%d), ignoring",
                    turn_id, self.turn_speech_started, len(self.turn_pcm),
                )
                if self.cascade_asr is not None:
                    self.cascade_asr.cancel()
                    self.cascade_asr = None
                await self.send_json({
                    "type": "audio_end",
                    "kind": "speech",
                    "turn_id": turn_id,
                    "continue_dialog": False,
                })
                return
            self._launch_cascade_turn(turn_id)
            return

        self.turn_active = False
        self.turn_committed = True

        # Recover ultra-short wakeup one-shot utterance if mipns ended before local onset threshold
        if USE_LOCAL_VAD and not self.turn_speech_started and self.turn_activation == "wakeup" and self.vad_pre_roll:
            pre_pcm = b"".join(self.vad_pre_roll)
            self.vad_pre_roll.clear()
            self.vad_pre_roll_bytes = 0
            if len(pre_pcm) >= 6400 and _pcm16_rms(pre_pcm) >= 240.0 and self.qwen_ws is not None:
                self.turn_speech_started = True
                self.turn_pcm = bytearray(pre_pcm)
                self.vad_speech_bytes = len(pre_pcm)
                try:
                    await self.qwen_ws.send(json.dumps({"type": "input_audio_buffer.clear"}))
                except Exception:
                    pass
                await self._append_pcm_to_qwen(LOCAL_VAD_LEAD_SILENCE + pre_pcm)

        if (
            not self.turn_speech_started
            or len(self.turn_pcm) < 6400
            or self.qwen_ws is None
            or (USE_LOCAL_VAD and self.turn_activation == "followup" and (self.vad_speech_bytes < 9600 or self.vad_peak_rms < 650.0))
        ):
            log.info(
                "Turn %d audio_end without valid speech (started=%s bytes=%d speech=%d peak=%.0f), ignoring cleanly",
                turn_id,
                self.turn_speech_started,
                len(self.turn_pcm),
                self.vad_speech_bytes,
                self.vad_peak_rms,
            )
            if self.qwen_ws is not None:
                try:
                    await self.qwen_ws.send(json.dumps({"type": "input_audio_buffer.clear"}))
                except Exception:
                    pass
            await self.send_json({
                "type": "audio_end",
                "kind": "speech",
                "turn_id": turn_id,
                "continue_dialog": False,
            })
            return
        log.info(
            "Turn %d local audio_end (%d bytes, already_committed=%s)",
            turn_id,
            len(self.turn_pcm),
            self.turn_buffer_committed,
        )
        if not self.turn_buffer_committed:
            if USE_LOCAL_VAD:
                await self._append_pcm_to_qwen(LOCAL_VAD_TRAIL_SILENCE)
            try:
                await self.qwen_ws.send(json.dumps({"type": "input_audio_buffer.commit"}))
                self.turn_buffer_committed = True
            except Exception as e:
                log.warning("input_audio_buffer.commit failed: %s", e)
        await self._trigger_turn_response()

    async def handle_abort(self, reason: str) -> None:
        log.info("Abort received: %s", reason)
        self.turn_active = False
        self.turn_committed = True
        self._cancel_tool_tasks()
        self._cancel_cascade_turn()
        await self.stop_music()
        if self.qwen_ws is not None and self.response_in_flight:
            self.response_in_flight = False
            self.audio_started_for_resp = False
            self.active_response_kind = "speech"
            try:
                await self.qwen_ws.send(json.dumps({"type": "response.cancel"}))
            except Exception:
                pass


def _decode_b64_pcm(raw: Any) -> bytes:
    if not raw or not isinstance(raw, str):
        return b""
    try:
        return base64.b64decode(raw)
    except Exception:
        return b""


def _authorize(path: str, headers: Headers) -> bool:
    if not REALTIME_TOKEN:
        return True
    auth = headers.get("Authorization", "")
    if auth == f"Bearer {REALTIME_TOKEN}":
        return True
    parts = [p for p in path.split("?")[0].split("/") if p]
    if parts and parts[-1] == REALTIME_TOKEN:
        return True
    return False


async def process_request(connection: ServerConnection, request: Any) -> Optional[Response]:
    path = getattr(request, "path", "/")
    if path == "/health":
        body = json.dumps({
            "status": "ok",
            "mode": BRAIN_MODE,
            "model": ACTIVE_MODEL_NAME,
            "voice": ACTIVE_VOICE_NAME,
            "greetings": len(greeting_cache.clips),
            "member_greetings": list(greeting_cache.member_clips.keys()),
            "tools": len(TOOL_SCHEMAS),
            "tvboxes": tvbox_hub.list_online(),
        }, ensure_ascii=False).encode("utf-8")
        return Response(200, "OK", Headers([("Content-Type", "application/json")]), body)
    if not _authorize(path, request.headers):
        return Response(401, "Unauthorized", Headers(), b"unauthorized\n")
    return None


async def handle_client(ws: ServerConnection) -> None:
    req_headers = ws.request.headers if ws.request else {}
    device_type = str(req_headers.get("Device-Type", "")).strip().lower()
    if device_type == "tvbox":
        await tvbox_hub.handle_ws(ws)
        return

    device_id = req_headers.get("Device-Id", DEFAULT_DEVICE_ID)
    log.info("Device connected: %s remote=%s", device_id, ws.remote_address)
    session = DeviceSession(ws, device_id)
    speaker_registry.register(session.device_id, remote=str(ws.remote_address), session_ref=session)
    asyncio.create_task(asyncio.to_thread(upsert_device, session.device_id, device_kind="speaker", agent_id=session.ctx.agent_id))
    if BRAIN_MODE == "cascade":
        asyncio.create_task(session.ensure_silero_vad())

    try:
        await session.send_json({
            "type": "hello_ok",
            "mode": BRAIN_MODE,
            "model": ACTIVE_MODEL_NAME,
            "voice": ACTIVE_VOICE_NAME,
            "greetings_ready": len(greeting_cache.clips) > 0,
        })

        async for msg in ws:
            if isinstance(msg, bytes):
                await session.handle_pcm_chunk(msg)
                continue

            try:
                data = json.loads(msg)
            except Exception:
                continue
            mtype = data.get("type", "")
            if mtype == "hello":
                if str(data.get("role") or "").strip().lower() == "tvbox":
                    await tvbox_hub.handle_ws(ws, initial_hello=data)
                    return
                if data.get("device_id"):
                    old_id = session.device_id
                    new_id = str(data["device_id"])
                    if new_id != old_id:
                        speaker_registry.unregister(old_id, session_ref=session)
                        session.device_id = new_id
                        speaker_registry.register(new_id, remote=str(ws.remote_address), session_ref=session)
                        asyncio.create_task(asyncio.to_thread(upsert_device, new_id, device_kind="speaker", agent_id=session.ctx.agent_id))
                await session.send_json({
                    "type": "hello_ok",
                    "mode": BRAIN_MODE,
                    "model": ACTIVE_MODEL_NAME,
                    "voice": ACTIVE_VOICE_NAME,
                    "greetings_ready": len(greeting_cache.clips) > 0,
                })
            elif mtype == "bare_wakeup":
                wpcm = _decode_b64_pcm(data.get("wakeup_pcm_b64"))
                await session.handle_bare_wakeup(int(data.get("turn_id") or 0), wakeup_pcm=wpcm)
            elif mtype == "turn_start":
                wpcm = _decode_b64_pcm(data.get("wakeup_pcm_b64"))
                await session.handle_turn_start(
                    int(data.get("turn_id") or 0),
                    str(data.get("activation") or "wakeup"),
                    wakeup_pcm=wpcm,
                )
            elif mtype == "audio_end":
                await session.handle_audio_end(int(data.get("turn_id") or 0))
            elif mtype == "abort":
                await session.handle_abort(str(data.get("reason") or "client_abort"))
            elif mtype == "session_end":
                log.info("Session end: %s", data.get("reason"))
                await session.close_upstream(save_memory=True)
            elif mtype == "ping":
                speaker_registry.touch(session.device_id, speaker=session.current_speaker_name)
                await session.send_json({"type": "pong"})
    except websockets.ConnectionClosed as e:
        log.info("Device disconnected (%s): code=%s reason=%s", session.device_id, e.code, e.reason)
    except Exception as e:
        log.exception("Device handler error: %s", e)
    finally:
        speaker_registry.unregister(session.device_id, session_ref=session)
        await session.stop_music()
        await session.close_upstream(save_memory=True)


async def main() -> None:
    try:
        ctx = load_agent_context()
        prof = family_memory.load(ctx.summary_memory)
        if long_term_memory.count_active() == 0:
            seeded = await long_term_memory.seed_from_family_profile(prof, api_key=ctx.dashscope_api_key)
            if seeded:
                log.info("Seeded %d initial long-term memories from family profile", seeded)
        elif ctx.dashscope_api_key:
            asyncio.create_task(long_term_memory.backfill_embeddings(ctx.dashscope_api_key, limit=30))
        if BRAIN_MODE == "cascade":
            await sync_active_cascade_voice(ctx)
        else:
            await greeting_cache.ensure_ready(
                ctx.dashscope_api_key,
                member_names=[vp.name for vp in ctx.voiceprints],
            )
    except Exception as e:
        log.warning("Initial warmup deferred: %s", e)

    log.info(
        "Starting HomeCortex Brain on %s:%d (mode=%s model=%s voice=%s tools=%d)",
        LISTEN_HOST, LISTEN_PORT, BRAIN_MODE, ACTIVE_MODEL_NAME, ACTIVE_VOICE_NAME, len(TOOL_SCHEMAS),
    )
    tv_admin_runner = await start_tvbox_admin_server()
    try:
        async with serve(
            handle_client,
            LISTEN_HOST,
            LISTEN_PORT,
            process_request=process_request,
            ping_interval=20,
            ping_timeout=20,
            max_size=4 * 1024 * 1024,
        ):
            await asyncio.Future()
    finally:
        await tv_admin_runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
