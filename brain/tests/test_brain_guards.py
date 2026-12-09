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
        reason = DS._is_blocked_music_call("一会儿的话，一定。")
        self.assertIsNotNone(reason)
        self.assertIn("环境杂音", reason)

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

        # Self-introduction right after proactive "你是家里哪位呀？" prompt is allowed
        self.assertIsNone(
            DS._is_blocked_voiceprint_call("我是宝宝爸爸。", "enroll", recent_unknown_prompt=True)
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
        finally:
            fm_mod.MEMORY_FILE = orig_file


if __name__ == "__main__":
    unittest.main()
