"""Unit tests for HomeCortex SQLite Three-Tier Hybrid Long-Term Memory Engine."""

from __future__ import annotations

import asyncio
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import memory_store as ms  # noqa: E402


class LongTermMemoryStoreTests(unittest.TestCase):
    def test_vector_pack_and_cosine(self) -> None:
        v1 = ms.unpack_vector(ms.pack_vector([3.0, 4.0, 0.0]))
        v2 = ms.unpack_vector(ms.pack_vector([6.0, 8.0, 0.0]))
        v3 = ms.unpack_vector(ms.pack_vector([0.0, 0.0, 5.0]))
        assert v1 is not None and v2 is not None and v3 is not None
        self.assertAlmostEqual(ms.cosine_similarity(v1, v2), 1.0, places=5)
        self.assertAlmostEqual(ms.cosine_similarity(v1, v3), 0.0, places=5)

    def test_cjk_hybrid_lexical_scoring(self) -> None:
        s_hit = ms.lexical_score("宝宝对芒果过敏吗", "宝宝对芒果过敏，不能吃芒果制品")
        s_miss = ms.lexical_score("宝宝对芒果过敏吗", "客厅路由器管理密码是123456")
        self.assertGreater(s_hit, 0.45)
        self.assertLess(s_miss, 0.1)

    def test_crud_dedup_supersede_search_and_forget(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as td:
                store = ms.LongTermMemoryStore(db_path=Path(td) / "test.db")
                self.assertEqual(store.count_active(), 0)

                m1, op1 = await store.add_memory(
                    content="宝宝对芒果过敏，绝不能吃芒果",
                    member="宝宝",
                    category="health",
                    importance=5,
                    pinned=True,
                    source="voice_explicit",
                )
                self.assertEqual(op1, "added")

                # Duplicate content should merge/update in place instead of duplicating
                m1_dup, op_dup = await store.add_memory(
                    content="宝宝对芒果过敏，绝不能吃芒果！",
                    member="宝宝",
                    category="health",
                    importance=5,
                    pinned=True,
                )
                self.assertEqual(op_dup, "updated")
                self.assertEqual(m1_dup["id"], m1["id"])
                self.assertEqual(store.count_active(), 1)

                m2, _ = await store.add_memory(
                    content="周末带宝宝去儿童游乐场坐了小火车",
                    member="宝宝",
                    category="event",
                    importance=3,
                    event_date="2026-12-06",
                )
                await store.add_memory(
                    content="家里书房抽屉第二格放着户口本和备用钥匙",
                    member="family",
                    category="home",
                    importance=4,
                    pinned=True,
                )
                self.assertEqual(store.count_active(), 3)

                # Hybrid search: member + shared family
                hits = await store.search("儿童游乐场玩了什么", member="宝宝", top_k=5)
                self.assertTrue(hits)
                self.assertEqual(hits[0]["id"], m2["id"])

                # Family shared memory is visible when searching for a specific member
                key_hits = await store.search("备用钥匙放哪里了", member="宝宝", top_k=5)
                self.assertTrue(key_hits)
                self.assertIn("备用钥匙", key_hits[0]["content"])

                # Pinned block surfaces critical health + home facts
                pblock = store.get_pinned_prompt_block()
                self.assertIn("芒果过敏", pblock)
                self.assertIn("备用钥匙", pblock)
                self.assertIn("3 条家庭长期记忆", pblock)

                # Supersede (Mem0 UPDATE semantics) preserves count and replaces old text
                m2_new, op_sup = await store.add_memory(
                    content="周末带宝宝去儿童游乐场坐了小火车和挖掘机",
                    member="宝宝",
                    category="event",
                    importance=3,
                    supersede_id=m2["id"],
                )
                self.assertEqual(op_sup, "superseded")
                self.assertNotEqual(m2_new["id"], m2["id"])
                self.assertEqual(store.count_active(), 3)

                # Forget by query
                deleted = await store.forget_by_query("儿童游乐场", member="宝宝")
                self.assertEqual(len(deleted), 1)
                self.assertEqual(store.count_active(), 2)

        asyncio.run(_run())

    def test_seed_from_family_profile(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as td:
                store = ms.LongTermMemoryStore(db_path=Path(td) / "seed.db")
                profile = {
                    "shared_notes": "测试",
                    "members": {
                        "宝宝": {
                            "introduce": "三岁小朋友",
                            "likes": ["汪汪队", "极速赛车"],
                            "dislikes": ["恐龙世界儿歌"],
                            "learning": {"learned_words": ["bird", "ambulance"]},
                            "recent_topics": ["去儿童游乐场坐小车", "点播汪汪队第三季"],
                        }
                    },
                }
                added = await store.seed_from_family_profile(profile)
                # Should seed introduce, likes, dislikes, learned_words, and valid topic (skipping transient "点播...")
                self.assertEqual(added, 5)
                # Idempotent on second call
                added2 = await store.seed_from_family_profile(profile)
                self.assertEqual(added2, 0)

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
