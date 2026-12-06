package com.homecortex.tv.ui

import android.content.Intent
import android.graphics.Color
import android.graphics.Typeface
import android.graphics.drawable.GradientDrawable
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.text.TextUtils
import android.util.TypedValue
import android.view.Gravity
import android.view.View
import android.widget.FrameLayout
import android.widget.HorizontalScrollView
import android.widget.ImageView
import android.widget.LinearLayout
import android.widget.TextView
import androidx.appcompat.app.AppCompatActivity
import com.homecortex.tv.HomeCortexApp
import com.homecortex.tv.R
import com.homecortex.tv.agent.CloudAgentService
import com.homecortex.tv.model.VodItem
import com.homecortex.tv.player.PlayRequest
import com.homecortex.tv.player.PlayerBus
import org.json.JSONObject
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

/**
 * Private-Cinema Minimalist TV Home Screen:
 * - Single-screen 1280x720 composition (zero scrolling, zero ads, zero recommendations clutter).
 * - Four grand dark-velvet & champagne-gold cinema module cards: 看电视 / 动画片 / 电影 / 电视剧.
 * - Built-in silent casting (DLNA + AirPlay 2 always active in background; discreet top-right icon).
 * - Clean bottom 「最近播放」 rail when watch history exists.
 */
class MainActivity : AppCompatActivity() {
    private val handler = Handler(Looper.getMainLooper())
    private val timeFmt = SimpleDateFormat("HH:mm", Locale.CHINA)
    private val dateFmt = SimpleDateFormat("M月d日 · EEEE", Locale.CHINA)

    private lateinit var clockText: TextView
    private lateinit var dateText: TextView
    private lateinit var firstCard: View
    private lateinit var historySection: LinearLayout
    private lateinit var historyRail: LinearLayout

    private val stateListener: () -> Unit = {
        handler.post { refreshHistoryRail() }
    }

    private val clockTicker = object : Runnable {
        override fun run() {
            val now = Date()
            clockText.text = timeFmt.format(now)
            dateText.text = dateFmt.format(now)
            handler.postDelayed(this, 15_000)
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        CloudAgentService.ensureStarted(this)
        setContentView(buildRootView())
        HomeCortexApp.instance.addStateListener(stateListener)
        handler.post(clockTicker)
        refreshHistoryRail()
        firstCard.requestFocus()
    }

    override fun onResume() {
        super.onResume()
        PlayerBus.updateState {
            if (PlayerBus.activePlayer == null) it.copy(mode = "home", playing = false) else it
        }
        refreshHistoryRail()
    }

    override fun onDestroy() {
        handler.removeCallbacks(clockTicker)
        HomeCortexApp.instance.removeStateListener(stateListener)
        super.onDestroy()
    }

    @Deprecated("Launcher consumes back")
    override fun onBackPressed() {
        // Stay on Home
    }

    private fun buildRootView(): View {
        val d = { v: Int -> TvUiKit.dp(this, v) }
        val outer = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            clipChildren = false
            clipToPadding = false
            setBackgroundResource(R.drawable.bg_cinema_backdrop)
        }

        // ==================== 1. 影院极简顶栏（时间日期 + 搜索 / 投屏 / 设置） ====================
        val topBar = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            clipChildren = false
            clipToPadding = false
            setPadding(d(52), d(32), d(52), d(16))
        }

        val timeRow = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.BOTTOM
            clockText = TextView(this@MainActivity).apply {
                setTextColor(TvUiKit.COLOR_TEXT_PRIMARY)
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 38f)
                typeface = Typeface.create("sans-serif-light", Typeface.NORMAL)
                letterSpacing = 0.04f
            }
            dateText = TextView(this@MainActivity).apply {
                setTextColor(TvUiKit.COLOR_TEXT_MUTED)
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 15f)
                typeface = Typeface.create("sans-serif", Typeface.NORMAL)
                letterSpacing = 0.04f
                setPadding(d(18), 0, 0, d(6))
            }
            addView(clockText)
            addView(dateText)
        }
        topBar.addView(timeRow, LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f))

        val searchBtn = TvUiKit.makeIconButton(this, R.drawable.ic_search) {
            openVod("search", "搜索")
        }
        val castBtn = TvUiKit.makeIconButton(this, R.drawable.ic_cast_airplay) {
            startActivity(Intent(this, CastActivity::class.java))
        }
        val settingsBtn = TvUiKit.makeIconButton(this, R.drawable.ic_settings) {
            startActivity(Intent(this, SettingsActivity::class.java))
        }
        topBar.addView(searchBtn, LinearLayout.LayoutParams(d(42), d(42)))
        topBar.addView(castBtn, LinearLayout.LayoutParams(d(42), d(42)).apply { leftMargin = d(12) })
        topBar.addView(settingsBtn, LinearLayout.LayoutParams(d(42), d(42)).apply { leftMargin = d(12) })
        outer.addView(topBar)

        // ==================== 2. 主体居中容器（一屏完整呈现，零滚动零冗余） ====================
        val content = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            gravity = Gravity.CENTER_VERTICAL
            clipChildren = false
            clipToPadding = false
            setPadding(d(52), d(8), d(52), d(34))
        }

        // 四大影院主模块：看电视 / 动画片 / 电影 / 电视剧
        val mainRow = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            clipChildren = false
            clipToPadding = false
            setPadding(d(4), d(8), d(4), d(10))
        }

        val specs = listOf(
            CinemaModule("看电视", R.drawable.bg_tile_live, R.drawable.ic_tv_live, Color.parseColor("#38FFFFFF")) {
                PlayerBus.launchLiveDirect(this)
            },
            CinemaModule("动画片", R.drawable.bg_tile_kids, R.drawable.ic_kids_star, Color.parseColor("#38FFFFFF")) {
                openVod("kids", "动画片")
            },
            CinemaModule("电影", R.drawable.bg_tile_movie, R.drawable.ic_movie_reel, Color.parseColor("#38FFFFFF")) {
                openVod("movie", "电影")
            },
            CinemaModule("电视剧", R.drawable.bg_tile_series, R.drawable.ic_series_play, Color.parseColor("#38FFFFFF")) {
                openVod("tv", "电视剧")
            }
        )

        specs.forEachIndexed { idx, spec ->
            val card = buildCinemaCard(spec)
            if (idx == 0) firstCard = card
            mainRow.addView(
                card,
                LinearLayout.LayoutParams(0, d(316), 1f).apply {
                    if (idx > 0) leftMargin = d(22)
                }
            )
        }
        content.addView(mainRow)

        // ==================== 3. 最近播放（极简暗金进度卡片，无记录时自动隐藏） ====================
        historyRail = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            clipChildren = false
            clipToPadding = false
            setPadding(d(4), d(6), d(4), d(10))
        }
        historySection = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            clipChildren = false
            clipToPadding = false
            setPadding(0, d(28), 0, 0)
            addView(TextView(this@MainActivity).apply {
                text = "最近播放"
                setTextColor(Color.parseColor("#546074"))
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 14.5f)
                typeface = Typeface.create("sans-serif-medium", Typeface.NORMAL)
                letterSpacing = 0.08f
                setPadding(d(6), 0, 0, d(10))
            })
            val hs = HorizontalScrollView(this@MainActivity).apply {
                isHorizontalScrollBarEnabled = false
                clipChildren = false
                clipToPadding = false
                addView(historyRail)
            }
            addView(hs)
            visibility = View.GONE
        }
        content.addView(historySection)

        outer.addView(content, LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, 0, 1f))
        return outer
    }

    private data class CinemaModule(
        val title: String,
        val bgRes: Int,
        val iconRes: Int,
        val ringTint: Int,
        val onClick: () -> Unit
    )

    private fun buildCinemaCard(spec: CinemaModule): View {
        val d = { v: Int -> TvUiKit.dp(this, v) }
        val normalHalo = GradientDrawable().apply {
            shape = GradientDrawable.OVAL
            setColor(Color.parseColor("#26FFFFFF"))
            setStroke(d(1), Color.parseColor("#44FFFFFF"))
        }
        val focusHalo = GradientDrawable().apply {
            shape = GradientDrawable.OVAL
            setColor(spec.ringTint)
            setStroke(d(1), Color.parseColor("#99FFFFFF"))
        }

        val halo = FrameLayout(this).apply {
            background = normalHalo
            val icon = ImageView(this@MainActivity).apply {
                setImageResource(spec.iconRes)
                scaleType = ImageView.ScaleType.FIT_CENTER
            }
            addView(icon, FrameLayout.LayoutParams(d(50), d(50), Gravity.CENTER))
        }

        val titleTv = TextView(this).apply {
            text = spec.title
            setTextColor(Color.WHITE)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 25f)
            typeface = Typeface.create("sans-serif-medium", Typeface.NORMAL)
            letterSpacing = 0.10f
            gravity = Gravity.CENTER
            setPadding(0, d(28), 0, 0)
        }

        val accentBar = View(this).apply {
            background = GradientDrawable().apply {
                setColor(Color.WHITE)
                cornerRadius = d(99).toFloat()
            }
            alpha = 0.35f
        }

        return LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            gravity = Gravity.CENTER
            setPadding(d(20), d(28), d(20), d(28))
            setBackgroundResource(spec.bgRes)
            addView(halo, LinearLayout.LayoutParams(d(104), d(104)))
            addView(titleTv)
            addView(accentBar, LinearLayout.LayoutParams(d(30), d(3)).apply { topMargin = d(16) })

            TvUiKit.attachFocusScale(this, 1.06f) { focused ->
                halo.background = if (focused) focusHalo else normalHalo
                accentBar.animate()
                    .alpha(if (focused) 0.95f else 0.35f)
                    .scaleX(if (focused) 1.5f else 1.0f)
                    .setDuration(150)
                    .start()
            }
            setOnClickListener { spec.onClick() }
        }
    }

    private fun openVod(category: String, title: String) {
        startActivity(
            Intent(this, VodActivity::class.java).apply {
                putExtra("category", category)
                putExtra("title", title)
            }
        )
    }

    private fun refreshHistoryRail() {
        val d = { v: Int -> TvUiKit.dp(this, v) }
        val history = HomeCortexApp.instance.configStore.loadHistory().take(8)
        historyRail.removeAllViews()
        if (history.isEmpty()) {
            historySection.visibility = View.GONE
            return
        }

        historySection.visibility = View.VISIBLE
        history.forEachIndexed { idx, item ->
            val card = FrameLayout(this).apply {
                setBackgroundResource(R.drawable.bg_card_selector)
                clipToOutline = true
                TvUiKit.attachFocusScale(this, 1.05f)

                val inner = LinearLayout(this@MainActivity).apply {
                    orientation = LinearLayout.VERTICAL
                    gravity = Gravity.CENTER_VERTICAL
                    setPadding(d(18), d(14), d(18), d(16))

                    addView(TextView(this@MainActivity).apply {
                        text = item.title
                        setTextColor(TvUiKit.COLOR_TEXT_PRIMARY)
                        setTextSize(TypedValue.COMPLEX_UNIT_SP, 15.5f)
                        typeface = Typeface.create("sans-serif-medium", Typeface.NORMAL)
                        maxLines = 1
                        ellipsize = TextUtils.TruncateAt.END
                    })

                    val sub = when {
                        item.mode == "live" -> "电视直播"
                        item.mode == "cast" -> "手机投屏"
                        item.episodeName.isNotBlank() && item.positionMs >= 60_000L ->
                            "${item.episodeName} · 已看 ${item.positionMs / 60_000} 分钟"
                        item.episodeName.isNotBlank() -> item.episodeName
                        item.positionMs >= 60_000L -> "已看 ${item.positionMs / 60_000} 分钟"
                        else -> "点击继续观看"
                    }
                    addView(TextView(this@MainActivity).apply {
                        text = sub
                        setTextColor(TvUiKit.COLOR_TEXT_MUTED)
                        setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
                        maxLines = 1
                        ellipsize = TextUtils.TruncateAt.END
                        setPadding(0, d(5), 0, 0)
                    })
                }
                addView(inner, FrameLayout.LayoutParams(FrameLayout.LayoutParams.MATCH_PARENT, FrameLayout.LayoutParams.MATCH_PARENT))

                if (item.mode == "vod" && item.durationMs > 0L) {
                    val ratio = (item.positionMs.toFloat() / item.durationMs.toFloat()).coerceIn(0.06f, 1f)
                    val track = FrameLayout(this@MainActivity).apply {
                        setBackgroundColor(Color.parseColor("#E2E8F0"))
                        val bar = View(this@MainActivity).apply { setBackgroundColor(TvUiKit.COLOR_GOLD) }
                        addView(bar, FrameLayout.LayoutParams((d(232) * ratio).toInt(), FrameLayout.LayoutParams.MATCH_PARENT))
                    }
                    addView(track, FrameLayout.LayoutParams(FrameLayout.LayoutParams.MATCH_PARENT, d(3), Gravity.BOTTOM))
                }

                setOnClickListener {
                    when {
                        item.mode == "live" -> PlayerBus.launchLiveDirect(this@MainActivity, item.title)
                        item.mode == "vod" && item.vodItemJson.isNotBlank() -> {
                            val restored = try {
                                VodItem.fromFullJson(JSONObject(item.vodItemJson))
                            } catch (_: Exception) {
                                null
                            }
                            if (restored != null) {
                                val eps = item.lineKey.takeIf { it.isNotBlank() }?.let { restored.playGroups[it] }
                                    ?.takeIf { it.isNotEmpty() }
                                    ?: restored.allEpisodes()
                                val finishedLast = item.durationMs > 60_000L && item.positionMs >= item.durationMs - 10_000L
                                val rawIdx = item.episodeIndex.coerceIn(0, (eps.size - 1).coerceAtLeast(0))
                                val epIdx = if (finishedLast && rawIdx + 1 < eps.size) rawIdx + 1 else rawIdx
                                val startPos = if (finishedLast) 0L else item.positionMs
                                val playUrl = eps.getOrNull(epIdx)?.url ?: item.url
                                PlayerBus.launchPlayback(
                                    this@MainActivity,
                                    PlayRequest(
                                        mode = "vod",
                                        title = restored.title,
                                        url = playUrl,
                                        headers = restored.headers,
                                        vodItem = restored,
                                        vodEpisodes = eps,
                                        episodeIndex = epIdx,
                                        startPositionMs = startPos
                                    )
                                )
                            } else if (item.url.isNotBlank()) {
                                PlayerBus.launchPlayback(
                                    this@MainActivity,
                                    PlayRequest(
                                        mode = "vod",
                                        title = item.title,
                                        url = item.url,
                                        episodeIndex = item.episodeIndex,
                                        startPositionMs = item.positionMs
                                    )
                                )
                            }
                        }
                        item.url.isNotBlank() -> PlayerBus.launchPlayback(
                            this@MainActivity,
                            PlayRequest(
                                mode = item.mode,
                                title = item.title,
                                url = item.url,
                                episodeIndex = item.episodeIndex,
                                startPositionMs = item.positionMs
                            )
                        )
                    }
                }
            }

            historyRail.addView(
                card,
                LinearLayout.LayoutParams(d(232), d(82)).apply { if (idx > 0) leftMargin = d(16) }
            )
        }

        if (currentFocus == null && ::firstCard.isInitialized) {
            firstCard.requestFocus()
        }
    }
}
