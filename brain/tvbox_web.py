import asyncio
import json
import logging
import os
import time
from typing import Any, Optional

from aiohttp import ClientSession, ClientTimeout, web

from tvbox import tvbox_hub

log = logging.getLogger("realtime.tvbox_web")

TVBOX_WEB_PORT = int(os.environ.get("TVBOX_WEB_PORT", "8007"))
REALTIME_TOKEN = os.environ.get("REALTIME_TOKEN", "").strip()
XIAOZHI_WEB_AUTH_URL = os.environ.get(
    "XIAOZHI_WEB_AUTH_URL",
    "http://xiaozhi-esp32-server-web:8002/xiaozhi/user/info",
).strip()

# Cache validated user tokens for 60s -> (valid, username, expires_at)
_auth_cache: dict[str, tuple[bool, str, float]] = {}


def _extract_bearer(request: web.Request) -> str:
    auth = request.headers.get("Authorization", "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return request.query.get("token", "").strip()


async def _verify_token(token: str) -> tuple[bool, str]:
    if not token:
        return False, ""
    if REALTIME_TOKEN and token == REALTIME_TOKEN:
        return True, "admin"

    now = time.time()
    cached = _auth_cache.get(token)
    if cached and cached[2] > now:
        return cached[0], cached[1]

    if not XIAOZHI_WEB_AUTH_URL:
        return False, ""

    try:
        async with ClientSession(timeout=ClientTimeout(total=4)) as sess:
            async with sess.get(
                XIAOZHI_WEB_AUTH_URL,
                headers={"Authorization": f"Bearer {token}"},
            ) as resp:
                if resp.status == 200:
                    data = await resp.json(content_type=None)
                    code = data.get("code")
                    if code == 0 or code == "success":
                        user_data = data.get("data") or {}
                        uname = str(user_data.get("username") or user_data.get("realName") or "管理员")
                        _auth_cache[token] = (True, uname, now + 60.0)
                        return True, uname
    except Exception as e:
        log.warning("Verify token against xiaozhi web failed: %s", e)

    _auth_cache[token] = (False, "", now + 5.0)
    return False, ""


async def _require_auth(request: web.Request) -> Optional[tuple[str, str]]:
    tok = _extract_bearer(request)
    ok, uname = await _verify_token(tok)
    if not ok:
        return None
    return tok, uname


async def _handle_index(request: web.Request) -> web.Response:
    return web.Response(text=ADMIN_HTML, content_type="text/html", charset="utf-8")


async def _handle_nav_inject(request: web.Request) -> web.Response:
    return web.Response(text=NAV_INJECT_JS, content_type="application/javascript", charset="utf-8")


async def _handle_devices(request: web.Request) -> web.Response:
    auth = await _require_auth(request)
    if not auth:
        return web.json_response({"ok": False, "code": 401, "message": "未登录或登录已过期"}, status=401)
    _, uname = auth
    return web.json_response({
        "ok": True,
        "user": uname,
        "devices": tvbox_hub.list_online(),
    })


async def _handle_rpc(request: web.Request) -> web.Response:
    auth = await _require_auth(request)
    if not auth:
        return web.json_response({"ok": False, "code": 401, "message": "未登录或登录已过期"}, status=401)
    _, uname = auth
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "message": "请求体必须为 JSON"}, status=400)

    cmd = str(body.get("cmd") or "").strip()
    params = body.get("params") if isinstance(body.get("params"), dict) else {}
    device_name = str(body.get("device_id") or body.get("device_name") or "").strip()
    if not cmd:
        return web.json_response({"ok": False, "message": "缺少 cmd 参数"}, status=400)

    res = await tvbox_hub.dispatch(
        cmd=cmd,
        params=params,
        device_name=device_name,
        speaker=f"后台({uname})",
    )
    # Strip cloud_wss_url / cloud_token secret before sending config back to browser UI
    if isinstance(res.get("config"), dict):
        safe_cfg = dict(res["config"])
        if safe_cfg.get("cloud_wss_url"):
            safe_cfg["cloud_wss_url_masked"] = "已配置（默认保留当前云端连接）"
        safe_cfg["cloud_wss_url"] = ""
        safe_cfg["cloud_token"] = ""
        res = dict(res, config=safe_cfg)
    return web.json_response(res)


async def _handle_public_live_m3u(request: web.Request) -> web.Response:
    p = "/data/public_live.m3u"
    if not os.path.exists(p):
        return web.Response(text="#EXTM3U\n", content_type="audio/x-mpegurl", charset="utf-8")
    with open(p, "r", encoding="utf-8") as f:
        return web.Response(text=f.read(), content_type="audio/x-mpegurl", charset="utf-8")


async def start_tvbox_admin_server(host: str = "0.0.0.0", port: int = TVBOX_WEB_PORT) -> web.AppRunner:
    app = web.Application()
    app.router.add_get("/tv", _handle_index)
    app.router.add_get("/tv/", _handle_index)
    app.router.add_get("/tv/nav-inject.js", _handle_nav_inject)
    app.router.add_get("/tv/public-live.m3u", _handle_public_live_m3u)
    app.router.add_get("/tv/api/devices", _handle_devices)
    app.router.add_post("/tv/api/rpc", _handle_rpc)

    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, host, port)
    await site.start()
    log.info("TVBox Cloud Admin Web listening on http://%s:%d/tv/", host, port)
    return runner


NAV_INJECT_JS = r"""(function(){
  if (window.__hcTvNavInjected) return;
  window.__hcTvNavInjected = true;

  function hasValidToken() {
    try {
      var raw = localStorage.getItem('token');
      if (!raw) return false;
      var parsed = JSON.parse(raw);
      return Boolean(parsed && parsed.token);
    } catch (e) {
      return Boolean(localStorage.getItem('token'));
    }
  }

  function isLoginPage() {
    var h = (location.hash || '').toLowerCase();
    return h.indexOf('login') !== -1 || h.indexOf('register') !== -1;
  }

  var btn = document.createElement('a');
  btn.id = 'hc-tv-console-entry';
  btn.href = '/tv/';
  btn.innerHTML = '<span style="font-size:15px;line-height:1">📺</span><span>客厅电视</span>';
  btn.title = '打开 HomeCortex TV 电视盒子管理与片源配置';
  btn.style.cssText = [
    'position:fixed',
    'right:24px',
    'bottom:24px',
    'z-index:9999',
    'display:none',
    'align-items:center',
    'gap:8px',
    'padding:10px 18px',
    'border-radius:999px',
    'background:linear-gradient(135deg,#0284c7,#2563eb)',
    'color:#ffffff',
    'font-size:14px',
    'font-weight:600',
    'font-family:-apple-system,BlinkMacSystemFont,"PingFang SC",sans-serif',
    'text-decoration:none',
    'box-shadow:0 8px 24px rgba(37,99,235,0.35)',
    'transition:transform .15s ease,box-shadow .15s ease'
  ].join(';');
  btn.onmouseenter = function(){ btn.style.transform = 'translateY(-2px)'; btn.style.boxShadow = '0 12px 28px rgba(37,99,235,0.48)'; };
  btn.onmouseleave = function(){ btn.style.transform = 'none'; btn.style.boxShadow = '0 8px 24px rgba(37,99,235,0.35)'; };

  function syncVisibility() {
    if (document.body && !document.getElementById('hc-tv-console-entry')) {
      document.body.appendChild(btn);
    }
    btn.style.display = (hasValidToken() && !isLoginPage()) ? 'inline-flex' : 'none';
  }

  setInterval(syncVisibility, 1200);
  window.addEventListener('hashchange', syncVisibility);
  window.addEventListener('storage', syncVisibility);
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', syncVisibility);
  } else {
    syncVisibility();
  }
})();
"""


ADMIN_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>客厅电视管理 · HomeCortex TV</title>
<style>
  :root{--bg:#f4f7fb;--card:#ffffff;--line:#e2e8f0;--accent:#2563eb;--accent2:#0284c7;--ok:#16a34a;--warn:#d97706;--danger:#dc2626;--text:#0f172a;--sub:#64748b}
  *{box-sizing:border-box}
  body{margin:0;background:var(--bg);color:var(--text);font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif}
  .topbar{background:#fff;border-bottom:1px solid var(--line);padding:14px 24px;display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;position:sticky;top:0;z-index:20}
  .brand{display:flex;align-items:center;gap:12px}
  .brand h1{font-size:19px;margin:0}
  .pill{display:inline-flex;align-items:center;gap:6px;padding:4px 12px;border-radius:999px;font-size:12px;font-weight:600}
  .pill.ok{background:#dcfce7;color:#15803d}
  .pill.off{background:#fee2e2;color:#b91c1c}
  .pill.info{background:#e0f2fe;color:#0369a1}
  .wrap{max-width:1080px;margin:20px auto;padding:0 16px 48px}
  .tabs{display:flex;gap:8px;margin-bottom:16px;flex-wrap:wrap}
  .tab{padding:9px 18px;border-radius:10px;border:1px solid var(--line);background:#fff;color:var(--sub);font-weight:600;cursor:pointer;font-size:14px}
  .tab.active{background:var(--accent);color:#fff;border-color:var(--accent)}
  .panel{display:none}
  .panel.active{display:block}
  .card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:18px;margin-bottom:16px;box-shadow:0 1px 3px rgba(15,23,42,0.04)}
  .card h2{margin:0 0 12px;font-size:16px;display:flex;align-items:center;justify-content:space-between;gap:8px}
  .sub{font-size:13px;color:var(--sub);margin:0 0 12px}
  .row{display:flex;gap:10px;flex-wrap:wrap;align-items:center;margin-bottom:10px}
  .col{flex:1;min-width:200px}
  label{display:block;font-size:13px;color:var(--sub);margin:8px 0 4px;font-weight:500}
  input,select,textarea{width:100%;padding:9px 12px;border:1px solid #cbd5e1;border-radius:8px;font-size:14px;background:#fff;color:var(--text)}
  textarea{min-height:96px;font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:13px}
  button,.btn{display:inline-flex;align-items:center;justify-content:center;gap:6px;padding:9px 16px;border-radius:8px;border:none;background:var(--accent);color:#fff;font-size:14px;font-weight:600;cursor:pointer;text-decoration:none}
  button.sec,.btn.sec{background:#fff;color:var(--text);border:1px solid #cbd5e1}
  button.danger{background:#fee2e2;color:#b91c1c}
  button:disabled{opacity:.55;cursor:not-allowed}
  .src-list{display:flex;flex-direction:column;gap:8px;margin-bottom:12px}
  .src-item{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:10px 14px;border:1px solid var(--line);border-radius:10px;background:#f8fafc;flex-wrap:wrap}
  .src-meta{min-width:0;flex:1}
  .src-name{font-weight:600;font-size:14px}
  .src-url{font-size:12px;color:var(--sub);word-break:break-all;margin-top:2px}
  .grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(130px,1fr));gap:10px}
  .ch-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(175px,1fr));gap:10px;max-height:420px;overflow:auto;padding:2px}
  .ch-btn{padding:11px 12px;border-radius:10px;border:1px solid var(--line);background:#f8fafc;text-align:left;cursor:pointer;color:var(--text)}
  .ch-btn:hover{border-color:var(--accent);background:#eff6ff}
  .vod-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(210px,1fr));gap:12px;margin-top:12px}
  .vod-card{border:1px solid var(--line);border-radius:12px;padding:12px;background:#f8fafc;display:flex;flex-direction:column;gap:6px}
  .toast{position:fixed;bottom:24px;left:50%;transform:translateX(-50%);background:#0f172a;color:#fff;padding:10px 20px;border-radius:999px;font-size:14px;display:none;z-index:999;box-shadow:0 10px 24px rgba(0,0,0,0.22)}
  .auth-box{max-width:440px;margin:80px auto;background:#fff;border:1px solid var(--line);border-radius:16px;padding:28px;text-align:center}
</style>
</head>
<body>
  <div class="topbar">
    <div class="brand">
      <a class="btn sec" href="/">← 返回智控台</a>
      <h1>📺 HomeCortex TV 远程管理</h1>
      <span id="onlineBadge" class="pill info">检测中...</span>
    </div>
    <div class="row" style="margin:0">
      <select id="deviceSelect" style="width:auto;min-width:170px" onchange="loadDeviceConfig()"></select>
      <button class="sec" onclick="refreshAll()">刷新状态</button>
    </div>
  </div>

  <div id="authGate" class="auth-box" style="display:none">
    <h2 style="margin-top:0">请先登录智控台</h2>
    <p class="sub">本页面直接复用你在当前智控台的登录凭证，无需单独注册密码。</p>
    <a class="btn" href="/#/login">前往智控台登录</a>
  </div>

  <div id="mainApp" class="wrap" style="display:none">
    <div class="card" id="statusCard">
      <div class="row" style="margin:0;justify-content:space-between">
        <div>
          <strong id="stName">客厅电视</strong>
          <span class="sub" id="stSummary" style="margin-left:8px">正在连接盒子...</span>
        </div>
        <span class="pill info" id="stLocal"></span>
      </div>
    </div>

    <div class="tabs">
      <button class="tab active" onclick="switchTab('sources',this)">📡 片源与直播配置</button>
      <button class="tab" onclick="switchTab('play',this)">🎬 远程点播与选台</button>
      <button class="tab" onclick="switchTab('remote',this)">🎮 远程遥控器</button>
    </div>

    <!-- TAB 1: SOURCES & CONFIG -->
    <div id="tab-sources" class="panel active">
      <div class="card">
        <h2>一键导入 TVBox 聚合配置</h2>
        <p class="sub">粘贴标准 TVBox JSON 地址，盒子端会自动提取其中的 IPTV 直播源与标准点播站点并立即可用（支持小爱语音直接点播）。</p>
        <div class="row">
          <input id="tvboxImportUrl" class="col" placeholder="https://example.com/tvbox.json" />
          <button onclick="importTvBox()">一键导入到盒子</button>
        </div>
      </div>

      <div class="card">
        <h2>IPTV 电视直播源（M3U / TXT 订阅）
          <button class="sec" onclick="refreshLive()">立即刷新频道</button>
        </h2>
        <p class="sub">每行一个直播源地址（支持标准 <code>.m3u</code> / <code>.m3u8</code> 与 <code>.txt</code>），同名频道自动聚合多条备用线路，失败自动切源。</p>
        <textarea id="liveUrlsInput" placeholder="https://example.com/iptv.m3u&#10;https://example.com/live.txt"></textarea>
      </div>

      <div class="card">
        <h2>电影 / 电视剧 / 动画片点播源 & 网盘 / NAS 片库</h2>
        <p class="sub">已配置的片源会被电视点播页与小爱音箱并发聚合搜索，优先推荐私有网盘/NAS片库与精准片名。</p>
        <div id="vodSourceList" class="src-list"></div>

        <div style="border-top:1px dashed var(--line);padding-top:12px;margin-top:8px">
          <strong style="font-size:14px">添加新片源 / 私有网盘</strong>
          <div class="row" style="margin-top:8px">
            <div class="col" style="max-width:190px">
              <label>类型</label>
              <select id="newSrcType">
                <option value="cms_json">CMS JSON 影视接口</option>
                <option value="cms_xml">CMS XML 影视接口</option>
                <option value="alist">Alist / OpenList 网盘</option>
                <option value="emby">Emby 媒体库</option>
                <option value="jellyfin">Jellyfin 媒体库</option>
                <option value="webdav">WebDAV / NAS</option>
              </select>
            </div>
            <div class="col" style="max-width:200px">
              <label>显示名称</label>
              <input id="newSrcName" placeholder="如：夸克网盘 / 动画片库" />
            </div>
            <div class="col">
              <label>接口 / 服务地址</label>
              <input id="newSrcUrl" placeholder="https://.../api.php/provide/vod/ 或 http://192.168.x.x:5244" />
            </div>
          </div>
          <div class="row">
            <div class="col">
              <label>Token / API Key（Alist/Emby/Jellyfin 可选）</label>
              <input id="newSrcToken" placeholder="可选" />
            </div>
            <div class="col" style="max-width:190px">
              <label>用户名（WebDAV 可选）</label>
              <input id="newSrcUser" placeholder="可选" />
            </div>
            <div class="col" style="max-width:190px">
              <label>密码（WebDAV 可选）</label>
              <input id="newSrcPass" type="password" placeholder="可选" />
            </div>
          </div>
          <button class="sec" onclick="addVodSource()">+ 添加到列表</button>
        </div>
      </div>

      <div class="card">
        <h2>基础设置（设备名与无广告投屏）</h2>
        <div class="row">
          <div class="col">
            <label>电视盒子名称（小爱语音称呼）</label>
            <input id="cfgDeviceName" placeholder="客厅电视" />
          </div>
          <div class="col">
            <label>DLNA 零广告手机投屏名称</label>
            <input id="cfgDlnaName" placeholder="HomeCortex 客厅电视" />
          </div>
        </div>
        <div class="row" style="margin-top:12px">
          <button onclick="saveAllConfig()">💾 保存全部配置并同步到客厅盒子</button>
        </div>
      </div>
    </div>

    <!-- TAB 2: REMOTE PLAY & BROWSE -->
    <div id="tab-play" class="panel">
      <div class="card">
        <h2>直推任意视频链接 / 语音点播模拟</h2>
        <div class="row">
          <input id="quickQuery" class="col" placeholder="输入频道名（如 CCTV-1）、影片/动画名（如 小猪佩奇）或 .m3u8 / .mp4 直链" />
          <input id="quickEp" style="width:95px" type="number" min="1" placeholder="第几集" />
        </div>
        <div class="row">
          <button onclick="quickPlay('play_live')">播直播频道</button>
          <button onclick="quickPlay('play_vod')">搜播电影/动画</button>
          <button class="sec" onclick="quickPlay('play_url')">直推视频链接</button>
        </div>
      </div>

      <div class="card">
        <h2>搜片并在电视播放</h2>
        <div class="row">
          <input id="vodSearchInput" class="col" placeholder="搜索全源片库（如：小猪佩奇、汪汪队、流浪地球）" />
          <button onclick="searchVod()">搜索</button>
        </div>
        <div id="vodResults" class="vod-grid"></div>
      </div>

      <div class="card">
        <h2>直播频道列表（点击即在电视播放）
          <select id="groupSelect" style="width:auto;min-width:140px" onchange="loadChannels()"></select>
        </h2>
        <div id="channelGrid" class="ch-grid"></div>
      </div>
    </div>

    <!-- TAB 3: REMOTE CONTROL -->
    <div id="tab-remote" class="panel">
      <div class="card">
        <h2>播放与遥控</h2>
        <div class="grid">
          <button onclick="ctrl('resume')">▶ 继续播放</button>
          <button class="sec" onclick="ctrl('pause')">⏸ 暂停</button>
          <button class="sec" onclick="ctrl('stop')">⏹ 停止</button>
          <button class="sec" onclick="ctrl('seek_backward',{seconds:30})">⏪ 快退 30s</button>
          <button class="sec" onclick="ctrl('seek_forward',{seconds:30})">⏩ 快进 30s</button>
          <button class="sec" onclick="ctrl('seek_forward',{seconds:120})">⏩ 快进 2m</button>
          <button class="sec" onclick="ctrl('prev_channel')">⬆ 上一个台</button>
          <button class="sec" onclick="ctrl('next_channel')">⬇ 下一个台</button>
          <button class="sec" onclick="ctrl('prev_episode')">⏮ 上一集</button>
          <button class="sec" onclick="ctrl('next_episode')">⏭ 下一集</button>
          <button class="sec" onclick="ctrl('volume_down')">🔉 音量 -</button>
          <button class="sec" onclick="ctrl('volume_up')">🔊 音量 +</button>
          <button class="sec" onclick="ctrl('mute')">🔇 静音</button>
          <button class="sec" onclick="ctrl('back')">↩ 返回上一页</button>
          <button class="sec" onclick="ctrl('home')">🏠 返回主页</button>
          <button class="sec" onclick="ctrl('open_cast')">📱 投屏页</button>
          <button class="sec" onclick="ctrl('screen_on')">💡 亮屏唤醒</button>
          <button class="danger" onclick="ctrl('screen_off')">🌙 息屏待机</button>
        </div>
      </div>
    </div>
  </div>

  <div id="toast" class="toast"></div>

<script>
let currentDevices = [];
let currentConfig = null;

function getToken() {
  try {
    const raw = localStorage.getItem('token');
    if (!raw) return '';
    try {
      const obj = JSON.parse(raw);
      return (obj && obj.token) ? obj.token : raw;
    } catch (_) {
      return raw;
    }
  } catch (_) {
    return '';
  }
}

function toast(msg) {
  const el = document.getElementById('toast');
  el.textContent = msg;
  el.style.display = 'block';
  clearTimeout(window.__toastTimer);
  window.__toastTimer = setTimeout(() => { el.style.display = 'none'; }, 3000);
}

function switchTab(id, btn) {
  document.querySelectorAll('.tab').forEach(b => b.classList.remove('active'));
  document.querySelectorAll('.panel').forEach(p => p.classList.remove('active'));
  btn.classList.add('active');
  document.getElementById('tab-' + id).classList.add('active');
  if (id === 'play') loadChannels();
}

async function apiGet(path) {
  const tok = getToken();
  const r = await fetch(path, { headers: { Authorization: 'Bearer ' + tok } });
  if (r.status === 401) { showAuthGate(); throw new Error('unauthorized'); }
  return r.json();
}

async function rpc(cmd, params) {
  const tok = getToken();
  const deviceId = document.getElementById('deviceSelect').value || '';
  const r = await fetch('/tv/api/rpc', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', Authorization: 'Bearer ' + tok },
    body: JSON.stringify({ cmd, params: params || {}, device_id: deviceId })
  });
  if (r.status === 401) { showAuthGate(); throw new Error('unauthorized'); }
  return r.json();
}

function showAuthGate() {
  document.getElementById('authGate').style.display = 'block';
  document.getElementById('mainApp').style.display = 'none';
  document.getElementById('onlineBadge').className = 'pill off';
  document.getElementById('onlineBadge').textContent = '未登录';
}

async function refreshAll() {
  try {
    const data = await apiGet('/tv/api/devices');
    document.getElementById('authGate').style.display = 'none';
    document.getElementById('mainApp').style.display = 'block';
    currentDevices = data.devices || [];

    const sel = document.getElementById('deviceSelect');
    const prev = sel.value;
    sel.innerHTML = '';
    if (currentDevices.length === 0) {
      sel.innerHTML = '<option value="">暂无在线电视盒子</option>';
      document.getElementById('onlineBadge').className = 'pill off';
      document.getElementById('onlineBadge').textContent = '盒子离线';
      document.getElementById('stSummary').textContent = '请确认客厅 Webox 盒子已开机联网';
      return;
    }
    currentDevices.forEach(d => {
      const opt = document.createElement('option');
      opt.value = d.device_id;
      opt.textContent = d.name + ' (' + d.model + ')';
      sel.appendChild(opt);
    });
    if (prev && currentDevices.some(d => d.device_id === prev)) sel.value = prev;

    const dev = currentDevices.find(d => d.device_id === sel.value) || currentDevices[0];
    document.getElementById('onlineBadge').className = 'pill ok';
    document.getElementById('onlineBadge').textContent = '● 云端已连接';
    document.getElementById('stName').textContent = dev.name + ' (' + dev.model + ')';
    const st = dev.state || {};
    const playDesc = st.playing && st.title ? ('正在播放：' + st.title) : (st.mode !== 'home' && st.title ? ('已暂停：' + st.title) : '主页待机');
    document.getElementById('stSummary').textContent = playDesc + ' · 频道 ' + (st.channels_count || 0) + ' 个 · 点播源 ' + (st.vod_sources_count || 0) + ' 个 · 音量 ' + (st.volume || 0) + '%';
    document.getElementById('stLocal').textContent = dev.local_url ? ('局域网 ' + dev.local_url) : '';

    await loadDeviceConfig();
  } catch (e) {
    if (e.message !== 'unauthorized') toast('加载状态失败：' + e.message);
  }
}

async function loadDeviceConfig() {
  if (currentDevices.length === 0) return;
  const res = await rpc('get_config', {});
  if (!res.ok) { toast(res.message || '读取配置失败'); return; }
  currentConfig = res.config || {};
  document.getElementById('cfgDeviceName').value = currentConfig.device_name || '客厅电视';
  document.getElementById('cfgDlnaName').value = currentConfig.dlna_name || 'HomeCortex 客厅电视';
  document.getElementById('liveUrlsInput').value = (currentConfig.live_source_urls || []).join('\n');
  renderVodSources();
}

function renderVodSources() {
  const list = (currentConfig && currentConfig.vod_sources) || [];
  const box = document.getElementById('vodSourceList');
  if (list.length === 0) {
    box.innerHTML = '<div class="sub">暂未添加点播源或私有网盘，可以在上方一键导入 TVBox JSON 或在下方手动添加。</div>';
    return;
  }
  box.innerHTML = '';
  list.forEach((s, idx) => {
    const div = document.createElement('div');
    div.className = 'src-item';
    div.innerHTML =
      '<div class="src-meta">' +
        '<div class="src-name"><span class="pill info" style="margin-right:6px">' + esc(s.type) + '</span>' + esc(s.name) + '</div>' +
        '<div class="src-url">' + esc(s.base_url) + '</div>' +
      '</div>' +
      '<button class="danger" onclick="removeVodSource(' + idx + ')">删除</button>';
    box.appendChild(div);
  });
}

function addVodSource() {
  if (!currentConfig) currentConfig = { vod_sources: [] };
  if (!currentConfig.vod_sources) currentConfig.vod_sources = [];
  const type = document.getElementById('newSrcType').value;
  const name = document.getElementById('newSrcName').value.trim() || (type.toUpperCase() + ' 片源');
  const baseUrl = document.getElementById('newSrcUrl').value.trim();
  if (!baseUrl) { toast('请填写片源接口或网盘地址'); return; }
  currentConfig.vod_sources.push({
    name,
    type,
    base_url: baseUrl,
    token: document.getElementById('newSrcToken').value.trim(),
    username: document.getElementById('newSrcUser').value.trim(),
    password: document.getElementById('newSrcPass').value.trim(),
    enabled: true
  });
  document.getElementById('newSrcName').value = '';
  document.getElementById('newSrcUrl').value = '';
  document.getElementById('newSrcToken').value = '';
  document.getElementById('newSrcUser').value = '';
  document.getElementById('newSrcPass').value = '';
  renderVodSources();
  toast('已加入列表，请点下方「保存全部配置」同步到盒子');
}

function removeVodSource(idx) {
  if (!currentConfig || !currentConfig.vod_sources) return;
  currentConfig.vod_sources.splice(idx, 1);
  renderVodSources();
}

async function saveAllConfig() {
  const payload = Object.assign({}, currentConfig || {}, {
    device_name: document.getElementById('cfgDeviceName').value.trim() || '客厅电视',
    dlna_name: document.getElementById('cfgDlnaName').value.trim() || 'HomeCortex 客厅电视',
    live_source_urls: document.getElementById('liveUrlsInput').value.split('\n').map(x => x.trim()).filter(Boolean),
    vod_sources: (currentConfig && currentConfig.vod_sources) || []
  });
  toast('正在同步配置到客厅电视盒子...');
  const res = await rpc('save_config', { config: payload });
  toast(res.message || (res.ok ? '已保存' : '保存失败'));
  if (res.ok) refreshAll();
}

async function importTvBox() {
  const url = document.getElementById('tvboxImportUrl').value.trim();
  if (!url) { toast('请先粘贴 TVBox 配置 JSON 地址'); return; }
  toast('正在让客厅电视解析并导入 TVBox 配置...');
  const res = await rpc('import_tvbox', { url });
  toast(res.message || (res.ok ? '导入成功' : '导入失败'));
  if (res.ok) refreshAll();
}

async function refreshLive() {
  toast('正在刷新电视直播源...');
  const res = await rpc('refresh_live', {});
  toast(res.message || '已刷新');
  if (res.ok) refreshAll();
}

async function loadChannels() {
  const grp = document.getElementById('groupSelect').value || '';
  const res = await rpc('list_channels', { group: grp });
  if (!res.ok) return;
  const gSel = document.getElementById('groupSelect');
  if (gSel.options.length === 0 && res.groups) {
    res.groups.forEach(g => {
      const o = document.createElement('option');
      o.value = g; o.textContent = g;
      gSel.appendChild(o);
    });
  }
  const grid = document.getElementById('channelGrid');
  grid.innerHTML = '';
  (res.channels || []).forEach(ch => {
    const b = document.createElement('button');
    b.className = 'ch-btn';
    b.innerHTML = '<div style="font-weight:600;font-size:14px">' + esc(ch.name) + '</div><div style="font-size:12px;color:#64748b;margin-top:2px">' + esc(ch.group) + ' · ' + (ch.urls ? ch.urls.length : 1) + '线</div>';
    b.onclick = async () => {
      const r = await rpc('play_live', { query: ch.name });
      toast(r.message || '已切台');
    };
    grid.appendChild(b);
  });
}

async function searchVod() {
  const q = document.getElementById('vodSearchInput').value.trim();
  toast('正在跨源搜索...');
  const res = await rpc('search_vod', { query: q });
  const box = document.getElementById('vodResults');
  box.innerHTML = '';
  const items = res.items || [];
  if (items.length === 0) {
    box.innerHTML = '<div class="sub">未找到结果，请先在「片源与直播配置」添加点播源或网盘。</div>';
    return;
  }
  items.forEach(it => {
    const card = document.createElement('div');
    card.className = 'vod-card';
    card.innerHTML =
      '<div style="font-weight:600;font-size:15px">' + esc(it.title) + '</div>' +
      '<div class="sub" style="margin:0">' + esc(it.source_name) + ' · ' + esc(it.remarks || (it.episodes_count + '集')) + '</div>' +
      '<button style="margin-top:6px" onclick="playVodTitle(' + JSON.stringify(it.title) + ')">▶ 在客厅电视播放</button>';
    box.appendChild(card);
  });
}

async function playVodTitle(title) {
  const r = await rpc('play_vod', { query: title });
  toast(r.message || '已推送播放');
}

async function quickPlay(cmd) {
  const query = document.getElementById('quickQuery').value.trim();
  if (!query) { toast('请先输入频道名、影片名或视频链接'); return; }
  const ep = parseInt(document.getElementById('quickEp').value || '0', 10);
  const params = { query };
  if (ep > 0) params.episode = ep;
  const r = await rpc(cmd, params);
  toast(r.message || '已执行');
}

async function ctrl(action, extra) {
  const params = Object.assign({ action }, extra || {});
  const r = await rpc('control', params);
  toast(r.message || '已执行');
}

function esc(s) {
  return String(s || '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}

if (!getToken()) {
  showAuthGate();
} else {
  refreshAll();
}
</script>
</body>
</html>
"""
