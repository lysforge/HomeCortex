package com.homecortex.tv.net

import com.homecortex.tv.HomeCortexApp
import com.homecortex.tv.cast.DlnaRendererServer
import com.homecortex.tv.data.ConfigStore
import com.homecortex.tv.model.TvConfig
import com.homecortex.tv.model.VodSource
import fi.iki.elonen.NanoHTTPD
import kotlinx.coroutines.runBlocking
import org.json.JSONArray
import org.json.JSONObject

class WebConsoleServer(
    port: Int,
    private val dlna: DlnaRendererServer,
    private val onConfigUpdated: () -> Unit,
    private val onExecuteRpc: suspend (cmd: String, params: JSONObject, speaker: String) -> JSONObject
) : NanoHTTPD(port) {

    override fun serve(session: IHTTPSession): Response {
        val uri = session.uri
        val bodyText = readBody(session)

        if (uri.startsWith("/dlna/")) {
            return dlna.handleHttp(session, bodyText)
        }

        if (session.method == Method.OPTIONS) {
            return cors(newFixedLengthResponse(Response.Status.OK, "text/plain", ""))
        }

        return try {
            when {
                uri == "/" || uri == "/index.html" ->
                    newFixedLengthResponse(Response.Status.OK, "text/html; charset=utf-8", CONSOLE_HTML)

                uri == "/search" ->
                    newFixedLengthResponse(Response.Status.OK, "text/html; charset=utf-8", PHONE_SEARCH_HTML)

                uri == "/api/tv_search" && session.method == Method.POST -> {
                    val req = JSONObject(bodyText)
                    val q = req.optString("query", "").trim()
                    if (q.isEmpty()) {
                        jsonErr("请输入片名")
                    } else {
                        com.homecortex.tv.ui.VodActivity.pushRemoteSearch(HomeCortexApp.instance, q)
                        jsonOk(JSONObject().put("ok", true).put("message", "已推送到电视搜索：$q"))
                    }
                }

                uri == "/api/status" -> {
                    val app = HomeCortexApp.instance
                    val cfg = app.configStore.load()
                    val obj = JSONObject().apply {
                        put("ok", true)
                        put("device_name", cfg.deviceName)
                        put("device_id", cfg.deviceId)
                        put("local_ip", ConfigStore.getLocalIpAddress())
                        put("web_port", cfg.webPort)
                        put("cloud_connected", app.cloudConnected)
                        put("cloud_status", app.cloudStatusText)
                        put("channels_count", app.liveManager.channels.size)
                        put("vod_sources_count", cfg.vodSources.size)
                        put("state", app.playbackState.toJson())
                    }
                    jsonOk(obj)
                }

                uri == "/api/config" && session.method == Method.GET -> {
                    jsonOk(HomeCortexApp.instance.configStore.load().toJson())
                }

                uri == "/api/config" && session.method == Method.POST -> {
                    val req = JSONObject(bodyText)
                    val newCfg = TvConfig.fromJson(req)
                    HomeCortexApp.instance.configStore.save(newCfg)
                    onConfigUpdated()
                    jsonOk(JSONObject().put("ok", true).put("message", "配置已保存，正在刷新片源并重连云端大脑"))
                }

                uri == "/api/import_tvbox" && session.method == Method.POST -> {
                    val req = JSONObject(bodyText)
                    val url = req.optString("url", "").trim()
                    if (url.isEmpty()) {
                        jsonErr("请填写 TVBox 配置 JSON 地址")
                    } else {
                        val res = runBlocking { HomeCortexApp.instance.vodManager.importTvBoxConfig(url) }
                        val cfg = HomeCortexApp.instance.configStore.load()
                        val mergedLives = (cfg.liveSourceUrls + res.liveUrls).distinct()
                        val existingUrls = cfg.vodSources.map { it.baseUrl }.toSet()
                        val mergedVods = cfg.vodSources + res.vodSources.filterNot { it.baseUrl in existingUrls }
                        val mergedTvbox = (cfg.tvboxConfigUrls + url).distinct()
                        HomeCortexApp.instance.configStore.save(
                            cfg.copy(
                                liveSourceUrls = mergedLives,
                                tvboxConfigUrls = mergedTvbox,
                                vodSources = mergedVods
                            )
                        )
                        val count = runBlocking { HomeCortexApp.instance.liveManager.refresh() }
                        onConfigUpdated()
                        jsonOk(
                            JSONObject().apply {
                                put("ok", true)
                                put("imported_live_sources", res.liveUrls.size)
                                put("imported_vod_sources", res.vodSources.size)
                                put("total_channels", count)
                                put("message", "导入完成：新增 ${res.liveUrls.size} 个直播源、${res.vodSources.size} 个点播站，共解析 $count 个直播频道")
                            }
                        )
                    }
                }

                uri == "/api/refresh" && session.method == Method.POST -> {
                    val count = runBlocking { HomeCortexApp.instance.liveManager.refresh() }
                    jsonOk(JSONObject().put("ok", true).put("channels_count", count).put("message", "已刷新 $count 个直播频道"))
                }

                uri == "/api/channels" -> {
                    val arr = JSONArray()
                    HomeCortexApp.instance.liveManager.channels.forEach { arr.put(it.toJson()) }
                    jsonOk(JSONObject().put("ok", true).put("channels", arr))
                }

                uri == "/api/search" -> {
                    val q = session.parms["q"] ?: ""
                    val items = runBlocking { HomeCortexApp.instance.vodManager.search(q) }
                    val arr = JSONArray()
                    items.forEach { arr.put(it.toSummaryJson()) }
                    jsonOk(JSONObject().put("ok", true).put("items", arr))
                }

                uri == "/api/rpc" && session.method == Method.POST -> {
                    val req = JSONObject(bodyText)
                    val cmd = req.optString("cmd", "")
                    val params = req.optJSONObject("params") ?: JSONObject()
                    val speaker = req.optString("speaker", "网页控制台")
                    val res = runBlocking { onExecuteRpc(cmd, params, speaker) }
                    jsonOk(res)
                }

                else -> cors(newFixedLengthResponse(Response.Status.NOT_FOUND, "application/json", """{"ok":false,"message":"not found"}"""))
            }
        } catch (e: Exception) {
            jsonErr("请求处理异常：${e.message}")
        }
    }

    private fun readBody(session: IHTTPSession): String {
        if (session.method != Method.POST && session.method != Method.PUT) return ""
        val contentLength = session.headers["content-length"]?.toIntOrNull() ?: 0
        if (contentLength <= 0) return ""
        return try {
            val buf = ByteArray(contentLength)
            var offset = 0
            while (offset < contentLength) {
                val n = session.inputStream.read(buf, offset, contentLength - offset)
                if (n <= 0) break
                offset += n
            }
            String(buf, 0, offset, Charsets.UTF_8)
        } catch (_: Exception) {
            ""
        }
    }

    private fun jsonOk(obj: JSONObject): Response =
        cors(newFixedLengthResponse(Response.Status.OK, "application/json; charset=utf-8", obj.toString()))

    private fun jsonErr(msg: String): Response =
        cors(newFixedLengthResponse(Response.Status.BAD_REQUEST, "application/json; charset=utf-8", JSONObject().put("ok", false).put("message", msg).toString()))

    private fun cors(r: Response): Response = r.apply {
        addHeader("Access-Control-Allow-Origin", "*")
        addHeader("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        addHeader("Access-Control-Allow-Headers", "Content-Type")
    }

    companion object {
        private const val PHONE_SEARCH_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1" />
<title>手机搜片 · 客厅电视</title>
<style>
  body { margin:0; font-family:-apple-system,BlinkMacSystemFont,"PingFang SC",sans-serif; background:#090C13; color:#F8FAFC; min-height:100vh; display:flex; align-items:center; justify-content:center; padding:20px; box-sizing:border-box; }
  .box { width:100%; max-width:440px; background:#141A29; border:1px solid #26314A; border-radius:20px; padding:24px; }
  h1 { margin:0 0 8px; font-size:22px; }
  p { margin:0 0 18px; color:#94A3B8; font-size:14px; }
  input { width:100%; box-sizing:border-box; background:#0B101C; border:1.5px solid #334155; color:#fff; border-radius:12px; padding:14px 16px; font-size:17px; outline:none; }
  input:focus { border-color:#38BDF8; }
  button.primary { width:100%; margin-top:14px; background:#fff; color:#090C13; border:none; border-radius:12px; padding:14px; font-size:16px; font-weight:700; cursor:pointer; }
  .chips { display:flex; flex-wrap:wrap; gap:8px; margin-top:18px; }
  .chip { background:#1E293B; color:#E2E8F0; border:none; border-radius:999px; padding:8px 14px; font-size:14px; cursor:pointer; }
  #msg { margin-top:14px; font-size:14px; color:#38BDF8; min-height:20px; text-align:center; }
</style>
</head>
<body>
<div class="box">
  <h1>📺 手机输入 · 推送到电视</h1>
  <p>用手机中文键盘或语音输入，点击即可在电视上直接搜片</p>
  <input id="q" type="search" placeholder="输入电影、电视剧或动画片名..." autofocus />
  <button class="primary" onclick="send()">发送到电视搜索</button>
  <div class="chips">
    <button class="chip" onclick="quick('汪汪队')">汪汪队</button>
    <button class="chip" onclick="quick('小猪佩奇')">小猪佩奇</button>
    <button class="chip" onclick="quick('熊出没')">熊出没</button>
    <button class="chip" onclick="quick('奥特曼')">奥特曼</button>
    <button class="chip" onclick="quick('三国演义')">三国演义</button>
    <button class="chip" onclick="quick('西游记')">西游记</button>
    <button class="chip" onclick="quick('流浪地球')">流浪地球</button>
    <button class="chip" onclick="quick('甄嬛传')">甄嬛传</button>
  </div>
  <div id="msg"></div>
</div>
<script>
const input = document.getElementById('q');
input.addEventListener('keydown', e => { if (e.key === 'Enter') send(); });
function quick(w) { input.value = w; send(); }
async function send() {
  const q = input.value.trim();
  if (!q) return;
  document.getElementById('msg').textContent = '正在推送到电视...';
  try {
    const r = await fetch('/api/tv_search', { method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({query:q}) });
    const d = await r.json();
    document.getElementById('msg').textContent = d.ok ? '✓ 已在电视上搜索「' + q + '」' : (d.message || '推送失败');
  } catch (e) {
    document.getElementById('msg').textContent = '连接电视失败，请确认手机和电视在同一 Wi-Fi';
  }
}
</script>
</body>
</html>"""

        private const val CONSOLE_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>HomeCortex TV 控制台</title>
<style>
  :root{--bg:#090e1a;--card:#131c31;--line:#243354;--accent:#38bdf8;--ok:#22c55e;--text:#f8fafc;--sub:#94a3b8}
  *{box-sizing:border-box} body{margin:0;background:var(--bg);color:var(--text);font-family:-apple-system,BlinkMacSystemFont,"PingFang SC",sans-serif;padding:16px;max-width:860px;margin:0 auto}
  h1{font-size:22px;margin:0 0 6px} .sub{color:var(--sub);font-size:13px;margin-bottom:16px}
  .card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:16px;margin-bottom:14px}
  .card h2{margin:0 0 12px;font-size:16px;color:var(--accent)}
  .row{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-bottom:10px}
  .badge{display:inline-block;padding:4px 10px;border-radius:999px;font-size:12px;background:#1e293b}
  .badge.ok{background:#14532d;color:#86efac} .badge.off{background:#334155;color:#cbd5e1}
  label{display:block;font-size:13px;color:var(--sub);margin:8px 0 4px}
  input,textarea,select{width:100%;background:#0b1222;border:1px solid var(--line);color:var(--text);border-radius:8px;padding:10px;font-size:14px}
  textarea{min-height:84px;font-family:ui-monospace,monospace}
  button{background:var(--accent);color:#061224;border:none;border-radius:8px;padding:10px 14px;font-weight:600;cursor:pointer;font-size:14px}
  button.sec{background:#1e293b;color:var(--text);border:1px solid var(--line)}
  .grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(108px,1fr));gap:8px}
  .toast{position:fixed;bottom:18px;left:50%;transform:translateX(-50%);background:#0f172a;border:1px solid var(--accent);padding:10px 16px;border-radius:999px;display:none;z-index:99}
</style>
</head>
<body>
  <h1>HomeCortex TV 控制台</h1>
  <div class="sub" id="statusLine">正在加载盒子状态...</div>

  <div class="card">
    <h2>快速投屏 & 语音模拟测试</h2>
    <div class="row">
      <input id="quickPlay" placeholder="输入频道名（如 CCTV-1）、影片/动画名（如 小猪佩奇）或视频直链 URL" />
    </div>
    <div class="row">
      <button onclick="quickRpc('play_live')">播直播台</button>
      <button onclick="quickRpc('play_vod')">搜播电影/动画</button>
      <button onclick="quickRpc('play_url')">直推视频链接</button>
    </div>
    <div class="grid" style="margin-top:10px">
      <button class="sec" onclick="ctrl('pause')">暂停</button>
      <button class="sec" onclick="ctrl('resume')">继续</button>
      <button class="sec" onclick="ctrl('seek_backward',{seconds:30})">快退 30s</button>
      <button class="sec" onclick="ctrl('seek_forward',{seconds:60})">快进 1m</button>
      <button class="sec" onclick="ctrl('prev_channel')">上一台</button>
      <button class="sec" onclick="ctrl('next_channel')">下一台</button>
      <button class="sec" onclick="ctrl('prev_episode')">上一集</button>
      <button class="sec" onclick="ctrl('next_episode')">下一集</button>
      <button class="sec" onclick="ctrl('volume_down')">音量 -</button>
      <button class="sec" onclick="ctrl('volume_up')">音量 +</button>
      <button class="sec" onclick="ctrl('open_cast')">手机投屏</button>
      <button class="sec" onclick="ctrl('home')">回主页</button>
    </div>
  </div>

  <div class="card">
    <h2>一键导入 TVBox 聚合配置（自动提取直播源 + 点播站）</h2>
    <div class="row">
      <input id="tvboxUrl" placeholder="粘贴标准 TVBox JSON 接口地址，如 https://.../tvbox.json" />
      <button onclick="importTvBox()">一键导入</button>
    </div>
  </div>

  <div class="card">
    <h2>小爱音箱（HomeCortex 云端大脑）与设备设置</h2>
    <label>盒子名称（供小爱语音识别）</label>
    <input id="deviceName" placeholder="客厅电视" />
    <label>DLNA 手机投屏显示名称</label>
    <input id="dlnaName" placeholder="HomeCortex 客厅电视" />
    <label>HomeCortex 云端 WSS 地址（复用小爱音箱同一个 /realtime/v1/... 地址）</label>
    <input id="cloudWssUrl" placeholder="wss://your-domain.example.com:8443/realtime/v1/你的TOKEN" />
    <label>Bearer Token（若地址末尾已带 TOKEN 可留空）</label>
    <input id="cloudToken" placeholder="可选" />
  </div>

  <div class="card">
    <h2>IPTV 电视直播源（每行一个 M3U / TXT 订阅地址）</h2>
    <textarea id="liveUrls" placeholder="https://example.com/iptv.m3u&#10;https://example.com/live.txt"></textarea>
    <div class="row" style="margin-top:8px">
      <button class="sec" onclick="refreshLive()">立即刷新直播频道</button>
    </div>
  </div>

  <div class="card">
    <h2>电影 / 电视剧 / 动画片点播源 & 网盘/NAS（JSON 数组）</h2>
    <div class="sub">支持 type: <code>cms_json</code>、<code>cms_xml</code>、<code>alist</code>、<code>emby</code>、<code>jellyfin</code>、<code>webdav</code></div>
    <textarea id="vodSources" style="min-height:150px"></textarea>
    <div class="row" style="margin-top:10px">
      <button onclick="saveConfig()">保存全部配置</button>
    </div>
  </div>

  <div class="toast" id="toast"></div>
<script>
let currentCfg = {};
function toast(msg){const t=document.getElementById('toast');t.textContent=msg;t.style.display='block';setTimeout(()=>t.style.display='none',2800);}
async function load(){
  const [s, c] = await Promise.all([fetch('/api/status').then(r=>r.json()), fetch('/api/config').then(r=>r.json())]);
  currentCfg = c;
  const badge = s.cloud_connected ? '<span class="badge ok">小爱大脑已连接</span>' : '<span class="badge off">'+s.cloud_status+'</span>';
  const playing = s.state && s.state.title ? (' · 当前：' + s.state.title) : '';
  document.getElementById('statusLine').innerHTML = badge + ' · 直播频道 ' + s.channels_count + ' 个 · 点播源 ' + s.vod_sources_count + ' 个' + playing;
  document.getElementById('deviceName').value = c.device_name || '客厅电视';
  document.getElementById('dlnaName').value = c.dlna_name || 'HomeCortex 客厅电视';
  document.getElementById('cloudWssUrl').value = c.cloud_wss_url || '';
  document.getElementById('cloudToken').value = c.cloud_token || '';
  document.getElementById('liveUrls').value = (c.live_source_urls || []).join('\n');
  document.getElementById('vodSources').value = JSON.stringify(c.vod_sources || [], null, 2);
}
async function saveConfig(){
  let vods = [];
  try{ vods = JSON.parse(document.getElementById('vodSources').value || '[]'); }catch(e){ toast('点播源 JSON 格式有误'); return; }
  const payload = Object.assign({}, currentCfg, {
    device_name: document.getElementById('deviceName').value.trim() || '客厅电视',
    dlna_name: document.getElementById('dlnaName').value.trim() || 'HomeCortex 客厅电视',
    cloud_wss_url: document.getElementById('cloudWssUrl').value.trim(),
    cloud_token: document.getElementById('cloudToken').value.trim(),
    live_source_urls: document.getElementById('liveUrls').value.split('\n').map(x=>x.trim()).filter(Boolean),
    vod_sources: vods
  });
  const r = await fetch('/api/config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)}).then(x=>x.json());
  toast(r.message || '已保存');
  setTimeout(load, 800);
}
async function importTvBox(){
  const u = document.getElementById('tvboxUrl').value.trim();
  if(!u){toast('请先填入地址');return;}
  toast('正在解析导入...');
  const r = await fetch('/api/import_tvbox',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({url:u})}).then(x=>x.json());
  toast(r.message || '完成');
  load();
}
async function refreshLive(){
  toast('正在刷新直播源...');
  const r = await fetch('/api/refresh',{method:'POST'}).then(x=>x.json());
  toast(r.message || '已刷新');
  load();
}
async function quickRpc(cmd){
  const q = document.getElementById('quickPlay').value.trim();
  if(!q){toast('请先输入内容');return;}
  const r = await fetch('/api/rpc',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({cmd,params:{query:q}})}).then(x=>x.json());
  toast(r.message || (r.ok ? '已执行' : '失败'));
  setTimeout(load, 800);
}
async function ctrl(action, extra){
  const params = Object.assign({action}, extra || {});
  const r = await fetch('/api/rpc',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({cmd:'control',params})}).then(x=>x.json());
  toast(r.message || '已执行');
  setTimeout(load, 500);
}
load();
</script>
</body>
</html>"""
    }
}
