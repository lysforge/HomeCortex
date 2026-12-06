"""Unit tests for HomeCortex Narwal J3 (ax3 / YJCC012) protocol & room matching."""

from __future__ import annotations

import struct
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import narwal  # noqa: E402


class NarwalProtocolTests(unittest.TestCase):
    def test_envelope_roundtrip(self) -> None:
        body = b"\x08\x01\x10\x02"
        env = narwal.build_narwal_envelope(
            "0123456789abcdef0123456789abcdef",
            "/cUlfJN5JYP/dev1/map/get_map/response",
            body,
            msg_id="req-123",
        )
        self.assertEqual(env[0], 1)
        self.assertEqual(narwal.unwrap_narwal_envelope(env), body)

    def test_j3_easy_clean_whole_house_and_rooms(self) -> None:
        whole = narwal.build_easy_clean_payload(mode=1, map_id=2, all_room_ids=[1, 3, 5])
        fields = narwal.decode_pb_fields(whole)
        self.assertEqual(narwal._pb_int(fields, 1), 1)  # SMART
        self.assertEqual(narwal._pb_int(fields, 2), 2)  # map_id
        areas = narwal._pb_msgs(fields, 3)
        self.assertEqual(len(areas), 3)
        for rid, raw_area in zip([1, 3, 5], areas):
            af = narwal.decode_pb_fields(raw_area)
            self.assertEqual(narwal._pb_int(af, 1), rid)
            self.assertEqual(narwal._pb_int(af, 2), 3)  # WHOLE_MAP

        room_only = narwal.build_easy_clean_payload(mode=2, map_id=1, room_ids=[3], suction=3, cycles=2)
        rf = narwal.decode_pb_fields(room_only)
        self.assertEqual(narwal._pb_int(rf, 1), 2)  # SWEEP
        r_areas = narwal._pb_msgs(rf, 3)
        self.assertEqual(len(r_areas), 1)
        af = narwal.decode_pb_fields(r_areas[0])
        self.assertEqual(narwal._pb_int(af, 1), 3)
        self.assertEqual(narwal._pb_int(af, 2), 1)  # ROOM
        opt = narwal.decode_pb_fields(narwal._pb_msg(af, 4))
        self.assertEqual(narwal._pb_int(opt, 1), 3)  # fan strong
        self.assertEqual(narwal._pb_int(opt, 2), 2)  # 2 cycles

    def test_parse_map_rooms_and_fuzzy_match(self) -> None:
        r1 = narwal._pb_varint(1, 1) + narwal._pb_varint(2, 3) + narwal._pb_str(3, "客厅")
        r2 = narwal._pb_varint(1, 2) + narwal._pb_varint(2, 6)  # fallback to 卫生间
        r3 = narwal._pb_varint(1, 3) + narwal._pb_varint(2, 7) + narwal._pb_str(3, "餐厅")
        map_msg = narwal._pb_varint(1, 5) + narwal._pb_bytes(12, r1) + narwal._pb_bytes(12, r2) + narwal._pb_bytes(12, r3)
        resp_body = narwal._pb_varint(1, 1) + narwal._pb_bytes(2, map_msg)
        payload = narwal.build_narwal_envelope("u" * 32, "", resp_body)

        map_id, rooms = narwal.parse_map_rooms(payload)
        self.assertEqual(map_id, 5)
        self.assertEqual([r["name"] for r in rooms], ["客厅", "卫生间", "餐厅"])

        matched, unmatched = narwal.match_rooms_by_names(["饭厅", "厕所", "不存在的地下室"], rooms)
        self.assertEqual([r["name"] for r in matched], ["餐厅", "卫生间"])
        self.assertEqual(unmatched, ["不存在的地下室"])

    def test_parse_base_status(self) -> None:
        bat_bytes = narwal._varint((2 << 3) | 5) + struct.pack("<f", 84.0)
        task_msg = narwal._pb_varint(1, 6) + narwal._pb_varint(2, 1)  # SMART_CLEAN + paused
        body = bat_bytes + narwal._pb_bytes(3, task_msg) + narwal._pb_varint(11, 2) + narwal._pb_varint(47, 1)
        st = narwal.parse_base_status(body)
        self.assertEqual(st["battery"], 84)
        self.assertEqual(st["task_code"], 6)
        self.assertTrue(st["paused"])
        self.assertTrue(st["docked"])
        self.assertTrue(st["charging"])

    def test_public_config_hides_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            hub = narwal.NarwalHub(config_path=Path(td) / "narwal_config.json")
            hub._config["phone"] = "13812345678"
            hub._config["password"] = "SuperSecretPw!"
            hub._config["device_id"] = "dev1"
            hub._config["product_id"] = "cUlfJN5JYP"
            pub = hub.public_config()
            self.assertEqual(pub["phone_masked"], "138••••5678")
            self.assertNotIn("password", pub)
            self.assertNotIn("SuperSecretPw!", str(pub))
            self.assertTrue(pub["configured"])


if __name__ == "__main__":
    unittest.main()
