import asyncio
import datetime
import json
import logging
import os
import time
from pathlib import Path
from typing import Any, Optional

import httpx

from db import AgentContext, update_agent_summary
from memory_store import long_term_memory

log = logging.getLogger("realtime.memory")

MEMORY_FILE = Path(os.environ.get("FAMILY_MEMORY_PATH", "/data/family_memory.json"))
PROACTIVE_COOLDOWN_SECS = int(os.environ.get("PROACTIVE_COOLDOWN_SECS", str(30 * 60)))
BEDTIME_HOUR = int(os.environ.get("BEDTIME_HOUR", "21"))


def _default_seed(existing_summary: str = "") -> dict[str, Any]:
    return {
        "shared_notes": existing_summary.strip(),
        "members": {},
    }


def _infer_role(name: str, introduce: str = "") -> str:
    txt = f"{name} {introduce}".lower()
    if any(k in txt for k in ("小朋友", "宝宝", "孩子", "儿子", "女儿", "child", "kid", "岁")):
        if not any(a in name for a in ("爸爸", "妈妈", "爷爷", "奶奶", "外公", "外婆")):
            return "child"
    return "adult"


class FamilyMemoryStore:
    def __init__(self) -> None:
        self._data: dict[str, Any] = {}
        self._loaded = False
        self._mtime = 0.0

    def load(self, existing_summary: str = "") -> dict[str, Any]:
        if MEMORY_FILE.exists():
            try:
                mt = MEMORY_FILE.stat().st_mtime
                if self._loaded and self._data and mt == self._mtime:
                    return self._data
                self._data = json.loads(MEMORY_FILE.read_text(encoding="utf-8"))
                self._data.setdefault("shared_notes", existing_summary.strip())
                self._data.setdefault("members", {})
                self._loaded = True
                self._mtime = mt
                return self._data
            except Exception as e:
                log.warning("Failed reading %s (keeping backup, NOT wiping!): %s", MEMORY_FILE, e)
                if self._loaded and self._data:
                    return self._data
                try:
                    bak = MEMORY_FILE.with_name(f"{MEMORY_FILE.name}.corrupt.{int(time.time())}")
                    bak.write_bytes(MEMORY_FILE.read_bytes())
                except Exception:
                    pass
                self._data = _default_seed(existing_summary)
                self._loaded = True
                return self._data
        self._data = _default_seed(existing_summary)
        self._loaded = True
        self.save()
        return self._data

    def save(self) -> None:
        try:
            MEMORY_FILE.parent.mkdir(parents=True, exist_ok=True)
            tmp = MEMORY_FILE.with_name(f".{MEMORY_FILE.name}.{os.getpid()}.{time.time_ns()}.tmp")
            tmp.write_text(json.dumps(self._data, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(MEMORY_FILE)
            self._mtime = MEMORY_FILE.stat().st_mtime
        except Exception as e:
            log.warning("Failed saving %s: %s", MEMORY_FILE, e)

    def ensure_member(self, name: str, introduce: str = "") -> dict[str, Any]:
        data = self.load()
        members = data.setdefault("members", {})
        clean = name.strip()
        if clean not in members:
            members[clean] = {
                "role": _infer_role(clean, introduce),
                "introduce": introduce.strip(),
                "last_seen_at": 0.0,
                "last_proactive_greet_at": 0.0,
                "likes": [],
                "dislikes": [],
                "learning": {"learned_words": [], "review_next": [], "notes": ""},
                "recent_topics": [],
                "recent_songs": [],
            }
            self.save()
        elif introduce.strip() and not members[clean].get("introduce"):
            members[clean]["introduce"] = introduce.strip()
            self.save()
        return members[clean]

    def get_member(self, name: str) -> Optional[dict[str, Any]]:
        data = self.load()
        return (data.get("members") or {}).get(name.strip())

    def is_child(self, name: str) -> bool:
        m = self.get_member(name)
        if m and m.get("role"):
            return m["role"] == "child"
        return _infer_role(name) == "child"

    def is_proactive_greeting_due(self, name: str, now_ts: Optional[float] = None) -> bool:
        now = now_ts if now_ts is not None else time.time()
        m = self.ensure_member(name)
        last_g = float(m.get("last_proactive_greet_at") or 0.0)
        if last_g <= 0:
            return True
        if (now - last_g) >= PROACTIVE_COOLDOWN_SECS:
            return True
        # Also trigger on first interaction of a new calendar day (Shanghai local time)
        d_now = datetime.datetime.fromtimestamp(now).date()
        d_last = datetime.datetime.fromtimestamp(last_g).date()
        return d_now != d_last

    def mark_seen(self, name: str) -> None:
        if not name:
            return
        m = self.ensure_member(name)
        m["last_seen_at"] = time.time()
        self.save()

    def mark_proactive_greeted(self, name: str) -> None:
        if not name:
            return
        now = time.time()
        m = self.ensure_member(name)
        m["last_seen_at"] = now
        m["last_proactive_greet_at"] = now
        self.save()

    def record_song(self, name: str, title: str) -> None:
        if not name or not title:
            return
        m = self.ensure_member(name)
        songs = list(m.get("recent_songs") or [])
        clean = title.strip()
        if clean in songs:
            songs.remove(clean)
        songs.insert(0, clean)
        m["recent_songs"] = songs[:6]
        self.save()

    def build_member_context(self, name: str, introduce: str = "", need_address_name: bool = True) -> str:
        m = self.ensure_member(name, introduce)
        now = datetime.datetime.now()
        is_kid = self.is_child(name)
        is_bedtime = is_kid and (now.hour >= BEDTIME_HOUR or now.hour < 6)

        lines = [f"[当前说话人声纹已确认：{name}]"]
        if m.get("introduce"):
            lines.append(f"- 身份：{m['introduce']}")
        if m.get("likes"):
            lines.append(f"- 喜好：{'、'.join(m['likes'][:6])}")
        if m.get("dislikes"):
            lines.append(f"- 忌讳/不喜欢（绝不主动推荐）：{'、'.join(m['dislikes'][:5])}")
        learning = m.get("learning") or {}
        if learning.get("learned_words"):
            lines.append(f"- 近期已学英语：{'、'.join(learning['learned_words'][-10:])}")
        if learning.get("review_next"):
            lines.append(f"- 可顺势轻松复习：{'、'.join(learning['review_next'][:4])}")
        if m.get("recent_songs"):
            lines.append(f"- 最近常听：{'、'.join(m['recent_songs'][:4])}")
        if m.get("recent_topics"):
            lines.append(f"- 最近聊过：{'；'.join(m['recent_topics'][:3])}")

        if need_address_name:
            lines.append(
                f"- [必须执行的打招呼规则] 本次已通过 3D-Speaker 声纹确认当前说话人是「{name}」（首次认出或刚换人说话）。"
                f"无论刚才唤醒时是否问过你是谁，现在身份已经明确确认是「{name}」，绝对禁止再反问「你是谁 / 你是家里哪位」！\n"
                f"  你这一次回复的开头第一句话必须先亲切自然地叫一声「{name}」主动打招呼"
                f"（例如「{name}，在呢！……」「{name}好呀！……」「{name}，怎么啦？……」），然后再回应对方刚才说的话！"
                f"严禁只回光秃秃的「我在呢」不叫名字！"
                + ("用温柔耐心活泼的哄娃语气回应。" if is_kid else "用干脆温暖像老朋友的语气回应。")
            )
        else:
            lines.append(
                f"- [连续对话规则] 现在仍是「{name}」在连续对话（身份已确认，绝对不要问对方是谁），直接自然接话即可，不要每句话机械重复喊名字。"
            )
        if is_bedtime:
            lines.append("- [睡前轻柔模式] 现在已经过了 21:00，和小朋友说话请放轻放慢节奏，优先引导柔和的睡前故事，不要推荐太兴奋的歌。")
        return "\n".join(lines)

    def build_unknown_speaker_context(
        self,
        *,
        should_ask_identity: bool = False,
        already_asked: bool = False,
        has_enrolled_members: bool = True,
    ) -> str:
        lines = [
            "[当前说话人声纹未识别 — 严禁瞎猜身份]",
            "- 3D-Speaker 声纹系统本次未能匹配到已录入的家庭成员（可能是尚未录入声纹的家人，或声音较远/环境嘈杂）。",
            "- 铁律：绝对禁止根据家庭共享记忆去瞎猜对方是爸爸、妈妈或孩子！绝不能在没认出声纹时说「你是XX呀，我认得你」。",
            "- 如果对方问「我是谁」「你认识我吗」，必须诚实亲切地回答还没记住对方的声音，请问对方是家里哪位，并说明报上名字就能立刻记住声纹。",
        ]
        if already_asked:
            lines.append(
                "- [已询问身份上下文] 刚刚已经主动问过对方「你是家里哪位呀？」。如果对方现在回答「我是XX / 叫我XX」，"
                "请立刻调用 enroll_voiceprint(action=\"enroll\", speaker_name=\"XX\", use_next_turn=false) 记住对方声纹并开心打招呼；"
                "如果对方没有自我介绍而是直接下达其他指令，先正常办好事情即可。"
            )
        elif should_ask_identity:
            hint_tail = (
                "如果刚才用户是在正常跟你说话（不是无意义环境杂音），请先自然回应用户的问题或请求，"
                "然后在回复末尾顺口亲切地补一句轻快的询问，例如「对了，你的声音我好像还没记住呢，请问你是家里哪位呀？告诉我名字我就能记住你啦！」。"
            )
            if not has_enrolled_members:
                hint_tail = (
                    "目前家里还没有人录过声纹。如果刚才用户是在正常跟你说话（不是环境杂音），请先自然回应用户，"
                    "然后在回复末尾顺口亲切地问一句「对了，我还不知道你是家里哪位呢，告诉我你的名字我就可以记住你的声音啦！」。"
                )
            lines.append(f"- [主动询问身份规则] {hint_tail}")
        return "\n".join(lines)

    def build_proactive_greeting_brief(self, name: str, introduce: str = "", weather_hint: str = "") -> str:
        m = self.ensure_member(name, introduce)
        now = datetime.datetime.now()
        hour = now.hour
        is_kid = self.is_child(name)

        if 6 <= hour < 10:
            period = "早上（早安时段）"
        elif 10 <= hour < 14:
            period = "上午/中午"
        elif 14 <= hour < 17:
            period = "下午"
        elif 17 <= hour < BEDTIME_HOUR:
            period = "傍晚/晚上"
        else:
            period = "睡前轻柔时段（21:00后）"

        last_seen = float(m.get("last_seen_at") or 0.0)
        if last_seen <= 0:
            gap_desc = "第一次用声纹打招呼"
        else:
            dt_last = datetime.datetime.fromtimestamp(last_seen)
            hrs = (time.time() - last_seen) / 3600.0
            if dt_last.date() != now.date():
                gap_desc = "今天第一次见面"
            else:
                gap_desc = f"隔了大约 {max(1, int(round(hrs)))} 个小时再次见面"

        hints = []
        if m.get("recent_songs"):
            hints.append(f"常听曲目/故事：{'、'.join(m['recent_songs'][:3])}")
        elif m.get("likes"):
            hints.append(f"喜好：{'、'.join(m['likes'][:4])}")
        if m.get("dislikes"):
            hints.append(f"忌讳不提：{'、'.join(m['dislikes'][:4])}")
        learning = m.get("learning") or {}
        if learning.get("review_next"):
            hints.append(f"英语可顺势复习/衔接：{'、'.join(learning['review_next'][:3])}")
        if m.get("recent_topics"):
            hints.append(f"上次聊过：{'；'.join(m['recent_topics'][:2])}")
        if weather_hint:
            hints.append(f"今日上海天气提醒：{weather_hint}")

        if is_kid and (hour >= BEDTIME_HOUR or hour < 6):
            bedtime_rule = "现在是睡前轻柔时段，语气温柔放慢，简短问候即可，严禁主动推荐歌曲。"
        elif weather_hint:
            bedtime_rule = (
                f"简短自然地问候「{name}」并顺口提醒一句今日天气（{weather_hint}），"
                f"严禁主动推荐歌曲或追问想听什么歌，严禁把其他家庭成员喜欢的歌安到「{name}」头上！"
            )
        else:
            bedtime_rule = (
                f"简短温暖地问候「{name}」一句「我在呢」或询问有什么可以帮忙，"
                f"严禁主动推荐歌曲或追问想听什么歌，严禁把其他家庭成员喜欢的歌或动画安到「{name}」头上！"
            )

        return (
            f"「{name}」刚刚喊了你一声「小爱同学」（{gap_desc}，现在是{period}）。"
            f"请你立刻开口跟「{name}」简短打个招呼：开头先叫一声「{name}」，"
            f"{bedtime_rule} 总长度严格控制在 1 句短话（12~22字以内），说完立刻等对方说话。"
        )

    async def update_after_session(
        self,
        ctx: AgentContext,
        speaker_turns: list[tuple[str, str, str]],  # (role, speaker_name, text)
        played_songs: list[tuple[str, str]],  # (speaker_name, title)
    ) -> None:
        if not speaker_turns:
            return
        for spk, title in played_songs:
            if spk:
                self.record_song(spk, title)
        if not ctx.deepseek_api_key:
            return

        data = self.load(ctx.summary_memory)
        lines = []
        involved = set()
        for role, spk, text in speaker_turns[-24:]:
            if role == "user":
                tag = spk if spk else "未识别家人"
                if spk:
                    involved.add(spk)
                lines.append(f"[{tag}]: {text}")
            else:
                lines.append(f"[小爱]: {text}")
        transcript = "\n".join(lines)
        if len(transcript) < 20:
            return

        # Skip memory LLM call when session only contained short device commands or exact filler noise
        user_utts = [t.strip() for role, _, t in speaker_turns if role == "user" and t.strip()]
        exact_fillers = {"又", "好", "好的", "好嘞", "行", "嗯", "哎", "现在呢", "哦", "对", "是的"}
        device_kws = (
            "扫地", "拖地", "云鲸", "小鲸", "小云", "基站", "洗拖布", "烘干", "回去", "回家",
            "电视", "音量", "暂停", "继续", "快进", "快退", "换台", "关机", "停止", "睡一觉", "拜拜", "再见",
        )
        if not played_songs and user_utts and all(
            (u.strip("，。！？、,.!? ") in exact_fillers)
            or (len(u) <= 18 and any(k in u for k in device_kws))
            for u in user_utts
        ):
            log.info("Skipping memory update for transient device-control/noise session (%d user turns)", len(user_utts))
            return

        # Provide compact current JSON to DeepSeek for clean incremental update
        compact_members = {}
        for mname, mval in (data.get("members") or {}).items():
            compact_members[mname] = {
                "role": mval.get("role", "adult"),
                "likes": mval.get("likes", [])[:8],
                "dislikes": mval.get("dislikes", [])[:6],
                "learning": mval.get("learning", {}),
                "recent_topics": mval.get("recent_topics", [])[:4],
                "recent_songs": mval.get("recent_songs", [])[:5],
            }

        prompt = (
            "请根据下面的家庭语音对话，增量更新结构化家庭记忆 JSON，并生成一段 280 字以内纯文本总摘要。\n"
            "要求：\n"
            "1. 严格只输出一个合法 JSON 对象，格式为：\n"
            '{"shared_notes":"...","members":{"成员名":{"role":"child|adult","likes":[...],"dislikes":[...],"learning":{"learned_words":[...],"review_next":[...],"notes":"..."},"recent_topics":[...],"recent_songs":[...]}},"summary_text":"..."}\n'
            "2. 只保留长期稳定的家庭偏好、忌讳、英语单词学习进度、常用称呼和约定；**严禁**记录任何一次性设备控制流水账（例如“本轮播放了XX”“切到CCTV-1”“调音量”“让设备关机”“让云鲸扫地/回充/停止”“电视卡顿”等），**绝对不要**出现“本轮……”字样！\n"
            "3. shared_notes 必须精炼控制在 260 字以内，句子完整不截断；likes/dislikes 最多各保留 8 条，recent_topics 最多 4 条，learned_words 最多 20 个，review_next 最多 4 个。\n\n"
            f"【当前记忆 JSON】\n{json.dumps({'shared_notes': data.get('shared_notes',''), 'members': compact_members}, ensure_ascii=False)}\n\n"
            f"【本轮对话】\n{transcript}\n"
        )
        url = ctx.deepseek_base_url
        if not url.endswith("/chat/completions"):
            url = f"{url}/v1/chat/completions" if not url.endswith("/v1") else f"{url}/chat/completions"

        try:
            async with httpx.AsyncClient(timeout=25.0) as client:
                resp = await client.post(
                    url,
                    headers={"Authorization": f"Bearer {ctx.deepseek_api_key}"},
                    json={
                        "model": ctx.deepseek_model,
                        "messages": [{"role": "user", "content": prompt}],
                        "temperature": 0.1,
                        "max_tokens": 2000,
                        "response_format": {"type": "json_object"},
                    },
                )
                if resp.status_code != 200:
                    log.warning("Structured memory LLM HTTP %d: %s", resp.status_code, resp.text[:200])
                else:
                    raw_json = resp.json()["choices"][0]["message"]["content"].strip()
                    if raw_json.startswith("```"):
                        raw_json = raw_json.split("\n", 1)[-1].rsplit("```", 1)[0].strip()
                    parsed = json.loads(raw_json)
                    # Reload latest disk state after 25s await so concurrent Console edits aren't clobbered!
                    data = self.load(ctx.summary_memory)
                    if isinstance(parsed.get("shared_notes"), str) and parsed["shared_notes"].strip():
                        notes = parsed["shared_notes"].strip()
                        if len(notes) > 420:
                            cut = notes[:420].rfind("。")
                            notes = notes[: cut + 1] if cut >= 120 else notes[:420]
                        data["shared_notes"] = notes
                    new_members = parsed.get("members") or {}
                    reserved_names = {"未识别家人", "小爱", "用户", "family", "unknown", "系统"}
                    if isinstance(new_members, dict):
                        for mname, mobj in new_members.items():
                            clean_mn = str(mname or "").strip()
                            if not isinstance(mobj, dict) or not clean_mn or clean_mn in reserved_names:
                                continue
                            cur_m = self.ensure_member(clean_mn)
                            if mobj.get("role") in ("child", "adult"):
                                cur_m["role"] = mobj["role"]
                            for lk, cap in (("likes", 8), ("dislikes", 6), ("recent_topics", 4), ("recent_songs", 6)):
                                val = mobj.get(lk)
                                if isinstance(val, list):
                                    cur_m[lk] = [str(x).strip() for x in val if isinstance(x, (str, int, float)) and str(x).strip()][:cap]
                            lrn = mobj.get("learning")
                            if isinstance(lrn, dict):
                                cur_l = cur_m.get("learning") if isinstance(cur_m.get("learning"), dict) else {}
                                if isinstance(lrn.get("learned_words"), list):
                                    cur_l["learned_words"] = [str(x).strip() for x in lrn["learned_words"] if isinstance(x, str) and x.strip()][-20:]
                                if isinstance(lrn.get("review_next"), list):
                                    cur_l["review_next"] = [str(x).strip() for x in lrn["review_next"] if isinstance(x, str) and x.strip()][:4]
                                if isinstance(lrn.get("notes"), str):
                                    cur_l["notes"] = lrn["notes"].strip()[:200]
                                cur_m["learning"] = cur_l
                    self.save()

                    summary_text = str(parsed.get("summary_text") or "").strip()
                    if summary_text:
                        await asyncio.to_thread(update_agent_summary, ctx.agent_id, summary_text)
                    log.info("Structured family_memory updated (members=%d, summary=%d chars)", len(data.get("members") or {}), len(summary_text))
        except Exception as e:
            log.warning("Structured family_memory update failed: %s", e)

        # Decoupled: always consolidate durable atomic facts into L1 SQLite long-term memory vault!
        try:
            has_unknown = any(role == "user" and not spk for role, spk, _ in speaker_turns[-24:])
            default_mem = next(iter(involved)) if (len(involved) == 1 and not has_unknown) else "family"
            await long_term_memory.consolidate_session(
                deepseek_api_key=ctx.deepseek_api_key,
                deepseek_base_url=ctx.deepseek_base_url,
                deepseek_model=ctx.deepseek_model,
                dashscope_api_key=ctx.dashscope_api_key,
                transcript=transcript,
                default_member=default_mem,
            )
        except Exception as e:
            log.warning("Long-term memory consolidation failed: %s", e)


family_memory = FamilyMemoryStore()
