# HomeCortex

> **打破厂商生态围墙的开源家庭实时语音 AI 中枢（Home AI Voice Cortex）**
>
> 用低成本现成硬件（小米智能音箱 Pro OH2P、未来的 ESP32-S3 机器人等）做家庭的「耳朵与嘴巴」，以**端到端全模态实时语音大模型 + 唤醒即声纹识人 + 每人独立记忆 + MCP / 跨生态设备控制**做统一大脑，逐步统管全屋非同一生态设备（电视盒子远端控制、扫地机器人、电视、曲库、出行与家庭服务）。

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![OH2P Client: LGPL-3.0](https://img.shields.io/badge/OH2P%20Takeover-LGPL--3.0-orange.svg)](devices/oh2p/LICENSE-LGPL-3.0)

---

## 核心特性

### 1. 硬件级无损接管，零提示音、零小米云端抢话
- **小米 OH2P 固件 `1.62.2` 原生 PCM 接管**：保留小米 `mipns-xiaomi` 独占 3 麦波束成形与硬件 AEC（待机 CPU ~0%），通过 `/etc/init.d/pns` 运行时覆写移除 `-r opus32` 输出干净的 16kHz `S16_LE` 音频（实测录音削波率 `0.00%`），并用 `speech.usock` 自绑定挂载物理隔离 `mico_aivs_lab`，小米云端收不到一字节音频。
- **零破音原生静默唤醒**：启用固件内置 `/data/mipns/no_wakeup_tone` 开关 + 标准 44 字节静音 WAV 双保险，彻底消除“叮”声与文件头爆音。
- **方案 A 智能双兼容唤醒**：
  - **一口气连着说**（「小爱同学，上海今天天气怎么样」）→ 零中间停顿直接流式回答；
  - **单喊唤醒词停住**（「小爱同学」）→ 同一个超拟人音色几十毫秒应答或主动打招呼，并自动进入多轮连续对话。
- **毫秒级随时打断（Barge-In）**：无论在说话还是放歌/放故事，喊一声「小爱同学」即可在 `<10ms` 内中断播放并接管新指令。

### 2. 端到端全模态实时大脑 + 原生工具调用合二为一
- 基于阿里云百炼 **`qwen3.8-omni-flash-realtime`**，无需“管家模式 / 畅聊模式”来回切换：
  - 闲聊、哄娃讲故事、陪练英语 → 端到端听声生声，自带语气起伏与情绪表达；
  - 查天气、高德地点/路线、12306 高铁余票、热榜新闻、农历时间、放歌控音、设备控制 → 同一会话原生 Function Calling，全程保持同一个温暖音色（默认 `Tina`，支持自由切换）。

### 3. 唤醒词瞬间声纹识人 + 个人成长档案 + 智能主动打招呼
- **喊出「小爱同学」即认人**：音箱端直接把小米 DSP 吐出的 1.4~1.6 秒 `STREAM_WAKEUP` 高清唤醒原声送往云端，**~36ms** 通过多样本 **3D-Speaker (CAM++) ONNX** 认出说话的家人，并支持对话中自动追加唤醒样本，越用越准。
- **全语音录入与管理声纹**：无需开网页后台，直接说「我是爸爸，记住我的声音」或「接下来是宝宝跟你说话，把他的声音记住」即可自动采集入库（同时兼容同步至 `xiaozhi-esp32-server` Web 控制台）。
- **懂分寸的分级主动招呼**：
  - **当天首次 / 隔了 ≥ 3 小时**：结合 TA 的独立记忆档案、常听曲目、英语复习词、当前时段（以及早上雨雪/冷热轻提醒），实时即兴说一句暖心问候；
  - **3 小时内再次单喊**：不啰嗦，~10ms 秒播专属带称呼短应答（「XX，我在呢~」）；
  - **儿童睡前轻柔模式（21:00 后）**：自动放轻放慢节奏，优先推荐舒缓睡前故事，绝不推荐忌讳内容；
  - **多轮自然称呼**：首轮或中途换人插话时自然唤称呼并切换语气，同一人连续追问不机械复读名字。

### 4. 本地曲库 + 全网自动搜歌 + 单曲循环 & 系列顺序连播
- 支持本地音频库秒播与未命中时通过 `go-music-dl` 自动全网搜歌入库；
- 支持 **单曲循环**、**系列专辑按自然集数自动顺序连播**（如第 1 集 → 第 2 集 → … → 第 58 集）、**下一首 / 上一首 / 音量控制**，切曲自带 0.6s 平滑静音间隔且支持随时打断。

---

## 系统架构

```mermaid
flowchart LR
    subgraph Terminal["语音终端层 (devices/)"]
        MIC["3-Mic 硬件 DSP + AEC<br/>mipns-xiaomi (16kHz PCM16)"]
        OH2P["homecortex-oh2p (Rust)<br/>speech.usock 锁定 · 方案A唤醒 · aplay"]
        MIC -->|"STREAM_WAKEUP + STREAM_ASR"| OH2P
        OH2P -->|"24kHz PCM16"| SPK["音箱扬声器 / 灯环 / mysoftvol"]
    end

    subgraph Cloud["HomeCortex 大脑层 (brain/ & voiceprint/)"]
        BRAIN["HomeCortex Realtime Brain (Python)<br/>TLS WebSocket Gateway"]
        VP["3D-Speaker CAM++ ONNX<br/>多样本声纹 (~36ms)"]
        MEM["结构化家庭与个人记忆<br/>family_memory.json + MySQL"]
        QWEN["Qwen3.8-Omni-Flash-Realtime<br/>端到端语音 + 原生 Function Calling"]
        MUSIC["本地曲库 + go-music-dl<br/>单曲循环 / 系列连播 / FFmpeg 流"]

        BRAIN <--> VP
        BRAIN <--> MEM
        BRAIN <--> QWEN
        BRAIN <--> MUSIC
    end

    subgraph Ecosystem["工具与跨生态设备层 (MCP & adapters/)"]
        MCP["MCP 服务<br/>高德地图 / 12306 / TrendRadar"]
        ADAPT["跨生态设备适配器 (Roadmap)<br/>电视盒子远控 / 扫地机 / 电视 / HA"]
        BRAIN <--> MCP
        BRAIN <--> ADAPT
    end

    OH2P <-->|"WSS (TLS 1.3)"| BRAIN
```

---

## 目录结构

```text
HomeCortex/
├── brain/                       # 云端实时语音大脑 + 统一后台 API (Python asyncio, SQLite WAL)
│   ├── server.py                # 设备 WSS 网关 (8006) + Qwen3.8-Omni 实时编排 + 主动问候
│   ├── console_api.py           # HomeCortex 统一管理后台 API 与静态前端服务 (8007)
│   ├── db.py                    # 本地 SQLite (WAL) 核心存储与独立管理员认证（零 MySQL 依赖）
│   ├── migrate_from_xiaozhi_mysql.py # 可选：从旧 xiaozhi-esp32-server MySQL 无损迁入 SQLite
│   ├── runtime_state.py         # 在线音箱实时心跳注册表
│   ├── memory.py                # 每人独立结构化记忆档案 + 冷却与睡前策略
│   ├── greetings.py             # 通用与个人专属 Tina 极速短应答缓存
│   ├── voiceprint.py            # 3D-Speaker 识别、多样本强化、录入与删除客户端
│   ├── music.py                 # 本地系列自然排序匹配 + go-music-dl + 单曲循环/连播流
│   ├── tools.py                 # 11 个高语义复合工具（含电视点播/直播/遥控）+ MCP 客户端
│   ├── tvbox.py                 # 客厅电视盒子 WSS 双向远控中心
│   └── requirements.txt
├── console/                     # HomeCortex 统一全屋管理后台（无构建依赖暗色暖金 SPA）
│   ├── index.html
│   └── assets/                  # style.css / app.js
├── tv-source-hub/               # 云端电视源池与自愈网关（8008 独立进程故障隔离）
│   ├── tv_hub/                  # crawler / probe / vod(MacCMS聚合) / live(IPv4优选) / m3u8(去广告) / server
│   ├── data/default_seeds.json  # 可配置上游种子源模板
│   └── tests/test_core.py       # 单元与端到端测试
├── voiceprint/
│   └── app.py                   # 多样本 3D-Speaker CAM++ ONNX 声纹微服务 (FastAPI)
├── devices/
│   ├── oh2p/                    # 小米智能音箱 Pro (OH2P 1.62.2) 硬件级接管终端
│   └── we60c2/                  # 泰捷 Webox we60c2 电视盒子纯净系统 APK 与无损接管脚本
├── adapters/
│   └── README.md                # 跨生态设备控制层设计
├── deploy/
│   ├── docker-compose.yml       # Docker Compose 编排模板（去 MySQL/小智依赖）
│   ├── tv-source-hub.service.example # tv-source-hub systemd 服务模板
│   ├── .env.example             # 环境变量模板（严禁提交真实 .env）
│   ├── mcp_servers.example.json # MCP 服务配置模板
│   └── nginx.conf.example       # Nginx TLS WSS + 统一控制台 + TV Source Hub 反代模板
├── THIRD_PARTY.md               # 第三方开源代码标注、许可证与致谢
└── LICENSE                      # MIT License
```

---

## 快速开始

### 1. 部署云端大脑与声纹服务

```bash
cd deploy
cp .env.example .env
cp mcp_servers.example.json mcp_servers.json
# 编辑 .env 填入你的 DASHSCOPE_API_KEY、REALTIME_TOKEN、VOICEPRINT_API_KEY 等密钥
# 将开源声纹模型 3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx 放入 deploy/models/

docker compose up -d
curl http://127.0.0.1:8006/health
```

配置 Nginx（参考 `deploy/nginx.conf.example`）将 `wss://your-domain.example.com/realtime/v1/<REALTIME_TOKEN>` 反代到 `127.0.0.1:8006`。

### 2. 编译并部署 OH2P 音箱端

前置条件：音箱已按 [devices/oh2p/FLASHING.md](devices/oh2p/FLASHING.md) 开启 SSH Root 权限。

```bash
cd devices/oh2p
./scripts/build-armv7.sh
./scripts/install-oh2p.sh root@192.168.1.100 "wss://your-domain.example.com/realtime/v1/YOUR_REALTIME_TOKEN"
```

### 3. 开箱常用语音指令

- **声纹录入与管理**：「我是爸爸，记住我的声音」「接下来是小明跟你说话，把他的声音记住」「家里记住了谁的声音」「把某某的声纹删掉」
- **音乐与故事**：「放汪汪队第一季」「单曲循环晴天」「列表连播」「下一集」「声音小一点」「别放了」
- **生活工具**：「今天天气怎么样」「明天去杭州的高铁」「附近有什么公园」「今天有什么热门新闻」

---

## 路线图 (Roadmap)

- [x] 小米 OH2P `1.62.2` `mipns-xiaomi` 硬件级 PCM 接管 + 原生零破音唤醒 + OTA 屏蔽
- [x] `qwen3.8-omni-flash-realtime` 端到端语音 + 原生工具合一架构
- [x] `STREAM_WAKEUP` 唤醒词 3D-Speaker 多样本识人 + 分级主动打招呼 + 个人记忆档案
- [x] 本地曲库系列顺序连播 + 单曲循环 + `go-music-dl` 自动搜歌
- [x] **HomeCortex TV (`we60c2`) + 云端自动源池 (`tv-source-hub`)**（自动爬取、三级点播探活、IPv4 直播 `ffprobe` 画质优选、智能搜片重排、零流量 M3U8 去广告改写）
- [x] **彻底去小智化 & HomeCortex 统一全屋管理后台 (`console/`)**（本地 SQLite WAL + 独立认证，一屏统管语音大脑、家庭记忆、声纹、曲库、客厅电视与云端源池）
- [ ] **非小米生态扫地机器人 & 电视适配器**（多品牌扫地机分区清扫、红外/HDMI-CEC 电视控制）
- [ ] **Home Assistant MCP 深度联动**与基于声纹的儿童/家长权限分级
- [ ] **ESP32-S3 桌面机器人终端接入**（共用同一套 HomeCortex 大脑与记忆）

---

## 开源致谢与许可证 (Acknowledgments & License)

本项目主体代码基于 **MIT License** 开源，但**明确标注并严格遵守所有上游开源协议**。详见 [THIRD_PARTY.md](THIRD_PARTY.md)：

- 特别致谢 **[stevenjoezhang/xiaoai-agent](https://github.com/stevenjoezhang/xiaoai-agent)**（**GNU LGPL v3.0**）：本项目 `devices/oh2p/src/speech.rs` 与 `devices/oh2p/scripts/start-agent.sh` 直接适配自该项目的 OH2P `speech.usock` 协议与运行时接管启动器，相关文件继续以 LGPL-3.0 协议开源并完整附带 [LICENSE-LGPL-3.0](devices/oh2p/LICENSE-LGPL-3.0)。
- 致谢 **[idootop/open-xiaoai](https://github.com/idootop/open-xiaoai)**、**[rolazd/xiaoai-doubao](https://github.com/rolazd/xiaoai-doubao)**、**[kslr/xiaoai-plus](https://github.com/kslr/xiaoai-plus)** 在小爱音箱刷机解包与实时对话体验上的开创性工作。
- 致谢 **[xinnan-tech/xiaozhi-esp32-server](https://github.com/xinnan-tech/xiaozhi-esp32-server)**、**[k2-fsa/sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx)** 与阿里巴巴达摩院 **[3D-Speaker](https://github.com/modelscope/3D-Speaker)** 开源生态。
