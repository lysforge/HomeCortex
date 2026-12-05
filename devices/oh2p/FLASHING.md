# 小米智能音箱 Pro (OH2P, 固件 1.62.2) 刷机与硬件接管指南

> **为什么仓库里不直接存放小米官方 ROM / 补丁 `.img` 镜像？**
> 1. **版权合规**：小米音箱 SquashFS 系统分区包含厂商闭源专有二进制与模型，开源仓库不得直接分发厂商固件镜像；
> 2. **GitHub 限制**：完整系统分区镜像超过 GitHub 单文件 100MB 限制。
>
> 本指南提供完整的开源刷机前置步骤、OTA 永久屏蔽机制，以及 HomeCortex 原生硬件接管客户端的一键编译与部署方法。

---

## 一、支持设备与前提

- **设备型号**：Xiaomi 智能音箱 Pro（代号 `OH2P`，Amlogic 芯片，ARMv7，glibc `2.25`）
- **已验证固件版本**：`1.62.2`（可在米家 App 设备设置中核对）
- **风险提示**：刷机有变砖与失去官方保修风险，请务必先读出备份再写入。

---

## 二、第 1 步：开启 OH2P 的 SSH Root 权限（刷入补丁固件）

OH2P 开启 SSH 的底层刷机工具与 `1.62.2` 补丁方法由开源社区成熟维护，推荐直接按以下任一开源项目完成 **仅开启 SSH + `/data/init.sh` 钩子** 的固件补丁（不修改原厂音频程序）：

1. **[rolazd/xiaoai-doubao](https://github.com/rolazd/xiaoai-doubao)**（推荐，`1.62.2` 专用分步核对脚本，读出双重备份 + 哈希校验，仅注入 Dropbear SSH 公钥与开机钩子）
2. **[idootop/open-xiaoai](https://github.com/idootop/open-xiaoai/blob/main/docs/flash.md)**（经典刷机文档，适用于具备一定 Linux 基础的开发者）

刷机完成并确认能 `ssh root@<音箱IP>` 登录且 `/etc/rc.local` 会调用 `/data/init.sh` 后，继续下一步。

---

## 三、第 2 步：为什么 HomeCortex 的硬件接管方案优于传统 `noop` 录音？

传统基于 `arecord -D noop` 的改装方案在 OH2P 上存在三个顽疾：
1. `noop` 走 `S32_LE` 与 `speexrate_medium` 重采样，极易出现 8-bit 量化与削波失真；
2. 缺乏原厂 3 麦波束成形和硬件 AEC，放歌时难以远场唤醒；
3. 需要和 `mico_aivs_lab` 抢麦，经常出现“原厂小爱和自定义 AI 混着说话”。

HomeCortex 适配自 [stevenjoezhang/xiaoai-agent](https://github.com/stevenjoezhang/xiaoai-agent)（LGPL-3.0）的 **运行时无破坏硬件接管架构**：

1. **保留小米 `mipns-xiaomi` 独占 3 麦硬件 DSP**：享受 100% 原厂远场唤醒、波束成形与硬件 AEC，待机 CPU 几乎为 0%；
2. **PCM 覆写**：启动器在 `/tmp` 下复制 `/etc/init.d/pns` 并移除 `-r opus32`，通过 `mount -o bind` 覆写，使 `mipns-xiaomi` 直接输出无损 16kHz `S16_LE` 硬件 AEC 音频；
3. **物理级隔离小米云端**：客户端绑定 `/tmp/mico_aivs_lab/usock/speech.usock` 后立即执行自绑定挂载（`mount -o bind speech.usock speech.usock`），`mico_aivs_lab` 启动时无法 `unlink` 接管（返回 `EBUSY`），**一字节麦克风音频都不会流向小米云端**；
4. **原生静默唤醒（零破音）**：创建 `/data/mipns/no_wakeup_tone`（`mipns-xiaomi` 固件内置开关），彻底跳过本地 ALSA `notify` 提示音播放，消除一切唤醒叮声与文件头爆音；
5. **唤醒原声直传**：转发 `STREAM_WAKEUP`（约 1.4~1.6 秒高清「小爱同学」原声）给 HomeCortex Brain，36ms 即可在喊出唤醒词瞬间用 3D-Speaker 认出是哪位家人；
6. **永久屏蔽静默 OTA**：自动维护 `/etc/crontabs/root` 的 `bind-mount`，移除 `/bin/ota slient`，防止小米凌晨自动升级冲掉 SSH 权限。

---

## 四、第 3 步：交叉编译并一键部署到音箱

```bash
# 1. 在开发机或云服务器上交叉编译 ARMv7 二进制（glibc 2.23，完美兼容 OH2P glibc 2.25）
cd devices/oh2p
./scripts/build-armv7.sh

# 2. 一键部署到已开 SSH 的 OH2P 音箱
./scripts/install-oh2p.sh root@192.168.1.100 "wss://your-domain.example.com/realtime/v1/YOUR_REALTIME_TOKEN"
```

### 日常运维与无损回滚

```bash
# 查看运行状态（确认 pns_pcm=yes speech_protected=yes）
/data/homecortex/start-agent.sh status

# 查看实时日志
tail -f /tmp/homecortex-oh2p.log

# 随时无损停止并恢复原厂小爱服务
/data/homecortex/start-agent.sh stop
```
