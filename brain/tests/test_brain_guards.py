"""Regression tests for XiaoAi Realtime brain intent guards & missed-tool recovery."""

from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

try:
    import narwal
    import server as rt_server

    _HAS_SERVER_DEPS = True
except ImportError:
    _HAS_SERVER_DEPS = False


@unittest.skipUnless(_HAS_SERVER_DEPS, "server runtime deps (websockets/httpx) not installed locally")
class BrainGuardRegressionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_cfg = dict(narwal.narwal_hub._config)
        narwal.narwal_hub._config.update({
            "phone": "13800000000",
            "password": "pw",
            "device_id": "dev1",
            "product_id": "cUlfJN5JYP",
            "robot_name": "小鲸灵",
            "rooms": [{"id": 4, "name": "客厅"}, {"id": 3, "name": "厨房"}],
        })

    def tearDown(self) -> None:
        narwal.narwal_hub._config = self._orig_cfg

    def test_vacuum_guard_allows_natural_followups_and_blocks_noise(self) -> None:
        DS = rt_server.DeviceSession
        self.assertIsNone(DS._is_blocked_vacuum_call("让他回去吧。", "return_dock"))
        self.assertIsNone(DS._is_blocked_vacuum_call("让小云先停止回家。", "return_dock"))
        self.assertIsNone(DS._is_blocked_vacuum_call("让他出来扫个地。", "start_clean"))
        self.assertIsNone(DS._is_blocked_vacuum_call("好。", "start_clean", recent_vacuum_context=True))
        # Genuine ambient noise must still be blocked
        self.assertIsNotNone(DS._is_blocked_vacuum_call("一会儿的话，一定。", "start_clean"))
        self.assertIsNotNone(DS._is_blocked_vacuum_call("现在钱有点多", "return_dock"))

    def test_music_guard_blocks_ambient_noise(self) -> None:
        DS = rt_server.DeviceSession
        # Ambient noise with unrelated hallucinated song must be blocked
        reason = DS._is_blocked_music_call("一会儿的话，一定。", song_name="汪汪队立大功")
        self.assertIsNotNone(reason)
        self.assertIn("环境杂音", reason)
        # Negative stop command must NEVER start music
        stop_reason = DS._is_blocked_music_call("不播放了。", song_name="ABC歌曲")
        self.assertIsNotNone(stop_reason)
        self.assertIn("停止", stop_reason)
        # Direct song title / "放 + English song" from Dec 11 logs MUST be allowed!
        self.assertIsNone(DS._is_blocked_music_call("青花瓷。", song_name="青花瓷"))
        self.assertIsNone(DS._is_blocked_music_call("放finger family。", song_name="Finger Family"))
        self.assertIsNone(DS._is_blocked_music_call("Baby singer.", song_name="Baby Shark"))
        # Clarification follow-up must be allowed
        self.assertIsNone(DS._is_blocked_music_call("音箱里面播放。", song_name="ABC歌曲", recent_clarify=True))

    def test_missed_music_recovery_and_vod_query_clean(self) -> None:
        DS = rt_server.DeviceSession
        import tvbox as tvb

        # Qwen verbally promised speaker playback without calling play_music (Dec 11 logs)
        self.assertEqual(
            DS._detect_missed_music_play("Baby singer.", "好嘞，这就在音箱里给你放ABC歌曲。"),
            "ABC歌曲",
        )
        # Recovery using pending clarification when user answers "家里。" / "音箱里面播放。"
        pend = {"query": "Baby Shark", "orig_fn": "play_music", "ts": time.monotonic()}
        self.assertEqual(
            DS._detect_missed_music_play("音箱里面播放。", "行，那就在音箱里放。", pending_clarify=pend),
            "Baby Shark",
        )
        # Stop command must never recover playback
        self.assertIsNone(DS._detect_missed_music_play("不播放了。", "好嘞，这就给你播放ABC歌曲。"))

        # Conversational VOD query normalization (Dec 12 logs)
        self.assertEqual(tvb.clean_vod_query("工程车相关动画片"), "工程车")
        self.assertEqual(tvb.clean_vod_query("第五季的汪汪队"), "汪汪队第五季")
        self.assertEqual(tvb.clean_vod_query("汪汪队立大功 第五季"), "汪汪队立大功第五季")
        # Must NOT mangle "大电影" titles!
        self.assertEqual(tvb.clean_vod_query("汪汪队大电影"), "汪汪队大电影")

        # Online music relevance guard: reject unrelated tracks & distinct token scoring
        import music as mus

        unrelated = [{"name": "我只想", "artist": "言承旭、吴建豪、周渝民", "album": "", "source": "netease", "duration": 240}]
        self.assertEqual(mus._sort_songs_by_relevance(unrelated, "三分三分等等我"), [])
        mixed = [
            {"name": "Baby Song", "artist": "BabyBus", "album": "", "source": "netease", "duration": 180},
            {"name": "Baby Shark", "artist": "Pinkfong", "album": "", "source": "netease", "duration": 135},
        ]
        ranked = mus._sort_songs_by_relevance(mixed, "Baby Shark")
        self.assertEqual(ranked[0]["name"], "Baby Shark")

    def test_recover_missed_vacuum_call(self) -> None:
        DS = rt_server.DeviceSession
        # Case 1: Direct request where Qwen lied without calling tool
        rec = DS._detect_missed_vacuum_call(
            "让他出来扫个地。",
            "行，这就让小鲸灵出来全屋清扫。",
            [],
        )
        self.assertEqual(rec, ("start_clean", {"mode": "smart"}))

        # Case 2: Short confirmation "好。" after assistant asked "要让它去扫个地吗？"
        rec2 = DS._detect_missed_vacuum_call(
            "好。",
            "好嘞，小鲸灵已经开始全屋清扫了。",
            [("assistant", "", "小鲸灵现在就在基站充电呢，电量百分百。你要让它去扫个地吗？")],
        )
        self.assertEqual(rec2, ("start_clean", {"mode": "smart"}))

        # Case 3: Specific room cleaning recovery
        rec3 = DS._detect_missed_vacuum_call(
            "让小鲸灵去拖一下客厅。",
            "好呀，小鲸灵这就去只拖客厅。",
            [],
        )
        self.assertEqual(rec3, ("start_clean", {"mode": "mop", "rooms": ["客厅"]}))

        # Case 4: Clarifying question must NOT trigger recovery
        self.assertIsNone(
            DS._detect_missed_vacuum_call(
                "扫地机器人在哪儿？",
                "小鲸灵现在就在基站充电呢，你要让它去扫个地吗？",
                [],
            )
        )

    def test_farewell_and_followup_noise_detection(self) -> None:
        DS = rt_server.DeviceSession
        self.assertTrue(DS._is_farewell_reply("好嘞，这就去睡觉啦。"))
        self.assertTrue(DS._is_farewell_reply("拜拜，路上小心呀。"))
        self.assertTrue(DS._is_farewell_reply("那先这样，有需要随时叫我。"))
        self.assertFalse(DS._is_farewell_reply("小鲸灵已经开始清扫了。"))
        self.assertFalse(DS._is_farewell_reply("你要去睡觉了吗？"))

        self.assertTrue(DS._is_followup_noise_reply("又。", "哎，我在呢。"))
        self.assertTrue(DS._is_followup_noise_reply("他怎么。", "我在呢，有什么需要我帮忙的吗？"))
        self.assertFalse(DS._is_followup_noise_reply("帮我查明天上海天气", "明天上海多云。"))

    def test_stale_narwal_status_omitted_from_prompt(self) -> None:
        narwal.narwal_hub._last_status = {"state_text": "在基站充电待机", "battery": 100}
        narwal.narwal_hub._last_status_ts = time.time() - 600  # 10 minutes stale
        summary = narwal.narwal_hub.prompt_summary()
        self.assertNotIn("电量100%", summary)
        narwal.narwal_hub._last_status_ts = time.time() - 10  # fresh
        self.assertIn("电量100%", narwal.narwal_hub.prompt_summary())

    def test_memory_save_guard_allows_explicit_and_blocks_noise(self) -> None:
        DS = rt_server.DeviceSession
        self.assertIsNone(DS._is_blocked_memory_save("小爱记住，宝宝对花生过敏。"))
        self.assertIsNone(DS._is_blocked_memory_save("忘掉刚才记的那个备忘。"))
        self.assertIsNone(DS._is_blocked_memory_save("备用钥匙放在玄关抽屉里。"))
        self.assertIsNotNone(DS._is_blocked_memory_save("嗯。"))
        self.assertIsNotNone(DS._is_blocked_memory_save("一会儿的话，一定。"))

    def test_voiceprint_guard_blocks_hallucination_and_allows_prompted_intro(self) -> None:
        DS = rt_server.DeviceSession
        # Real-world Dec 9 hallucination bug: "啊，我之前烧点汤。" must NEVER enroll voiceprint!
        self.assertIsNotNone(DS._is_blocked_voiceprint_call("啊，我之前烧点汤。", "enroll"))
        self.assertIsNotNone(DS._is_blocked_voiceprint_call("嗯。", "enroll"))
        self.assertIsNotNone(DS._is_blocked_voiceprint_call("今天天气怎么样", "delete"))

        # Explicit requests are allowed
        self.assertIsNone(DS._is_blocked_voiceprint_call("记住我的声音，我是宝宝妈妈。", "enroll"))
        self.assertIsNone(DS._is_blocked_voiceprint_call("帮我重新录一下声纹", "enroll"))
        self.assertIsNone(DS._is_blocked_voiceprint_call("把爸爸的声纹删掉", "delete"))
        self.assertIsNone(DS._is_blocked_voiceprint_call("你记住谁的声音了", "list"))

        # Self-introduction right after proactive "你是家里哪位呀？" prompt is allowed (with or without "我是")
        self.assertIsNone(
            DS._is_blocked_voiceprint_call("我是宝宝爸爸。", "enroll", recent_unknown_prompt=True)
        )
        self.assertIsNone(
            DS._is_blocked_voiceprint_call("宝宝，爸爸。", "enroll", recent_unknown_prompt=True)
        )
        self.assertIsNone(
            DS._is_blocked_voiceprint_call(
                "我是爷爷。",
                "enroll",
                prior_turns=[("assistant", "", "我在呢！请问你是家里哪位呀？")],
            )
        )
        # Unrelated reply after prompt is still blocked
        self.assertIsNotNone(
            DS._is_blocked_voiceprint_call("今天上海多少度？", "enroll", recent_unknown_prompt=True)
        )

    def test_dismissal_utterance_and_unknown_speaker_prompts(self) -> None:
        DS = rt_server.DeviceSession
        self.assertTrue(DS._is_dismissal_utterance("没人叫你呀。"))
        self.assertTrue(DS._is_dismissal_utterance("没叫你，没事了。"))
        self.assertFalse(DS._is_dismissal_utterance("明天几号？"))

        import tempfile
        import memory as fm_mod

        orig_file = fm_mod.MEMORY_FILE
        try:
            with tempfile.TemporaryDirectory() as td:
                fm_mod.MEMORY_FILE = Path(td) / "family_memory.json"
                store = fm_mod.FamilyMemoryStore()
                unk_ctx = store.build_unknown_speaker_context(should_ask_identity=True, has_enrolled_members=True)
                self.assertIn("严禁瞎猜身份", unk_ctx)
                self.assertIn("请问你是家里哪位呀", unk_ctx)

                mem_ctx = store.build_member_context("宝宝妈妈", "家里的大人", need_address_name=True)
                self.assertIn("必须执行的打招呼规则", mem_ctx)
                self.assertIn("宝宝妈妈", mem_ctx)

                brief = store.build_proactive_greeting_brief("宝宝妈妈", "家里的大人")
                self.assertIn("严禁把其他家庭成员喜欢的歌", brief)
                self.assertIn("严禁主动推荐歌曲", brief)
        finally:
            fm_mod.MEMORY_FILE = orig_file

    def test_local_vad_preserves_short_utterance_and_ignores_pop(self) -> None:
        import asyncio
        import struct

        class FakeWS:
            def __init__(self) -> None:
                self.sent: list[str] = []

            async def send(self, msg: str) -> None:
                self.sent.append(msg)

        async def _run() -> None:
            orig_mode = rt_server.BRAIN_MODE
            rt_server.BRAIN_MODE = "realtime"
            try:
                sess = rt_server.DeviceSession.__new__(rt_server.DeviceSession)
                sess.ws = FakeWS()
                sess.send_lock = asyncio.Lock()
                sess.qwen_ws = FakeWS()
                sess.current_turn_id = 3
                sess.turn_active = True
                sess.turn_activation = "followup"
                sess.turn_pcm = bytearray()
                sess.turn_speech_started = False
                sess.turn_committed = False
                sess.turn_buffer_committed = False
                sess.vad_noise_floor = 100.0
                sess.vad_pre_roll = __import__("collections").deque()
                sess.vad_pre_roll_bytes = 0
                sess.vad_speech_chunks = 0
                sess.vad_speech_bytes = 0
                sess.vad_silence_bytes = 0
                sess.vad_peak_rms = 0.0
                sess.last_activity = 0.0
                triggered = []

                async def fake_trigger() -> None:
                    triggered.append(len(sess.turn_pcm))

                sess._trigger_turn_response = fake_trigger  # type: ignore[method-assign]

                quiet = b"\x00" * 1920  # 60ms
                faint = struct.pack("<" + "h" * 960, *([420] * 960))  # distant room murmur
                loud = struct.pack("<" + "h" * 960, *([2000] * 960))  # 60ms direct speech

                # 1. Single 60ms pop or 180ms bump followed by silence must be ignored (no trigger!)
                await sess.handle_pcm_chunk(loud)
                await sess.handle_pcm_chunk(loud)
                for _ in range(16):
                    await sess.handle_pcm_chunk(quiet)
                await asyncio.sleep(0.01)
                self.assertEqual(triggered, [])
                self.assertFalse(sess.turn_committed)
                self.assertTrue(sess.turn_active)

                # 2. Faint distant room chatter (< 480 RMS) must NEVER trigger followup
                for _ in range(10):
                    await sess.handle_pcm_chunk(faint)
                for _ in range(16):
                    await sess.handle_pcm_chunk(quiet)
                await asyncio.sleep(0.01)
                self.assertEqual(triggered, [])

                # 3. Direct 0.6s speech ("今天几号？" / "明日天气。") followed by 0.9s silence triggers cleanly!
                for _ in range(10):
                    await sess.handle_pcm_chunk(loud)
                for _ in range(16):
                    await sess.handle_pcm_chunk(quiet)
                await asyncio.sleep(0.02)
                self.assertEqual(len(triggered), 1)
                self.assertTrue(sess.turn_committed)
                self.assertTrue(sess.turn_buffer_committed)
                self.assertGreaterEqual(triggered[0], 19200)
            finally:
                rt_server.BRAIN_MODE = orig_mode

        asyncio.run(_run())

    def test_silero_vad_wrapper_and_cascade_helpers(self) -> None:
        import struct
        import vad as vad_mod
        import cascade as casc_mod
        import tools as tools_mod

        # Clause splitter streams crisp first sentence and merges short comma clauses safely (no infinite loop!)
        clauses, rem = casc_mod.split_speech_clauses("今天是星期六。明天上海有小雨，后天转晴，出门记得带伞", flush=False)
        self.assertEqual(clauses, ["今天是星期六。", "明天上海有小雨，后天转晴，"])
        self.assertEqual(rem, "出门记得带伞")
        tail_clauses, rem2 = casc_mod.split_speech_clauses(rem, flush=True)
        self.assertEqual(tail_clauses, ["出门记得带伞"])
        self.assertEqual(rem2, "")

        # Speech cleaner strips markdown artifacts
        self.assertEqual(casc_mod.clean_speech_text("**明天**上海有雨（微笑）"), "明天上海有雨")

        # Tool schema converter preserves all tools in OpenAI Chat format
        oai_tools = casc_mod.convert_tools_to_openai(tools_mod.TOOL_SCHEMAS)
        self.assertEqual(len(oai_tools), len(tools_mod.TOOL_SCHEMAS))
        self.assertTrue(all(t["type"] == "function" and "function" in t for t in oai_tools))

        # TTS voice routing: Cherry/Serena/legacy Tina -> qwen3-tts-flash-realtime; long* -> CosyVoice
        self.assertEqual(casc_mod.resolve_cascade_tts_spec("Cherry"), ("qwen_tts", "qwen3-tts-flash-realtime", "Cherry"))
        self.assertEqual(casc_mod.resolve_cascade_tts_spec("Serena"), ("qwen_tts", "qwen3-tts-flash-realtime", "Serena"))
        self.assertEqual(casc_mod.resolve_cascade_tts_spec("Tina"), ("qwen_tts", "qwen3-tts-flash-realtime", "Cherry"))
        self.assertEqual(casc_mod.resolve_cascade_tts_spec("longxiaochun_v3"), ("cosyvoice", "cosyvoice-v3-flash", "longxiaochun_v3"))
        self.assertEqual(casc_mod.resolve_cascade_tts_spec("longxiaochun_v2"), ("cosyvoice", "cosyvoice-v2", "longxiaochun_v2"))

        # SileroVadDetector with fake deterministic neural backend: rejects non-speech loud bang, accepts speech
        class FakeNeuralBackend:
            available = True
            def __init__(self) -> None:
                self.next_prob = 0.0
            def reset(self) -> None:
                pass
            def speech_prob(self, frame_bytes: bytes) -> float:
                return self.next_prob

        fb = FakeNeuralBackend()
        det = vad_mod.SileroVadDetector(backend=fb, silence_ms=320)
        det.reset(activation="followup")
        loud_frame = struct.pack("<" + "h" * 512, *([2500] * 512))
        quiet_frame = b"\x00" * 1024

        # Loud clap/door bang (rms=2500, neural prob=0.05) -> ZERO onset!
        fb.next_prob = 0.05
        for _ in range(12):
            evs = det.feed(loud_frame)
            self.assertEqual(evs, [])

        # Clear human speech (rms=2500, neural prob=0.95) for 0.4s then 0.4s silence -> started + stopped!
        fb.next_prob = 0.95
        seen_kinds: list[str] = []
        for _ in range(14):
            seen_kinds.extend(e.kind for e in det.feed(loud_frame))
        fb.next_prob = 0.02
        for _ in range(14):
            seen_kinds.extend(e.kind for e in det.feed(quiet_frame))
        self.assertIn("started", seen_kinds)
        self.assertIn("stopped", seen_kinds)

    def test_should_continue_dialog_prevents_self_talking(self) -> None:
        DS = rt_server.DeviceSession
        # Greeting always opens mic
        self.assertTrue(DS._should_continue_dialog(
            resp_kind="greeting", should_end=False, turn_activation="wakeup",
            user_text="", reply_text="我在呢！", pending_voiceprint=False,
            pending_clarify_play=False, turn_allow_followup=False,
            turn_completed_tool=False, followup_turn_count=0,
        ))
        # Completed weather answer MUST close mic (zero eavesdropping!)
        self.assertFalse(DS._should_continue_dialog(
            resp_kind="speech", should_end=False, turn_activation="followup",
            user_text="明日天气。", reply_text="明天上海中雨转小雨，7到12度，出门记得带伞。",
            pending_voiceprint=False, pending_clarify_play=False,
            turn_allow_followup=False, turn_completed_tool=True, followup_turn_count=1,
        ))
        # Even if Qwen tacks a trailing question onto completed weather, still closes mic!
        self.assertFalse(DS._should_continue_dialog(
            resp_kind="speech", should_end=False, turn_activation="followup",
            user_text="明日天气。", reply_text="明天上海中雨，需要我再查后天吗？",
            pending_voiceprint=False, pending_clarify_play=False,
            turn_allow_followup=False, turn_completed_tool=True, followup_turn_count=1,
        ))
        # TV screen_on / volume_up allows 1 follow-up
        self.assertTrue(DS._should_continue_dialog(
            resp_kind="speech", should_end=False, turn_activation="followup",
            user_text="电视声音调大一点", reply_text="已调大到73%。",
            pending_voiceprint=False, pending_clarify_play=False,
            turn_allow_followup=True, turn_completed_tool=False, followup_turn_count=1,
        ))
        # Empty ASR / noise reply closes mic on Turn 1
        self.assertFalse(DS._should_continue_dialog(
            resp_kind="speech", should_end=False, turn_activation="followup",
            user_text="", reply_text="嗯，我在听。",
            pending_voiceprint=False, pending_clarify_play=False,
            turn_allow_followup=False, turn_completed_tool=False, followup_turn_count=1,
        ))
        # Pending TV-vs-speaker clarification keeps mic open
        self.assertTrue(DS._should_continue_dialog(
            resp_kind="speech", should_end=False, turn_activation="followup",
            user_text="播放汪汪队", reply_text="请问是在电视上放，还是在音箱里放呀？",
            pending_voiceprint=False, pending_clarify_play=True,
            turn_allow_followup=False, turn_completed_tool=False, followup_turn_count=1,
        ))
        # If assistant proactively asked unknown speaker who they are after answering weather, keep mic open for 1 turn!
        self.assertTrue(DS._should_continue_dialog(
            resp_kind="speech", should_end=False, turn_activation="followup",
            user_text="明日天气。", reply_text="上海明天中雨转小雨。对了，你的声音我好像还没记住呢，请问你是家里哪位呀？",
            pending_voiceprint=False, pending_clarify_play=False,
            turn_allow_followup=False, turn_completed_tool=True, followup_turn_count=1,
        ))
        # Trailing question stops after 2 followups (no infinite chatter loop!)
        self.assertFalse(DS._should_continue_dialog(
            resp_kind="speech", should_end=False, turn_activation="followup",
            user_text="随便聊聊", reply_text="你在忙什么呀？",
            pending_voiceprint=False, pending_clarify_play=False,
            turn_allow_followup=False, turn_completed_tool=False, followup_turn_count=2,
        ))


if __name__ == "__main__":
    unittest.main()
