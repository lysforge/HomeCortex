package com.homecortex.tv.agent

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.Service
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.net.ConnectivityManager
import android.net.wifi.WifiManager
import android.os.Build
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.os.PowerManager
import android.util.Log
import com.homecortex.tv.HomeCortexApp
import com.homecortex.tv.R
import com.homecortex.tv.cast.DlnaRendererServer
import com.homecortex.tv.data.ConfigStore
import com.homecortex.tv.model.TvConfig
import com.homecortex.tv.net.WebConsoleServer
import com.homecortex.tv.player.PlayRequest
import com.homecortex.tv.player.PlayerBus
import com.homecortex.tv.ui.CastActivity
import com.homecortex.tv.ui.MainActivity
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import org.json.JSONObject
import java.util.concurrent.atomic.AtomicBoolean

class CloudAgentService : Service() {
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private val mainHandler = Handler(Looper.getMainLooper())
    private val destroyed = AtomicBoolean(false)

    private var dlnaServer: DlnaRendererServer? = null
    private var webServer: WebConsoleServer? = null

    private val wsLock = Any()

    @Volatile
    private var activeWs: WebSocket? = null

    @Volatile
    private var reconnectDelayMs = 2000L

    private var wakeLock: PowerManager.WakeLock? = null
    private var wifiLock: WifiManager.WifiLock? = null
    private var systemReceiver: BroadcastReceiver? = null

    override fun onCreate() {
        super.onCreate()
        startForegroundCompat()
        acquirePartialWakeLock()
        acquireWifiLock()
        registerSystemReceivers()

        dlnaServer = DlnaRendererServer(
            context = this,
            onCastPlay = { url, title ->
                PlayerBus.launchPlayback(
                    this,
                    PlayRequest(
                        mode = "cast",
                        title = title,
                        url = url,
                        voiceBanner = "手机投屏：$title"
                    )
                )
            },
            onCastPause = { mainHandler.post { PlayerBus.activePlayer?.pausePlayback() } },
            onCastResume = { mainHandler.post { PlayerBus.activePlayer?.resumePlayback() } },
            onCastStop = { mainHandler.post { PlayerBus.activePlayer?.stopPlayback() } },
            onCastSeekSec = { sec -> mainHandler.post { PlayerBus.activePlayer?.seekToSeconds(sec) } },
            onCastVolume = { vol -> PlayerBus.setVolumePercent(this, vol) },
            onCastMute = { mute -> PlayerBus.setMute(this, mute) }
        ).also { it.start() }

        val port = HomeCortexApp.instance.configStore.load().webPort
        webServer = WebConsoleServer(
            port = port,
            dlna = dlnaServer!!,
            onConfigUpdated = {
                scope.launch {
                    HomeCortexApp.instance.liveManager.refresh()
                    PlayerBus.updateState { it }
                    reconnectCloudNow()
                }
            },
            onExecuteRpc = { cmd, params, speaker -> executeRpc(cmd, params, speaker) }
        ).also {
            try {
                it.start()
                Log.i("CloudAgent", "WebConsoleServer started on :$port")
            } catch (e: Exception) {
                Log.e("CloudAgent", "WebConsoleServer start failed: ${e.message}")
            }
        }

        scope.launch {
            PlayerBus.updateState { it.copy(volume = PlayerBus.getVolumePercent(this@CloudAgentService)) }
            connectCloudLoop()
        }

        scope.launch {
            HomeCortexApp.instance.liveManager.refresh()
            PlayerBus.updateState { it }
        }

        scope.launch {
            HomeCortexApp.instance.vodManager.ensureProbed()
        }

        scope.launch {
            while (!destroyed.get()) {
                delay(20_000)
                val ws = synchronized(wsLock) { activeWs }
                if (ws != null && HomeCortexApp.instance.cloudConnected) {
                    val ping = JSONObject().apply {
                        put("type", "ping")
                        put("state", HomeCortexApp.instance.playbackState.toJson())
                    }
                    val ok = try {
                        ws.send(ping.toString())
                    } catch (_: Exception) {
                        false
                    }
                    if (!ok) {
                        Log.w("CloudAgent", "Ping send failed; forcing cloud reconnect")
                        reconnectCloudNow()
                    }
                }
            }
        }

        instance = this
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (intent?.action == ACTION_RECONNECT) {
            scope.launch { reconnectCloudNow() }
        }
        return START_STICKY
    }

    override fun onDestroy() {
        destroyed.set(true)
        instance = null
        try {
            systemReceiver?.let { unregisterReceiver(it) }
        } catch (_: Exception) {
        }
        systemReceiver = null
        try {
            synchronized(wsLock) {
                activeWs?.close(1000, "service_stop")
                activeWs = null
            }
        } catch (_: Exception) {
        }
        try {
            webServer?.stop()
        } catch (_: Exception) {
        }
        try {
            dlnaServer?.stop()
        } catch (_: Exception) {
        }
        try {
            wifiLock?.takeIf { it.isHeld }?.release()
        } catch (_: Exception) {
        }
        try {
            wakeLock?.takeIf { it.isHeld }?.release()
        } catch (_: Exception) {
        }
        scope.cancel()
        super.onDestroy()
    }

    override fun onBind(intent: Intent?): IBinder? = null

    private fun startForegroundCompat() {
        val channelId = "homecortex_tv_agent"
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            val nm = getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
            val ch = NotificationChannel(channelId, "HomeCortex TV 服务", NotificationManager.IMPORTANCE_LOW)
            nm.createNotificationChannel(ch)
        }
        val builder = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            Notification.Builder(this, channelId)
        } else {
            @Suppress("DEPRECATION")
            Notification.Builder(this)
        }
        val notif = builder
            .setContentTitle("客厅电视服务")
            .setContentText("语音控制与手机投屏已就绪")
            .setSmallIcon(R.drawable.ic_launcher_tv)
            .build()
        startForeground(101, notif)
    }

    private fun acquirePartialWakeLock() {
        try {
            val pm = getSystemService(Context.POWER_SERVICE) as PowerManager
            wakeLock = pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "HomeCortexTV::AgentLock").apply {
                setReferenceCounted(false)
                acquire()
            }
        } catch (_: Exception) {
        }
    }

    @Suppress("DEPRECATION")
    private fun acquireWifiLock() {
        try {
            val wm = applicationContext.getSystemService(Context.WIFI_SERVICE) as WifiManager
            wifiLock = wm.createWifiLock(WifiManager.WIFI_MODE_FULL_HIGH_PERF, "HomeCortexTV::WifiLock").apply {
                setReferenceCounted(false)
                acquire()
            }
        } catch (_: Exception) {
        }
    }

    @Suppress("DEPRECATION")
    private fun isNetworkConnected(): Boolean {
        return try {
            val cm = getSystemService(Context.CONNECTIVITY_SERVICE) as? ConnectivityManager ?: return true
            val info = cm.activeNetworkInfo
            info != null && info.isConnected
        } catch (_: Exception) {
            true
        }
    }

    @Suppress("DEPRECATION")
    private fun registerSystemReceivers() {
        val receiver = object : BroadcastReceiver() {
            override fun onReceive(context: Context?, intent: Intent?) {
                if (destroyed.get()) return
                when (intent?.action) {
                    Intent.ACTION_SCREEN_ON -> {
                        Log.i("CloudAgent", "ACTION_SCREEN_ON -> verifying cloud & VOD health")
                        scope.launch {
                            val app = HomeCortexApp.instance
                            if (!app.cloudConnected || synchronized(wsLock) { activeWs == null }) {
                                reconnectCloudNow()
                            }
                            if (app.vodManager.getAliveSources().isEmpty()) {
                                app.vodManager.invalidateProbe()
                                app.vodManager.ensureProbed(force = true)
                            }
                        }
                    }
                    ConnectivityManager.CONNECTIVITY_ACTION -> {
                        if (!isNetworkConnected()) return
                        Log.i("CloudAgent", "Network connected -> verifying cloud & source pools")
                        scope.launch {
                            val app = HomeCortexApp.instance
                            if (!app.cloudConnected || synchronized(wsLock) { activeWs == null }) {
                                reconnectCloudNow()
                            }
                            if (app.vodManager.getAliveSources().isEmpty()) {
                                app.vodManager.invalidateProbe()
                                app.vodManager.ensureProbed(force = true)
                            }
                            if (app.liveManager.channels.isEmpty()) {
                                app.liveManager.refresh()
                                PlayerBus.updateState { it }
                            }
                        }
                    }
                }
            }
        }
        val filter = IntentFilter().apply {
            addAction(Intent.ACTION_SCREEN_ON)
            addAction(ConnectivityManager.CONNECTIVITY_ACTION)
        }
        try {
            registerReceiver(receiver, filter)
            systemReceiver = receiver
        } catch (e: Exception) {
            Log.w("CloudAgent", "registerSystemReceivers failed: ${e.message}")
        }
    }

    fun reconnectCloudNow() {
        val prev = synchronized(wsLock) {
            val old = activeWs
            activeWs = null
            HomeCortexApp.instance.cloudConnected = false
            reconnectDelayMs = 1500L
            old
        }
        try {
            prev?.cancel()
        } catch (_: Exception) {
        }
        openCloudWebSocket()
    }

    private suspend fun connectCloudLoop() {
        while (!destroyed.get()) {
            val cfg = HomeCortexApp.instance.configStore.load()
            if (cfg.cloudWssUrl.isBlank()) {
                HomeCortexApp.instance.cloudConnected = false
                HomeCortexApp.instance.cloudStatusText = "未配置云端大脑（可手机打开 :${cfg.webPort} 配置）"
                HomeCortexApp.instance.notifyStateChanged()
                delay(5000)
                continue
            }
            val needConnect = synchronized(wsLock) { activeWs == null }
            if (needConnect) {
                openCloudWebSocket()
            }
            delay(reconnectDelayMs)
        }
    }

    private fun openCloudWebSocket() {
        val app = HomeCortexApp.instance
        val cfg = app.configStore.load()
        val url = cfg.cloudWssUrl.trim()
        if (url.isEmpty()) return

        val safeDeviceId = cfg.deviceId.replace(Regex("[^\\x20-\\x7E]"), "").ifBlank { "we60c2-tv" }
        val req = try {
            Request.Builder()
                .url(url)
                .header("Device-Type", "tvbox")
                .header("Device-Id", safeDeviceId)
                .apply {
                    val tok = cfg.cloudToken.replace(Regex("[^\\x20-\\x7E]"), "")
                    if (tok.isNotBlank()) header("Authorization", "Bearer $tok")
                }
                .build()
        } catch (e: Exception) {
            app.cloudConnected = false
            app.cloudStatusText = "云端地址格式错误：${e.message?.take(30)}"
            app.notifyStateChanged()
            return
        }

        val prevToCancel = synchronized(wsLock) {
            val prev = activeWs
            app.cloudStatusText = "正在连接云端大脑..."
            val ws = app.httpClient.newWebSocket(req, object : WebSocketListener() {
                override fun onOpen(webSocket: WebSocket, response: Response) {
                    val isCurrent = synchronized(wsLock) {
                        if (activeWs !== webSocket) {
                            false
                        } else {
                            reconnectDelayMs = 2000L
                            app.cloudConnected = true
                            app.cloudStatusText = "小爱云端大脑已连接"
                            true
                        }
                    }
                    if (!isCurrent) {
                        try {
                            webSocket.close(1000, "superseded")
                        } catch (_: Exception) {
                        }
                        return
                    }
                    app.notifyStateChanged()

                    val ip = ConfigStore.getLocalIpAddress()
                    val hello = JSONObject().apply {
                        put("type", "hello")
                        put("role", "tvbox")
                        put("device_id", cfg.deviceId)
                        put("name", cfg.deviceName)
                        put("model", Build.MODEL ?: "we60c2")
                        put("version", "2.1.0")
                        put("local_url", "http://$ip:${cfg.webPort}")
                        put("state", app.playbackState.toJson())
                    }
                    webSocket.send(hello.toString())
                    Log.i("CloudAgent", "Connected to HomeCortex Brain: $url")
                }

                override fun onMessage(webSocket: WebSocket, text: String) {
                    val isCurrent = synchronized(wsLock) { activeWs === webSocket }
                    if (!isCurrent) return
                    try {
                        val msg = JSONObject(text)
                        val type = msg.optString("type")
                        if (type == "tv_cmd") {
                            val reqId = msg.optString("req_id")
                            val cmd = msg.optString("cmd")
                            val params = msg.optJSONObject("params") ?: JSONObject()
                            val speaker = msg.optString("speaker", "")
                            scope.launch {
                                val res = executeRpc(cmd, params, speaker)
                                res.put("type", "tv_result")
                                res.put("req_id", reqId)
                                res.put("state", app.playbackState.toJson())
                                webSocket.send(res.toString())
                            }
                        }
                    } catch (e: Exception) {
                        Log.w("CloudAgent", "Handle WS message error: ${e.message}")
                    }
                }

                override fun onClosing(webSocket: WebSocket, code: Int, reason: String) {
                    try {
                        webSocket.close(1000, null)
                    } catch (_: Exception) {
                    }
                    val changed = synchronized(wsLock) {
                        if (activeWs === webSocket) {
                            activeWs = null
                            app.cloudConnected = false
                            app.cloudStatusText = "云端连接正在重连..."
                            reconnectDelayMs = 1500L
                            true
                        } else {
                            false
                        }
                    }
                    if (changed) {
                        app.notifyStateChanged()
                        Log.i("CloudAgent", "Cloud WS closing ($code $reason); scheduled fast reconnect")
                    }
                }

                override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
                    val changed = synchronized(wsLock) {
                        if (activeWs === webSocket) {
                            activeWs = null
                            app.cloudConnected = false
                            app.cloudStatusText = "云端重连中 (${t.message?.take(36) ?: "网络异常"})"
                            reconnectDelayMs = (reconnectDelayMs * 2).coerceAtMost(15_000L)
                            true
                        } else {
                            false
                        }
                    }
                    if (changed) {
                        app.notifyStateChanged()
                        Log.w("CloudAgent", "Cloud WS failure: ${t.message}")
                    }
                }

                override fun onClosed(webSocket: WebSocket, code: Int, reason: String) {
                    val changed = synchronized(wsLock) {
                        if (activeWs === webSocket) {
                            activeWs = null
                            app.cloudConnected = false
                            app.cloudStatusText = "云端连接已断开，等待重连"
                            reconnectDelayMs = 2000L
                            true
                        } else {
                            false
                        }
                    }
                    if (changed) {
                        app.notifyStateChanged()
                    }
                }
            })
            activeWs = ws
            prev
        }
        try {
            prevToCancel?.cancel()
        } catch (_: Exception) {
        }
        app.notifyStateChanged()
    }

    suspend fun executeRpc(cmd: String, params: JSONObject, speaker: String): JSONObject {
        val app = HomeCortexApp.instance
        val who = if (speaker.isNotBlank()) "$speaker · " else ""
        return when (cmd) {
            "play_live" -> {
                val query = params.optString("query", "").trim()
                val channels = app.liveManager.channels
                if (channels.isEmpty()) {
                    return okJson(false, "还没有配置电视直播源，请用手机打开 http://${ConfigStore.getLocalIpAddress()}:${app.configStore.load().webPort} 添加直播源。")
                }
                val ch = if (query.isBlank()) channels.first() else app.liveManager.findChannel(query)
                if (ch == null) {
                    okJson(false, "在当前直播源里没有找到「$query」，目前共有 ${channels.size} 个频道。")
                } else {
                    val idx = channels.indexOf(ch).coerceAtLeast(0)
                    PlayerBus.launchPlayback(
                        this,
                        PlayRequest(
                            mode = "live",
                            title = ch.name,
                            url = ch.urls.first(),
                            headers = ch.headers,
                            liveChannels = channels,
                            liveIndex = idx,
                            voiceBanner = "${who}切换直播：${ch.name}"
                        )
                    )
                    okJson(true, "已为你把客厅电视切换到${ch.name}。")
                }
            }

            "play_vod" -> {
                val query = params.optString("query", "").trim()
                val reqEp = params.optInt("episode", 0)
                val hint = params.optString("category_hint", "any")
                if (query.isEmpty()) return okJson(false, "请告诉我要在电视上播放哪部电影、电视剧或动画片。")

                val cfg = app.configStore.load()
                if (cfg.vodSources.isEmpty()) {
                    return okJson(false, "还没有配置影视点播源，请用手机打开 http://${ConfigStore.getLocalIpAddress()}:${cfg.webPort} 导入 TVBox 或网盘片源。")
                }
                val items = app.vodManager.searchFastForVoice(query, categoryHint = hint)
                val best = items.firstOrNull { it.allEpisodes().isNotEmpty() }
                if (best == null) {
                    okJson(false, "在已配置的影视源里没有找到可播放的《$query》，要不要换个片名试试？")
                } else {
                    val hist = app.configStore.findHistory("${best.sourceName}:${best.title}", best.title)
                    val preferredLine = hist?.lineKey?.takeIf { it.isNotBlank() && best.playGroups[it]?.isNotEmpty() == true }
                    val eps = if (preferredLine != null) best.playGroups[preferredLine]!! else best.allEpisodes()
                    val finishedLast = hist != null && hist.durationMs > 60_000L && hist.positionMs >= hist.durationMs - 10_000L
                    val epIndex = when {
                        reqEp > 0 -> (reqEp - 1).coerceIn(0, eps.lastIndex)
                        hist != null -> {
                            val raw = hist.episodeIndex.coerceIn(0, eps.lastIndex)
                            if (finishedLast && raw + 1 < eps.size) raw + 1 else raw
                        }
                        else -> 0
                    }
                    val ep = eps[epIndex]
                    val startMs = if (reqEp <= 0 && hist != null && hist.episodeIndex == epIndex && !finishedLast) hist.positionMs else 0L
                    PlayerBus.launchPlayback(
                        this,
                        PlayRequest(
                            mode = "vod",
                            title = best.title,
                            url = ep.url,
                            headers = best.headers,
                            vodItem = best,
                            vodEpisodes = eps,
                            episodeIndex = epIndex,
                            startPositionMs = startMs,
                            voiceBanner = "${who}正在播放：${best.title} ${ep.name}"
                        )
                    )
                    val epDesc = if (eps.size > 1) "（${ep.name}）" else ""
                    okJson(true, "已为你播放《${best.title}》$epDesc。")
                }
            }

            "play_url" -> {
                val url = params.optString("query", "").ifBlank { params.optString("url", "") }.trim()
                val title = params.optString("title", "语音推送视频").ifBlank { "语音推送视频" }
                if (!url.startsWith("http://", true) && !url.startsWith("https://", true) &&
                    !url.startsWith("rtsp://", true) && !url.startsWith("rtmp://", true)
                ) {
                    return okJson(false, "视频链接格式无效：$url")
                }
                PlayerBus.launchPlayback(
                    this,
                    PlayRequest(
                        mode = "url",
                        title = title,
                        url = url,
                        voiceBanner = "${who}推送播放：$title"
                    )
                )
                okJson(true, "已开始在电视上播放 $title。")
            }

            "control" -> executeControlAction(params, who)

            "get_config" -> {
                val cfg = app.configStore.load()
                val ip = ConfigStore.getLocalIpAddress()
                JSONObject().apply {
                    put("ok", true)
                    put("config", cfg.toJson())
                    put("local_ip", ip)
                    put("channels_count", app.liveManager.channels.size)
                    put("vod_sources_count", cfg.vodSources.size)
                    put("state", app.playbackState.toJson())
                }
            }

            "save_config" -> {
                val cfgObj = params.optJSONObject("config") ?: params
                val prev = app.configStore.load()
                val incoming = TvConfig.fromJson(cfgObj)
                // Preserve active cloud WSS URL/token if omitted so remote saves never drop the cloud tunnel
                val merged = incoming.copy(
                    cloudWssUrl = incoming.cloudWssUrl.ifBlank { prev.cloudWssUrl },
                    cloudToken = incoming.cloudToken.ifBlank { prev.cloudToken }
                )
                app.configStore.save(merged)
                app.vodManager.invalidateProbe()
                scope.launch { app.vodManager.ensureProbed(force = true) }
                val cnt = app.liveManager.refresh()
                PlayerBus.updateState { it }
                JSONObject().apply {
                    put("ok", true)
                    put("message", "配置已同步到电视盒子，共加载 $cnt 个直播频道、${merged.vodSources.size} 个点播源。")
                    put("config", merged.toJson())
                    put("channels_count", cnt)
                    put("vod_sources_count", merged.vodSources.size)
                }
            }

            "import_tvbox" -> {
                val url = params.optString("url", "").trim()
                if (url.isEmpty()) {
                    okJson(false, "请填写 TVBox 配置 JSON 地址。")
                } else {
                    val res = app.vodManager.importTvBoxConfig(url)
                    val cfg = app.configStore.load()
                    val mergedLives = (cfg.liveSourceUrls + res.liveUrls).distinct()
                    val existingUrls = cfg.vodSources.map { it.baseUrl }.toSet()
                    val mergedVods = cfg.vodSources + res.vodSources.filterNot { it.baseUrl in existingUrls }
                    val mergedTvbox = (cfg.tvboxConfigUrls + url).distinct()
                    val updated = cfg.copy(
                        liveSourceUrls = mergedLives,
                        tvboxConfigUrls = mergedTvbox,
                        vodSources = mergedVods
                    )
                    app.configStore.save(updated)
                    app.vodManager.invalidateProbe()
                    scope.launch { app.vodManager.ensureProbed(force = true) }
                    val cnt = app.liveManager.refresh()
                    PlayerBus.updateState { it }
                    JSONObject().apply {
                        put("ok", true)
                        put("imported_live_sources", res.liveUrls.size)
                        put("imported_vod_sources", res.vodSources.size)
                        put("channels_count", cnt)
                        put("config", updated.toJson())
                        put("message", "导入完成：新增 ${res.liveUrls.size} 个直播源、${res.vodSources.size} 个点播站，共解析 $cnt 个频道。")
                    }
                }
            }

            "refresh_live" -> {
                val cnt = app.liveManager.refresh()
                PlayerBus.updateState { it }
                JSONObject().apply {
                    put("ok", true)
                    put("channels_count", cnt)
                    put("message", "已刷新直播源，当前共 $cnt 个频道。")
                }
            }

            "list_channels" -> {
                val group = params.optString("group", "").trim()
                val list = app.liveManager.channelsByGroup(group)
                val arr = org.json.JSONArray()
                list.take(300).forEach { arr.put(it.toJson()) }
                JSONObject().apply {
                    put("ok", true)
                    put("groups", org.json.JSONArray(app.liveManager.groups()))
                    put("channels", arr)
                    put("total", list.size)
                }
            }

            "search_vod" -> {
                val q = params.optString("query", "").trim()
                val hint = params.optString("category_hint", "any")
                val items = if (q.isBlank()) app.vodManager.browseLatest() else app.vodManager.search(q, hint)
                val arr = org.json.JSONArray()
                items.take(40).forEach { arr.put(it.toSummaryJson()) }
                JSONObject().apply {
                    put("ok", true)
                    put("items", arr)
                    put("total", items.size)
                }
            }

            else -> okJson(false, "不支持的电视控制指令：$cmd")
        }
    }

    private fun executeControlAction(params: JSONObject, who: String): JSONObject {
        val action = params.optString("action", "").trim()
        val player = PlayerBus.activePlayer
        return when (action) {
            "pause" -> {
                if (player != null) {
                    mainHandler.post {
                        player.pausePlayback()
                        player.showVoiceToast("${who}已暂停")
                    }
                } else {
                    runRootKeyEvent(127) // KEYCODE_MEDIA_PAUSE
                }
                okJson(true, "已暂停电视播放。")
            }
            "resume" -> {
                if (player != null) {
                    mainHandler.post {
                        player.resumePlayback()
                        player.showVoiceToast("${who}继续播放")
                    }
                } else {
                    runRootKeyEvent(126) // KEYCODE_MEDIA_PLAY
                }
                okJson(true, "已继续播放。")
            }
            "stop" -> {
                mainHandler.post { player?.stopPlayback() }
                okJson(true, "已停止电视播放。")
            }
            "seek_forward" -> {
                val sec = params.optLong("seconds", 30L).coerceIn(5L, 3600L)
                if (player == null) return okJson(false, "当前没有在播放视频。")
                mainHandler.post {
                    player.seekBySeconds(sec)
                    player.showVoiceToast("${who}快进 ${formatDelta(sec)}")
                }
                okJson(true, "已快进${formatDelta(sec)}。")
            }
            "seek_backward" -> {
                val sec = params.optLong("seconds", 30L).coerceIn(5L, 3600L)
                if (player == null) return okJson(false, "当前没有在播放视频。")
                mainHandler.post {
                    player.seekBySeconds(-sec)
                    player.showVoiceToast("${who}快退 ${formatDelta(sec)}")
                }
                okJson(true, "已快退${formatDelta(sec)}。")
            }
            "next_episode" -> {
                if (player == null) return okJson(false, "当前没有在播放剧集。")
                var msg: String? = null
                val latch = java.util.concurrent.CountDownLatch(1)
                mainHandler.post {
                    msg = player.switchEpisode(1)
                    latch.countDown()
                }
                latch.await(2, java.util.concurrent.TimeUnit.SECONDS)
                okJson(msg != null, msg ?: "已经是最后一集了。")
            }
            "prev_episode" -> {
                if (player == null) return okJson(false, "当前没有在播放剧集。")
                var msg: String? = null
                val latch = java.util.concurrent.CountDownLatch(1)
                mainHandler.post {
                    msg = player.switchEpisode(-1)
                    latch.countDown()
                }
                latch.await(2, java.util.concurrent.TimeUnit.SECONDS)
                okJson(msg != null, msg ?: "已经是第一集了。")
            }
            "next_channel" -> {
                if (player == null) return okJson(false, "当前没有在看电视直播。")
                var msg: String? = null
                val latch = java.util.concurrent.CountDownLatch(1)
                mainHandler.post {
                    msg = player.switchChannel(1)
                    latch.countDown()
                }
                latch.await(2, java.util.concurrent.TimeUnit.SECONDS)
                okJson(msg != null, msg ?: "没有更多频道了。")
            }
            "prev_channel" -> {
                if (player == null) return okJson(false, "当前没有在看电视直播。")
                var msg: String? = null
                val latch = java.util.concurrent.CountDownLatch(1)
                mainHandler.post {
                    msg = player.switchChannel(-1)
                    latch.countDown()
                }
                latch.await(2, java.util.concurrent.TimeUnit.SECONDS)
                okJson(msg != null, msg ?: "没有上一个频道了。")
            }
            "volume_up" -> {
                val v = PlayerBus.adjustVolume(this, 15)
                mainHandler.post { player?.showVoiceToast("${who}电视音量 $v%") }
                okJson(true, "已把电视音量调大到 $v%。")
            }
            "volume_down" -> {
                val v = PlayerBus.adjustVolume(this, -15)
                mainHandler.post { player?.showVoiceToast("${who}电视音量 $v%") }
                okJson(true, "已把电视音量调小到 $v%。")
            }
            "set_volume" -> {
                val target = params.optInt("volume", 50)
                val v = PlayerBus.setVolumePercent(this, target)
                mainHandler.post { player?.showVoiceToast("${who}电视音量 $v%") }
                okJson(true, "已把电视音量设置为 $v%。")
            }
            "mute" -> {
                PlayerBus.setMute(this, true)
                mainHandler.post { player?.showVoiceToast("${who}已静音") }
                okJson(true, "已将电视静音。")
            }
            "home" -> {
                mainHandler.post {
                    player?.stopPlayback()
                    val intent = Intent(this, MainActivity::class.java).apply {
                        addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TOP)
                    }
                    startActivity(intent)
                }
                okJson(true, "已返回电视主页。")
            }
            "back" -> {
                runRootKeyEvent(4) // KEYCODE_BACK
                okJson(true, "已返回上一页。")
            }
            "open_cast" -> {
                mainHandler.post {
                    val intent = Intent(this, CastActivity::class.java).apply {
                        addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
                    }
                    startActivity(intent)
                }
                val dlnaName = HomeCortexApp.instance.configStore.load().dlnaName.ifBlank { "客厅电视" }
                okJson(true, "已打开手机投屏页面，手机投屏或苹果屏幕镜像选择「$dlnaName」即可。")
            }
            "open_app" -> {
                val appName = params.optString("app_name", "").trim()
                val q = appName.lowercase()
                when {
                    q.contains("投屏") || q.contains("镜像") || q.contains("airplay") -> {
                        mainHandler.post {
                            startActivity(Intent(this, CastActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
                        }
                        okJson(true, "已打开手机投屏。")
                    }
                    q.contains("电影") || q.contains("剧") || q.contains("动画") || q.contains("少儿") -> {
                        val (cat, title) = when {
                            q.contains("动画") || q.contains("少儿") -> "kids" to "动画片"
                            q.contains("剧") -> "tv" to "电视剧"
                            else -> "movie" to "电影"
                        }
                        mainHandler.post {
                            startActivity(
                                Intent(this, com.homecortex.tv.ui.VodActivity::class.java)
                                    .putExtra("category", cat)
                                    .putExtra("title", title)
                                    .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
                            )
                        }
                        okJson(true, "已打开$title。")
                    }
                    q.contains("直播") || q.contains("央视") || q.contains("电视") -> {
                        PlayerBus.launchLiveDirect(this)
                        okJson(true, "已打开电视直播。")
                    }
                    q.contains("设置") -> {
                        mainHandler.post {
                            startActivity(Intent(this, com.homecortex.tv.ui.SettingsActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
                        }
                        okJson(true, "已打开系统设置。")
                    }
                    else -> okJson(false, "系统已内置电视直播、电影动画和手机投屏功能。")
                }
            }
            "screen_off" -> {
                mainHandler.post { player?.pausePlayback() }
                runRootKeyEvent(223) // KEYCODE_SLEEP
                okJson(true, "已让电视盒子息屏待机。")
            }
            "screen_on" -> {
                PlayerBus.wakeScreenNow(this)
                runRootKeyEvent(224) // KEYCODE_WAKEUP
                okJson(true, "已唤醒电视盒子。")
            }
            "status" -> {
                val st = HomeCortexApp.instance.playbackState
                val desc = when {
                    st.playing && st.title.isNotBlank() ->
                        "电视正在播放「${st.title}」${if (st.episode.isNotBlank()) " ${st.episode}" else ""}，音量 ${st.volume}%。"
                    st.mode != "home" && st.title.isNotBlank() ->
                        "电视当前暂停在「${st.title}」${if (st.episode.isNotBlank()) " ${st.episode}" else ""}，音量 ${st.volume}%。"
                    else ->
                        "电视当前在主页待机，已配置 ${st.channelsCount} 个直播频道和 ${st.vodSourcesCount} 个点播源，音量 ${st.volume}%。"
                }
                okJson(true, desc)
            }
            else -> okJson(false, "暂不支持遥控动作：$action")
        }
    }

    private fun runRootKeyEvent(keyCode: Int) {
        scope.launch {
            try {
                Runtime.getRuntime().exec(arrayOf("su", "0", "input", "keyevent", keyCode.toString())).waitFor()
            } catch (_: Exception) {
            }
        }
    }

    private fun formatDelta(sec: Long): String {
        val m = sec / 60
        val s = sec % 60
        return when {
            m > 0 && s > 0 -> "${m}分${s}秒"
            m > 0 -> "${m}分钟"
            else -> "${s}秒"
        }
    }

    private fun okJson(ok: Boolean, msg: String): JSONObject =
        JSONObject().put("ok", ok).put("message", msg)

    companion object {
        const val ACTION_RECONNECT = "com.homecortex.tv.ACTION_RECONNECT"

        @Volatile
        var instance: CloudAgentService? = null
            private set

        fun ensureStarted(context: Context) {
            val intent = Intent(context, CloudAgentService::class.java)
            try {
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                    context.startForegroundService(intent)
                } else {
                    context.startService(intent)
                }
            } catch (_: Exception) {
            }
        }
    }
}
