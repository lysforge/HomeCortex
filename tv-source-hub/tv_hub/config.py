"""配置与静态词典模块（无业务逻辑，无硬编码密钥）。"""

from __future__ import annotations

import json
import os
import secrets
from dataclasses import dataclass
from pathlib import Path
from typing import Any


# 家庭客厅标准父子分类树（含 type_pid，100% 兼容 we60c2 大屏 电影/剧集/少儿动画 分区与标准 MacCMS v10）
STANDARD_CATEGORIES: list[dict[str, Any]] = [
    {"type_id": 1, "type_pid": 0, "type_name": "电影"},
    {"type_id": 101, "type_pid": 1, "type_name": "动作片"},
    {"type_id": 102, "type_pid": 1, "type_name": "喜剧片"},
    {"type_id": 103, "type_pid": 1, "type_name": "爱情片"},
    {"type_id": 104, "type_pid": 1, "type_name": "科幻片"},
    {"type_id": 105, "type_pid": 1, "type_name": "悬疑片"},
    {"type_id": 106, "type_pid": 1, "type_name": "剧情片"},
    {"type_id": 2, "type_pid": 0, "type_name": "电视剧"},
    {"type_id": 201, "type_pid": 2, "type_name": "国产剧"},
    {"type_id": 202, "type_pid": 2, "type_name": "港台剧"},
    {"type_id": 203, "type_pid": 2, "type_name": "韩剧"},
    {"type_id": 204, "type_pid": 2, "type_name": "美剧"},
    {"type_id": 205, "type_pid": 2, "type_name": "日剧"},
    {"type_id": 3, "type_pid": 0, "type_name": "动漫"},
    {"type_id": 301, "type_pid": 3, "type_name": "少儿动画"},
    {"type_id": 302, "type_pid": 3, "type_name": "国漫"},
    {"type_id": 303, "type_pid": 3, "type_name": "日漫"},
    {"type_id": 304, "type_pid": 3, "type_name": "欧美动漫"},
    {"type_id": 4, "type_pid": 0, "type_name": "综艺"},
    {"type_id": 5, "type_pid": 0, "type_name": "纪录片"},
]

# 上游五花八门的分类名 -> 标准子分类 ID 的关键词映射（按优先级匹配）
CATEGORY_KEYWORDS: list[tuple[int, tuple[str, ...]]] = [
    (301, ("少儿", "儿童", "儿歌", "早教", "益智", "宝宝", "幼教", "亲子", "小猪佩奇", "汪汪队")),
    (302, ("国产动漫", "国漫", "大陆动漫", "内地动漫")),
    (303, ("日本动漫", "日漫", "日韩动漫", "番剧")),
    (304, ("欧美动漫", "海外动漫", "港台动漫", "动漫电影", "动画片", "动漫")),
    (5, ("纪录", "记录", "探索", "自然", "人文", "历史纪实")),
    (4, ("综艺", "真人秀", "脱口秀", "晚会", "访谈", "大陆综艺", "港台综艺", "日韩综艺", "欧美综艺")),
    (201, ("国产剧", "大陆剧", "内地剧", "古装剧", "网剧", "短剧")),
    (202, ("港剧", "台剧", "香港剧", "台湾剧", "港台剧")),
    (203, ("韩剧", "韩国剧")),
    (204, ("美剧", "欧美剧", "美国剧", "英剧", "海外剧", "泰剧")),
    (205, ("日剧", "日本剧")),
    (201, ("剧", "连续剧")),
    (101, ("动作", "武侠", "枪战", "战争", "犯罪")),
    (102, ("喜剧",)),
    (103, ("爱情",)),
    (104, ("科幻", "奇幻", "灾难", "冒险")),
    (105, ("悬疑", "惊悚", "恐怖")),
    (106, ("剧情", "电影", "片")),
]

# 家庭客厅纯净模式：默认拦截的不良分类与敏感词
DEFAULT_BLOCKED_CATEGORY_KEYWORDS: tuple[str, ...] = (
    "伦理",
    "福利",
    "午夜",
    "理论",
    "三级",
    "成人",
    "色情",
    "情色",
    "里番",
    "无码",
    "有码",
    "写真",
    "女优",
    "av",
    "18+",
    "限制级",
    "日本有码",
    "日本无码",
    "中文字幕伦理",
    "解说",
    "预告",
    "电影解说",
    "体育赛事",
    "足球",
    "篮球",
    "nba",
)

DEFAULT_BLOCKED_TITLE_KEYWORDS: tuple[str, ...] = (
    "伦理",
    "福利",
    "三级",
    "无码",
    "有码",
    "女优",
    "约炮",
    "自拍偷拍",
    "中出",
    "强奸",
    "乱伦",
    "sm调教",
    "成人动漫",
    "里番",
)

# 常见直播频道标准名及别名匹配规则: (标准名, 所属分组, 别名列表)
# 排序即输出顺序
CHANNEL_CANONICAL_RULES: list[tuple[str, str, tuple[str, ...]]] = [
    ("CCTV-1 综合", "央视频道", ("cctv1", "cctv-1", "cctv1综合", "cctv-1综合", "央视一套", "中央一台", "cctv1hd", "cctv-1hd")),
    ("CCTV-2 财经", "央视频道", ("cctv2", "cctv-2", "cctv2财经", "cctv-2财经", "央视二套", "中央二台", "cctv2hd")),
    ("CCTV-3 综艺", "央视频道", ("cctv3", "cctv-3", "cctv3综艺", "cctv-3综艺", "央视三套", "中央三台", "cctv3hd")),
    ("CCTV-4 中文国际", "央视频道", ("cctv4", "cctv-4", "cctv4中文国际", "cctv-4中文国际", "cctv4亚洲", "央视四套", "cctv4hd")),
    ("CCTV-5 体育", "央视频道", ("cctv5", "cctv-5", "cctv5体育", "cctv-5体育", "央视五套", "中央五台", "cctv5hd")),
    ("CCTV-5+ 体育赛事", "央视频道", ("cctv5+", "cctv-5+", "cctv5plus", "cctv-5+体育赛事", "cctv5+体育赛事", "体育赛事")),
    ("CCTV-6 电影", "央视频道", ("cctv6", "cctv-6", "cctv6电影", "cctv-6电影", "央视六套", "中央六台", "cctv6hd")),
    ("CCTV-7 国防军事", "央视频道", ("cctv7", "cctv-7", "cctv7国防军事", "cctv-7国防军事", "cctv7军事", "央视七套", "cctv7hd")),
    ("CCTV-8 电视剧", "央视频道", ("cctv8", "cctv-8", "cctv8电视剧", "cctv-8电视剧", "央视八套", "中央八台", "cctv8hd")),
    ("CCTV-9 纪录", "央视频道", ("cctv9", "cctv-9", "cctv9纪录", "cctv-9纪录", "cctv9记录", "央视九套", "cctv9hd")),
    ("CCTV-10 科教", "央视频道", ("cctv10", "cctv-10", "cctv10科教", "cctv-10科教", "央视十套", "cctv10hd")),
    ("CCTV-11 戏曲", "央视频道", ("cctv11", "cctv-11", "cctv11戏曲", "cctv-11戏曲", "cctv11hd")),
    ("CCTV-12 社会与法", "央视频道", ("cctv12", "cctv-12", "cctv12社会与法", "cctv-12社会与法", "cctv12hd")),
    ("CCTV-13 新闻", "央视频道", ("cctv13", "cctv-13", "cctv13新闻", "cctv-13新闻", "央视新闻", "cctv13hd")),
    ("CCTV-14 少儿", "少儿动画", ("cctv14", "cctv-14", "cctv14少儿", "cctv-14少儿", "央视少儿", "中央少儿", "cctv少儿", "cctv14hd")),
    ("CCTV-15 音乐", "央视频道", ("cctv15", "cctv-15", "cctv15音乐", "cctv-15音乐", "cctv15hd")),
    ("CCTV-16 奥林匹克", "央视频道", ("cctv16", "cctv-16", "cctv16奥林匹克", "cctv-16奥林匹克", "cctv164k", "cctv16hd")),
    ("CCTV-17 农业农村", "央视频道", ("cctv17", "cctv-17", "cctv17农业农村", "cctv-17农业农村", "cctv17hd")),
    ("CCTV-4K 超高清", "央视频道", ("cctv4k", "cctv-4k", "cctv4k超高清", "cctv-4k超高清")),
    ("湖南卫视", "卫视频道", ("湖南卫视", "湖南卫视hd", "湖南卫视高清", "芒果台")),
    ("浙江卫视", "卫视频道", ("浙江卫视", "浙江卫视hd", "浙江卫视高清")),
    ("江苏卫视", "卫视频道", ("江苏卫视", "江苏卫视hd", "江苏卫视高清")),
    ("东方卫视", "卫视频道", ("东方卫视", "东方卫视hd", "东方卫视高清", "上海东方卫视")),
    ("北京卫视", "卫视频道", ("北京卫视", "北京卫视hd", "北京卫视高清", "btv北京卫视")),
    ("深圳卫视", "卫视频道", ("深圳卫视", "深圳卫视hd", "深圳卫视高清")),
    ("广东卫视", "卫视频道", ("广东卫视", "广东卫视hd", "广东卫视高清")),
    ("山东卫视", "卫视频道", ("山东卫视", "山东卫视hd", "山东卫视高清")),
    ("安徽卫视", "卫视频道", ("安徽卫视", "安徽卫视hd", "安徽卫视高清")),
    ("天津卫视", "卫视频道", ("天津卫视", "天津卫视hd", "天津卫视高清")),
    ("重庆卫视", "卫视频道", ("重庆卫视", "重庆卫视hd", "重庆卫视高清")),
    ("四川卫视", "卫视频道", ("四川卫视", "四川卫视hd", "四川卫视高清")),
    ("河南卫视", "卫视频道", ("河南卫视", "河南卫视hd", "河南卫视高清")),
    ("湖北卫视", "卫视频道", ("湖北卫视", "湖北卫视hd", "湖北卫视高清")),
    ("河北卫视", "卫视频道", ("河北卫视", "河北卫视hd", "河北卫视高清")),
    ("辽宁卫视", "卫视频道", ("辽宁卫视", "辽宁卫视hd", "辽宁卫视高清")),
    ("黑龙江卫视", "卫视频道", ("黑龙江卫视", "黑龙江卫视hd", "黑龙江卫视高清")),
    ("吉林卫视", "卫视频道", ("吉林卫视", "吉林卫视hd", "吉林卫视高清")),
    ("东南卫视", "卫视频道", ("东南卫视", "东南卫视hd", "东南卫视高清", "福建东南卫视")),
    ("江西卫视", "卫视频道", ("江西卫视", "江西卫视hd", "江西卫视高清")),
    ("贵州卫视", "卫视频道", ("贵州卫视", "贵州卫视hd", "贵州卫视高清")),
    ("云南卫视", "卫视频道", ("云南卫视", "云南卫视hd", "云南卫视高清")),
    ("陕西卫视", "卫视频道", ("陕西卫视", "陕西卫视hd", "陕西卫视高清")),
    ("山西卫视", "卫视频道", ("山西卫视", "山西卫视hd", "山西卫视高清")),
    ("广西卫视", "卫视频道", ("广西卫视", "广西卫视hd", "广西卫视高清")),
    ("海南卫视", "卫视频道", ("海南卫视", "海南卫视hd", "海南卫视高清", "旅游卫视")),
    ("金鹰卡通", "少儿动画", ("金鹰卡通", "金鹰卡通卫视", "金鹰卡通hd")),
    ("卡酷少儿", "少儿动画", ("卡酷少儿", "北京卡酷少儿", "卡酷动画", "卡酷少儿hd")),
    ("哈哈炫动", "少儿动画", ("哈哈炫动", "炫动卡通", "哈哈少儿")),
    ("嘉佳卡通", "少儿动画", ("嘉佳卡通", "嘉佳卡通卫视")),
    ("优漫卡通", "少儿动画", ("优漫卡通", "江苏优漫卡通")),
    ("CHC 影迷电影", "影视频道", ("chc影迷电影", "chc高清电影", "chc电影")),
    ("CHC 动作电影", "影视频道", ("chc动作电影",)),
    ("CHC 家庭影院", "影视频道", ("chc家庭影院",)),
    ("凤凰中文", "港澳精选", ("凤凰中文", "凤凰卫视中文台", "凤凰卫视中文")),
    ("凤凰资讯", "港澳精选", ("凤凰资讯", "凤凰卫视资讯台", "凤凰卫视资讯")),
]

# 默认直播分组排序权重
GROUP_PRIORITY: dict[str, int] = {
    "央视频道": 10,
    "卫视频道": 20,
    "少儿动画": 30,
    "影视频道": 40,
    "港澳精选": 50,
    "地方频道": 60,
    "其他频道": 90,
}

# 搜索词中常见的口语前后缀噪声，供智能重排和二次兜底检索使用
SEARCH_NOISE_PREFIXES: tuple[str, ...] = (
    "新版",
    "老版",
    "旧版",
    "经典版",
    "高清版",
    "完整版",
    "未删减版",
    "国语版",
    "粤语版",
    "电视剧",
    "电影",
    "动画片",
    "动漫",
    "少儿",
)

SEARCH_NOISE_SUFFIXES: tuple[str, ...] = (
    "全集",
    "高清",
    "超清",
    "蓝光",
    "完整版",
    "未删减",
    "在线观看",
    "免费看",
    "电视剧",
    "电影",
    "动画片",
    "动漫",
)


@dataclass(frozen=True)
class HubConfig:
    host: str
    port: int
    public_base_url: str
    data_dir: Path
    db_path: Path
    live_output_path: Path
    seeds_file: Path
    tv_key: str
    hmac_secret: str
    admin_token: str
    xiaozhi_rpc_url: str
    xiaozhi_token: str
    enable_m3u8_proxy: bool
    m3u8_proxy_ttl_sec: int
    vod_probe_interval_sec: int
    live_probe_interval_sec: int
    crawl_interval_sec: int
    vod_search_top_n: int
    vod_search_timeout_sec: float
    vod_probe_concurrency: int
    live_probe_concurrency: int
    ffprobe_concurrency: int
    live_max_per_channel: int
    live_epg_url: str
    enable_ffprobe: bool
    auto_notify_box: bool
    allow_private_upstream: bool


def _load_or_create_secrets(secrets_path: Path) -> dict[str, str]:
    secrets_path.parent.mkdir(parents=True, exist_ok=True)
    data: dict[str, str] = {}
    if secrets_path.exists():
        try:
            loaded = json.loads(secrets_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = {str(k): str(v) for k, v in loaded.items() if v}
        except Exception:
            data = {}

    changed = False
    for key, nbytes in (("tv_key", 16), ("hmac_secret", 32), ("admin_token", 24)):
        if not data.get(key):
            data[key] = secrets.token_hex(nbytes)
            changed = True

    if changed:
        tmp = secrets_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        os.chmod(tmp, 0o600)
        tmp.replace(secrets_path)
    return data


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def load_config() -> HubConfig:
    data_dir = Path(os.environ.get("TV_HUB_DATA_DIR", "./data")).resolve()
    data_dir.mkdir(parents=True, exist_ok=True)
    secrets_data = _load_or_create_secrets(data_dir / "secrets.json")

    default_seeds = Path(__file__).resolve().parent.parent / "data" / "default_seeds.json"
    seeds_file = Path(os.environ.get("TV_HUB_SEEDS_FILE", str(default_seeds))).resolve()

    tv_key = os.environ.get("TV_HUB_TV_KEY", "").strip() or secrets_data["tv_key"]
    hmac_secret = os.environ.get("TV_HUB_HMAC_SECRET", "").strip() or secrets_data["hmac_secret"]
    admin_token = os.environ.get("TV_HUB_ADMIN_TOKEN", "").strip() or secrets_data["admin_token"]

    public_base = os.environ.get("TV_HUB_PUBLIC_BASE_URL", "http://127.0.0.1:8008").strip().rstrip("/")
    live_out = Path(
        os.environ.get("TV_HUB_LIVE_OUTPUT_PATH", str(data_dir / "live.m3u"))
    ).resolve()

    return HubConfig(
        host=os.environ.get("TV_HUB_HOST", "127.0.0.1").strip(),
        port=int(os.environ.get("TV_HUB_PORT", "8008")),
        public_base_url=public_base,
        data_dir=data_dir,
        db_path=data_dir / "tv_hub.db",
        live_output_path=live_out,
        seeds_file=seeds_file,
        tv_key=tv_key,
        hmac_secret=hmac_secret,
        admin_token=admin_token,
        xiaozhi_rpc_url=os.environ.get("XIAOZHI_TV_API_BASE", "http://127.0.0.1:8007").strip().rstrip("/"),
        xiaozhi_token=os.environ.get("XIAOZHI_REALTIME_TOKEN", "").strip(),
        enable_m3u8_proxy=_env_bool("TV_HUB_ENABLE_M3U8_PROXY", True),
        m3u8_proxy_ttl_sec=max(300, int(os.environ.get("TV_HUB_M3U8_TTL_SEC", "14400"))),
        vod_probe_interval_sec=max(300, int(os.environ.get("TV_HUB_VOD_PROBE_INTERVAL", "1800"))),
        live_probe_interval_sec=max(600, int(os.environ.get("TV_HUB_LIVE_PROBE_INTERVAL", "7200"))),
        crawl_interval_sec=max(1800, int(os.environ.get("TV_HUB_CRAWL_INTERVAL", "21600"))),
        vod_search_top_n=max(2, min(15, int(os.environ.get("TV_HUB_VOD_SEARCH_TOP_N", "6")))),
        vod_search_timeout_sec=max(1.0, min(8.0, float(os.environ.get("TV_HUB_VOD_SEARCH_TIMEOUT", "2.8")))),
        vod_probe_concurrency=max(1, min(12, int(os.environ.get("TV_HUB_VOD_PROBE_CONCURRENCY", "6")))),
        live_probe_concurrency=max(2, min(24, int(os.environ.get("TV_HUB_LIVE_PROBE_CONCURRENCY", "12")))),
        ffprobe_concurrency=max(1, min(4, int(os.environ.get("TV_HUB_FFPROBE_CONCURRENCY", "2")))),
        live_max_per_channel=max(1, min(6, int(os.environ.get("TV_HUB_LIVE_MAX_PER_CHANNEL", "3")))),
        live_epg_url=os.environ.get("TV_HUB_EPG_URL", "https://epg.112114.xyz/pp.xml").strip(),
        enable_ffprobe=_env_bool("TV_HUB_ENABLE_FFPROBE", True),
        auto_notify_box=_env_bool("TV_HUB_AUTO_NOTIFY_BOX", True),
        allow_private_upstream=_env_bool("TV_HUB_ALLOW_PRIVATE_UPSTREAM", False),
    )
