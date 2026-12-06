# HomeCortex TV — 泰捷 Webox `we60c2` 专属纯净系统

基于原生 Android 7.1.2 驱动层（保留 Rockchip `OMX.rk.video_decoder.*` 4K 硬解、`ssv6x5x` Wi-Fi 与红外遥控）进行 Root 系统级无损接管，将老旧带广告的电视盒子改造成属于你自己的 **HomeCortex TV OS**：

- **零广告专属大屏桌面（Launcher）**：开机直达「电视直播 / 电影·剧集·动画 / 手机投屏 / 精选应用 / 源与系统配置」，针对 `1280x720` 电视屏与方向键遥控器深度优化；
- **电视直播（IPTV）**：支持标准 M3U / TXT 直播源订阅、多线路自动容错切换、中文频道别名模糊匹配（如「央视一套」→ `CCTV-1`）；
- **电影 / 电视剧 / 动画片点播**：支持标准 CMS VOD JSON/XML 点播站、TVBox JSON 配置一键导入、Alist 网盘、Emby / Jellyfin、WebDAV 私有片库，全源并发聚合搜索与断点续播；
- **零广告手机投屏**：内置纯原生 UPnP/DLNA MediaRenderer（`HomeCortex 客厅电视`），B站/爱优腾/夸克/百度网盘点 TV 投屏直接走 ExoPlayer 硬解播放，无广告且支持小爱音箱语音暂停/快进/调音量；同时支持按需唤起 iPhone AirPlay 屏幕镜像；
- **手机/电脑 Web 控制台（`http://<盒子IP>:8765`）**：扫码即可配源、填云端大脑地址、推视频链接和网页遥控；
- **小爱音箱（HomeCortex 云端大脑）直连**：常驻 Foreground Service 复用 `/realtime/v1/{REALTIME_TOKEN}` WSS 通道，无需修改 Nginx，一句话完成换台、搜片、选集、快进、调音量、打开投屏和待机。

## 快速构建与接管

```bash
# 1. 编译 APK
./scripts/build-apk.sh

# 2. 备份原厂并无损接管 Webox（默认 192.168.0.102:5555）
./scripts/takeover-we60c2.sh 192.168.0.102:5555

# 如需随时恢复原厂泰捷系统：
./scripts/restore-stock.sh 192.168.0.102:5555
```
