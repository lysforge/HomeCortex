package com.homecortex.tv.ui

import android.content.Intent
import android.graphics.Color
import android.graphics.Typeface
import android.graphics.drawable.GradientDrawable
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.text.TextUtils
import android.util.Log
import android.util.TypedValue
import android.view.Gravity
import android.view.KeyEvent
import android.view.View
import android.view.ViewGroup
import android.view.WindowManager
import android.widget.FrameLayout
import android.widget.LinearLayout
import android.widget.ProgressBar
import android.widget.TextView
import androidx.appcompat.app.AppCompatActivity
import androidx.recyclerview.widget.LinearLayoutManager
import androidx.recyclerview.widget.RecyclerView
import com.google.android.exoplayer2.C
import com.google.android.exoplayer2.DefaultLoadControl
import com.google.android.exoplayer2.DefaultRenderersFactory
import com.google.android.exoplayer2.ExoPlayer
import com.google.android.exoplayer2.MediaItem
import com.google.android.exoplayer2.PlaybackException
import com.google.android.exoplayer2.Player
import com.google.android.exoplayer2.audio.AudioAttributes
import com.google.android.exoplayer2.ext.okhttp.OkHttpDataSource
import com.google.android.exoplayer2.source.DefaultMediaSourceFactory
import com.google.android.exoplayer2.source.hls.HlsMediaSource
import com.google.android.exoplayer2.ui.StyledPlayerView
import com.homecortex.tv.HomeCortexApp
import com.homecortex.tv.R
import com.homecortex.tv.model.Episode
import com.homecortex.tv.model.LiveChannel
import com.homecortex.tv.model.PlayHistoryItem
import com.homecortex.tv.model.VodItem
import com.homecortex.tv.player.ActivePlayerControl
import com.homecortex.tv.player.PlayRequest
import com.homecortex.tv.player.PlayerBus

/**
 * Full-screen TV Player inspired by FongMi/TV and MyTV-Android:
 * - Instant fullscreen Live TV with translucent left-side 2-column Group + Channel drawer while video plays live.
 * - Sleek left-side Episode drawer for VOD series.
 * - Tuned ExoPlayer buffers (15s-50s) + dedicated HTTP pool + 8s live stall auto-failover.
 * - Strict onStop() teardown so ZERO ghost audio ever leaks after pressing Home, while preserving exact resume point.
 */
class PlayerActivity : AppCompatActivity(), ActivePlayerControl {
    private val handler = Handler(Looper.getMainLooper())
    private var exoPlayer: ExoPlayer? = null

    private lateinit var playerView: StyledPlayerView
    private lateinit var osdPanel: LinearLayout
    private lateinit var osdTitle: TextView
    private lateinit var osdSub: TextView
    private lateinit var osdTime: TextView
    private lateinit var osdProgress: ProgressBar
    private lateinit var voiceToastView: TextView
    private lateinit var loadingBox: LinearLayout
    private lateinit var loadingLabel: TextView

    // Left-side translucent Live TV drawer (Groups + Channels)
    private lateinit var liveDrawer: LinearLayout
    private lateinit var drawerGroupRv: RecyclerView
    private lateinit var drawerChannelRv: RecyclerView
    private var drawerGroups: List<String> = emptyList()
    private var drawerSelectedGroup: String = ""
    private var drawerChannelsInGroup: List<LiveChannel> = emptyList()

    // Left-side translucent VOD Episode drawer
    private lateinit var vodDrawer: LinearLayout
    private lateinit var vodDrawerTitle: TextView
    private lateinit var vodEpisodeRv: RecyclerView

    private var currentMode: String = "url"
    private var currentTitle: String = ""
    private var currentUrl: String = ""
    private var currentHeaders: Map<String, String> = emptyMap()

    private var liveChannels: List<LiveChannel> = emptyList()
    private var liveIndex: Int = 0
    private var liveLineIndex: Int = 0
    private var liveFailoverAttempts: Int = 0

    private var vodItem: VodItem? = null
    private var vodEpisodes: List<Episode> = emptyList()
    private var episodeIndex: Int = 0

    private val hideOsdRunnable = Runnable { osdPanel.visibility = View.GONE }
    private val hideToastRunnable = Runnable { voiceToastView.visibility = View.GONE }
    private val hideDrawerRunnable = Runnable { closeAllDrawers() }
    private val liveStallWatchdog = Runnable {
        if (currentMode == "live" && liveChannels.isNotEmpty() && exoPlayer?.playbackState == Player.STATE_BUFFERING) {
            val ch = liveChannels[liveIndex]
            if (ch.urls.size > 1 && liveFailoverAttempts < ch.urls.size - 1) {
                liveFailoverAttempts++
                liveLineIndex = (liveLineIndex + 1) % ch.urls.size
                showVoiceToast("线路卡顿，自动切换线路 ${liveLineIndex + 1}/${ch.urls.size}")
                playMediaUrl(ch.urls[liveLineIndex], ch.headers, 0L)
            }
        }
    }

    private val stateTicker = object : Runnable {
        override fun run() {
            syncPlaybackState()
            handler.postDelayed(this, 1500)
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        setContentView(buildLayout())
        initPlayer()
        PlayerBus.activePlayer = this

        val req = PlayerBus.pendingRequest
        if (req != null) {
            loadRequest(req)
        } else {
            finish()
            return
        }
        handler.post(stateTicker)
    }

    override fun onNewIntent(intent: Intent?) {
        super.onNewIntent(intent)
        val req = PlayerBus.pendingRequest
        if (req != null) {
            loadRequest(req)
        }
    }

    override fun onPause() {
        super.onPause()
        // Instant silence on Home key / task switch (drawers are in-window so they never trigger onPause)
        exoPlayer?.playWhenReady = false
    }

    override fun onStop() {
        super.onStop()
        // Immediately stop audio & free RK3229 HW decoder whenever user presses Home or leaves!
        teardownPlayerAndSaveSession()
        if (!isFinishing) {
            finish()
        }
    }

    override fun onDestroy() {
        teardownPlayerAndSaveSession()
        super.onDestroy()
    }

    private fun teardownPlayerAndSaveSession() {
        handler.removeCallbacksAndMessages(null)
        val pos = (exoPlayer?.currentPosition ?: 0L).coerceAtLeast(0L)
        saveCurrentProgress()
        // Save resumable session so MainActivity offers 1-click "▶ 返回播放" without playing ghost audio
        if (currentTitle.isNotBlank() && currentUrl.isNotBlank()) {
            PlayerBus.lastSession = PlayRequest(
                mode = currentMode,
                title = currentTitle,
                url = currentUrl,
                headers = currentHeaders,
                liveChannels = liveChannels,
                liveIndex = liveIndex,
                vodItem = vodItem,
                vodEpisodes = vodEpisodes,
                episodeIndex = episodeIndex,
                startPositionMs = if (currentMode == "vod" || currentMode == "cast" || currentMode == "url") pos else 0L
            )
        }
        if (PlayerBus.activePlayer === this) {
            PlayerBus.activePlayer = null
        }
        try {
            exoPlayer?.playWhenReady = false
            exoPlayer?.stop()
            exoPlayer?.release()
        } catch (_: Exception) {
        }
        exoPlayer = null
        PlayerBus.updateState { it.copy(mode = "home", playing = false) }
    }

    private fun buildLayout(): View {
        val d = { v: Int -> TvUiKit.dp(this, v) }
        val root = FrameLayout(this).apply {
            setBackgroundColor(Color.BLACK)
        }

        // 1. Fullscreen Hardware Video Surface
        playerView = StyledPlayerView(this).apply {
            useController = false
            keepScreenOn = true
            isFocusable = false
        }
        root.addView(
            playerView,
            FrameLayout.LayoutParams(FrameLayout.LayoutParams.MATCH_PARENT, FrameLayout.LayoutParams.MATCH_PARENT)
        )

        // 2. Clean Centered Buffering Indicator
        loadingBox = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            gravity = Gravity.CENTER
            background = GradientDrawable().apply {
                setColor(Color.parseColor("#B30A0F1C"))
                cornerRadius = d(16).toFloat()
            }
            setPadding(d(26), d(20), d(26), d(18))
            addView(ProgressBar(this@PlayerActivity), LinearLayout.LayoutParams(d(42), d(42)))
            loadingLabel = TextView(this@PlayerActivity).apply {
                text = "缓冲中..."
                setTextColor(Color.parseColor("#E2E8F0"))
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 14f)
                setSingleLine(true)
                gravity = Gravity.CENTER
                minWidth = d(128)
                setPadding(0, d(10), 0, 0)
            }
            addView(loadingLabel)
            visibility = View.GONE
        }
        root.addView(
            loadingBox,
            FrameLayout.LayoutParams(FrameLayout.LayoutParams.WRAP_CONTENT, FrameLayout.LayoutParams.WRAP_CONTENT, Gravity.CENTER)
        )

        // 3. Top-right Voice / Channel Toast Pill
        voiceToastView = TextView(this).apply {
            setBackgroundResource(R.drawable.bg_toast_pill)
            setTextColor(Color.parseColor("#F8FAFC"))
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 16f)
            typeface = Typeface.DEFAULT_BOLD
            setPadding(d(20), d(10), d(20), d(10))
            visibility = View.GONE
        }
        root.addView(
            voiceToastView,
            FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.WRAP_CONTENT,
                FrameLayout.LayoutParams.WRAP_CONTENT,
                Gravity.TOP or Gravity.END
            ).apply {
                topMargin = d(24)
                rightMargin = d(28)
            }
        )

        // 4. Bottom Minimal OSD Bar
        osdPanel = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(d(32), d(20), d(32), d(22))
            background = GradientDrawable(
                GradientDrawable.Orientation.TOP_BOTTOM,
                intArrayOf(Color.parseColor("#00000000"), Color.parseColor("#E6080C16"))
            )
            osdTitle = TextView(this@PlayerActivity).apply {
                setTextColor(Color.WHITE)
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 22f)
                typeface = Typeface.DEFAULT_BOLD
            }
            osdSub = TextView(this@PlayerActivity).apply {
                setTextColor(Color.parseColor("#A1A9BC"))
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
                setPadding(0, d(4), 0, d(10))
            }
            osdProgress = ProgressBar(this@PlayerActivity, null, android.R.attr.progressBarStyleHorizontal).apply {
                max = 1000
            }
            osdTime = TextView(this@PlayerActivity).apply {
                setTextColor(Color.parseColor("#CBD5E1"))
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
                setPadding(0, d(6), 0, 0)
            }
            addView(osdTitle)
            addView(osdSub)
            addView(osdProgress, LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, d(7)))
            addView(osdTime)
            visibility = View.GONE
        }
        root.addView(
            osdPanel,
            FrameLayout.LayoutParams(FrameLayout.LayoutParams.MATCH_PARENT, FrameLayout.LayoutParams.WRAP_CONTENT, Gravity.BOTTOM)
        )

        // 5. Left-Side Translucent 2-Column Live TV Drawer (video keeps playing unobstructed on the right!)
        liveDrawer = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            background = GradientDrawable(
                GradientDrawable.Orientation.LEFT_RIGHT,
                intArrayOf(Color.parseColor("#F0080C16"), Color.parseColor("#E00B1120"), Color.parseColor("#B80B1120"))
            )
            setPadding(d(16), d(24), d(16), d(24))
            visibility = View.GONE

            drawerGroupRv = RecyclerView(this@PlayerActivity).apply {
                layoutManager = LinearLayoutManager(this@PlayerActivity)
                isVerticalScrollBarEnabled = false
            }
            val divider = View(this@PlayerActivity).apply {
                setBackgroundColor(Color.parseColor("#1FFFFFFF"))
            }
            drawerChannelRv = RecyclerView(this@PlayerActivity).apply {
                layoutManager = LinearLayoutManager(this@PlayerActivity)
                isVerticalScrollBarEnabled = false
            }

            addView(drawerGroupRv, LinearLayout.LayoutParams(d(156), LinearLayout.LayoutParams.MATCH_PARENT))
            addView(divider, LinearLayout.LayoutParams(d(1), LinearLayout.LayoutParams.MATCH_PARENT).apply {
                leftMargin = d(8); rightMargin = d(8)
            })
            addView(drawerChannelRv, LinearLayout.LayoutParams(d(260), LinearLayout.LayoutParams.MATCH_PARENT))
        }
        root.addView(
            liveDrawer,
            FrameLayout.LayoutParams(FrameLayout.LayoutParams.WRAP_CONTENT, FrameLayout.LayoutParams.MATCH_PARENT, Gravity.START)
        )

        // 6. Left-Side Translucent VOD Episode Drawer
        vodDrawer = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            background = GradientDrawable(
                GradientDrawable.Orientation.LEFT_RIGHT,
                intArrayOf(Color.parseColor("#F2080C16"), Color.parseColor("#D90B1120"))
            )
            setPadding(d(20), d(26), d(20), d(24))
            visibility = View.GONE

            vodDrawerTitle = TextView(this@PlayerActivity).apply {
                setTextColor(Color.WHITE)
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 19f)
                typeface = Typeface.DEFAULT_BOLD
                setPadding(d(8), 0, d(8), d(14))
            }
            vodEpisodeRv = RecyclerView(this@PlayerActivity).apply {
                layoutManager = LinearLayoutManager(this@PlayerActivity)
                isVerticalScrollBarEnabled = false
            }
            addView(vodDrawerTitle)
            addView(vodEpisodeRv, LinearLayout.LayoutParams(d(280), 0, 1f))
        }
        root.addView(
            vodDrawer,
            FrameLayout.LayoutParams(FrameLayout.LayoutParams.WRAP_CONTENT, FrameLayout.LayoutParams.MATCH_PARENT, Gravity.START)
        )

        return root
    }

    private fun initPlayer() {
        val renderers = DefaultRenderersFactory(this)
            .setExtensionRendererMode(DefaultRenderersFactory.EXTENSION_RENDERER_MODE_OFF)
            .setEnableDecoderFallback(true)

        // FongMi/TV proven buffer strategy: fast 1.5s start + generous 15s-50s cache to kill jitter
        val loadControl = DefaultLoadControl.Builder()
            .setBufferDurationsMs(15_000, 50_000, 1_500, 2_500)
            .build()

        val audioAttrs = AudioAttributes.Builder()
            .setUsage(C.USAGE_MEDIA)
            .setContentType(C.CONTENT_TYPE_MOVIE)
            .build()

        exoPlayer = ExoPlayer.Builder(this, renderers)
            .setLoadControl(loadControl)
            .build()
            .also { player ->
                player.setAudioAttributes(audioAttrs, true)
                player.setHandleAudioBecomingNoisy(true)
                playerView.player = player
                player.playWhenReady = true
                player.addListener(object : Player.Listener {
                    override fun onPlaybackStateChanged(playbackState: Int) {
                        when (playbackState) {
                            Player.STATE_BUFFERING -> {
                                loadingLabel.text = if (currentMode == "live") "正在连接频道..." else "缓冲中..."
                                loadingBox.visibility = View.VISIBLE
                                if (currentMode == "live") {
                                    handler.removeCallbacks(liveStallWatchdog)
                                    handler.postDelayed(liveStallWatchdog, 8_000L)
                                }
                            }
                            Player.STATE_READY -> {
                                handler.removeCallbacks(liveStallWatchdog)
                                loadingBox.visibility = View.GONE
                                liveFailoverAttempts = 0
                                syncPlaybackState()
                            }
                            Player.STATE_ENDED -> {
                                handler.removeCallbacks(liveStallWatchdog)
                                loadingBox.visibility = View.GONE
                                if (currentMode == "vod" && episodeIndex + 1 < vodEpisodes.size) {
                                    switchEpisode(1)
                                }
                            }
                            Player.STATE_IDLE -> {
                                handler.removeCallbacks(liveStallWatchdog)
                                loadingBox.visibility = View.GONE
                            }
                        }
                    }

                    override fun onPlayerError(error: PlaybackException) {
                        handler.removeCallbacks(liveStallWatchdog)
                        Log.w("PlayerActivity", "ExoPlayer error ($currentUrl): ${error.errorCodeName} ${error.message}")
                        if (currentMode == "live" && liveChannels.isNotEmpty()) {
                            val ch = liveChannels[liveIndex]
                            if (ch.urls.size > 1 && liveFailoverAttempts < ch.urls.size - 1) {
                                liveFailoverAttempts++
                                liveLineIndex = (liveLineIndex + 1) % ch.urls.size
                                showVoiceToast("线路不可用，自动切换线路 ${liveLineIndex + 1}/${ch.urls.size}")
                                playMediaUrl(ch.urls[liveLineIndex], ch.headers, 0L)
                                return
                            }
                        }
                        loadingBox.visibility = View.GONE
                        showVoiceToast("当前线路无法播放，按右键换线或按确认选台")
                    }
                })
            }
    }

    override fun loadRequest(req: PlayRequest) {
        closeAllDrawers()
        currentMode = req.mode
        currentTitle = req.title
        currentHeaders = req.headers
        liveChannels = req.liveChannels
        liveIndex = req.liveIndex.coerceIn(0, (req.liveChannels.size - 1).coerceAtLeast(0))
        liveLineIndex = 0
        liveFailoverAttempts = 0
        vodItem = req.vodItem
        vodEpisodes = req.vodEpisodes
        episodeIndex = req.episodeIndex.coerceIn(0, (req.vodEpisodes.size - 1).coerceAtLeast(0))

        val targetUrl = when {
            req.mode == "live" && liveChannels.isNotEmpty() -> liveChannels[liveIndex].urls.first()
            req.mode == "vod" && vodEpisodes.isNotEmpty() -> vodEpisodes[episodeIndex].url
            else -> req.url
        }
        playMediaUrl(targetUrl, req.headers, req.startPositionMs)
        if (req.voiceBanner.isNotBlank()) {
            showVoiceToast(req.voiceBanner)
        }
        showOsd()
    }

    private fun playMediaUrl(url: String, headers: Map<String, String>, startPosMs: Long) {
        val player = exoPlayer ?: return
        currentUrl = url
        loadingLabel.text = if (currentMode == "live") "正在切换：$currentTitle" else "缓冲中..."
        loadingBox.visibility = View.VISIBLE

        val mergedHeaders = HashMap<String, String>().apply {
            put("User-Agent", "Mozilla/5.0 (Linux; Android 7.1.2; TV) AppleWebKit/537.36")
            putAll(headers)
        }
        val dataSourceFactory = OkHttpDataSource.Factory(HomeCortexApp.instance.playerHttpClient)
            .setDefaultRequestProperties(mergedHeaders)

        val mediaItem = MediaItem.fromUri(url)
        val mediaSource = if (url.contains(".m3u8", ignoreCase = true)) {
            HlsMediaSource.Factory(dataSourceFactory)
                .setAllowChunklessPreparation(true)
                .createMediaSource(mediaItem)
        } else {
            DefaultMediaSourceFactory(dataSourceFactory)
                .createMediaSource(mediaItem)
        }

        player.setMediaSource(mediaSource)
        if (startPosMs > 3000L) {
            player.seekTo(startPosMs)
        }
        player.prepare()
        player.playWhenReady = true

        if (currentMode == "live" || currentMode == "cast" || currentMode == "url") {
            HomeCortexApp.instance.configStore.upsertHistory(
                PlayHistoryItem(
                    key = "$currentMode:$currentTitle",
                    mode = currentMode,
                    title = currentTitle,
                    url = url
                )
            )
        }
        syncPlaybackState()
    }

    // ==================== LEFT-SIDE LIVE TV DRAWER ====================

    private fun openLiveDrawer() {
        if (liveChannels.isEmpty()) return
        osdPanel.visibility = View.GONE
        val grpSet = linkedSetOf<String>()
        liveChannels.forEach { if (it.group.isNotBlank()) grpSet.add(it.group) }
        drawerGroups = grpSet.toList()
        val curChannel = liveChannels.getOrNull(liveIndex)
        drawerSelectedGroup = curChannel?.group?.takeIf { it in drawerGroups } ?: drawerGroups.firstOrNull().orEmpty()

        drawerGroupRv.adapter = DrawerGroupAdapter(drawerGroups)
        loadDrawerChannelsForGroup(drawerSelectedGroup, focusPlayingChannel = true)
        liveDrawer.visibility = View.VISIBLE
        resetDrawerAutoHide()
    }

    private fun loadDrawerChannelsForGroup(group: String, focusPlayingChannel: Boolean) {
        drawerSelectedGroup = group
        drawerChannelsInGroup = liveChannels.filter { it.group == group }
        drawerChannelRv.adapter = DrawerChannelAdapter(drawerChannelsInGroup)

        val curCh = liveChannels.getOrNull(liveIndex)
        val playingPos = drawerChannelsInGroup.indexOfFirst { it.name == curCh?.name }.coerceAtLeast(0)
        (drawerChannelRv.layoutManager as? LinearLayoutManager)?.scrollToPositionWithOffset(playingPos, TvUiKit.dp(this, 160))
        if (focusPlayingChannel) {
            drawerChannelRv.post {
                drawerChannelRv.findViewHolderForAdapterPosition(playingPos)?.itemView?.requestFocus()
            }
        }
    }

    private fun openVodDrawer() {
        if (vodEpisodes.size <= 1) {
            showOsd()
            return
        }
        osdPanel.visibility = View.GONE
        vodDrawerTitle.text = "$currentTitle · 选集 (${vodEpisodes.size})"
        vodEpisodeRv.adapter = DrawerEpisodeAdapter(vodEpisodes)
        vodDrawer.visibility = View.VISIBLE
        (vodEpisodeRv.layoutManager as? LinearLayoutManager)?.scrollToPositionWithOffset(episodeIndex, TvUiKit.dp(this, 160))
        vodEpisodeRv.post {
            vodEpisodeRv.findViewHolderForAdapterPosition(episodeIndex)?.itemView?.requestFocus()
        }
        resetDrawerAutoHide()
    }

    private fun closeAllDrawers() {
        handler.removeCallbacks(hideDrawerRunnable)
        liveDrawer.visibility = View.GONE
        vodDrawer.visibility = View.GONE
    }

    private fun isDrawerOpen(): Boolean =
        liveDrawer.visibility == View.VISIBLE || vodDrawer.visibility == View.VISIBLE

    private fun resetDrawerAutoHide() {
        handler.removeCallbacks(hideDrawerRunnable)
        handler.postDelayed(hideDrawerRunnable, 10_000L)
    }

    private inner class DrawerGroupAdapter(private val groups: List<String>) : RecyclerView.Adapter<DrawerRowVH>() {
        override fun onCreateViewHolder(parent: ViewGroup, viewType: Int): DrawerRowVH {
            val d = { v: Int -> TvUiKit.dp(this@PlayerActivity, v) }
            val tv = TextView(this@PlayerActivity).apply {
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 15f)
                typeface = Typeface.DEFAULT_BOLD
                maxLines = 1
                ellipsize = TextUtils.TruncateAt.END
                gravity = Gravity.CENTER_VERTICAL
                setPadding(d(14), d(11), d(14), d(11))
                isFocusable = true
                isFocusableInTouchMode = true
                layoutParams = RecyclerView.LayoutParams(RecyclerView.LayoutParams.MATCH_PARENT, RecyclerView.LayoutParams.WRAP_CONTENT).apply {
                    setMargins(d(2), d(3), d(2), d(3))
                }
            }
            return DrawerRowVH(tv)
        }

        override fun getItemCount() = groups.size

        override fun onBindViewHolder(holder: DrawerRowVH, position: Int) {
            val g = groups[position]
            val selected = g == drawerSelectedGroup
            holder.tv.text = g
            styleDrawerItem(holder.tv, focused = holder.tv.hasFocus(), active = selected)

            holder.tv.setOnFocusChangeListener { _, hasFocus ->
                styleDrawerItem(holder.tv, focused = hasFocus, active = (g == drawerSelectedGroup))
                if (hasFocus) {
                    resetDrawerAutoHide()
                    if (g != drawerSelectedGroup) {
                        val oldIdx = groups.indexOf(drawerSelectedGroup)
                        loadDrawerChannelsForGroup(g, focusPlayingChannel = false)
                        if (oldIdx >= 0) notifyItemChanged(oldIdx)
                        styleDrawerItem(holder.tv, focused = true, active = true)
                    }
                }
            }
            holder.tv.setOnClickListener {
                loadDrawerChannelsForGroup(g, focusPlayingChannel = true)
            }
        }
    }

    private inner class DrawerChannelAdapter(private val list: List<LiveChannel>) : RecyclerView.Adapter<DrawerRowVH>() {
        override fun onCreateViewHolder(parent: ViewGroup, viewType: Int): DrawerRowVH {
            val d = { v: Int -> TvUiKit.dp(this@PlayerActivity, v) }
            val tv = TextView(this@PlayerActivity).apply {
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 16f)
                typeface = Typeface.DEFAULT_BOLD
                maxLines = 1
                ellipsize = TextUtils.TruncateAt.END
                gravity = Gravity.CENTER_VERTICAL
                setPadding(d(16), d(12), d(16), d(12))
                isFocusable = true
                isFocusableInTouchMode = true
                layoutParams = RecyclerView.LayoutParams(RecyclerView.LayoutParams.MATCH_PARENT, RecyclerView.LayoutParams.WRAP_CONTENT).apply {
                    setMargins(d(2), d(3), d(2), d(3))
                }
            }
            return DrawerRowVH(tv)
        }

        override fun getItemCount() = list.size

        override fun onBindViewHolder(holder: DrawerRowVH, position: Int) {
            val ch = list[position]
            val isPlaying = liveChannels.getOrNull(liveIndex)?.name == ch.name
            holder.tv.text = if (isPlaying) "●  ${ch.name}" else ch.name
            styleDrawerItem(holder.tv, focused = holder.tv.hasFocus(), active = isPlaying)

            holder.tv.setOnFocusChangeListener { _, hasFocus ->
                styleDrawerItem(holder.tv, focused = hasFocus, active = isPlaying)
                if (hasFocus) resetDrawerAutoHide()
            }
            holder.tv.setOnClickListener {
                val globalIdx = liveChannels.indexOfFirst { it.name == ch.name }
                if (globalIdx >= 0) {
                    liveIndex = globalIdx
                    liveLineIndex = 0
                    liveFailoverAttempts = 0
                    currentTitle = ch.name
                    currentHeaders = ch.headers
                    playMediaUrl(ch.urls.first(), ch.headers, 0L)
                    closeAllDrawers()
                    showOsd()
                }
            }
        }
    }

    private inner class DrawerEpisodeAdapter(private val eps: List<Episode>) : RecyclerView.Adapter<DrawerRowVH>() {
        override fun onCreateViewHolder(parent: ViewGroup, viewType: Int): DrawerRowVH {
            val d = { v: Int -> TvUiKit.dp(this@PlayerActivity, v) }
            val tv = TextView(this@PlayerActivity).apply {
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 16f)
                typeface = Typeface.DEFAULT_BOLD
                maxLines = 1
                ellipsize = TextUtils.TruncateAt.END
                gravity = Gravity.CENTER_VERTICAL
                setPadding(d(16), d(12), d(16), d(12))
                isFocusable = true
                isFocusableInTouchMode = true
                layoutParams = RecyclerView.LayoutParams(RecyclerView.LayoutParams.MATCH_PARENT, RecyclerView.LayoutParams.WRAP_CONTENT).apply {
                    setMargins(d(2), d(3), d(2), d(3))
                }
            }
            return DrawerRowVH(tv)
        }

        override fun getItemCount() = eps.size

        override fun onBindViewHolder(holder: DrawerRowVH, position: Int) {
            val ep = eps[position]
            val active = position == episodeIndex
            holder.tv.text = if (active) "●  ${ep.name}" else ep.name
            styleDrawerItem(holder.tv, focused = holder.tv.hasFocus(), active = active)

            holder.tv.setOnFocusChangeListener { _, hasFocus ->
                styleDrawerItem(holder.tv, focused = hasFocus, active = active)
                if (hasFocus) resetDrawerAutoHide()
            }
            holder.tv.setOnClickListener {
                saveCurrentProgress()
                episodeIndex = position
                playMediaUrl(ep.url, currentHeaders, 0L)
                closeAllDrawers()
                showOsd()
            }
        }
    }

    private fun styleDrawerItem(tv: TextView, focused: Boolean, active: Boolean) {
        val d = { v: Int -> TvUiKit.dp(this, v) }
        tv.background = GradientDrawable().apply {
            cornerRadius = d(10).toFloat()
            when {
                focused -> setColor(Color.WHITE)
                active -> setColor(Color.parseColor("#2A38BDF8"))
                else -> setColor(Color.TRANSPARENT)
            }
        }
        tv.setTextColor(
            when {
                focused -> Color.parseColor("#080C16")
                active -> Color.parseColor("#38BDF8")
                else -> Color.parseColor("#E2E8F0")
            }
        )
    }

    private class DrawerRowVH(val tv: TextView) : RecyclerView.ViewHolder(tv)

    // ==================== PLAYER CONTROLS ====================

    override fun pausePlayback() {
        exoPlayer?.playWhenReady = false
        syncPlaybackState()
        showOsd()
    }

    override fun resumePlayback() {
        exoPlayer?.playWhenReady = true
        syncPlaybackState()
        showOsd()
    }

    override fun stopPlayback() {
        teardownPlayerAndSaveSession()
        finish()
    }

    override fun seekBySeconds(deltaSec: Long) {
        val p = exoPlayer ?: return
        val dur = p.duration.takeIf { it > 0 } ?: Long.MAX_VALUE
        val target = (p.currentPosition + deltaSec * 1000L).coerceIn(0L, dur)
        p.seekTo(target)
        syncPlaybackState()
        showOsd()
    }

    override fun seekToSeconds(targetSec: Long) {
        val p = exoPlayer ?: return
        p.seekTo((targetSec * 1000L).coerceAtLeast(0L))
        syncPlaybackState()
        showOsd()
    }

    override fun switchEpisode(delta: Int): String? {
        if (currentMode != "vod" || vodEpisodes.isEmpty()) return null
        val nextIdx = episodeIndex + delta
        if (nextIdx !in vodEpisodes.indices) return null
        saveCurrentProgress()
        episodeIndex = nextIdx
        val ep = vodEpisodes[episodeIndex]
        playMediaUrl(ep.url, currentHeaders, 0L)
        showVoiceToast("已切换：${currentTitle} ${ep.name}")
        showOsd()
        return "已切换到《$currentTitle》${ep.name}。"
    }

    override fun switchChannel(delta: Int): String? {
        if (currentMode != "live" || liveChannels.isEmpty()) return null
        liveIndex = (liveIndex + delta + liveChannels.size) % liveChannels.size
        liveLineIndex = 0
        liveFailoverAttempts = 0
        val ch = liveChannels[liveIndex]
        currentTitle = ch.name
        currentHeaders = ch.headers
        playMediaUrl(ch.urls.first(), ch.headers, 0L)
        showVoiceToast("${ch.name}")
        showOsd()
        return "已切换到${ch.name}。"
    }

    override fun showVoiceToast(text: String) {
        voiceToastView.text = text
        voiceToastView.visibility = View.VISIBLE
        handler.removeCallbacks(hideToastRunnable)
        handler.postDelayed(hideToastRunnable, 3600)
    }

    private fun showOsd() {
        if (isDrawerOpen()) return
        val p = exoPlayer
        val pos = (p?.currentPosition ?: 0L).coerceAtLeast(0L)
        val dur = (p?.duration ?: 0L).coerceAtLeast(0L)

        osdTitle.text = when (currentMode) {
            "vod" -> {
                val epName = vodEpisodes.getOrNull(episodeIndex)?.name.orEmpty()
                if (epName.isNotBlank()) "$currentTitle · $epName" else currentTitle
            }
            "live" -> {
                val ch = liveChannels.getOrNull(liveIndex)
                val lineInfo = if (ch != null && ch.urls.size > 1) "  ·  线路 ${liveLineIndex + 1}/${ch.urls.size}" else ""
                "$currentTitle$lineInfo"
            }
            else -> currentTitle
        }
        osdSub.text = when (currentMode) {
            "live" -> "确定/左键 选台  ·  上下 换台  ·  右键 换线路  ·  返回 退出"
            "vod" -> if (vodEpisodes.size > 1) "左右 快进快退  ·  确定 暂停  ·  上下 选集  ·  返回 退出" else "左右 快进快退  ·  确定 暂停  ·  返回 退出"
            else -> "左右 快进快退  ·  确定 暂停  ·  返回 退出"
        }

        if (dur > 0) {
            osdProgress.visibility = View.VISIBLE
            osdProgress.progress = ((pos * 1000L) / dur).toInt().coerceIn(0, 1000)
            osdTime.text = "${fmtMs(pos)} / ${fmtMs(dur)}   ${if (p?.playWhenReady == true) "▶ 播放中" else "⏸ 已暂停"}"
        } else {
            osdProgress.visibility = View.GONE
            osdTime.text = if (p?.playWhenReady == true) "● 直播中" else "⏸ 已暂停"
        }

        osdPanel.visibility = View.VISIBLE
        handler.removeCallbacks(hideOsdRunnable)
        handler.postDelayed(hideOsdRunnable, 4200)
    }

    private fun syncPlaybackState() {
        val p = exoPlayer
        val posSec = ((p?.currentPosition ?: 0L) / 1000L).coerceAtLeast(0L)
        val durSec = ((p?.duration ?: 0L) / 1000L).coerceAtLeast(0L)
        val playing = p?.playWhenReady == true && p.playbackState != Player.STATE_ENDED
        val ch = if (currentMode == "live") liveChannels.getOrNull(liveIndex) else null
        val ep = if (currentMode == "vod") vodEpisodes.getOrNull(episodeIndex) else null

        PlayerBus.updateState {
            it.copy(
                mode = currentMode,
                title = currentTitle,
                channel = ch?.name ?: "",
                group = ch?.group ?: "",
                episode = ep?.name ?: "",
                episodeIndex = episodeIndex,
                totalEpisodes = vodEpisodes.size,
                playing = playing,
                positionSec = posSec,
                durationSec = durSec,
                volume = PlayerBus.getVolumePercent(this),
                url = currentUrl
            )
        }
    }

    private fun saveCurrentProgress() {
        val item = vodItem ?: return
        val ep = vodEpisodes.getOrNull(episodeIndex) ?: return
        val pos = exoPlayer?.currentPosition ?: 0L
        val dur = exoPlayer?.duration ?: 0L
        if (pos > 3000L) {
            PlayerBus.saveVodHistory(item, episodeIndex, ep.name, ep.url, pos, dur)
        }
    }

    override fun dispatchKeyEvent(event: KeyEvent): Boolean {
        if (event.action == KeyEvent.ACTION_DOWN) {
            val code = event.keyCode
            if (isDrawerOpen()) {
                resetDrawerAutoHide()
                if (code == KeyEvent.KEYCODE_BACK) {
                    closeAllDrawers()
                    return true
                }
                if (liveDrawer.visibility == View.VISIBLE) {
                    val focused = currentFocus
                    val inChannels = focused != null && isDescendantOf(focused, drawerChannelRv)
                    val inGroups = focused != null && isDescendantOf(focused, drawerGroupRv)
                    if (code == KeyEvent.KEYCODE_DPAD_LEFT && inChannels) {
                        val grpIdx = drawerGroups.indexOf(drawerSelectedGroup).coerceAtLeast(0)
                        (drawerGroupRv.layoutManager as? LinearLayoutManager)?.scrollToPositionWithOffset(grpIdx, TvUiKit.dp(this, 160))
                        drawerGroupRv.post {
                            drawerGroupRv.findViewHolderForAdapterPosition(grpIdx)?.itemView?.requestFocus()
                        }
                        return true
                    }
                    if (code == KeyEvent.KEYCODE_DPAD_RIGHT && inGroups) {
                        drawerChannelRv.post {
                            val firstVis = (drawerChannelRv.layoutManager as? LinearLayoutManager)?.findFirstVisibleItemPosition()?.coerceAtLeast(0) ?: 0
                            drawerChannelRv.findViewHolderForAdapterPosition(firstVis)?.itemView?.requestFocus()
                        }
                        return true
                    }
                    if (code == KeyEvent.KEYCODE_DPAD_RIGHT && inChannels) {
                        closeAllDrawers()
                        return true
                    }
                }
                return super.dispatchKeyEvent(event)
            }

            when (code) {
                KeyEvent.KEYCODE_DPAD_UP -> {
                    if (currentMode == "live") switchChannel(-1) else openVodDrawer()
                    return true
                }
                KeyEvent.KEYCODE_DPAD_DOWN -> {
                    if (currentMode == "live") switchChannel(1) else openVodDrawer()
                    return true
                }
                KeyEvent.KEYCODE_DPAD_LEFT -> {
                    if (currentMode == "live") {
                        openLiveDrawer()
                    } else {
                        seekBySeconds(-15)
                    }
                    return true
                }
                KeyEvent.KEYCODE_DPAD_RIGHT -> {
                    if (currentMode == "live" && liveChannels.isNotEmpty()) {
                        val ch = liveChannels[liveIndex]
                        if (ch.urls.size > 1) {
                            liveLineIndex = (liveLineIndex + 1) % ch.urls.size
                            liveFailoverAttempts = 0
                            showVoiceToast("切换线路 ${liveLineIndex + 1}/${ch.urls.size}")
                            playMediaUrl(ch.urls[liveLineIndex], ch.headers, 0L)
                        }
                        showOsd()
                    } else {
                        seekBySeconds(15)
                    }
                    return true
                }
                KeyEvent.KEYCODE_DPAD_CENTER, KeyEvent.KEYCODE_ENTER -> {
                    if (currentMode == "live") {
                        openLiveDrawer()
                    } else {
                        if (exoPlayer?.playWhenReady == true) pausePlayback() else resumePlayback()
                    }
                    return true
                }
                KeyEvent.KEYCODE_MEDIA_PLAY_PAUSE -> {
                    if (exoPlayer?.playWhenReady == true) pausePlayback() else resumePlayback()
                    return true
                }
                KeyEvent.KEYCODE_MENU -> {
                    if (currentMode == "live") openLiveDrawer() else openVodDrawer()
                    return true
                }
                KeyEvent.KEYCODE_BACK -> {
                    stopPlayback()
                    return true
                }
            }
        }
        return super.dispatchKeyEvent(event)
    }

    private fun isDescendantOf(child: View, ancestor: View): Boolean {
        var p = child.parent
        while (p != null) {
            if (p === ancestor) return true
            p = p.parent
        }
        return false
    }

    private fun fmtMs(ms: Long): String {
        val totalSec = (ms / 1000L).coerceAtLeast(0L)
        val h = totalSec / 3600
        val m = (totalSec % 3600) / 60
        val s = totalSec % 60
        return if (h > 0) String.format("%d:%02d:%02d", h, m, s) else String.format("%02d:%02d", m, s)
    }
}
