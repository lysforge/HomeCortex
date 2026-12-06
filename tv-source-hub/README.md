# HomeCortex TV Source Hub

独立进程运行的云端电视源聚合、探活与去广告网关（默认监听 `127.0.0.1:8008`），为 HomeCortex TV 及标准 MacCMS / IPTV 播放器提供稳定、纯净、默认高清的片源接口。

---

## 核心能力

- **上游种子自动发现**：支持从 `data/default_seeds.json` 及管理后台动态增删点播 CMS 站、TVBox JSON 配置与直播 M3U/TXT 订阅源。
- **点播四级真流探活**：
  1. 拉取并映射上游真实分类树（`vod_source_categories`）；
  2. 抽样拉取最新片单详情并执行家庭纯净过滤；
  3. 穿透解析 M3U8（含最多 3 层 Master Playlist，按 `(分辨率, 码率)` 锁定最高清分片）；
  4. 校验首个 `.ts` 视频分片返回 HTTP 200 且为有效媒体字节。
- **默认 4K / 1080P 高清排位**：
  - **点播多源合并**：严格按 `4K > 1080P/蓝光/超清 > HD/720P > 正片 > 标清 > 抢版/TC` 排定默认首线路，并在各线路名附加清晰度标签；
  - **直播频道优选**：通过 `ffprobe` 抽检真实视频轨与分辨率，优先挖掘 `4K` / `1080P` IPv4 候选流并按 `4K > 1080P > 720P > 标清` 排序生成原子快照 `live.m3u`，带防雪崩保护。
- **SQLite 持久化片库与精准筛选**：后台深页预热片库入 SQLite，原生支持标准父/子分类（`t`）、地区同义词（`area`）与年份（`year`）毫秒级筛选。
- **零流量 M3U8 去广告重写**：`/tv/play.m3u8` 仅拉取清洗 M3U8 文本并过滤插播广告切片，通过 HMAC-SHA256 签名防盗链；真实视频分片全部由播放器直连上游 CDN。

---

## 主要端点

| 路径 | 鉴权 | 说明 |
|---|---|---|
| `GET /tv/vod/{tv_key}/api.php/provide/vod/` | 路径 `tv_key` | 兼容标准 MacCMS v10 JSON 聚合接口（支持 `ac=list/detail`、`t`、`area`、`year`、`wd`、`pg`） |
| `GET /tv/live/{tv_key}.m3u` | 路径 `tv_key` | 经 `ffprobe` 校验排序的 IPv4 高清直播 M3U 快照 |
| `GET /tv/play.m3u8?u=...&exp=...&sig=...` | HMAC 签名 | M3U8 广告切片清洗与绝对化重写代理 |
| `GET /admin/v1/overview` | `Bearer <admin_token>` | 供 HomeCortex 统一后台聚合展示健康统计与任务状态 |
| `POST /admin/v1/actions/{action}` | `Bearer <admin_token>` | 手动触发 `crawl`、`probe-vod`、`probe-live`、`prewarm-catalog`、`clear-cache`、`sync-box` |

---

## 本地运行与测试

```bash
# 安装依赖
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

# 运行单元测试与端到端集成测试
pytest -v tests/test_core.py

# 启动服务（参考 ../deploy/tv-source-hub.env.example 配置环境变量）
.venv/bin/python -m tv_hub
```

生产环境推荐使用 [deploy/tv-source-hub.service.example](../deploy/tv-source-hub.service.example) 以独立 systemd 进程托管，并将内存限制在 `300M` 以内。
