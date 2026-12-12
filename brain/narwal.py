"""Narwal (云鲸) China Mainland Cloud API + pure-Python MQTT5/Protobuf client.

Supports Narwal J3 (ax3 / cUlfJN5JYP / YJCC012) via `clean/easy_clean/start`
and newer Narwal models via `clean/start_clean`, using only Python stdlib
(`asyncio`, `ssl`, `struct`) + `aiohttp` with zero extra dependencies.

Protocol references:
- Mainland China HTTP API (`https://cn-app.narwaltech.com`) & J3/J4 protobuf
  mappings informed by open-source community research (`chliny/ha-narwal`,
  `mk0000001/ha-narwal-cloud`).
- Credentials and tokens are NEVER logged or exposed in plaintext API responses.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import ssl
import struct
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional
from urllib.parse import urlparse

if TYPE_CHECKING:
    from aiohttp import ClientSession

log = logging.getLogger("realtime.narwal")

APP_VERSION = "2.6.90"
VERSION_CODE = "2137"
DEFAULT_BASE_URL = "https://cn-app.narwaltech.com"
REQUEST_TIMEOUT_SEC = 20.0
_AUTH_EXPIRED_CODES = frozenset({"130105", "401", "403"})
_DEFAULT_MQTT_PORT = 8883

# Models using StartEasyClean (`clean/easy_clean/start`) instead of `clean/start_clean`
EASY_CLEAN_PRODUCT_KEYS = frozenset({"cUlfJN5JYP"})  # ax3 / 云鲸 J3 (YJCC012)

_ZONE_TYPE_ROOM = 1
_ZONE_TYPE_WHOLE_MAP = 3

MODEL_LABELS: dict[str, str] = {
    "cUlfJN5JYP": "云鲸 J3 (Freo)",
    "YJCC012": "云鲸 J3 (Freo)",
}

ROOM_TYPE_ZH: dict[int, str] = {
    0: "房间",
    1: "主卧",
    2: "卧室",
    3: "客厅",
    4: "厨房",
    5: "书房",
    6: "卫生间",
    7: "餐厅",
    8: "走廊",
    9: "阳台",
    10: "走廊",
    11: "衣帽间",
    12: "儿童房",
    13: "娱乐室",
    14: "淋浴间",
    15: "其他房间",
}

ROOM_ALIASES: dict[str, tuple[str, ...]] = {
    "客厅": ("客厅", "大厅", "起居室", "living"),
    "餐厅": ("餐厅", "饭厅", "餐桌", "dining"),
    "厨房": ("厨房", "灶台", "kitchen"),
    "主卧": ("主卧", "主卧室", "大卧室", "爸妈房间", "main bedroom"),
    "次卧": ("次卧", "客卧", "小卧室", "卧室"),
    "卧室": ("卧室", "房间", "睡觉", "bedroom"),
    "儿童房": ("儿童房", "宝宝房", "小孩房", "nursery"),
    "书房": ("书房", "办公室", "工作间", "study"),
    "卫生间": ("卫生间", "厕所", "洗手间", "浴室", "淋浴间", "bathroom"),
    "阳台": ("阳台", "露台", "balcony"),
    "走廊": ("走廊", "过道", "玄关", "入户", "corridor"),
    "衣帽间": ("衣帽间", "储物间", "cloakroom"),
}

WORKING_STATUS_ZH: dict[int, str] = {
    0: "未知",
    1: "待机中",
    2: "正在扫地",
    3: "正在拖地",
    4: "正在先扫后拖",
    5: "正在扫拖同时",
    6: "正在鲸灵托管清扫",
    7: "正在建图",
    8: "正在入基站",
    9: "正在离开基站",
    10: "正在返回基站",
    11: "配网中",
    12: "固件升级中",
    13: "重新定位中",
    14: "正在清洗并烘干拖布",
    15: "配对中",
    16: "更新地图中",
    17: "组合清扫中",
    18: "调试模式",
    19: "正在基站集尘",
    20: "正在烘干尘袋",
    21: "遥控模式",
    22: "地板养护中",
    28: "等待指令",
}

SERVICE_RESULT_ZH: dict[int, str] = {
    1: "执行成功",
    2: "设备暂时无法执行该指令",
    3: "设备已经在执行该任务了",
    4: "电量过低，无法启动清扫",
    5: "机器人被卡在基站里了",
    6: "机器人已经在基站里了",
    8: "机器人未与基站接触，无法执行基站任务",
    9: "尘盒未安装",
    10: "拖布未安装",
    17: "基站未连接",
    18: "无法到达指定清扫区域",
    20: "当前还没有建好地图，无法自动回基站",
    26: "上盖未盖好",
}

CLEAN_MODE_MAP: dict[str, tuple[int, str]] = {
    "smart": (1, "鲸灵托管"),
    "freo": (1, "鲸灵托管"),
    "auto": (1, "鲸灵托管"),
    "sweep": (2, "单扫"),
    "vacuum": (2, "单扫"),
    "mop": (3, "单拖"),
    "sweep_and_mop": (4, "扫拖同时"),
    "vacuum_and_mop": (4, "扫拖同时"),
    "sweep_then_mop": (5, "先扫后拖"),
    "vacuum_then_mop": (5, "先扫后拖"),
}

SUCTION_MAP: dict[str, int] = {
    "quiet": 1,
    "low": 1,
    "静音": 1,
    "normal": 2,
    "standard": 2,
    "标准": 2,
    "strong": 3,
    "high": 3,
    "强劲": 3,
    "max": 3,
}

HUMIDITY_MAP: dict[str, int] = {
    "dry": 1,
    "low": 1,
    "偏干": 1,
    "normal": 2,
    "standard": 2,
    "标准": 2,
    "wet": 3,
    "high": 3,
    "偏湿": 3,
}


class NarwalError(Exception):
    """Base error for Narwal cloud/MQTT operations."""


class NarwalAuthError(NarwalError):
    """Credentials rejected or expired."""


class NarwalMqttError(NarwalError):
    """MQTT transport or command timeout error."""


# ==================== Pure-Python Protobuf Helpers ====================


def _varint(value: int) -> bytes:
    if value < 0:
        value &= 0xFFFFFFFFFFFFFFFF
    out = bytearray()
    while value > 0x7F:
        out.append((value & 0x7F) | 0x80)
        value >>= 7
    out.append(value)
    return bytes(out)


def _read_varint(data: bytes, offset: int = 0) -> tuple[int, int]:
    val = 0
    shift = 0
    while offset < len(data) and shift <= 63:
        b = data[offset]
        offset += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, offset
        shift += 7
    raise ValueError("invalid protobuf varint")


def _pb_varint(field_num: int, val: int) -> bytes:
    return _varint(field_num << 3) + _varint(val)


def _pb_bytes(field_num: int, val: bytes) -> bytes:
    return _varint((field_num << 3) | 2) + _varint(len(val)) + val


def _pb_str(field_num: int, val: str) -> bytes:
    return _pb_bytes(field_num, val.encode("utf-8"))


@dataclass(frozen=True)
class ProtoField:
    number: int
    wire_type: int
    value: Any


def decode_pb_fields(data: bytes) -> list[ProtoField]:
    fields: list[ProtoField] = []
    pos = 0
    n = len(data)
    while pos < n:
        key, pos = _read_varint(data, pos)
        number = key >> 3
        wire = key & 7
        if number == 0:
            raise ValueError("invalid protobuf field number 0")
        if wire == 0:
            val, pos = _read_varint(data, pos)
        elif wire == 1:
            end = pos + 8
            if end > n:
                raise ValueError("truncated fixed64")
            val = data[pos:end]
            pos = end
        elif wire == 2:
            size, pos = _read_varint(data, pos)
            end = pos + size
            if end > n:
                raise ValueError("truncated length-delimited field")
            val = data[pos:end]
            pos = end
        elif wire == 5:
            end = pos + 4
            if end > n:
                raise ValueError("truncated fixed32")
            val = data[pos:end]
            pos = end
        else:
            raise ValueError(f"unsupported wire type {wire}")
        fields.append(ProtoField(number, wire, val))
    return fields


def _pb_int(fields: list[ProtoField], num: int, default: int = 0) -> int:
    vals = [f.value for f in fields if f.number == num and f.wire_type == 0]
    return int(vals[-1]) if vals else default


def _pb_msg(fields: list[ProtoField], num: int) -> bytes:
    vals = [f.value for f in fields if f.number == num and f.wire_type == 2]
    return bytes(vals[-1]) if vals else b""


def _pb_msgs(fields: list[ProtoField], num: int) -> list[bytes]:
    return [bytes(f.value) for f in fields if f.number == num and f.wire_type == 2]


def _pb_float32(fields: list[ProtoField], num: int) -> Optional[float]:
    vals = [f.value for f in fields if f.number == num and f.wire_type == 5]
    if not vals:
        return None
    f = float(struct.unpack("<f", bytes(vals[-1]))[0])
    return f if math.isfinite(f) else None


def unwrap_narwal_envelope(payload: bytes) -> bytes:
    """Strip Narwal's `0x01 + varint(header_len) + header` transport prefix if present."""
    if not payload:
        return b""
    if payload[0] == 1:
        try:
            hdr_len, start = _read_varint(payload, 1)
            end = start + hdr_len
            if end <= len(payload):
                return payload[end:]
        except ValueError:
            pass
    return payload


def build_narwal_envelope(client_uuid: str, response_topic: str = "", body: bytes = b"", msg_id: str = "") -> bytes:
    header = _pb_str(1, client_uuid) + _pb_str(2, client_uuid)
    if response_topic:
        resp_msg = _pb_str(1, response_topic) + _pb_str(2, msg_id or str(uuid.uuid4()))
        header += _pb_bytes(5, resp_msg)
    return b"\x01" + _varint(len(header)) + header + body


def build_easy_clean_payload(
    *,
    mode: int = 1,
    map_id: int = 1,
    room_ids: Optional[list[int]] = None,
    all_room_ids: Optional[list[int]] = None,
    suction: int = 2,
    humidity: int = 2,
    cycles: int = 1,
) -> bytes:
    """Build J3 (`ax3` / `YJCC012`) `clean/easy_clean/start` protobuf payload."""
    mode = mode if mode in (1, 2, 3, 4, 5) else 1
    fan = max(1, min(3, int(suction)))
    hum = max(1, min(3, int(humidity)))
    cyc = max(1, min(3, int(cycles)))
    mid = map_id if isinstance(map_id, int) and map_id > 0 else 1

    def _option_bytes() -> tuple[int, bytes]:
        if mode == 2:  # SWEEP
            return 4, _pb_varint(1, fan) + _pb_varint(2, cyc)
        if mode == 3:  # MOP
            return 5, _pb_varint(1, 1) + _pb_varint(2, hum) + _pb_varint(3, cyc)
        if mode in (1, 4):  # SMART / SWEEP_MOP_SYNC
            opt = _pb_varint(1, fan) + _pb_varint(2, 1) + _pb_varint(3, hum) + _pb_varint(4, 1 if mode == 1 else cyc)
            return 6, opt
        # 5: SWEEP_THEN_MOP
        sweep = _pb_varint(1, fan) + _pb_varint(2, cyc)
        mop = _pb_varint(1, 1) + _pb_varint(2, hum) + _pb_varint(3, cyc)
        return 7, _pb_bytes(1, sweep) + _pb_bytes(2, mop)

    opt_field, opt_msg = _option_bytes()
    payload = _pb_varint(1, mode) + _pb_varint(2, mid)

    if room_ids:
        for rid in dict.fromkeys(r for r in room_ids if isinstance(r, int) and r > 0):
            area = _pb_varint(1, rid) + _pb_varint(2, _ZONE_TYPE_ROOM) + _pb_bytes(opt_field, opt_msg)
            payload += _pb_bytes(3, area)
    else:
        targets = [r for r in (all_room_ids or []) if isinstance(r, int) and r > 0]
        if targets:
            for rid in dict.fromkeys(targets):
                area = _pb_varint(1, rid) + _pb_varint(2, _ZONE_TYPE_WHOLE_MAP) + _pb_bytes(opt_field, opt_msg)
                payload += _pb_bytes(3, area)
        else:
            area = _pb_varint(2, _ZONE_TYPE_WHOLE_MAP) + _pb_bytes(opt_field, opt_msg)
            payload += _pb_bytes(3, area)
    return payload


def build_start_clean_v2_payload(
    *,
    mode: int = 1,
    map_id: int = 1,
    room_ids: Optional[list[int]] = None,
    suction: int = 2,
    humidity: int = 2,
    cycles: int = 1,
) -> bytes:
    """Build `clean/start_clean` protobuf payload for non-J3 Narwal models (J4/J5/etc.)."""
    mode = mode if mode in (1, 2, 3, 4, 5) else 1
    smart = mode == 1
    fan = max(1, min(4, int(suction)))
    hum = max(1, min(3, int(humidity)))
    cyc = max(1, min(3, int(cycles)))
    mid = map_id if isinstance(map_id, int) and map_id > 0 else 1

    params = _pb_varint(1, mode) + _pb_varint(2, fan) + _pb_varint(4, hum)
    if smart:
        params += _pb_varint(3, 1) + _pb_varint(7, 1) + _pb_varint(9, 1)
    elif mode == 4:
        params += _pb_varint(7, cyc)
    elif mode == 2:
        params += _pb_varint(5, cyc)
    elif mode == 3:
        params += _pb_varint(6, cyc)
    elif mode == 5:
        params += _pb_varint(5, cyc) + _pb_varint(6, cyc)

    items_bytes = b""
    if room_ids:
        for idx, rid in enumerate(dict.fromkeys(r for r in room_ids if isinstance(r, int) and r > 0), start=1):
            zone = _pb_varint(1, _ZONE_TYPE_ROOM) + _pb_varint(2, rid)
            item = _pb_bytes(1, zone) + _pb_bytes(2, params) + _pb_varint(3, idx)
            items_bytes += _pb_bytes(2, item)
    else:
        zone = _pb_varint(1, _ZONE_TYPE_WHOLE_MAP)
        item = _pb_bytes(1, zone) + _pb_bytes(2, params) + _pb_varint(3, 1)
        items_bytes += _pb_bytes(2, item)

    task = _pb_varint(1, mid) + items_bytes
    task += _pb_bytes(3, _pb_varint(1, 1) if smart else b"")
    if not smart:
        task += _pb_varint(5, 6)  # CleanTaskType.SHORTCUT
    return _pb_bytes(1, task)


def _active_robot_body() -> bytes:
    inner = _pb_varint(1, 10000) + _pb_varint(2, 10000) + _pb_varint(3, 10000) + _pb_varint(8, 0)
    return _pb_bytes(1, inner) + _pb_varint(2, 60000) + _pb_varint(3, 0)


def parse_map_rooms(payload: bytes) -> tuple[int, list[dict[str, Any]]]:
    """Parse `/map/get_map/response` into `(map_id, rooms)`."""
    body = unwrap_narwal_envelope(payload)
    top = decode_pb_fields(body)
    if _pb_int(top, 1) != 1:
        raise NarwalMqttError("地图接口返回失败，机器人可能未建图或正在休眠")
    map_raw = _pb_msg(top, 2)
    if not map_raw:
        return 1, []
    mf = decode_pb_fields(map_raw)
    map_id = _pb_int(mf, 1, 0) or 1
    rooms: list[dict[str, Any]] = []
    name_counts: dict[str, int] = {}
    for raw_room in _pb_msgs(mf, 12):
        rf = decode_pb_fields(raw_room)
        rid = _pb_int(rf, 1, 0)
        rtype = _pb_int(rf, 2, 0)
        inst = _pb_int(rf, 8, 0)
        raw_name = _pb_msg(rf, 3)
        name = raw_name.decode("utf-8", errors="replace").strip() if raw_name else ""
        if not name:
            base = ROOM_TYPE_ZH.get(rtype, "房间")
            name = f"{base}{inst}" if inst > 1 else base
        name_counts[name] = name_counts.get(name, 0) + 1
        if name_counts[name] > 1:
            name = f"{name}{name_counts[name]}"
        if rid > 0:
            rooms.append({"id": rid, "name": name, "type": rtype})
    return map_id, rooms


def parse_base_status(payload: bytes) -> dict[str, Any]:
    """Parse `status/robot_base_status` protobuf broadcast."""
    body = unwrap_narwal_envelope(payload)
    fields = decode_pb_fields(body)
    out: dict[str, Any] = {}

    bat = _pb_float32(fields, 2)
    if bat is not None and 0.0 <= bat <= 100.0:
        out["battery"] = round(bat)

    station_contact = _pb_int(fields, 11, 0)
    out["station_contact"] = station_contact
    out["docked"] = station_contact in (2, 3)

    charging = _pb_int(fields, 47, 0)
    out["charging_status"] = charging
    out["charging"] = charging in (1, 2)

    f3_raw = _pb_msg(fields, 3)
    if f3_raw:
        f3 = decode_pb_fields(f3_raw)
        task_code = _pb_int(f3, 1, 0)
        out["task_code"] = task_code
        out["task_text"] = WORKING_STATUS_ZH.get(task_code, f"状态({task_code})")
        out["paused"] = bool(_pb_int(f3, 2, 0))

    f46_raw = _pb_msg(fields, 46)
    if f46_raw:
        f46 = decode_pb_fields(f46_raw)
        paused_vals = []
        for s_raw in _pb_msgs(f46, 1):
            sf = decode_pb_fields(s_raw)
            if any(x.number == 3 for x in sf):
                paused_vals.append(bool(_pb_int(sf, 3, 0)))
        if paused_vals:
            out["paused"] = any(paused_vals)

    err_codes: list[int] = []
    for er_raw in _pb_msgs(fields, 1):
        try:
            ef = decode_pb_fields(er_raw)
            code = _pb_int(ef, 1, 0)
            if 0 < code <= 0xFFFFFFFF:
                err_codes.append(code)
        except Exception:
            pass
    out["error_codes"] = err_codes
    return out


def parse_command_result(payload: bytes) -> tuple[int, str]:
    """Return `(service_result_code, chinese_message)` from a command response."""
    if not payload:
        return 1, "已发送指令"
    try:
        body = unwrap_narwal_envelope(payload)
        fields = decode_pb_fields(body)
        code = _pb_int(fields, 1, 1)
        return code, SERVICE_RESULT_ZH.get(code, f"设备返回状态码 {code}")
    except Exception:
        return 1, "指令已送达"


# ==================== Pure-Python Async MQTT 5 over TLS ====================


def _mqtt_str(s: str) -> bytes:
    b = s.encode("utf-8")
    return len(b).to_bytes(2, "big") + b


def _mqtt_bin(b: bytes) -> bytes:
    return len(b).to_bytes(2, "big") + b


async def _mqtt_read_varint(reader: asyncio.StreamReader) -> int:
    val = 0
    mult = 1
    for _ in range(4):
        b = (await reader.readexactly(1))[0]
        val += (b & 0x7F) * mult
        if not (b & 0x80):
            return val
        mult *= 128
    raise NarwalMqttError("MQTT 协议包长度非法")


def _mqtt_extract_publish(packet_body: bytes, qos: int = 0) -> tuple[str, bytes]:
    if len(packet_body) < 3:
        return "", b""
    tlen = int.from_bytes(packet_body[:2], "big")
    pos = 2 + tlen
    if pos >= len(packet_body):
        return "", b""
    topic = packet_body[2:pos].decode("utf-8", errors="replace")
    if qos > 0:
        pos += 2  # MQTT 5 Packet Identifier for QoS 1/2
        if pos >= len(packet_body):
            return topic, b""
    prop_len = 0
    mult = 1
    for _ in range(4):
        if pos >= len(packet_body):
            return topic, b""
        b = packet_body[pos]
        pos += 1
        prop_len += (b & 0x7F) * mult
        if not (b & 0x80):
            break
        mult *= 128
    pos += prop_len
    if pos > len(packet_body):
        return topic, b""
    return topic, packet_body[pos:]


async def _mqtt_session_exchange(
    *,
    broker_endpoint: str,
    access_token: str,
    client_uuid: str,
    product_id: str,
    device_id: str,
    requests: list[tuple[str, bytes, bool]],
    capture_topic_suffix: Optional[str] = None,
    timeout: float = 12.0,
) -> list[bytes]:
    """Open a short-lived MQTT 5 TLS session, send request sequence, return payloads."""
    ep = broker_endpoint.strip()
    parsed = urlparse(ep if "://" in ep else f"mqtts://{ep}")
    host = parsed.hostname
    if not host:
        raise NarwalMqttError("云鲸 MQTT 服务器地址无效")
    port = parsed.port or _DEFAULT_MQTT_PORT

    client_id = f"app_{client_uuid}_{uuid.uuid4()}"
    start_ts = str(int(time.time() * 1000))
    connect_props = (
        b"\x21" + (128).to_bytes(2, "big")
        + b"\x27" + (1_048_576).to_bytes(4, "big")
        + b"\x26" + _mqtt_str("startTimestamp") + _mqtt_str(start_ts)
    )
    connect_var = _mqtt_str("MQTT") + bytes([5, 0xC2]) + (20).to_bytes(2, "big") + _varint(len(connect_props)) + connect_props
    connect_payload = _mqtt_str(client_id) + _mqtt_str(client_uuid) + _mqtt_str(access_token)
    connect_body = connect_var + connect_payload
    connect_pkt = b"\x10" + _varint(len(connect_body)) + connect_body

    ssl_ctx = ssl.create_default_context()
    writer: Optional[asyncio.StreamWriter] = None
    stage = "connect"
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port, ssl=ssl_ctx, server_hostname=host),
            timeout=timeout,
        )
        writer.write(connect_pkt)
        await writer.drain()

        stage = "CONNACK"
        pkt_type = (await asyncio.wait_for(reader.readexactly(1), timeout=timeout))[0] >> 4
        rem = await asyncio.wait_for(_mqtt_read_varint(reader), timeout=timeout)
        body = await asyncio.wait_for(reader.readexactly(rem), timeout=timeout)
        if pkt_type != 2 or len(body) < 2 or body[1] != 0:
            reason = body[1] if len(body) >= 2 else -1
            if reason in (0x86, 0x87):
                raise NarwalAuthError("云鲸 MQTT 鉴权失败，请重新登录")
            raise NarwalMqttError(f"云鲸 MQTT 拒绝连接 (code={reason})")

        # Subscribe to standard robot broadcast topics (required by older J3 firmware)
        broadcast_suffixes = (
            "status/robot_base_status",
            "status/working_status",
            "map/display_map",
            "status/time_line_status",
            "general/topic",
        )
        sub_body = b"\xff\xfe\x00" + b"".join(
            _mqtt_str(f"/{product_id}/{device_id}/{sfx}") + b"\x00" for sfx in broadcast_suffixes
        )
        writer.write(b"\x82" + _varint(len(sub_body)) + sub_body)
        await writer.drain()

        stage = "broadcast SUBACK"
        while True:
            pt = (await asyncio.wait_for(reader.readexactly(1), timeout=timeout))[0] >> 4
            rem = await asyncio.wait_for(_mqtt_read_varint(reader), timeout=timeout)
            await asyncio.wait_for(reader.readexactly(rem), timeout=timeout)
            if pt == 9:
                break

        responses: list[bytes] = []
        captured_broadcast: Optional[bytes] = None
        capture_full = f"/{product_id}/{device_id}/{capture_topic_suffix}" if capture_topic_suffix else ""

        for pkt_id, (topic_suffix, cmd_body, need_resp) in enumerate(requests, start=1):
            req_topic = f"/{product_id}/{device_id}/{topic_suffix}"
            if topic_suffix == "common/notify_app_event":
                resp_topic = f"/{product_id}/{device_id}/general/service/response"
            else:
                resp_topic = f"{req_topic}/response" if need_resp else ""

            if need_resp and resp_topic:
                sb = pkt_id.to_bytes(2, "big") + b"\x00" + _mqtt_str(resp_topic) + b"\x00"
                writer.write(b"\x82" + _varint(len(sb)) + sb)
                await writer.drain()
                stage = f"{topic_suffix} SUBACK"
                while True:
                    pt = (await asyncio.wait_for(reader.readexactly(1), timeout=timeout))[0] >> 4
                    rem = await asyncio.wait_for(_mqtt_read_varint(reader), timeout=timeout)
                    pkt_data = await asyncio.wait_for(reader.readexactly(rem), timeout=timeout)
                    if pt == 3 and capture_full:
                        t, p = _mqtt_extract_publish(pkt_data)
                        if t == capture_full and captured_broadcast is None:
                            captured_broadcast = p
                    if pt == 9:
                        break

            msg_id = str(uuid.uuid4())
            corr_data = _pb_str(1, msg_id) + _pb_varint(4, time.time_ns() // 1_000)
            pub_props = b""
            if resp_topic:
                pub_props += b"\x08" + _mqtt_str(resp_topic) + b"\x09" + _mqtt_bin(corr_data)
            envelope = build_narwal_envelope(client_uuid, resp_topic, cmd_body, msg_id=msg_id)
            pub_body = _mqtt_str(req_topic) + _varint(len(pub_props)) + pub_props + envelope
            writer.write(b"\x30" + _varint(len(pub_body)) + pub_body)
            await writer.drain()

            if not need_resp:
                # Give broker/TLS stack time to deliver QoS 0 PUBLISH before DISCONNECT
                await asyncio.sleep(0.35)
                responses.append(b"")
                continue
            if topic_suffix in ("common/active_robot_publish", "common/notify_app_event", "status/get_device_base_status"):
                responses.append(b"")
                if topic_suffix == "common/active_robot_publish":
                    await asyncio.sleep(0.8)
                continue

            stage = f"{topic_suffix} response"
            deadline = time.monotonic() + timeout
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise asyncio.TimeoutError()
                first_b = (await asyncio.wait_for(reader.readexactly(1), timeout=left))[0]
                pt = first_b >> 4
                qos = (first_b >> 1) & 0x03
                rem = await asyncio.wait_for(_mqtt_read_varint(reader), timeout=left)
                pkt_data = await asyncio.wait_for(reader.readexactly(rem), timeout=left)
                if pt == 14 and pkt_data and pkt_data[0] in (0x86, 0x87):
                    raise NarwalAuthError(f"云鲸 MQTT 鉴权失效（DISCONNECT 0x{pkt_data[0]:02x}）")
                if pt == 3:
                    t, p = _mqtt_extract_publish(pkt_data, qos=qos)
                    if capture_full and t == capture_full and captured_broadcast is None:
                        captured_broadcast = p
                    if t == resp_topic:
                        responses.append(p)
                        break

        if capture_full:
            if captured_broadcast is not None:
                responses.append(captured_broadcast)
            else:
                stage = f"{capture_topic_suffix} broadcast"
                deadline = time.monotonic() + timeout
                while True:
                    left = deadline - time.monotonic()
                    if left <= 0:
                        raise asyncio.TimeoutError()
                    first_b = (await asyncio.wait_for(reader.readexactly(1), timeout=left))[0]
                    pt = first_b >> 4
                    qos = (first_b >> 1) & 0x03
                    rem = await asyncio.wait_for(_mqtt_read_varint(reader), timeout=left)
                    pkt_data = await asyncio.wait_for(reader.readexactly(rem), timeout=left)
                    if pt == 14 and pkt_data and pkt_data[0] in (0x86, 0x87):
                        raise NarwalAuthError(f"云鲸 MQTT 鉴权失效（DISCONNECT 0x{pkt_data[0]:02x}）")
                    if pt == 3:
                        t, p = _mqtt_extract_publish(pkt_data, qos=qos)
                        if t == capture_full:
                            responses.append(p)
                            break

        return responses
    except NarwalAuthError:
        raise
    except (OSError, TimeoutError, asyncio.TimeoutError, asyncio.IncompleteReadError) as err:
        raise NarwalMqttError(f"云鲸指令超时或连接中断（{stage}），机器人可能离线或深度休眠") from err
    finally:
        if writer is not None:
            try:
                writer.write(b"\xe0\x00")
                await writer.drain()
            except Exception:
                pass
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass


# ==================== High-Level HomeCortex Narwal Hub ====================


def _normalize_phone(phone: str, area_code: str = "86") -> str:
    s = (phone or "").strip().replace(" ", "").replace("-", "")
    for prefix in (f"+{area_code}", f"00{area_code}"):
        if s.startswith(prefix):
            return s[len(prefix) :].strip()
    return s


def _mask_phone(phone: str) -> str:
    s = (phone or "").strip()
    if len(s) >= 7:
        return f"{s[:3]}••••{s[-4:]}"
    if s:
        return "*" * len(s)
    return ""


def _default_config_path() -> Path:
    data_dir = Path(os.environ.get("DATA_DIR", "/data"))
    if not data_dir.exists():
        data_dir = Path(__file__).resolve().parent / "data"
    return data_dir / "narwal_config.json"


def match_rooms_by_names(requested: list[str], known_rooms: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[str]]:
    """Fuzzy-match spoken Chinese room names against the robot's cached rooms."""
    matched: list[dict[str, Any]] = []
    matched_ids: set[int] = set()
    unmatched: list[str] = []

    for raw in requested:
        q = (raw or "").strip()
        if not q:
            continue
        ql = q.lower()
        found_for_q: list[dict[str, Any]] = []

        # 1. Exact or substring match against actual room names
        for r in known_rooms:
            rn = str(r.get("name") or "").strip()
            rnl = rn.lower()
            if rn and (ql == rnl or ql in rnl or rnl in ql):
                found_for_q.append(r)

        # 2. Alias group match (e.g. 厕所 -> 卫生间, 饭厅 -> 餐厅)
        if not found_for_q:
            expanded_terms: list[str] = []
            for canonical, aliases in ROOM_ALIASES.items():
                if any(a in ql or ql in a for a in aliases):
                    expanded_terms.append(canonical)
                    expanded_terms.extend(aliases)
            if expanded_terms:
                for r in known_rooms:
                    rn = str(r.get("name") or "").strip().lower()
                    if any(t in rn or rn in t for t in expanded_terms):
                        found_for_q.append(r)

        if found_for_q:
            for r in found_for_q:
                rid = int(r.get("id") or 0)
                if rid > 0 and rid not in matched_ids:
                    matched_ids.add(rid)
                    matched.append(r)
        else:
            unmatched.append(q)

    return matched, unmatched


@dataclass
class NarwalHub:
    """Singleton cloud manager for HomeCortex's Narwal vacuum integration."""

    config_path: Path = field(default_factory=_default_config_path)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    _session: Optional[ClientSession] = None
    _token: str = ""
    _uuid: str = ""
    _broker: str = ""
    _broker_ts: float = 0.0
    _config: dict[str, Any] = field(default_factory=dict)
    _last_status: dict[str, Any] = field(default_factory=dict)
    _last_status_ts: float = 0.0

    def __post_init__(self) -> None:
        self._load_config()

    def _load_config(self) -> None:
        cfg: dict[str, Any] = {}
        if self.config_path.exists():
            try:
                raw = json.loads(self.config_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    cfg = raw
            except Exception as e:
                log.warning("Failed to load narwal_config.json: %s", e)

        # Environment variable fallback when no saved file exists
        if not cfg.get("phone") and os.environ.get("NARWAL_PHONE"):
            cfg["phone"] = _normalize_phone(os.environ.get("NARWAL_PHONE", ""))
        if not cfg.get("password") and os.environ.get("NARWAL_PASSWORD"):
            cfg["password"] = os.environ.get("NARWAL_PASSWORD", "")
        cfg.setdefault("area_code", os.environ.get("NARWAL_AREA_CODE", "86"))
        cfg.setdefault("country_code", os.environ.get("NARWAL_COUNTRY_CODE", "CN"))
        cfg.setdefault("base_url", os.environ.get("NARWAL_BASE_URL", DEFAULT_BASE_URL))
        cfg.setdefault("device_id", os.environ.get("NARWAL_DEVICE_ID", ""))
        cfg.setdefault("product_id", os.environ.get("NARWAL_PRODUCT_ID", ""))
        cfg.setdefault("robot_name", "")
        cfg.setdefault("firmware_version", "")
        cfg.setdefault("map_id", 1)
        cfg.setdefault("rooms", [])
        self._config = cfg

    def _save_config(self) -> None:
        try:
            self.config_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.config_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(self._config, ensure_ascii=False, indent=2), encoding="utf-8")
            os.chmod(tmp, 0o600)
            tmp.replace(self.config_path)
        except Exception as e:
            log.warning("Failed to save narwal_config.json: %s", e)

    @property
    def is_configured(self) -> bool:
        return bool(self._config.get("phone") and self._config.get("password"))

    @property
    def has_device(self) -> bool:
        return bool(self._config.get("device_id") and self._config.get("product_id"))

    def device_label(self) -> str:
        name = str(self._config.get("robot_name") or "").strip()
        pid = str(self._config.get("product_id") or "").strip()
        if name:
            return name
        return MODEL_LABELS.get(pid, "云鲸扫地机")

    def public_config(self) -> dict[str, Any]:
        pid = str(self._config.get("product_id") or "")
        return {
            "configured": self.is_configured,
            "has_device": self.has_device,
            "phone_masked": _mask_phone(str(self._config.get("phone") or "")),
            "has_password": bool(self._config.get("password")),
            "area_code": self._config.get("area_code", "86"),
            "country_code": self._config.get("country_code", "CN"),
            "device_id": self._config.get("device_id", ""),
            "product_id": pid,
            "model_label": MODEL_LABELS.get(pid, f"云鲸 ({pid})" if pid else "未绑定"),
            "robot_name": self.device_label() if self.has_device else "",
            "firmware_version": self._config.get("firmware_version", ""),
            "map_id": self._config.get("map_id", 1),
            "rooms": list(self._config.get("rooms") or []),
            "last_status": dict(self._last_status),
            "last_status_age_sec": round(time.time() - self._last_status_ts, 1) if self._last_status_ts else None,
        }

    def prompt_summary(self) -> str:
        if not self.is_configured:
            return "云鲸扫地机器人：尚未在 HomeCortex 控制台绑定云鲸账号。"
        name = self.device_label()
        rooms = [str(r.get("name") or "") for r in (self._config.get("rooms") or []) if r.get("name")]
        rooms_str = "、".join(rooms) if rooms else "尚未同步房间地图"
        st = self._last_status
        extra = ""
        # Only inject cached status if fresh (< 5 min); stale cache misleads Qwen into skipping live status check
        if st and self._last_status_ts > 0 and (time.time() - self._last_status_ts) < 300:
            parts = []
            if st.get("state_text"):
                parts.append(str(st["state_text"]))
            if st.get("battery") is not None:
                parts.append(f"电量{st['battery']}%")
            if parts:
                extra = f"，近期状态：{'，'.join(parts)}"
        return f"云鲸扫地机器人：{name}（已绑定，房间：{rooms_str}{extra}）。查实时电量/状态或控制清扫/暂停/回充/停止洗拖布/呼叫定位均必须调用 control_vacuum 工具。"

    async def _get_session(self) -> "ClientSession":
        import aiohttp

        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_SEC))
        return self._session

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
            self._session = None

    def _headers(self, *, device_id: str = "", product_id: str = "") -> dict[str, str]:
        return {
            "APP-VERSION": APP_VERSION,
            "version_code": VERSION_CODE,
            "APP-LANGUAGE": "zh_CN",
            "is_app": "true",
            "app_version": APP_VERSION,
            "country_code": str(self._config.get("country_code") or "CN").upper(),
            "language_code": "zh_CN",
            "did": device_id or str(self._config.get("device_id") or ""),
            "Authorization": self._token,
            "Aiot-Application-Id": product_id or str(self._config.get("product_id") or ""),
            "isMainland": "true",
            "is_beta": "false",
            "app_type": "normal",
            "x-b3-traceid": "",
            "platform": "android",
            "Auth-Token": self._token,
            "UUID": self._uuid,
        }

    async def _http(
        self,
        method: str,
        path: str,
        *,
        json_body: Optional[dict[str, Any]] = None,
        params: Optional[dict[str, str]] = None,
        device_id: str = "",
        product_id: str = "",
        retry_auth: bool = True,
    ) -> Any:
        is_login = path.endswith("/loginByPw")
        if not is_login and not self._token:
            await self.login()

        import aiohttp

        base = str(self._config.get("base_url") or DEFAULT_BASE_URL).rstrip("/")
        sess = await self._get_session()
        try:
            async with sess.request(
                method,
                f"{base}{path}",
                json=json_body,
                params=params,
                headers=self._headers(device_id=device_id, product_id=product_id),
                timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_SEC),
            ) as resp:
                if resp.status in (401, 403):
                    if retry_auth and not is_login:
                        self._token = ""
                        await self.login()
                        return await self._http(
                            method, path, json_body=json_body, params=params,
                            device_id=device_id, product_id=product_id, retry_auth=False,
                        )
                    raise NarwalAuthError("云鲸账号登录已失效或密码错误")
                resp.raise_for_status()
                body = await resp.json(content_type=None)
        except NarwalAuthError:
            raise
        except (aiohttp.ClientError, TimeoutError, asyncio.TimeoutError, ValueError) as e:
            raise NarwalError(f"无法连接云鲸云服务器：{type(e).__name__}") from None

        if not isinstance(body, dict):
            raise NarwalError("云鲸服务器返回了无效数据")
        raw_code = body.get("code")
        code = str(raw_code).strip() if raw_code is not None else ""
        norm = "0" if code and set(code) == {"0"} else code
        if norm not in ("0", "200"):
            msg = str(body.get("msg") or body.get("message") or "").strip()
            if is_login or code in _AUTH_EXPIRED_CODES or "token" in msg.lower():
                if retry_auth and not is_login:
                    self._token = ""
                    await self.login()
                    return await self._http(
                        method, path, json_body=json_body, params=params,
                        device_id=device_id, product_id=product_id, retry_auth=False,
                    )
                raise NarwalAuthError(f"云鲸登录失败：{msg or '请检查手机号与密码'}")
            raise NarwalError(f"云鲸接口拒绝请求（code={code}）{('：' + msg) if msg else ''}")
        res = body.get("result")
        return body.get("data") if res is None and "data" in body else res

    async def login(self) -> tuple[str, str]:
        if not self.is_configured:
            raise NarwalAuthError("尚未配置云鲸账号，请先在 HomeCortex 控制台绑定")
        phone = _normalize_phone(str(self._config.get("phone") or ""), str(self._config.get("area_code") or "86"))
        password = str(self._config.get("password") or "")
        area_code = str(self._config.get("area_code") or "86")
        res = await self._http(
            "POST",
            "/user-authentication-server/v2/login/loginByPw",
            json_body={
                "area_code": area_code,
                "mobile": phone,
                "password": password,
                "last_login_system": 3,
                "last_login_app_version": APP_VERSION,
                "terminal_brand": "HomeCortex",
                "terminal_device_name": "HomeCortex",
                "terminal_model": "HomeCortex",
                "terminal_version": "Python",
                "terminal_system_name": "Linux",
                "terminal_system_version": "",
                "terminal_system_language": "zh_CN",
                "terminal_display": "",
                "app_version": APP_VERSION,
                "app_language": "zh_CN",
                "source": 1,
                "user_agent": "HomeCortex Narwal",
                "captcha_code": "",
            },
            retry_auth=False,
        )
        if not isinstance(res, dict):
            raise NarwalAuthError("云鲸登录返回格式异常")
        tok = str(res.get("token") or "").strip()
        uid = str(res.get("uuid") or "").strip()
        if not tok or not uid:
            raise NarwalAuthError("云鲸登录未返回有效凭证，请检查手机号与密码")
        self._token = tok
        self._uuid = uid
        return tok, uid

    async def list_devices(self) -> list[dict[str, Any]]:
        res = await self._http("GET", "/user-device-platform-server/device-info/getDeviceInfoList")
        raw_list = res.get("deviceInfoList") if isinstance(res, dict) else None
        if not isinstance(raw_list, list):
            return []
        devices: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in raw_list:
            if not isinstance(item, dict):
                continue
            did = str(item.get("deviceId") or "").strip()
            pid = str(item.get("productId") or "").strip()
            if not did or not pid or did in seen:
                continue
            seen.add(did)
            devices.append({
                "device_id": did,
                "product_id": pid,
                "name": str(item.get("robotName") or "").strip() or MODEL_LABELS.get(pid, f"云鲸 {pid}"),
                "firmware_version": str(item.get("firmwareVersion") or "").strip(),
                "sn_number": str(item.get("snNumber") or "").strip(),
            })
        return devices

    async def ensure_device(self) -> tuple[str, str]:
        if self.has_device:
            return str(self._config["device_id"]), str(self._config["product_id"])
        devices = await self.list_devices()
        if not devices:
            raise NarwalError("当前云鲸账号下未发现已绑定的扫地机器人")
        dev = devices[0]
        self._config["device_id"] = dev["device_id"]
        self._config["product_id"] = dev["product_id"]
        self._config["robot_name"] = dev["name"]
        self._config["firmware_version"] = dev["firmware_version"]
        self._save_config()
        return dev["device_id"], dev["product_id"]

    async def get_broker(self, *, force: bool = False) -> str:
        if not force and self._broker and (time.time() - self._broker_ts) < 1800:
            return self._broker
        country = str(self._config.get("country_code") or "CN").upper()
        res = await self._http("GET", "/iot-broker-discover/app/v1/broker/discover", params={"country": country})
        if not isinstance(res, str) or not res.strip():
            raise NarwalError("未能获取云鲸 MQTT 服务器地址")
        self._broker = res.strip()
        self._broker_ts = time.time()
        return self._broker

    async def configure_and_bind(
        self,
        *,
        phone: str,
        password: str = "",
        area_code: str = "86",
        country_code: str = "CN",
        device_id: str = "",
    ) -> dict[str, Any]:
        """Save credentials, login to Narwal CN cloud, discover robot, and sync rooms/status."""
        async with self._lock:
            norm_phone = _normalize_phone(phone, area_code)
            effective_pw = password if password else str(self._config.get("password") or "")
            if not norm_phone or not effective_pw:
                raise NarwalAuthError("请输入云鲸 App 注册手机号和密码")

            prev_cfg = dict(self._config)
            self._config["phone"] = norm_phone
            self._config["password"] = effective_pw
            self._config["area_code"] = (area_code or "86").strip()
            self._config["country_code"] = (country_code or "CN").strip().upper()
            self._token = ""
            self._uuid = ""
            self._broker = ""

            try:
                await self.login()
                devices = await self.list_devices()
                if not devices:
                    raise NarwalError("登录成功，但该云鲸账号下没有绑定扫地机器人")
                chosen = next((d for d in devices if d["device_id"] == device_id), devices[0]) if device_id else devices[0]
                self._config["device_id"] = chosen["device_id"]
                self._config["product_id"] = chosen["product_id"]
                self._config["robot_name"] = chosen["name"]
                self._config["firmware_version"] = chosen["firmware_version"]
                await self.get_broker(force=True)
                self._save_config()
            except Exception:
                self._config = prev_cfg
                self._token = ""
                self._uuid = ""
                raise

        # Best-effort initial room map + status sync (do not fail binding if robot is sleeping)
        sync_note = ""
        try:
            await self.refresh_rooms()
        except Exception as e:
            sync_note = f"（设备已绑定，房间地图暂未同步：{e}）"
        try:
            await self.get_status(include_consumables=False)
        except Exception:
            pass

        info = self.public_config()
        info["devices"] = devices
        info["sync_note"] = sync_note
        return info

    def clear_config(self) -> None:
        self._token = ""
        self._uuid = ""
        self._broker = ""
        self._last_status = {}
        self._last_status_ts = 0.0
        self._config = {
            "area_code": "86",
            "country_code": "CN",
            "base_url": DEFAULT_BASE_URL,
            "device_id": "",
            "product_id": "",
            "robot_name": "",
            "firmware_version": "",
            "map_id": 1,
            "rooms": [],
        }
        try:
            if self.config_path.exists():
                self.config_path.unlink()
        except Exception:
            pass

    async def _mqtt_with_retry(
        self,
        requests: list[tuple[str, bytes, bool]],
        *,
        capture_topic_suffix: Optional[str] = None,
        timeout: float = 12.0,
    ) -> list[bytes]:
        did, pid = await self.ensure_device()
        broker = await self.get_broker()
        if not self._token or not self._uuid:
            await self.login()
        try:
            return await _mqtt_session_exchange(
                broker_endpoint=broker,
                access_token=self._token,
                client_uuid=self._uuid,
                product_id=pid,
                device_id=did,
                requests=requests,
                capture_topic_suffix=capture_topic_suffix,
                timeout=timeout,
            )
        except NarwalAuthError:
            self._token = ""
            await self.login()
            broker = await self.get_broker(force=True)
            return await _mqtt_session_exchange(
                broker_endpoint=broker,
                access_token=self._token,
                client_uuid=self._uuid,
                product_id=pid,
                device_id=did,
                requests=requests,
                capture_topic_suffix=capture_topic_suffix,
                timeout=timeout,
            )

    async def refresh_rooms(self) -> dict[str, Any]:
        """Query the robot's current saved map via MQTT and cache room IDs/names."""
        resps = await self._mqtt_with_retry(
            [
                ("common/active_robot_publish", _active_robot_body(), True),
                ("common/notify_app_event", b"\x08\x01", True),
                ("status/get_device_base_status", b"", True),
                ("map/get_map", b"\x08\x00\x10\x00", True),
            ],
            timeout=14.0,
        )
        map_id, rooms = parse_map_rooms(resps[-1])
        self._config["map_id"] = map_id
        if rooms:
            self._config["rooms"] = rooms
        self._save_config()
        return {"map_id": map_id, "rooms": rooms}

    async def get_consumables(self) -> list[dict[str, Any]]:
        did, pid = await self.ensure_device()
        res = await self._http(
            "POST",
            "/consumables-management-app-server/v3/consumables/list",
            json_body={
                "product_id": pid,
                "device_id": did,
                "deviceId": did,
                "productId": pid,
                "language": "zh_CN",
                "is_up_down_water": 0,
            },
            device_id=did,
            product_id=pid,
        )
        raw_list: Any = res
        if isinstance(res, dict):
            for k in ("consumable_list", "consumables", "list", "data_list"):
                if isinstance(res.get(k), list):
                    raw_list = res[k]
                    break
        if not isinstance(raw_list, list):
            return []
        items: list[dict[str, Any]] = []
        for it in raw_list:
            if not isinstance(it, dict):
                continue
            name = str(it.get("name") or "").strip()
            total = int(it.get("total_duration") or 0)
            used = int(it.get("usage_duration") or 0)
            if not name or total <= 0:
                continue
            rem_sec = max(0, total - used)
            pct = max(0, min(100, round(rem_sec * 100 / total)))
            items.append({
                "name": name,
                "remaining_percent": pct,
                "remaining_hours": math.ceil(rem_sec / 3600) if rem_sec > 0 else 0,
                "subtitle": str(it.get("subtitle") or "").strip(),
            })
        return items

    async def get_status(self, *, include_consumables: bool = False) -> dict[str, Any]:
        """Fetch live status from REST work-status + MQTT robot_base_status broadcast."""
        did, pid = await self.ensure_device()
        status: dict[str, Any] = {
            "device_id": did,
            "product_id": pid,
            "robot_name": self.device_label(),
            "firmware_version": self._config.get("firmware_version", ""),
            "rooms": list(self._config.get("rooms") or []),
            "online": True,
            "state_text": "在线待机",
            "battery": self._last_status.get("battery"),
            "docked": self._last_status.get("docked"),
            "paused": False,
        }

        # 1. Fast REST work-status (reliable even during sleep)
        try:
            ws = await self._http(
                "GET",
                "/device-task/work-status/get",
                params={"device_id": did, "product_id": pid, "source": "0"},
                device_id=did,
                product_id=pid,
            )
            if isinstance(ws, dict):
                status["rest_work_status"] = ws
                if ws.get("recall") is True:
                    status["state_text"] = "正在返回基站"
                elif ws.get("working") is True or ws.get("status") in (1, "working", "cleaning"):
                    status["state_text"] = "正在清扫中"
        except Exception as e:
            log.debug("Narwal REST work-status unavailable: %s", e)

        # 2. Live MQTT base status (real-time battery %, exact task state, dock contact)
        try:
            resps = await self._mqtt_with_retry(
                [
                    ("common/active_robot_publish", _active_robot_body(), True),
                    ("common/notify_app_event", b"\x08\x01", True),
                    ("status/get_device_base_status", b"", True),
                ],
                capture_topic_suffix="status/robot_base_status",
                timeout=10.0,
            )
            parsed = parse_base_status(resps[-1])
            if "battery" in parsed:
                status["battery"] = parsed["battery"]
            if "docked" in parsed:
                status["docked"] = parsed["docked"]
            if "paused" in parsed:
                status["paused"] = parsed["paused"]
            if parsed.get("task_text"):
                t = parsed["task_text"]
                if parsed.get("paused") and t != "待机中":
                    t = f"{t}（已暂停）"
                elif t == "待机中" and status.get("docked"):
                    t = "在基站充电待机"
                status["state_text"] = t
            if parsed.get("error_codes"):
                status["error_codes"] = parsed["error_codes"]
        except Exception as e:
            status["mqtt_note"] = str(e)

        if include_consumables:
            try:
                status["consumables"] = await self.get_consumables()
            except Exception as e:
                status["consumables_error"] = str(e)

        self._last_status = status
        self._last_status_ts = time.time()
        return status

    async def execute_action(
        self,
        action: str,
        *,
        rooms: Optional[list[str]] = None,
        mode: str = "smart",
        suction: str = "normal",
        humidity: str = "normal",
        cycles: int = 1,
    ) -> dict[str, Any]:
        """Execute a high-level vacuum control action and return a Chinese summary."""
        if not self.is_configured:
            return {
                "ok": False,
                "message": "云鲸扫地机器人还没有绑定账号。请先打开 HomeCortex 网页控制台的「云鲸扫地机」页面登录云鲸账号。",
            }

        act = (action or "status").strip().lower()
        name = self.device_label()

        if act == "status":
            st = await self.get_status(include_consumables=False)
            bat = f"电量 {st['battery']}%" if st.get("battery") is not None else "电量待唤醒读取"
            room_names = [r["name"] for r in st.get("rooms", []) if r.get("name")]
            room_hint = f"，可分区清扫的房间有：{'、'.join(room_names)}" if room_names else ""
            return {
                "ok": True,
                "message": f"{name}当前状态：{st.get('state_text', '在线')}，{bat}{room_hint}。",
                "status": st,
            }

        if act == "consumables":
            items = await self.get_consumables()
            if not items:
                return {"ok": True, "message": f"暂时没有读取到{name}的耗材寿命信息。", "consumables": []}
            summary = "；".join(f"{it['name']}剩余{it['remaining_percent']}%" for it in items[:6])
            return {"ok": True, "message": f"{name}耗材状态：{summary}。", "consumables": items}

        if act == "refresh_rooms":
            info = await self.refresh_rooms()
            rnames = [r["name"] for r in info.get("rooms", [])]
            if rnames:
                return {"ok": True, "message": f"已刷新{name}地图，识别到 {len(rnames)} 个房间：{'、'.join(rnames)}。", **info}
            return {"ok": True, "message": f"已刷新{name}地图，但未识别到命名房间。", **info}

        did, pid = await self.ensure_device()

        if act == "start_clean":
            mode_code, mode_zh = CLEAN_MODE_MAP.get((mode or "smart").strip().lower(), (1, "鲸灵托管"))
            fan_val = SUCTION_MAP.get((suction or "normal").strip().lower(), 2)
            hum_val = HUMIDITY_MAP.get((humidity or "normal").strip().lower(), 2)

            known_rooms = list(self._config.get("rooms") or [])
            if not known_rooms:
                try:
                    refreshed = await self.refresh_rooms()
                    known_rooms = refreshed.get("rooms") or []
                except Exception:
                    known_rooms = []

            target_room_ids: Optional[list[int]] = None
            target_room_names: list[str] = []
            if rooms:
                matched, unmatched = match_rooms_by_names(rooms, known_rooms)
                if not matched:
                    avail = "、".join(r["name"] for r in known_rooms) if known_rooms else "暂无房间列表"
                    return {
                        "ok": False,
                        "message": f"在{name}的地图里没找到「{'、'.join(unmatched)}」。当前地图房间有：{avail}。",
                    }
                target_room_ids = [int(r["id"]) for r in matched]
                target_room_names = [str(r["name"]) for r in matched]

            map_id = int(self._config.get("map_id") or 1)
            all_ids = [int(r["id"]) for r in known_rooms if int(r.get("id") or 0) > 0]
            if pid in EASY_CLEAN_PRODUCT_KEYS:
                topic = "clean/easy_clean/start"
                body = build_easy_clean_payload(
                    mode=mode_code,
                    map_id=map_id,
                    room_ids=target_room_ids,
                    all_room_ids=all_ids,
                    suction=fan_val,
                    humidity=hum_val,
                    cycles=cycles,
                )
            else:
                topic = "clean/start_clean"
                body = build_start_clean_v2_payload(
                    mode=mode_code,
                    map_id=map_id,
                    room_ids=target_room_ids,
                    suction=fan_val,
                    humidity=hum_val,
                    cycles=cycles,
                )
            resps = await self._mqtt_with_retry([(topic, body, True)], timeout=12.0)
            code, desc = parse_command_result(resps[-1])
            scope_txt = f"「{'、'.join(target_room_names)}」" if target_room_names else "全屋"
            if code in (1, 3):
                self._last_status = {**self._last_status, "state_text": f"正在{scope_txt}{mode_zh}清扫", "paused": False}
                self._last_status_ts = time.time()
                return {"ok": True, "message": f"已让{name}开始{scope_txt}{mode_zh}清扫。", "code": code}
            return {"ok": False, "message": f"启动{name}清扫失败：{desc}。", "code": code}

        if act == "pause":
            resps = await self._mqtt_with_retry([("task/pause", b"", True)], timeout=10.0)
            code, desc = parse_command_result(resps[-1])
            if code in (1, 3):
                self._last_status = {**self._last_status, "state_text": "已暂停", "paused": True}
                self._last_status_ts = time.time()
            return {"ok": code in (1, 3), "message": f"已暂停{name}。" if code in (1, 3) else f"暂停失败：{desc}。"}

        if act == "resume":
            resps = await self._mqtt_with_retry([("task/resume", b"", True)], timeout=10.0)
            code, desc = parse_command_result(resps[-1])
            if code in (1, 3):
                self._last_status = {**self._last_status, "state_text": "正在清扫中", "paused": False}
                self._last_status_ts = time.time()
            return {"ok": code in (1, 3), "message": f"已让{name}继续清扫。" if code in (1, 3) else f"继续清扫失败：{desc}。"}

        if act in ("return_dock", "recall", "dock", "charge"):
            resps = await self._mqtt_with_retry([("supply/recall", b"", True)], timeout=10.0)
            code, desc = parse_command_result(resps[-1])
            if code in (1, 3, 6):
                msg = f"{name}已经在基站里了。" if code == 6 else f"已让{name}返回基站充电。"
                self._last_status = {**self._last_status, "state_text": "在基站充电待机" if code == 6 else "正在返回基站", "paused": False}
                self._last_status_ts = time.time()
                return {"ok": True, "message": msg}
            return {"ok": False, "message": f"召回基站失败：{desc}。"}

        if act in ("stop", "end", "stop_wash", "end_wash"):
            # Official Narwal J3 app uses empty body on `task/force_end` to stop both active
            # cleaning AND station mop washing/drying; some older firmware applies silently
            # without replying, or expects legacy body `12 02 01 02` for active cleaning.
            stopped_ok = False
            try:
                resps = await self._mqtt_with_retry([("task/force_end", b"", True)], timeout=3.5)
                code, desc = parse_command_result(resps[-1])
                if code in (1, 3):
                    stopped_ok = True
                else:
                    log.info("task/force_end(empty) returned code=%s (%s), trying legacy body + task/cancel", code, desc)
            except NarwalMqttError:
                # J3 frequently executes `task/force_end` silently without returning a response;
                # send legacy body as a best-effort secondary signal too so cleaning & station tasks both stop.
                stopped_ok = True

            if not stopped_ok:
                try:
                    resps2 = await self._mqtt_with_retry([("task/force_end", _pb_bytes(2, b"\x01\x02"), True)], timeout=3.5)
                    c2, _ = parse_command_result(resps2[-1])
                    stopped_ok = c2 in (1, 3)
                except NarwalMqttError:
                    stopped_ok = True

            if not stopped_ok:
                try:
                    await self._mqtt_with_retry([("task/cancel", b"", False)], timeout=5.0)
                    stopped_ok = True
                except Exception:
                    pass

            self._last_status = {**self._last_status, "state_text": "已停止待机", "paused": False}
            self._last_status_ts = time.time()
            return {"ok": True, "message": f"已发送停止指令，结束{name}当前任务（含清洗/烘干拖布）。"}

        if act in ("wash_and_dry", "wash_mop", "dry_mop"):
            topic_map = {
                "wash_and_dry": ("supply/wash_and_dry_mop", "清洗并烘干拖布"),
                "wash_mop": ("supply/wash_mop", "清洗拖布"),
                "dry_mop": ("supply/dry_mop", "烘干拖布"),
            }
            topic, label = topic_map[act]
            resps = await self._mqtt_with_retry([(topic, b"", True)], timeout=10.0)
            code, desc = parse_command_result(resps[-1])
            if code in (1, 3):
                self._last_status = {**self._last_status, "state_text": f"正在{label}", "paused": False}
                self._last_status_ts = time.time()
            return {"ok": code in (1, 3), "message": f"已让{name}开始{label}。" if code in (1, 3) else f"{label}失败：{desc}。"}

        if act in ("find_robot", "locate", "yell"):
            resps = await self._mqtt_with_retry([("common/yell", b"", True)], timeout=10.0)
            code, desc = parse_command_result(resps[-1])
            return {"ok": code in (1, 3), "message": f"已呼叫{name}，听一下它在哪儿发声吧。" if code in (1, 3) else f"呼叫失败：{desc}。"}

        return {"ok": False, "message": f"不支持的扫地机操作：{action}"}


narwal_hub = NarwalHub()
