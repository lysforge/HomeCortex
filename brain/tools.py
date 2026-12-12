import asyncio
import datetime
import json
import logging
import os
import time
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

import cnlunar
import httpx2
from mcp import ClientSession
from mcp.client.sse import sse_client
from mcp.client.streamable_http import streamable_http_client

from music import MusicPlan, resolve_music_plan
from narwal import narwal_hub

log = logging.getLogger("realtime.tools")

MCP_SETTINGS_PATH = os.environ.get("MCP_SETTINGS_PATH", "/config/mcp_servers.json")
DEFAULT_CITY = os.environ.get("DEFAULT_CITY", "北京市")
_weather_hint_cache: dict[str, Any] = {"ts": 0.0, "hint": ""}

TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "name": "play_music",
        "description": "播放本地曲库或全网搜索的音乐、歌曲、儿歌或儿童故事（如汪汪队、宝宝巴士、贝乐虎、周杰伦等）。支持单曲播放、单曲循环、系列列表连播。",
        "parameters": {
            "type": "object",
            "properties": {
                "song_name": {
                    "type": "string",
                    "description": "歌名、歌手+歌名、或故事系列名（如「汪汪队第一季」「两只老虎」「晴天」「random」）",
                },
                "play_mode": {
                    "type": "string",
                    "enum": ["auto", "single", "loop_single", "playlist"],
                    "description": "播放模式：loop_single=单曲循环，playlist=列表/系列顺序连播，single=只播这一首，auto=自动判断（系列故事儿歌自动连播，单曲播一遍）",
                },
            },
            "required": ["song_name"],
        },
    },
    {
        "type": "function",
        "name": "control_speaker",
        "description": "控制音箱音量或控制音乐播放模式（单曲循环刚才/当前这首歌、开启列表连播、切下一首/下一集、上一首/上一集、停止播放）。",
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "volume_up",
                        "volume_down",
                        "set_volume",
                        "stop_music",
                        "loop_single",
                        "play_playlist",
                        "next_track",
                        "prev_track",
                    ],
                    "description": "loop_single=单曲循环当前/上一首，play_playlist=列表连播，next_track=下一首/下一集，prev_track=上一首/上一集，stop_music=停止放歌，volume_up/down/set_volume=调音量",
                },
                "volume": {
                    "type": "integer",
                    "description": "当 action 为 set_volume 时的目标音量（0到100）",
                },
            },
            "required": ["action"],
        },
    },
    {
        "type": "function",
        "name": "enroll_voiceprint",
        "description": "管理家庭成员 3D-Speaker 声纹：录入新声纹（action=enroll）、查看已记住哪些人（action=list）、删除某人声纹（action=delete）。本人说「我是XX，记住我的声音」时 use_next_turn=false；转述「接下来是小明/妈妈跟你说话，把他的声音记住」时必须传 use_next_turn=true。",
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["enroll", "list", "delete"],
                    "description": "enroll=录入或更新声纹，list=查询已录入的家庭成员名单，delete=删除指定成员声纹",
                },
                "speaker_name": {
                    "type": "string",
                    "description": "家庭成员称呼，如「小明」「爸爸」「妈妈」「爷爷」「奶奶」",
                },
                "introduce": {
                    "type": "string",
                    "description": "简短身份介绍，如「家里的小朋友」「家里的大人，爸爸」",
                },
                "use_next_turn": {
                    "type": "boolean",
                    "description": "仅 action=enroll 时使用：false=用当前这句话立刻录入；true=等下一句目标说话人开口时自动录入",
                },
            },
            "required": ["action"],
        },
    },
    {
        "type": "function",
        "name": "get_weather",
        "description": "查询中国城市的实时天气和未来几天天气预报。未指定城市时默认使用家庭所在城市。",
        "parameters": {
            "type": "object",
            "properties": {
                "city": {
                    "type": "string",
                    "description": "城市或区名，如「北京市」「上海市」「杭州市」",
                }
            },
            "required": ["city"],
        },
    },
    {
        "type": "function",
        "name": "get_date_lunar",
        "description": "获取当前准确的北京时间、公历日期、星期、农历日期、节气和近期节日。",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "type": "function",
        "name": "get_news",
        "description": "查询今日热门新闻、热搜榜单，或联网搜索最新实时资讯与事实。",
        "parameters": {
            "type": "object",
            "properties": {
                "topic": {
                    "type": "string",
                    "description": "可选，想搜的具体新闻关键词或实时问题；留空则返回今日热点新闻",
                }
            },
        },
    },
    {
        "type": "function",
        "name": "query_trains",
        "description": "查询中国铁路 12306 高铁、动车、火车车次、发车时间和余票。",
        "parameters": {
            "type": "object",
            "properties": {
                "from_city": {"type": "string", "description": "出发城市，如「北京」"},
                "to_city": {"type": "string", "description": "到达城市，如「杭州」「北京」"},
                "date": {"type": "string", "description": "出行日期 YYYY-MM-DD；留空默认今天"},
            },
            "required": ["from_city", "to_city"],
        },
    },
    {
        "type": "function",
        "name": "search_place_or_route",
        "description": "使用高德地图搜索地点、周边设施，或查询驾车/公交地铁/步行路线与耗时。",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "要搜索的地点或关键词，如「故宫」「附近的公园」"},
                "city": {"type": "string", "description": "城市，留空默认使用家庭所在城市"},
                "origin": {"type": "string", "description": "查路线时的起点名称或地址"},
                "destination": {"type": "string", "description": "查路线时的终点名称或地址"},
                "mode": {
                    "type": "string",
                    "enum": ["search", "driving", "transit", "walking"],
                    "description": "search=找地点，driving=驾车，transit=公交地铁，walking=步行",
                },
            },
        },
    },
    {
        "type": "function",
        "name": "play_tv",
        "description": "在客厅电视盒子（HomeCortex TV）上播放电视直播频道（如 CCTV-1、湖南卫视、少儿频道），或搜索并直接播放电影、电视剧、动画片（如小猪佩奇、汪汪队、流浪地球、甄嬛传），或直接推送视频链接播放。注意：用户在电视上看节目、电影、电视剧、动画片或换台时用本工具；仅在音箱上听歌或听音频故事时用 play_music。",
        "parameters": {
            "type": "object",
            "properties": {
                "content_type": {
                    "type": "string",
                    "enum": ["live", "vod", "url"],
                    "description": "live=电视直播频道，vod=电影/电视剧/动画片点播搜索起播，url=直接播放指定视频链接",
                },
                "query": {
                    "type": "string",
                    "description": "频道名称（如「CCTV-1」「央视一套」「湖南卫视」「少儿频道」）、影片/动画名称（如「小猪佩奇」「流浪地球」），或视频 URL",
                },
                "episode": {
                    "type": "integer",
                    "description": "可选，电视剧或动画片要播放的第几集（从 1 开始，不指定则自动续播或播第 1 集）",
                },
                "category_hint": {
                    "type": "string",
                    "enum": ["movie", "tv", "anime", "kids", "any"],
                    "description": "可选分类偏好：kids=少儿动画，anime=动漫，movie=电影，tv=电视剧，any=不限",
                },
                "device_name": {
                    "type": "string",
                    "description": "可选，目标电视盒子名称（如「客厅电视」），留空默认当前在线盒子",
                },
            },
            "required": ["content_type", "query"],
        },
    },
    {
        "type": "function",
        "name": "control_tv",
        "description": "遥控客厅电视盒子：暂停、继续播放、停止、快进、快退、下一集、上一集、换下一个/上一个频道、调大/调小/设置电视音量、静音、返回主页、返回上一页、打开手机投屏、打开直播/电影/电视剧/动画片/设置页面、息屏待机、亮屏唤醒，或查询电视盒子是否在线及当前播放状态。",
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "pause",
                        "resume",
                        "stop",
                        "seek_forward",
                        "seek_backward",
                        "next_episode",
                        "prev_episode",
                        "next_channel",
                        "prev_channel",
                        "volume_up",
                        "volume_down",
                        "set_volume",
                        "mute",
                        "home",
                        "back",
                        "open_cast",
                        "open_app",
                        "screen_off",
                        "screen_on",
                        "status",
                    ],
                    "description": "要执行的电视遥控动作",
                },
                "seconds": {
                    "type": "integer",
                    "description": "仅 seek_forward / seek_backward 使用：快进或快退的秒数（如两分钟填 120，默认 30）",
                },
                "volume": {
                    "type": "integer",
                    "description": "仅 set_volume 使用：目标电视音量（0 到 100）",
                },
                "app_name": {
                    "type": "string",
                    "description": "仅 open_app 使用：页面名称，如「直播」「电影」「电视剧」「动画片」「投屏」「设置」",
                },
                "device_name": {
                    "type": "string",
                    "description": "可选，目标电视盒子名称，留空默认当前在线盒子",
                },
            },
            "required": ["action"],
        },
    },
    {
        "type": "function",
        "name": "control_vacuum",
        "description": "控制家里的云鲸扫地机器人（Narwal J3 等）：全屋清扫/鲸灵托管、指定房间分区清扫（如客厅、餐厅、主卧、厨房等）、单扫/单拖/扫拖同时/先扫后拖、暂停、继续、返回基站充电、结束当前任务、清洗并烘干拖布、呼叫查找机器人、查询当前状态/电量/耗材余量、或刷新地图房间列表。",
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "status",
                        "start_clean",
                        "pause",
                        "resume",
                        "return_dock",
                        "stop",
                        "wash_and_dry",
                        "find_robot",
                        "consumables",
                        "refresh_rooms",
                    ],
                    "description": "status=查状态/电量，start_clean=开始全屋或指定房间清扫，pause=暂停，resume=继续，return_dock=回基站充电，stop=结束任务，wash_and_dry=洗烘拖布，find_robot=呼叫定位，consumables=查耗材余量，refresh_rooms=刷新地图房间",
                },
                "rooms": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "仅 start_clean 指定分区清扫时传入，如 [\"客厅\", \"餐厅\"]；全屋清扫请留空",
                },
                "mode": {
                    "type": "string",
                    "enum": ["smart", "sweep", "mop", "sweep_and_mop", "sweep_then_mop"],
                    "description": "清扫模式：smart=鲸灵托管（默认），sweep=只扫地，mop=只拖地，sweep_and_mop=扫拖同时，sweep_then_mop=先扫后拖",
                },
                "suction": {
                    "type": "string",
                    "enum": ["quiet", "normal", "strong"],
                    "description": "吸力档位：quiet=静音，normal=标准，strong=强劲",
                },
                "humidity": {
                    "type": "string",
                    "enum": ["dry", "normal", "wet"],
                    "description": "拖布湿度：dry=偏干，normal=标准，wet=偏湿",
                },
            },
            "required": ["action"],
        },
    },
    {
        "type": "function",
        "name": "save_memory",
        "description": "向家庭长期记忆库写入一条需要长期记住的重要信息（或忘掉/删除某条旧记忆）。当家人明确说「记住……」「帮我记一下……」「别忘了……」「以后不要……」「把之前记的那个删掉/忘掉」时必须立刻调用本工具，绝不能只口头答应！严禁记录一次性播放/扫地/查天气指令。",
        "parameters": {
            "type": "object",
            "properties": {
                "operation": {
                    "type": "string",
                    "enum": ["save", "forget"],
                    "description": "save=写入或更新长期记忆（默认），forget=按关键词检索并删除/忘掉对应记忆",
                },
                "content": {
                    "type": "string",
                    "description": "要记住的清晰完整的原子事实（如「宝宝对芒果过敏」「明天上午10点带宝宝打疫苗」「备用钥匙放在玄关抽屉」），或 forget 时要删除的关键词",
                },
                "member": {
                    "type": "string",
                    "description": "归属成员名（如「宝宝」「爸爸」「妈妈」），属于全家共用或未指定人时填「family」",
                },
                "category": {
                    "type": "string",
                    "enum": ["preference", "event", "learning", "health", "todo", "home", "fact"],
                    "description": "记忆分类：preference=喜好忌讳，event=生活成长事件，learning=学习进度，health=健康过敏用药，todo=提醒待办，home=家庭信息物品位置，fact=其他重要事实",
                },
                "importance": {
                    "type": "integer",
                    "description": "重要程度 1~5（健康过敏/生日/重要家庭信息填 5，日常提醒/偏好填 4，普通事件填 3）",
                },
                "pinned": {
                    "type": "boolean",
                    "description": "是否置顶常驻大脑提示词（健康禁忌、重要家庭规则或用户特别叮嘱牢记的设为 true）",
                },
                "event_date": {
                    "type": "string",
                    "description": "可选，相关日期 YYYY-MM-DD（如待办日期或事件发生日期）",
                },
            },
            "required": ["content"],
        },
    },
    {
        "type": "function",
        "name": "recall_memory",
        "description": "从家庭长期记忆库语义检索回忆过去记录过的事实、成长事件、备忘提醒、喜好忌讳、学习记录、健康信息或家庭物品位置。当家人问「我之前让你记的……」「上次带孩子去哪玩了」「家里备忘有哪些」「谁对什么过敏」时调用。",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "要回忆检索的自然语言关键词或问题（如「过敏」「游乐场」「明天提醒」「英语单词」）",
                },
                "member": {
                    "type": "string",
                    "description": "可选，限定某位家庭成员（如「宝宝」）；留空检索全家",
                },
                "category": {
                    "type": "string",
                    "enum": ["all", "preference", "event", "learning", "health", "todo", "home", "fact"],
                    "description": "可选分类过滤，默认 all",
                },
                "limit": {
                    "type": "integer",
                    "description": "返回条数，默认 6",
                },
            },
            "required": ["query"],
        },
    },
    {
        "type": "function",
        "name": "end_conversation",
        "description": "当用户明确说再见、拜拜、退下、没事了、晚安、关机等想结束对话时调用。",
        "parameters": {"type": "object", "properties": {}},
    },
]


def _load_mcp_cfg() -> dict[str, Any]:
    p = Path(MCP_SETTINGS_PATH)
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8")).get("mcpServers", {})
    except Exception as e:
        log.warning("Failed to read MCP config: %s", e)
        return {}


async def _call_mcp(server_name: str, tool_name: str, arguments: dict[str, Any], timeout: float = 12.0) -> str:
    cfg = _load_mcp_cfg().get(server_name)
    if not isinstance(cfg, dict) or not cfg.get("url"):
        return f"未配置 {server_name} 服务"
    url = str(cfg["url"]).strip()
    transport = cfg.get("transport", "sse")
    headers = cfg.get("headers") or {}

    async def _run() -> str:
        if transport in ("streamable-http", "http"):
            async with httpx2.AsyncClient(headers=headers, timeout=httpx2.Timeout(timeout, read=timeout)) as hc:
                async with streamable_http_client(url=url, http_client=hc) as (r, w):
                    async with ClientSession(r, w) as s:
                        await s.initialize()
                        res = await s.call_tool(tool_name, arguments=arguments)
        else:
            async with sse_client(url=url, headers=headers, timeout=timeout, sse_read_timeout=timeout) as (r, w):
                async with ClientSession(r, w) as s:
                    await s.initialize()
                    res = await s.call_tool(tool_name, arguments=arguments)
        parts = []
        for item in getattr(res, "content", []) or []:
            txt = getattr(item, "text", None)
            if txt:
                parts.append(txt)
        out_txt = "\n".join(parts).strip()
        if getattr(res, "isError", False):
            return f"调用 {server_name}.{tool_name} 失败: {out_txt}"
        return out_txt

    try:
        return await asyncio.wait_for(_run(), timeout=timeout + 2.0)
    except Exception as e:
        log.warning("MCP call %s.%s failed: %s", server_name, tool_name, e)
        return f"调用 {server_name}.{tool_name} 失败: {e}"


async def get_morning_weather_hint() -> str:
    """Only between 06:30 and 10:30 Shanghai time, return a short rain/cold/heat hint if notable."""
    now_dt = datetime.datetime.now()
    mins = now_dt.hour * 60 + now_dt.minute
    if mins < 390 or mins > 630:
        return ""
    now_ts = time.time()
    if (now_ts - _weather_hint_cache["ts"]) < 5400:
        return _weather_hint_cache["hint"]

    hint = ""
    fetch_ok = False
    try:
        raw = await asyncio.wait_for(_call_mcp("amap-maps", "maps_weather", {"city": DEFAULT_CITY}, timeout=3.0), timeout=3.5)
        data = json.loads(raw)
        forecasts = data.get("forecasts") or []
        if forecasts:
            fetch_ok = True
            f0 = forecasts[0]
            dayw = str(f0.get("dayweather") or "")
            nightw = str(f0.get("nightweather") or "")
            raw_hi = f0.get("daytemp")
            raw_lo = f0.get("nighttemp")
            hi = int(float(raw_hi)) if raw_hi not in (None, "") else 20
            lo = int(float(raw_lo)) if raw_lo not in (None, "") else 12
            notes = []
            if any(k in dayw or k in nightw for k in ("雨", "雪", "雷", "冰雹")):
                notes.append(f"今天{DEFAULT_CITY}{dayw}，出门记得带伞")
            if lo <= 8:
                notes.append(f"气温偏低（{lo}到{hi}度），注意穿暖")
            elif hi >= 34:
                notes.append(f"今天偏热（最高{hi}度），注意防晒补水")
            hint = "，".join(notes)
    except Exception:
        hint = ""
    # Only cache for full 90 min on success; on transient failure retry after 5 min
    _weather_hint_cache["ts"] = now_ts if fetch_ok else (now_ts - 5100)
    _weather_hint_cache["hint"] = hint
    return hint


def _extract_amap_location(geo_text: str) -> Optional[str]:
    try:
        data = json.loads(geo_text)
        if isinstance(data, dict):
            results = data.get("results") or data.get("return") or data.get("geocodes") or []
            if isinstance(results, list) and results:
                loc = results[0].get("location")
                if loc:
                    return str(loc)
            if data.get("location"):
                return str(data["location"])
    except Exception:
        pass
    import re
    m = re.search(r"(\d{2,3}\.\d+,\d{1,2}\.\d+)", geo_text)
    return m.group(1) if m else None


def _get_date_lunar_text() -> str:
    now = datetime.datetime.now()
    weekdays = ["星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日"]
    wd = weekdays[now.weekday()]
    try:
        lun = cnlunar.Lunar(now, godType="8char")
        lunar_str = f"农历{lun.year8Char}年（{lun.chineseYearZodiac}年）{lun.lunarMonthCn}{lun.lunarDayCn}"
        term = f"，节气：{lun.todaySolarTerms}" if getattr(lun, "todaySolarTerms", "") and lun.todaySolarTerms != "无" else ""
        fest = ""
        fests = [x for x in (getattr(lun, "lunarFestival", ""), getattr(lun, "solarFestival", "")) if x]
        if fests:
            fest = f"，节日：{'、'.join(fests)}"
        return f"现在是 {now.strftime('%Y年%m月%d日 %H:%M')} {wd}，{lunar_str}{term}{fest}。"
    except Exception:
        return f"现在是 {now.strftime('%Y年%m月%d日 %H:%M')} {wd}。"


async def execute_tool(
    name: str,
    args: dict[str, Any],
    on_music_plan: Callable[[MusicPlan], None],
    on_music_control: Callable[[str], Awaitable[str]],
    on_voiceprint_tool: Callable[[str, str, str, bool], Awaitable[str]],
    on_device_cmd: Callable[[dict[str, Any]], Awaitable[None]],
    on_end_conversation: Callable[[], None],
    on_tvbox_cmd: Optional[Callable[[str, dict[str, Any]], Awaitable[str]]] = None,
    on_memory_tool: Optional[Callable[[str, dict[str, Any]], Awaitable[str]]] = None,
) -> str:
    log.info("Executing tool %s args=%s", name, json.dumps(args, ensure_ascii=False))

    if name == "play_music":
        query = str(args.get("song_name") or "random").strip()
        play_mode = str(args.get("play_mode") or "auto").strip()
        plan = await resolve_music_plan(query, play_mode=play_mode)
        if not plan:
            return f"本地曲库和全网都没找到《{query}》，请礼貌告诉用户没找到，建议换个名字试试。"
        on_music_plan(plan)
        _, title = plan.current_track
        mode_desc = {
            "loop_single": "单曲循环模式",
            "playlist": f"列表连播模式（共 {len(plan.tracks)} 首）",
            "single": "单曲播放",
        }.get(plan.mode, "播放")
        return json.dumps(
            {
                "ok": True,
                "title": title,
                "mode": mode_desc,
                "instruction": f"音频已准备好，将以{mode_desc}马上播放。请用简短亲切的一句话告诉用户即将播放这首音频，不要念文件名里的横杠和多余符号。",
            },
            ensure_ascii=False,
        )

    if name == "control_speaker":
        action = str(args.get("action") or "").strip()
        if action in ("loop_single", "play_playlist", "next_track", "prev_track"):
            return await on_music_control(action)
        vol = args.get("volume")
        cmd: dict[str, Any] = {"type": "device_cmd", "cmd": action}
        if vol is not None and str(vol).strip() != "":
            try:
                num_s = re.sub(r"[^\d.\-]", "", str(vol))
                cmd["value"] = max(5, min(100, int(float(num_s)))) if num_s else 50
            except Exception:
                cmd["value"] = 50
        elif action == "set_volume":
            return "请告诉我需要把音箱音量调到多少（5 到 100 之间）。"
        await on_device_cmd(cmd)
        if action == "stop_music":
            return "已停止音乐播放。"
        if action == "volume_up":
            return "已把音箱音量调大。"
        if action == "volume_down":
            return "已把音箱音量调小。"
        if action == "set_volume":
            return f"已把音箱音量调整到 {cmd.get('value')}%。"
        return "已执行音箱控制指令。"

    if name == "enroll_voiceprint":
        action = str(args.get("action") or "enroll").strip()
        speaker_name = str(args.get("speaker_name") or "").strip()
        introduce = str(args.get("introduce") or "").strip()
        use_next = bool(args.get("use_next_turn", False))
        return await on_voiceprint_tool(action, speaker_name, introduce, use_next)

    if name == "get_date_lunar":
        return _get_date_lunar_text()

    if name == "get_weather":
        city = str(args.get("city") or DEFAULT_CITY).strip() or DEFAULT_CITY
        res = await _call_mcp("amap-maps", "maps_weather", {"city": city})
        return res[:1800]

    if name == "get_news":
        topic = str(args.get("topic") or "").strip()
        if topic:
            res = await _call_mcp("trendradar", "search_news", {"query": topic, "limit": 6})
            if not res or "失败" in res or len(res) < 40:
                res = await _call_mcp("trendradar", "live_web_search", {"query": topic, "limit": 5})
        else:
            res = await _call_mcp("trendradar", "get_trending_topics", {"top_n": 8})
            if not res or "失败" in res or len(res) < 40:
                res = await _call_mcp("trendradar", "get_latest_news", {"limit": 8})
        return res[:2000]

    if name == "query_trains":
        from_city = str(args.get("from_city") or DEFAULT_CITY).strip().rstrip("市")
        to_city = str(args.get("to_city") or "").strip().rstrip("市")
        date_str = str(args.get("date") or "").strip()
        if not date_str:
            date_str = datetime.datetime.now().strftime("%Y-%m-%d")
        if not to_city:
            return "请先问清楚用户要去哪个城市。"
        codes_raw = await _call_mcp("12306", "get-station-code-of-citys", {"citys": f"{from_city}|{to_city}"})
        try:
            codes_obj = json.loads(codes_raw)
        except Exception:
            return f"无法解析城市车站编码：{codes_raw[:400]}"
        if not isinstance(codes_obj, dict):
            return f"无法解析城市车站编码：{codes_raw[:400]}"
        from_code = (codes_obj.get(from_city) or {}).get("station_code") if isinstance(codes_obj.get(from_city), dict) else None
        to_code = (codes_obj.get(to_city) or {}).get("station_code") if isinstance(codes_obj.get(to_city), dict) else None
        if not from_code or not to_code:
            return f"未查到 {from_city} 或 {to_city} 的车站编码：{codes_raw[:400]}"
        tickets = await _call_mcp(
            "12306",
            "get-tickets",
            {
                "date": date_str,
                "fromStation": from_code,
                "toStation": to_code,
                "limitedNum": 8,
            },
            timeout=15.0,
        )
        return f"{date_str} {from_city}({from_code}) -> {to_city}({to_code}) 车次：\n{tickets[:2200]}"

    if name == "search_place_or_route":
        city = str(args.get("city") or DEFAULT_CITY).strip() or DEFAULT_CITY
        mode = str(args.get("mode") or "search").strip()
        query = str(args.get("query") or "").strip()
        origin = str(args.get("origin") or "").strip()
        destination = str(args.get("destination") or "").strip()

        if mode in ("driving", "transit", "walking") and origin and destination:
            o_geo, d_geo = await asyncio.gather(
                _call_mcp("amap-maps", "maps_geo", {"address": origin, "city": city}),
                _call_mcp("amap-maps", "maps_geo", {"address": destination, "city": city}),
            )
            o_loc = _extract_amap_location(o_geo)
            d_loc = _extract_amap_location(d_geo)
            if not o_loc or not d_loc:
                return f"未能定位起点或终点（{origin} / {destination}）。"
            if mode == "driving":
                res = await _call_mcp("amap-maps", "maps_direction_driving", {"origin": o_loc, "destination": d_loc})
            elif mode == "walking":
                res = await _call_mcp("amap-maps", "maps_direction_walking", {"origin": o_loc, "destination": d_loc})
            else:
                res = await _call_mcp(
                    "amap-maps",
                    "maps_direction_transit_integrated",
                    {"origin": o_loc, "destination": d_loc, "city": city, "cityd": city},
                )
            return res[:2200]
        else:
            kw = query or destination or origin
            if not kw:
                return "请提供要查询的地点或路线。"
            res = await _call_mcp("amap-maps", "maps_text_search", {"keywords": kw, "city": city})
            return res[:2000]

    if name == "play_tv":
        if on_tvbox_cmd is None:
            return "电视盒子控制服务暂未启用。"
        ctype = str(args.get("content_type") or "vod").strip().lower()
        cmd = "play_live" if ctype == "live" else ("play_url" if ctype == "url" else "play_vod")
        return await on_tvbox_cmd(cmd, args)

    if name == "control_tv":
        if on_tvbox_cmd is None:
            return "电视盒子控制服务暂未启用。"
        return await on_tvbox_cmd("control", args)

    if name == "control_vacuum":
        action = str(args.get("action") or "status").strip()
        raw_rooms = args.get("rooms")
        rooms = [str(r).strip() for r in raw_rooms if str(r).strip()] if isinstance(raw_rooms, list) else None
        mode = str(args.get("mode") or "smart").strip()
        suction = str(args.get("suction") or "normal").strip()
        humidity = str(args.get("humidity") or "normal").strip()
        try:
            res = await narwal_hub.execute_action(
                action,
                rooms=rooms,
                mode=mode,
                suction=suction,
                humidity=humidity,
            )
            return str(res.get("message") or json.dumps(res, ensure_ascii=False))
        except Exception as e:
            log.warning("control_vacuum failed: %s", e)
            return f"控制云鲸扫地机失败：{e}"

    if name in ("save_memory", "recall_memory"):
        if on_memory_tool is None:
            return "长期记忆服务暂未启用。"
        return await on_memory_tool(name, args)

    if name == "end_conversation":
        on_end_conversation()
        return "对话即将结束，请简短温暖地向用户道别。"

    return f"未知工具: {name}"
