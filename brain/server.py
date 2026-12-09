import asyncio
import base64
import datetime
import json
import logging
import os
import re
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
from greetings import GreetingCache, REALTIME_MODEL, REALTIME_URL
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
VOICE_NAME = os.environ.get("QWEN_REALTIME_VOICE", "Tina").strip() or "Tina"
VAD_THRESHOLD = float(os.environ.get("VAD_THRESHOLD", "0.5"))
VAD_SILENCE_MS = int(os.environ.get("VAD_SILENCE_MS", "1050"))
DEFAULT_DEVICE_ID = os.environ.get("DEFAULT_DEVICE_ID", "02:00:00:00:00:01")
UNKNOWN_ASK_COOLDOWN_SECS = int(os.environ.get("UNKNOWN_ASK_COOLDOWN_SECS", "180"))

greeting_cache = GreetingCache(VOICE_NAME)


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
        "- 铁律：严禁在没有实际调用工具的情况下口头声称「已经调大音量」「已经切到CCTV-1」「已经开始播放」「这就给你播XX」——必须先调用对应工具，拿到返回结果后再简短确认；如果用户只说了「电视播放」没说看什么，请反问想看什么，绝不要瞎猜并不调工具假装已播。\n"
        "- 防误触发：如果听到的内容断断续续、毫无逻辑、明显是电视里的台词或环境背景杂音，或用户说「没人叫你/没叫你/没事了」，直接调用 end_conversation 结束对话。\n"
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
        self.response_in_flight: bool = False
        self.active_response_kind: str = "speech"  # "speech" | "greeting"
        self.audio_started_for_resp: bool = False
        self.resp_had_tool_call: bool = False
        self.turn_called_tv_tool: bool = False
        self.turn_called_vacuum_tool: bool = False
        self.last_vacuum_turn_ts: float = 0.0
        self.consecutive_noise_turns: int = 0
        self.turn_asr_ready = asyncio.Event()
        self.turn_user_text: str = ""
        self.resp_transcript: list[str] = []

        self.last_user_pcm: bytes = b""
        self.last_wakeup_pcm: bytes = b""
        self.last_wakeup_pcm_ts: float = 0.0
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

        # Music playback state (last_music_plan survives abort/wakeups!)
        self.pending_music_plan: Optional[MusicPlan] = None
        self.last_music_plan: Optional[MusicPlan] = load_last_music_plan()
        self.music_task: Optional[asyncio.Task] = None
        self.music_cancel = asyncio.Event()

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
        if self.music_task and not self.music_task.done():
            self.music_cancel.set()
            try:
                await asyncio.wait_for(self.music_task, timeout=2.0)
            except Exception:
                self.music_task.cancel()
        self.music_task = None
        self.music_cancel.clear()

    async def close_upstream(self, save_memory: bool = True) -> None:
        self.pending_voiceprint = None
        self.current_speaker_name = ""
        self.announced_speaker_name = ""
        self.last_speaker_confirmed_ts = 0.0
        self.unknown_speaker_prompted = False
        self.reinforced_wakeup_this_session = False
        async with self.qwen_lock:
            if self.qwen_reader_task and not self.qwen_reader_task.done():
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
                await ws.send(json.dumps({
                    "type": "session.update",
                    "session": {
                        "modalities": ["text", "audio"],
                        "voice": VOICE_NAME,
                        "instructions": _build_instructions(self.ctx),
                        "input_audio_format": "pcm16",
                        "output_audio_format": "pcm24",
                        "turn_detection": {
                            "type": "server_vad",
                            "threshold": VAD_THRESHOLD,
                            "prefix_padding_ms": 300,
                            "silence_duration_ms": VAD_SILENCE_MS,
                            "create_response": False,
                        },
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
        self.turn_called_vacuum_tool = False
        self.turn_asr_ready.clear()
        self.turn_user_text = ""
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

                    vp = await asyncio.wait_for(
                        identify_speaker(probe_pcm, self.ctx.voiceprints),
                        timeout=0.35,
                    )
                except Exception as e:
                    log.warning("Voiceprint pre-response check skipped: %s", e)

            if vp is not None:
                entry, score = vp
                family_memory.mark_seen(entry.name)

                # Self-evolving voiceprint: ONLY reinforce with fresh same-turn wakeup + strict consistency check
                if (
                    score >= 0.58
                    and fresh_wakeup
                    and len(self.last_wakeup_pcm) >= 16000
                    and not self.reinforced_wakeup_this_session
                ):
                    self.reinforced_wakeup_this_session = True
                    asyncio.create_task(
                        append_speaker_sample(
                            entry.id,
                            self.last_wakeup_pcm,
                            tag="wakeup",
                            min_consistency=0.42,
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
                # Unrecognized speaker: prevent sticky identity bleed when speaker changes!
                recently_confirmed = (
                    bool(self.current_speaker_name)
                    and (now_m - self.last_speaker_confirmed_ts) <= 15.0
                )
                should_clear = (
                    (not recently_confirmed)
                    or (self.turn_activation == "wakeup")
                    or (len(self.last_user_pcm) >= 38400)  # >= 1.2s clear speech that did not match
                )
                if should_clear:
                    if self.current_speaker_name:
                        log.info(
                            "Cleared stale speaker %s (unrecognized utterance len=%dB activation=%s)",
                            self.current_speaker_name, len(self.last_user_pcm), self.turn_activation,
                        )
                    self.current_speaker_name = ""
                    self.announced_speaker_name = ""

                if not self.current_speaker_name:
                    already_asked = self.unknown_speaker_prompted
                    should_ask = (
                        (not already_asked)
                        and (len(self.last_user_pcm) >= 25600)  # >= 0.8s real speech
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

        # Only attach extra_wakeup_pcm if it came from THIS immediate wakeup (<= 15s)
        # AND voiceprint server will still enforce speaker consistency (>= 0.38)
        same_turn_wakeup = (
            self.last_wakeup_pcm
            if (
                self.last_wakeup_pcm
                and (time.monotonic() - self.last_wakeup_pcm_ts) <= 15.0
                and (self.turn_activation == "wakeup" or not self.last_wakeup_pcm_used)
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
                    asyncio.create_task(self._run_tool_and_reply(ws, fn_name, call_id, parsed_args))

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
                        if resp_kind == "speech" and not self.turn_called_tv_tool:
                            recovered = self._detect_missed_tv_play(self.turn_user_text, reply_text)
                            if recovered is not None:
                                r_cmd, r_params = recovered
                                log.warning(
                                    "Recovered missed TV tool call (turn=%d): %s %s (user=%r reply=%r)",
                                    self.current_turn_id, r_cmd, r_params, self.turn_user_text, reply_text,
                                )
                                self.turn_called_tv_tool = True
                                self.should_end = True
                                asyncio.create_task(
                                    tvbox_hub.dispatch(
                                        cmd=r_cmd,
                                        params=r_params,
                                        speaker=self.current_speaker_name or "",
                                    )
                                )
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
                        # Break follow-up noise echo loops ("又。" -> "我在呢" -> "他怎么。" -> "我在呢")
                        if resp_kind == "speech" and self.turn_activation == "followup" and not self.turn_called_tv_tool and not self.turn_called_vacuum_tool:
                            if self._is_followup_noise_reply(self.turn_user_text, reply_text):
                                self.consecutive_noise_turns += 1
                                if self.consecutive_noise_turns >= 2:
                                    log.info("Auto-ending session after %d consecutive followup noise turns", self.consecutive_noise_turns)
                                    self.should_end = True
                            else:
                                self.consecutive_noise_turns = 0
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
                        self._start_music_plan(plan)
                        asyncio.create_task(self.close_upstream(save_memory=True))
                        return
                    else:
                        cont = True if resp_kind == "greeting" else (not self.should_end)
                        await self.send_json({
                            "type": "audio_end",
                            "kind": resp_kind,
                            "turn_id": self.current_turn_id,
                            "continue_dialog": cont,
                        })
                        if self.should_end:
                            self.should_end = False
                            asyncio.create_task(self.close_upstream(save_memory=True))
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
    def _detect_missed_tv_play(user_text: str, reply_text: str) -> Optional[tuple[str, dict[str, Any]]]:
        """Catch Qwen Realtime speech hallucinations where it claims to start TV playback without calling play_tv."""
        if not tvbox_hub.list_online():
            return None
        u = (user_text or "").strip()
        r = (reply_text or "").strip()
        if not u or not r:
            return None
        # Only recover when the user actually expressed a TV / playback request (ignore ambient chatter)
        if not re.search(r"(电视|播放|放一|播一|想看|看个|切到|换台|频道|央视|卫视|cctv)", u, re.IGNORECASE):
            return None
        # Must be an affirmative claim of starting/switching TV playback, not a clarifying question
        if re.search(r"(想看什么|看哪|播什么|哪部|吗[？?]?$)", r):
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
    def _is_blocked_music_call(user_text: str) -> Optional[str]:
        """Prevent Qwen from randomly playing Jay Chou / Beilehu on ambient chatter or TV requests."""
        u = (user_text or "").strip()
        if not u:
            return None
        # 1. Explicit TV intent must NEVER trigger speaker music
        if re.search(r"(电视|央视|卫视|频道|换台|电视剧|电影|动画片|投屏|cctv)", u, re.IGNORECASE) and not re.search(r"(音箱|儿歌|唱歌|音乐|首)", u):
            return "用户说的是电视播放/控制，禁止调用 play_music 在音箱放歌！请改调用 play_tv 或反问想在电视看什么。"
        # 2. Require at least one genuine music/audio/story/song keyword so garbled chatter ("现在好吃的", "开始") never triggers music
        music_kw = re.search(
            r"(听|歌|音乐|儿歌|故事|唱|放一|播一|播放|来一首|来首|下一首|上一首|循环|连播|"
            r"周杰伦|稻香|贝乐虎|苹果香|极速赛车|赛车|警车|小兔子|宝宝巴士|恐龙|汪汪队|英文|英语|abc|睡前|摇篮曲|凤凰传奇|民族风)",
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
    def _is_dismissal_utterance(user_text: str) -> bool:
        u = (user_text or "").strip()
        if not u:
            return False
        return bool(re.search(r"(没人叫你|没叫你|没喊你|闭嘴|别说话|不用你|不要你管|退下|下去吧|别搭话|没事了)", u))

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
        last_asst = ""
        if prior_turns:
            last_asst = next((t for role, _, t in reversed(prior_turns[-4:]) if role == "assistant"), "")
        asked_identity = recent_unknown_prompt or bool(
            re.search(r"(你是家里哪位|你是哪位|请问你是谁|告诉我.*名字|记住你的声音|录.*声纹)", last_asst)
        )
        if asked_identity and re.search(
            r"(我是|我叫|叫我|是.{0,4}(爸爸|妈妈|爷爷|奶奶|外公|外婆|姥姥|姥爷|哥哥|姐姐|弟弟|妹妹|宝宝|小朋友))",
            u,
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
        """When TV is online and user says '播放汪汪队' without specifying TV vs speaker, ask first."""
        if not tvbox_hub.list_online():
            return False
        u = (user_text or "").strip()
        if not u:
            return False
        # Skip if the previous assistant turn already asked whether to use TV or speaker
        last_asst = next((t for role, _, t in reversed(self.speaker_turns[-4:]) if role == "assistant"), "")
        if "电视" in last_asst and ("音箱" in last_asst or "音响" in last_asst):
            return False
        # Skip live TV channels (CCTV / 卫视 / 频道 are obviously TV)
        if fn_name == "play_tv" and str(parsed_args.get("content_type") or "") == "live":
            return False
        explicit_tv = bool(re.search(r"(电视|大屏|投屏|频道|央视|卫视|cctv|电影|电视剧|动画片|看)", u, re.IGNORECASE))
        explicit_spk = bool(re.search(r"(音箱|音响|听|歌|儿歌|音乐|故事|唱|首|摇篮曲|睡前|音频|周杰伦|稻香|苹果香|最炫民族风|贝乐虎|宝宝巴士)", u, re.IGNORECASE))
        if explicit_tv or explicit_spk:
            return False
        # Ambiguous play request like "播放汪汪队" / "放一下小猪佩奇" / "播放三国演义"
        return bool(re.search(r"(播|放)", u))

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
            asyncio.create_task(self.close_upstream(save_memory=False))

    async def _run_tool_and_reply(self, ws: Any, fn_name: str, call_id: str, parsed_args: dict[str, Any]) -> None:
        # Wait briefly for async ASR transcription so intent guards never race with empty turn_user_text
        if not self.turn_user_text and not self.turn_asr_ready.is_set():
            try:
                await asyncio.wait_for(self.turn_asr_ready.wait(), timeout=0.35)
            except asyncio.TimeoutError:
                pass

        # Hard server-side intent guards against Qwen Realtime hallucinations on ambient audio / TV requests
        if fn_name == "play_music":
            block_reason = self._is_blocked_music_call(self.turn_user_text)
            if block_reason:
                if "环境杂音" in block_reason:
                    await self._abort_hallucinated_tool_silently(ws, fn_name, parsed_args)
                    return
                log.warning("Redirected play_music to TV (user=%r args=%s)", self.turn_user_text, parsed_args)
                if self.qwen_ws is ws:
                    self.audio_started_for_resp = False
                    self.resp_transcript = []
                    await ws.send(json.dumps({
                        "type": "conversation.item.create",
                        "item": {"type": "function_call_output", "call_id": call_id, "output": json.dumps({"ok": False, "error": block_reason}, ensure_ascii=False)},
                    }))
                    await ws.send(json.dumps({"type": "response.create"}))
                return
        if fn_name in ("play_music", "play_tv") and self._needs_playback_target_clarification(self.turn_user_text, fn_name, parsed_args):
            log.info("Clarifying TV vs speaker target before %s (user=%r)", fn_name, self.turn_user_text)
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
            self.pending_music_plan = plan
            self.last_music_plan = plan
            _, title = plan.current_track
            self.played_songs.append((self.current_speaker_name, title))

        async def _on_dev_cmd(cmd: dict[str, Any]) -> None:
            if cmd.get("cmd") == "stop_music":
                await self.stop_music()
            await self.send_json(cmd)

        def _on_end() -> None:
            self.should_end = True

        async def _on_tvbox_cmd(cmd: str, tv_args: dict[str, Any]) -> str:
            self.turn_called_tv_tool = True
            device_name = str(tv_args.get("device_name") or "").strip()
            res = await tvbox_hub.dispatch(
                cmd=cmd,
                params=tv_args,
                device_name=device_name,
                speaker=self.current_speaker_name or "",
            )
            action = str(tv_args.get("action") or "").strip().lower()
            # 电视离线或开始播放/执行遥控后，简短播报完即结束连续监听，防止环境串音
            if res.get("offline"):
                self.should_end = True
            elif res.get("ok") and (cmd in ("play_live", "play_vod", "play_url") or (cmd == "control" and action != "status")):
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
                member = str(m_args.get("member") or "").strip() or (self.current_speaker_name or "family")
                if not content:
                    return "请告诉我具体要记住什么内容。"
                if op == "forget":
                    deleted = await long_term_memory.forget_by_query(content, api_key=api_key, member=member if member != "family" else "")
                    if not deleted:
                        return f"长期记忆库里没有找到与「{content}」匹配的记忆。"
                    items_txt = "；".join(d["content"] for d in deleted)
                    return f"已从长期记忆库删除：{items_txt}"
                category = str(m_args.get("category") or "fact").strip().lower()
                importance = int(m_args.get("importance") or (5 if category == "health" else 4))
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
            limit = max(1, min(10, int(m_args.get("limit") or 6)))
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
        log.info("Tool %s result (%d chars): %s", fn_name, len(result), result[:180].replace("\n", " "))
        if self.qwen_ws is not ws:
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

    def _start_music_plan(self, plan: MusicPlan) -> None:
        self.music_cancel.clear()
        turn_id = self.current_turn_id
        _, first_title = plan.current_track
        save_last_music_plan(plan)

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
                    self.music_cancel,
                    on_track_start=_on_track_start,
                )
                log.info("Music plan ended (mode=%s, completed=%s)", plan.mode, completed)
                if not self.music_cancel.is_set():
                    await self.send_json({
                        "type": "audio_end",
                        "kind": "music",
                        "turn_id": turn_id,
                        "continue_dialog": False,
                    })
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
        self.last_wakeup_pcm = wakeup_pcm
        self.last_wakeup_pcm_ts = now_m if wakeup_pcm else 0.0
        self.last_wakeup_pcm_used = False
        self.reinforced_wakeup_this_session = False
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
        if wakeup_pcm and len(wakeup_pcm) >= 12800 and self.ctx.voiceprints:
            try:
                identified = await asyncio.wait_for(
                    identify_speaker(wakeup_pcm, self.ctx.voiceprints, threshold=WAKEUP_VP_THRESHOLD),
                    timeout=0.35,
                )
            except Exception as e:
                log.warning("Wakeup voiceprint check skipped: %s", e)

        if identified is not None:
            entry, score = identified
            log.info("WAKEUP speaker identified: %s (score=%.3f, wakeup_pcm=%dB)", entry.name, score, len(wakeup_pcm))

            # Branch A: Proactive warm personalized greeting (first time today or >= 30m cooldown!)
            if family_memory.is_proactive_greeting_due(entry.name):
                ok = await upstream_task
                if ok and self.qwen_ws is not None:
                    weather_hint = await get_morning_weather_hint()
                    brief = family_memory.build_proactive_greeting_brief(
                        entry.name, entry.introduce, weather_hint=weather_hint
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

                    log.info("Triggering PROACTIVE greeting for %s (weather_hint=%r)", entry.name, weather_hint)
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

            # Branch B: Within 30-min cooldown -> guaranteed instant personalized named greeting ("妈妈，我在呢！")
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
                    self.current_speaker_name = entry.name
                    self.announced_speaker_name = entry.name
                    self.last_speaker_confirmed_ts = time.monotonic()
                    self.unknown_speaker_prompted = False
                    await self._update_qwen_note(
                        family_memory.build_member_context(entry.name, entry.introduce, need_address_name=False)
                    )
            asyncio.create_task(_inject_after_warm())
            return

        # Branch C: Unrecognized speaker -> proactively ask who they are (with cooldown) and forbid guessing!
        self.current_speaker_name = ""
        self.announced_speaker_name = ""
        self.last_speaker_confirmed_ts = 0.0
        should_ask = (
            len(wakeup_pcm) >= 12800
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

    async def handle_turn_start(self, turn_id: int, activation: str, wakeup_pcm: bytes = b"") -> None:
        now_m = time.monotonic()
        self.last_activity = now_m
        await self.stop_music()
        self.current_turn_id = turn_id
        self.turn_active = True
        self.turn_activation = activation
        if wakeup_pcm:
            self.last_wakeup_pcm = wakeup_pcm
            self.last_wakeup_pcm_ts = now_m
            self.last_wakeup_pcm_used = False
        elif activation != "wakeup":
            # Keep last_wakeup_pcm for immediate Turn 1 after bare_wakeup only; clear on later turns!
            if self.last_wakeup_pcm_used or (now_m - self.last_wakeup_pcm_ts) > 12.0:
                self.last_wakeup_pcm = b""
                self.last_wakeup_pcm_ts = 0.0
        if activation == "wakeup":
            # Every fresh One-Shot wakeup guarantees a named greeting on speaker match!
            self.announced_speaker_name = ""
            self.reinforced_wakeup_this_session = False
        self.turn_pcm = bytearray()
        self.turn_speech_started = False
        self.turn_committed = False
        self.turn_buffer_committed = False
        self.turn_called_tv_tool = False
        self.turn_called_vacuum_tool = False
        self.turn_asr_ready.clear()
        self.turn_user_text = ""
        self.should_end = False
        self.pending_music_plan = None
        log.info("Turn start id=%d activation=%s wakeup_pcm=%dB", turn_id, activation, len(wakeup_pcm))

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

    async def handle_pcm_chunk(self, chunk: bytes) -> None:
        if not self.turn_active or self.turn_committed:
            return
        self.last_activity = time.monotonic()
        if len(self.turn_pcm) < 16000 * 2 * 15:
            self.turn_pcm.extend(chunk)
        if self.qwen_ws is not None:
            try:
                await self.qwen_ws.send(json.dumps({
                    "type": "input_audio_buffer.append",
                    "audio": base64.b64encode(chunk).decode("ascii"),
                }))
            except Exception as e:
                log.warning("audio append failed: %s", e)

    async def handle_audio_end(self, turn_id: int) -> None:
        if turn_id != self.current_turn_id or not self.turn_active or self.turn_committed:
            return
        self.turn_active = False
        self.turn_committed = True
        if not self.turn_speech_started or len(self.turn_pcm) < 6400 or self.qwen_ws is None:
            log.info(
                "Turn %d audio_end without server_vad speech (started=%s bytes=%d), ignoring cleanly",
                turn_id,
                self.turn_speech_started,
                len(self.turn_pcm),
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
            "model": REALTIME_MODEL,
            "voice": VOICE_NAME,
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

    try:
        await session.send_json({
            "type": "hello_ok",
            "model": REALTIME_MODEL,
            "voice": VOICE_NAME,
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
                    "model": REALTIME_MODEL,
                    "voice": VOICE_NAME,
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
        await greeting_cache.ensure_ready(
            ctx.dashscope_api_key,
            member_names=[vp.name for vp in ctx.voiceprints],
        )
    except Exception as e:
        log.warning("Initial warmup deferred: %s", e)

    log.info(
        "Starting HomeCortex Realtime Brain on %s:%d (model=%s voice=%s tools=%d)",
        LISTEN_HOST, LISTEN_PORT, REALTIME_MODEL, VOICE_NAME, len(TOOL_SCHEMAS),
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
