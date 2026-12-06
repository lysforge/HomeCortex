# HomeCortex

> **自托管一体式家庭中枢：统一管理后台 × 纯净影院大屏 × 云端高清影视源池 × 硬件级语音管家**

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Release](https://img.shields.io/github/v/release/lysforge/HomeCortex?color=e5a04b&label=TV%20APK)](https://github.com/lysforge/HomeCortex/releases/latest)
[![Storage: SQLite WAL](https://img.shields.io/badge/Storage-SQLite%20WAL-green.svg)](#系统架构)
[![OH2P Client: LGPL-3.0](https://img.shields.io/badge/OH2P%20Takeover-LGPL--3.0-orange.svg)](devices/oh2p/LICENSE-LGPL-3.0)

HomeCortex 把家庭里常见的老旧硬件（Android 电视盒子、智能音箱等）从厂商广告与封闭生态里解放出来，用一套轻量的自托管服务（本地 SQLite，无 MySQL / Redis 重依赖）统管全屋影音娱乐、语音交互与跨生态设备控制。

---

## 核心模块一览

| 模块 | 路径 | 职责 | 文档 |
|---|---|---|---|
| **云端大脑与网关** | `brain/` | 设备 WSS 长连接网关、实时语音编排、家人记忆档案、曲库连播、MCP 工具与电视双向远控 | [deploy/.env.example](deploy/.env.example) |
| **统一 Web 管理后台** | `console/` | 零构建暗色暖金 SPA，一屏管理设备在线态、家庭记忆、声纹、曲库、客厅电视遥控与源池状态 | [console/README.md](console/README.md) |
| **云端影视源中心** | `tv-source-hub/` | 独立进程源池：自动爬取、4 级真流探活、4K/1080P 优选排序、持久化片库与零流量 M3U8 去广告代理 | [tv-source-hub/README.md](tv-source-hub/README.md) |
| **客厅影院大屏 OS** | `devices/we60c2/` | Android TV 纯净大屏系统 APK（v2.0.0）：极简影院桌面、磁盘缓存秒开、高清锁定、菜单切比例/换源、零广告投屏 | [devices/we60c2/README.md](devices/we60c2/README.md) |
| **智能音箱接管终端** | `devices/oh2p/` | 硬件级 PCM 接管与本地唤醒隔离，保留原生 3 麦波束成形与硬件 AEC，毫秒级打断 | [devices/oh2p/FLASHING.md](devices/oh2p/FLASHING.md) |
| **离线声纹微服务** | `voiceprint/` | 本地 ONNX 多样本声纹提取与识别，支持纯语音录入、强化与删除 | [voiceprint/app.py](voiceprint/app.py) |

---

## 系统架构

```mermaid
flowchart LR
    subgraph Home["家庭终端层"]
        TV["HomeCortex TV (we60c2 APK)<br/>极简影院大屏 · ExoPlayer 4K/1080P · DLNA/AirPlay"]
        SPK["语音终端 (OH2P Rust 客户端)<br/>硬件 3-Mic AEC · 本地唤醒隔离"]
        WEB["手机 / 电脑浏览器<br/>统一管理控制台"]
    end

    subgraph Edge["统一入口 (deploy/nginx.conf.example)"]
        NGX["Nginx TLS 1.3 / HTTP2"]
    end

    subgraph Server["自托管核心服务（单机轻量，纯 SQLite WAL）"]
        BRAIN["HomeCortex Brain (:8006 / :8007)<br/>WSS 网关 · 记忆 · 曲库 · 电视远控 · Console API"]
        HUB["TV Source Hub (:8008 独立进程)<br/>自动爬取 · 4级探活 · 4K/HD重排 · M3U8去广告"]
        VP["Voiceprint (:8005)<br/>本地 ONNX 声纹识别"]
        DB[("SQLite WAL<br/>homecortex.db / tv_hub.db")]

        BRAIN <--> DB
        BRAIN <--> VP
        BRAIN <--> HUB
        HUB <--> DB
    end

    subgraph Ext["外部能力与媒体流"]
        AI["实时大模型 & MCP 服务<br/>（天气 / 出行 / 资讯 / 跨生态适配器）"]
        CDN["上游片源与直播 CDN<br/>（电视盒子直连拉流，服务器零视频流量）"]
    end

    TV <-->|"WSS 远控 & HTTP 聚合片单"| NGX
    SPK <-->|"WSS 实时音频流"| NGX
    WEB <-->|"HTTPS"| NGX
    NGX --> BRAIN
    NGX --> HUB
    BRAIN <--> AI
    TV -.->|"视频分片直连"| CDN
```

---

## 主要特性

### 1. 客厅影院大屏（HomeCortex TV v2.0.0）
- **极简暗色暖金桌面**：去除杂乱入口与广告，顶栏单行导航、随焦点海报联动的沉浸式 Hero 大图横幅、常看直播胶囊、带进度条的「接着看」与分类海报墙。
- **磁盘缓存 + 精准筛选**：片单与海报持久化本地缓存，首页与频道切换秒级渲染；片库页采用可折叠地区/年份抽屉 + 6 列 2:3 海报墙，联动云端数据库毫秒级筛选。
- **默认高清 / 4K 优先**：播放器显式锁定最高可用码率轨道（支持最高 4K 硬件解码），底部信息条实时显示当前解码分辨率（如 `4K · 3840×2160`、`1080P · 1920×1080`）。
- **遥控器菜单键快捷面板**：播放中随时呼出右侧半透明设置抽屉，一键切换**画面比例**（原始比例 / 全屏拉伸消黑边 / 等比铺满，自动持久化记忆）或无缝**切换高清备用线路**（点播保留当前进度续播），同时内置 10 秒断流/卡顿自动容错切线。
- **零广告手机投屏**：内置原生 UPnP/DLNA MediaRenderer，视频 App 点 TV 投屏直走 ExoPlayer 硬解，同时支持按需唤起 AirPlay 镜像。

### 2. 云端自动影视源池（TV Source Hub）
- **四级点播真流探活**：自动同步上游分类树 → 抽样片单 → 穿透解析 M3U8 → 校验首个 `.ts` 视频分片返回 HTTP 200，剔除死链与伪装网页链接。
- **默认 4K / 1080P 排位**：点播多源合并严格按 `4K > 1080P/蓝光 > HD/720P > 正片 > 标清 > 抢版/TC` 排序；HLS Master Playlist 按 `(分辨率, 码率)` 锁定最高清分片；直播巡检持续通过 `ffprobe` 挖掘 `4K / 1080P` IPv4 候选流并置顶。
- **零视频流量去广告代理**：仅重写 M3U8 文本并过滤插播广告切片，通过 HMAC 签名防盗链保护；真实视频分片全部由电视盒子直连上游 CDN，不消耗服务器带宽。
- **SQLite 持久化片库预热**：定时预热多页热门片库，年份与地区筛选 15–50ms 返回，彻底摆脱免费采集站接口超时。

### 3. 统一全屋管理后台（Console）与安全防护
- 彻底摆脱 MySQL、Redis 及旧版多套分散后台，单一 `homecortex.db`（SQLite WAL）即可驱动全部服务。
- **纵深安全防护**：禁用 `admin`/`root` 等高危默认账号（首次初始化自动生成随机专属账号与 16 位强密码）、登录强制一次性 SVG 图形验证码、Nginx + 应用层滑动窗口限流与失败自动封禁（5 次锁 15 分钟 / 10 次锁 60 分钟）、`HttpOnly + SameSite=Strict` 会话 Cookie、在线改账号改强密码自动踢出旧会话，以及完整 SQLite 安全审计日志与在线设备管理。
- 在一个页面内完成实时设备监控、家庭成员与记忆编辑、声纹管理、曲库浏览、客厅电视一键遥控、云端源池状态巡检与安全审计。

### 4. 硬件级语音终端与全屋联动
- **无损硬件接管**：音箱端保留原生麦克风阵列波束成形与硬件回声消除，物理屏蔽原厂云端与 OTA，支持零提示音静默唤醒与毫秒级随时打断。
- **声纹识人与独立记忆**：通过本地离线 ONNX 模型在唤醒瞬间识别说话成员，为每位家人维护独立偏好与对话记忆，支持儿童睡前轻柔模式与分级主动问候。
- **语音直控客厅电视**：一句话完成搜片、起播、换台、选集、快进快退与调音量；执行电视起播/操控后自动结束连续监听，避免电视播放声串入音箱麦克风。
- **可插拔工具与曲库**：通过标准 MCP 协议扩展天气、出行、资讯与更多跨生态智能家居设备；内置本地曲库系列顺序连播、单曲循环与伴生搜歌支持。

---

## 目录结构

```text
HomeCortex/
├── brain/                          # 云端大脑、设备 WSS 网关 (8006) 与统一后台 API (8007)
│   ├── server.py                   # 实时语音编排、设备鉴权、主动问候与防串麦控制
│   ├── console_api.py              # 统一 Web 控制台 REST API 与静态资源托管
│   ├── db.py                       # 本地 SQLite (WAL) 存储与 PBKDF2 认证
│   ├── memory.py                   # 家庭成员独立结构化记忆与时段策略
│   ├── voiceprint.py               # 本地声纹服务客户端（识别 / 多样本强化 / 录入 / 删除）
│   ├── music.py                    # 本地曲库自然集数排序、单曲循环与顺序连播
│   ├── tvbox.py                    # 客厅电视盒子 WSS 双向远控中心
│   ├── tools.py                    # 复合工具集与 MCP 协议客户端
│   └── migrate_from_xiaozhi_mysql.py # 可选：旧 MySQL 数据无损迁入 SQLite 工具
├── console/                        # HomeCortex 统一 Web 管理后台（无构建依赖 SPA）
│   ├── index.html
│   └── assets/                     # style.css / app.js
├── tv-source-hub/                  # 独立进程云端影视源池与去广告网关 (8008)
│   ├── tv_hub/                     # crawler / probe / vod / live / m3u8 / store / server
│   ├── data/default_seeds.json     # 上游种子源模板
│   └── tests/test_core.py          # 单元与端到端集成测试
├── voiceprint/                     # 本地 ONNX 离线声纹微服务 (8005)
├── devices/
│   ├── we60c2/                     # HomeCortex TV (Android TV APK v2.0.0) 与盒子接管脚本
│   └── oh2p/                       # 小米音箱 Pro (OH2P) 硬件级接管 Rust 客户端与脚本
├── adapters/                       # 跨生态设备适配器设计规范
├── deploy/                         # Docker Compose、独立 Dockerfile、systemd、Nginx 与配置模板
├── THIRD_PARTY.md                  # 第三方开源项目致谢与许可证说明
└── LICENSE                         # MIT License
```

---

## 快速开始

### 1. 直接安装电视端 APK（推荐最快体验）

前往 [Releases](https://github.com/lysforge/HomeCortex/releases/latest) 下载最新的 `HomeCortex-TV-v2.0.0.apk`，在电脑上执行两条命令即可无损安装或覆盖升级（保留全部已有配置与观看历史）：

```bash
adb connect <电视盒子IP>:5555
adb install -r HomeCortex-TV-v2.0.0.apk
```

如需自行编译 APK 或接管泰捷 `we60c2` 桌面，详见 [devices/we60c2/README.md](devices/we60c2/README.md)。

### 2. 部署云端大脑、统一后台与声纹服务

```bash
cd deploy
cp .env.example .env
cp mcp_servers.example.json mcp_servers.json
# 1. 编辑 .env 填入实时大模型 API Key、REALTIME_TOKEN、VOICEPRINT_API_KEY 等配置
# 2. 将离线声纹模型 ONNX 文件放入 deploy/models/

docker compose up -d --build
curl http://127.0.0.1:8006/health
```

首次启动会自动初始化 SQLite 数据库并在 `deploy/data/brain/admin_credentials.txt` 生成管理员初始密码（也可在 `.env` 中通过 `HC_ADMIN_PASS` 指定）。

### 3. 部署云端影视源池（独立进程）

```bash
cd tv-source-hub
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp ../deploy/tv-source-hub.env.example .env
# 编辑 .env 配置公网域名与数据目录后启动，或使用 deploy/tv-source-hub.service.example 托管为 systemd 服务
.venv/bin/python -m tv_hub
```

参考 [deploy/nginx.conf.example](deploy/nginx.conf.example) 配置统一 HTTPS 反代后，即可通过同一域名同时承载统一后台（`/`）、设备长连接（`/realtime/v1/<TOKEN>`）与电视聚合源（`/tv/...`）。

### 4. 部署音箱端（可选）

若需要接入硬件音箱，按 [devices/oh2p/FLASHING.md](devices/oh2p/FLASHING.md) 开启 SSH Root 后执行：

```bash
cd devices/oh2p
./scripts/build-armv7.sh
./scripts/install-oh2p.sh root@<音箱IP> "wss://your-domain.example.com/realtime/v1/<REALTIME_TOKEN>"
```

---

## 常用交互速查

### 电视遥控器操作（播放界面）

| 按键 | 直播模式 | 点播模式 |
|---|---|---|
| `确定` / `左键` | 打开分组与频道抽屉 | `确定` 暂停/继续；`左右` 快进/快退 15 秒 |
| `上` / `下` | 上一个 / 下一个频道 | 打开选集抽屉 |
| `右键` | 快速切换下一条直播线路 | 快进 15 秒 |
| `菜单键` (`☰`) | **打开「播放设置」面板**：切换画面比例（原始 / 全屏拉伸消黑边 / 等比铺满）与画质/备用线路 | **打开「播放设置」面板**：切换画面比例与高清片源线路（保进度续播） |
| `返回` | 关闭浮层或退出播放 | 关闭浮层或退出并保存断点进度 |

### 语音控制示例

- **客厅电视**：「电视上播放流浪地球」「客厅电视看 CCTV-1」「下一集」「快进两分钟」「电视声音调大一点」「打开手机投屏」
- **声纹与家庭**：「我是爸爸，记住我的声音」「家里记住了谁的声音」「把某某的声纹删掉」
- **曲库与生活**：「放汪汪队第一季」「单曲循环晴天」「今天天气怎么样」「明天去杭州的高铁」

---

## 开发、测试与安全设计

```bash
# 运行 tv-source-hub 单元测试与端到端集成测试
pytest -v tv-source-hub/tests/test_core.py

# 本地校验 brain 模块与统一控制台脚本语法
python3 -m py_compile brain/*.py
node --check console/assets/app.js

# 本地编译 Android TV Release APK（需 JDK 17 + Android SDK 34）
./devices/we60c2/scripts/build-apk.sh
```

**安全与隐私约定**：
- **零敏感信息入库**：所有 `.env`、`secrets.json`、`*.db`、`mcp_servers.json`、私钥与音频文件均已列入 `.gitignore`。
- **SSRF 与防盗链保护**：`tv-source-hub` 默认拦截内网/回环/元数据地址上游探测，所有对外 M3U8 代理链接均带时效与 HMAC 校验。
- **进程故障隔离**：`tv-source-hub` 独立进程运行并限制内存，影视源巡检波动不会影响家庭大脑与语音服务。

---

## 路线图

- [x] 纯 SQLite WAL 独立大脑与统一全屋 Web 管理后台（`console/`）
- [x] HomeCortex TV v2.0.0 影院大屏（暗色暖金 UI、磁盘缓存、折叠筛选、4K/1080P 画质锁、菜单键比例/换源面板、DLNA/AirPlay 投屏）
- [x] `tv-source-hub` 自动源池（4 级探活、4K/1080P 优选、持久化片库预热、零流量 M3U8 去广告）
- [x] OH2P 音箱硬件级接管、多样本离线声纹、个人记忆与电视语音防串麦控制
- [ ] 网盘 / 本地 NAS（WebDAV / Emby / Jellyfin）原生 4K 蓝光片源聚合接入
- [ ] 跨生态家电适配器（扫地机分区清扫、HDMI-CEC 电视控制、Home Assistant MCP 深度联动）
- [ ] 更多低成本语音终端支持（如 ESP32-S3 桌面终端）

---

## 开源协议与致谢

本项目主体代码基于 [MIT License](LICENSE) 开源；其中 `devices/oh2p/` 部分直接适配上游的文件继续遵循 [GNU LGPL v3.0](devices/oh2p/LICENSE-LGPL-3.0)。完整的第三方开源项目致谢、依赖列表与免责声明请参阅 [THIRD_PARTY.md](THIRD_PARTY.md)。
