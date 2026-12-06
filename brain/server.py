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
    if extra_note:
        parts.append(extra_note)
    parts.append(
        "[核心能力规则]\n"
        "- 当用户让你记住某人的声音、查看记住谁了、或删除某人声纹时，必须调用 enroll_voiceprint 工具（本人说记住我的声音用 use_next_turn=false；转述让下一个人来说用 use_next_turn=true），绝不能只嘴上答应不调工具。\n"
        "- 音箱自身 vs 客厅电视严格区分：控制小爱音箱音乐/音箱音量时调用 play_music / control_speaker；凡是提到「电视/客厅电视/频道/央视/卫视/剧/电影/动画片/换台/电视声音/电视音量/投屏/关电视」或当前客厅电视正在播放且用户说「声音大一点/小一点/静音/暂停/继续/快进/下一集」时，必须调用 play_tv 或 control_tv 工具，严禁调用 play_music！\n"
        "- 云鲸扫地机器人控制：凡是用户提到「云鲸/扫地机/扫地机器人/扫地/拖地/打扫/清扫/鲸灵托管/回充/回基站/洗拖布/烘干/找扫地机/扫地机电量/耗材」时，必须调用 control_vacuum 工具；支持指定具体房间（如「去扫一下客厅和餐厅」）和模式（鲸灵托管/单扫/单拖/扫拖同时/先扫后拖），严禁只嘴上答应不调工具！\n"
        "- 投放设备不明确时先反问：如果用户只说「播放XX / 放一下XX」，既没说「电视/看/频道/电影/电视剧/动画片」，也没说「音箱/听/歌/儿歌/故事/音乐」，请先简短亲切地反问一句「请问是在电视上放，还是在音箱里放呀？」，等用户回答后再调用对应工具！\n"
        "- 严禁擅自放歌：除非用户明确说出想听歌/儿歌/故事或具体歌名，绝不能因为家庭记忆里写着喜欢周杰伦/贝乐虎，就在听到模糊短句、杂音或电视指令时擅自调用 play_music！\n"
        "- 铁律：严禁在没有实际调用工具的情况下口头声称「已经调大音量」「已经切到CCTV-1」「已经开始播放」「这就给你播XX」——必须先调用对应工具，拿到返回结果后再简短确认；如果用户只说了「电视播放」没说看什么，请反问想看什么，绝不要瞎猜并不调工具假装已播。\n"
        "- 防误触发：如果听到的内容断断续续、毫无逻辑、明显是电视里的台词或环境背景杂音（不是在对你下指令），绝不要乱切台或乱调音量，直接调用 end_conversation 静默结束对话。\n"
        "- 语音播报自然温暖、有情绪起伏、简洁口语化，严禁输出任何星号/井号/列表/括号动作。"
    )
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
        self.turn_user_text: str = ""
        self.resp_transcript: list[str] = []

        self.last_user_pcm: bytes = b""
        self.last_wakeup_pcm: bytes = b""
        self.current_speaker_name: str = ""
        self.announced_speaker_name: str = ""
        self.reinforced_wakeup_this_session: bool = False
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
            try:
                self.ctx = await asyncio.to_thread(load_agent_context, self.device_id)
            except Exception as e:
                log.warning("Reload agent context failed, using cached: %s", e)
            if not self.ctx.dashscope_api_key:
                log.error("Missing DashScope API key in DB/env!")
                return False

            self.session_id = uuid.uuid4().hex[:24]
            self.current_speaker_name = ""
            self.announced_speaker_name = ""
            self.reinforced_wakeup_this_session = False
            self.pending_voiceprint = None
            self.qwen_ready.clear()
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
            await self.qwen_ws.send(json.dumps({
                "type": "session.update",
                "session": {"instructions": _build_instructions(self.ctx, note)},
            }))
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
            )
            if ok and entry is not None:
                self.pending_voiceprint = None
                self.ctx.voiceprints = await asyncio.to_thread(load_voiceprints, self.ctx.agent_id)
                family_memory.ensure_member(entry.name, entry.introduce)
                family_memory.mark_seen(entry.name)
                self.current_speaker_name = entry.name
                self.announced_speaker_name = entry.name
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

        # Case 2: Standard 36ms 3D-Speaker voiceprint identification + self-evolving wakeup reinforcement + natural Turn-1 naming
        elif self.ctx.voiceprints and len(self.last_user_pcm) >= 12800:
            try:
                # On short Turn-1 One-Shot, combine wakeup + speech PCM for even higher speaker accuracy
                probe_pcm = self.last_user_pcm
                if (
                    self.turn_activation == "wakeup"
                    and len(self.last_wakeup_pcm) >= 12800
                    and len(self.last_user_pcm) < 64000
                ):
                    probe_pcm = self.last_wakeup_pcm + self.last_user_pcm

                vp = await asyncio.wait_for(
                    identify_speaker(probe_pcm, self.ctx.voiceprints),
                    timeout=0.35,
                )
                if vp is not None:
                    entry, score = vp
                    family_memory.mark_seen(entry.name)

                    # Self-evolving voiceprint: reinforce with clean "小爱同学" wakeup audio when confident!
                    if (
                        score >= 0.56
                        and len(self.last_wakeup_pcm) >= 16000
                        and not self.reinforced_wakeup_this_session
                    ):
                        self.reinforced_wakeup_this_session = True
                        asyncio.create_task(
                            append_speaker_sample(entry.id, self.last_wakeup_pcm, tag="wakeup")
                        )

                    need_address = self.announced_speaker_name != entry.name
                    changed = self.current_speaker_name != entry.name
                    self.current_speaker_name = entry.name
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
                        # Switch from Turn-1 naming instruction to natural continuous-chat instruction
                        note = family_memory.build_member_context(
                            entry.name, entry.introduce, need_address_name=False
                        )
                        await self._update_qwen_note(note)
            except Exception as e:
                log.warning("Voiceprint pre-response check skipped: %s", e)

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

        ok, msg, entry = await register_speaker_voiceprint(
            self.ctx.agent_id,
            name,
            introduce,
            self.last_user_pcm,
            extra_wakeup_pcm=self.last_wakeup_pcm,
        )
        if ok and entry is not None:
            self.ctx.voiceprints = await asyncio.to_thread(load_voiceprints, self.ctx.agent_id)
            family_memory.ensure_member(entry.name, entry.introduce)
            family_memory.mark_seen(entry.name)
            self.current_speaker_name = entry.name
            self.announced_speaker_name = entry.name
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

                if etype == "input_audio_buffer.speech_started":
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
                        # Anti-hallucination safety net: if Qwen claimed it started playing a TV show/channel
                        # without actually invoking play_tv, dispatch play_tv now and end followup listening.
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
    def _is_blocked_vacuum_call(user_text: str, action: str) -> Optional[str]:
        """Prevent ambient chatter or TV dialogue from accidentally starting/stopping the Narwal vacuum."""
        u = (user_text or "").strip()
        if not u:
            return None
        vac_kw = re.search(
            r"(云鲸|扫地|拖地|扫拖|打扫|清扫|清理|托管|鲸灵|机器人|吸尘|回充|基站|充电|洗拖布|烘干|拖布|耗材|尘盒|"
            r"暂停|继续|停|结束|在哪|找到|呼叫|电量|状态|房间|地图|客厅|餐厅|厨房|卧室|主卧|次卧|卫生间|书房|阳台)",
            u,
            re.IGNORECASE,
        )
        if not vac_kw:
            return "刚才听到的内容不是扫地机器人控制指令（疑似环境杂音），禁止操作云鲸扫地机！请直接调用 end_conversation 结束对话。"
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

    async def _run_tool_and_reply(self, ws: Any, fn_name: str, call_id: str, parsed_args: dict[str, Any]) -> None:
        # Hard server-side intent guards against Qwen Realtime hallucinations on ambient audio / TV requests
        if fn_name == "play_music":
            block_reason = self._is_blocked_music_call(self.turn_user_text)
            if block_reason:
                log.warning("Blocked hallucinated play_music (user=%r args=%s)", self.turn_user_text, parsed_args)
                if "环境杂音" in block_reason:
                    self.should_end = True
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
                log.warning("Blocked hallucinated control_tv (user=%r args=%s)", self.turn_user_text, parsed_args)
                self.should_end = True
                if self.qwen_ws is ws:
                    self.audio_started_for_resp = False
                    self.resp_transcript = []
                    await ws.send(json.dumps({
                        "type": "conversation.item.create",
                        "item": {"type": "function_call_output", "call_id": call_id, "output": json.dumps({"ok": False, "error": block_reason}, ensure_ascii=False)},
                    }))
                    await ws.send(json.dumps({"type": "response.create"}))
                return
        elif fn_name == "control_vacuum":
            act = str(parsed_args.get("action") or "").strip().lower()
            block_reason = self._is_blocked_vacuum_call(self.turn_user_text, act)
            if block_reason:
                log.warning("Blocked hallucinated control_vacuum (user=%r args=%s)", self.turn_user_text, parsed_args)
                self.should_end = True
                if self.qwen_ws is ws:
                    self.audio_started_for_resp = False
                    self.resp_transcript = []
                    await ws.send(json.dumps({
                        "type": "conversation.item.create",
                        "item": {"type": "function_call_output", "call_id": call_id, "output": json.dumps({"ok": False, "error": block_reason}, ensure_ascii=False)},
                    }))
                    await ws.send(json.dumps({"type": "response.create"}))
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

        result = await execute_tool(
            fn_name,
            parsed_args,
            on_music_plan=_on_music_plan,
            on_music_control=self._handle_music_control_tool,
            on_voiceprint_tool=self._handle_voiceprint_tool,
            on_device_cmd=_on_dev_cmd,
            on_end_conversation=_on_end,
            on_tvbox_cmd=_on_tvbox_cmd,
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

    async def _stream_cached_greeting(self, turn_id: int, speaker_name: Optional[str]) -> None:
        text, pcm = greeting_cache.next_clip(speaker_name)
        if not pcm:
            await greeting_cache.ensure_ready(self.ctx.dashscope_api_key)
            text, pcm = greeting_cache.next_clip(speaker_name)
        log.info("Cached greeting turn=%d speaker=%s -> %r (%dB)", turn_id, speaker_name or "generic", text, len(pcm))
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
        self.last_activity = time.monotonic()
        self.current_turn_id = turn_id
        self.turn_active = False
        self.last_wakeup_pcm = wakeup_pcm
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

            # Branch A: Proactive warm personalized greeting (first time today or >= 3h cooldown!)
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

            # Branch B: Within 3-hour cooldown -> instant 10ms personalized short clip ("小明，我在呢~")!
            family_memory.mark_seen(entry.name)
            self.current_speaker_name = entry.name
            self.announced_speaker_name = entry.name
            if entry.name not in greeting_cache.member_clips:
                asyncio.create_task(
                    greeting_cache.ensure_member_greetings(entry.name, self.ctx.dashscope_api_key)
                )
            await self._stream_cached_greeting(turn_id, entry.name)
            # Once pre-warmed upstream finishes, inject member profile so next utterance knows who it is!
            async def _inject_after_warm() -> None:
                if await upstream_task and self.qwen_ws is not None:
                    await self._update_qwen_note(
                        family_memory.build_member_context(entry.name, entry.introduce, need_address_name=False)
                    )
            asyncio.create_task(_inject_after_warm())
            return

        # Branch C: Unrecognized speaker or no voiceprints enrolled yet -> instant 10ms generic Tina clip
        await self._stream_cached_greeting(turn_id, None)

    async def handle_turn_start(self, turn_id: int, activation: str, wakeup_pcm: bytes = b"") -> None:
        self.last_activity = time.monotonic()
        await self.stop_music()
        self.current_turn_id = turn_id
        self.turn_active = True
        self.turn_activation = activation
        if wakeup_pcm:
            self.last_wakeup_pcm = wakeup_pcm
        elif activation != "wakeup":
            # Keep last_wakeup_pcm for Turn 1 after bare_wakeup only; clear on later turns
            pass
        self.turn_pcm = bytearray()
        self.turn_speech_started = False
        self.turn_committed = False
        self.turn_buffer_committed = False
        self.turn_called_tv_tool = False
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
        family_memory.load(ctx.summary_memory)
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
