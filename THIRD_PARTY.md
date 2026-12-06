# 第三方开源项目致谢与许可证说明 (Third-Party Attributions)

HomeCortex 站在众多优秀开源社区项目的肩膀之上。我们严格尊重每一位原作者的版权与开源协议，以下列出本项目直接引用、适配或受其启发的所有第三方开源项目：

## 1. 直接适配 / 衍生的开源代码

| 项目 | 作者 / 组织 | 许可证 | 在 HomeCortex 中的位置与用途 |
|---|---|---|---|
| [xiaoai-agent](https://github.com/stevenjoezhang/xiaoai-agent) | stevenjoezhang | **GNU LGPL v3.0** | `devices/oh2p/src/speech.rs`（`mipns-xiaomi` `speech.usock` Protobuf UnixDatagram 协议实现）与 `devices/oh2p/scripts/start-agent.sh`（`/etc/init.d/pns` PCM 覆写、`speech.usock` 自绑定保护与 watchdog 启动器）。HomeCortex 在此基础上新增了 `STREAM_WAKEUP` 唤醒原声转发、幂等会话结束与 `/etc/crontabs/root` OTA 屏蔽保护。完整 LGPL-3.0 协议见 `devices/oh2p/LICENSE-LGPL-3.0`。 |

## 2. 硬件解锁研究、运行底座与核心模型生态

| 项目 | 作者 / 组织 | 许可证 | 贡献与用途 |
|---|---|---|---|
| [open-xiaoai](https://github.com/idootop/open-xiaoai) | idootop | MIT | 小米智能音箱 Pro（OH2P）刷机解包、SSH Root 权限开启及底层音频/系统研究的开创性项目。 |
| [xiaoai-doubao](https://github.com/rolazd/xiaoai-doubao) | rolazd | MIT | OH2P `1.62.2` 分步安全刷机脚本参考，以及面向儿童与家庭的端到端实时陪伴与跨天记忆理念启发。 |
| [xiaoai-plus](https://github.com/kslr/xiaoai-plus) | kslr | MIT | 在小爱音箱上探索端到端实时语音对话交互的先行项目。 |
| [xiaozhi-esp32-server](https://github.com/xinnan-tech/xiaozhi-esp32-server) | xinnan-tech | MIT | 早期架构演进参考，HomeCortex 已切换为纯 SQLite WAL 独立大脑与自研统一管理台，并在 `brain/migrate_from_xiaozhi_mysql.py` 保留可选数据迁移脚本。 |
| [sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx) | Next-gen Kaldi (k2-fsa) | Apache-2.0 | `voiceprint/app.py` 使用其离线 ONNX 说话人嵌入推理引擎实现 ~36ms 级本地声纹识别。 |
| [3D-Speaker (CAM++)](https://github.com/modelscope/3D-Speaker) | 阿里巴巴达摩院 (ModelScope) | Apache-2.0 | 提供开源高精度中英双语声纹模型 `3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx`。 |
| [android-airplay-server](https://github.com/jqssun/android-airplay-server) | jqssun (基于 UxPlay) | **GNU GPL v3.0** | 作为 `we60c2` 独立后台无广告 AirPlay 2 屏幕镜像守护服务（可选独立安装，与 HomeCortex TV 进程解耦），提供 iOS/iPadOS/macOS 控制中心原生屏幕镜像与音频投屏能力。 |
| [iptv-org/iptv](https://github.com/iptv-org/iptv) | iptv-org 社区 | Unlicense | 公开免费无线电视广播频道（FTA）开放索引，用于筛选与验证合法公开中文直播频道。 |

## 3. MCP 工具与伴生服务生态

- **[Model Context Protocol (MCP)](https://modelcontextprotocol.io/)** (MIT) — 统一工具与跨生态设备接入标准。
- **[TrendRadar](https://github.com/sansan0/TrendRadar)** — 热门榜单与实时资讯 MCP 服务。
- **[12306-mcp](https://github.com/Joooook/12306-mcp)** — 中国铁路 12306 车次与余票查询 MCP 服务。
- **[Amap MCP](https://lbs.amap.com/)** — 高德地图天气、地点搜索与路线规划 MCP 服务。
- **[go-music-dl](https://github.com/guoyk93/music-dl)** / 社区音乐下载伴生服务 — 本地曲库未命中时的多源音频自动检索。

## 4. 核心基础依赖库

- **Rust 端侧 (`devices/oh2p/`)**：`tokio` (MIT)、`tokio-tungstenite` (MIT)、`rustls` (Apache-2.0/ISC/MIT)、`ring` (ISC/OpenSSL)、`serde` / `serde_json` (MIT/Apache-2.0)、`futures-util` (MIT/Apache-2.0)、`cross-rs` (MIT/Apache-2.0)。
- **Android TV 端侧 (`devices/we60c2/app/`)**：`ExoPlayer` (Apache-2.0)、`OkHttp` (Apache-2.0)、`NanoHTTPD` (BSD-3-Clause)、`Glide` (BSD/MIT/Apache-2.0)、`ZXing` (Apache-2.0)。
- **Python 脑端 (`brain/` & `voiceprint/` & `tv-source-hub/`)**：`websockets` (BSD-3-Clause)、`aiohttp` (Apache-2.0)、`FastAPI` / `Uvicorn` (MIT/BSD)、`httpx` (BSD)、`cnlunar` (MIT)、`NumPy` (BSD)、`FFmpeg` (LGPL/GPL，外部 CLI 调用)。

## 免责声明

「小爱同学」「小米」「通义千问 / 阿里云百炼」「DeepSeek」「高德地图」等均为各自权利人的注册商标。本项目为个人开源技术研究与家庭自建中枢方案，与上述任何商业公司无从属或官方合作关系。请勿在公开仓库中提交任何厂商专有固件镜像或个人 API 密钥。
