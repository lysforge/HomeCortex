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
import android.widget.ScrollView
import android.widget.TextView
import androidx.appcompat.app.AppCompatActivity
import com.bumptech.glide.Glide
import com.homecortex.tv.HomeCortexApp
import com.homecortex.tv.R
import com.homecortex.tv.agent.CloudAgentService
import com.homecortex.tv.model.LiveChannel
import com.homecortex.tv.player.PlayRequest
import com.homecortex.tv.player.PlayerBus
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.launch
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

/**
 * Ultra-clean minimalist TV home screen designed for effortless use by both adults and kids.
 * No brand names, no marketing slogans, no duplicate menus, no technical diagnostics.
 */
class MainActivity : AppCompatActivity() {
    private val scope = CoroutineScope(Dispatchers.Main + Job())
    private val handler = Handler(Looper.getMainLooper())
    private val timeFmt = SimpleDateFormat("HH:mm", Locale.CHINA)
    private val dateFmt = SimpleDateFormat("M月d日 EEEE", Locale.CHINA)

    private lateinit var clockText: TextView
    private lateinit var dateText: TextView
    private lateinit var resumeBar: LinearLayout
    private lateinit var resumeBtn: TextView
    private lateinit var liveSection: LinearLayout
    private lateinit var liveRail: LinearLayout
    private lateinit var historySection: LinearLayout
    private lateinit var historyRail: LinearLayout
    private lateinit var vodSection: LinearLayout
    private lateinit var vodRail: LinearLayout
    private lateinit var firstCard: View

    private val stateListener: () -> Unit = {
        handler.post { refreshRails() }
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
        refreshRails()
        loadVodRail()
        firstCard.requestFocus()
    }

    override fun onResume() {
        super.onResume()
        PlayerBus.updateState {
            if (PlayerBus.activePlayer == null) it.copy(mode = "home", playing = false) else it
        }
        refreshRails()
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

        // === ULTRA-MINIMAL TOP BAR: ONLY TIME + SEARCH + SETTINGS ===
        val topBar = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            clipChildren = false
            clipToPadding = false
            setPadding(d(44), d(28), d(44), d(16))
        }

        val timeRow = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.BOTTOM
            clockText = TextView(this@MainActivity).apply {
                setTextColor(Color.WHITE)
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 34f)
                typeface = Typeface.create("sans-serif-light", Typeface.NORMAL)
            }
            dateText = TextView(this@MainActivity).apply {
                setTextColor(Color.parseColor("#8E97AB"))
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 16f)
                setPadding(d(16), 0, 0, d(5))
            }
            addView(clockText)
            addView(dateText)
        }
        topBar.addView(timeRow, LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f))

        val searchBtn = TvUiKit.makeIconButton(this, R.drawable.ic_search) {
            openVod("search", "搜索")
        }
        val settingsBtn = TvUiKit.makeIconButton(this, R.drawable.ic_settings) {
            startActivity(Intent(this, SettingsActivity::class.java))
        }

        // Clean 1-click "▶ 返回播放" pill (only visible when a session was recently exited/paused; zero ghost audio)
        resumeBar = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            clipChildren = false
            clipToPadding = false
            visibility = View.GONE
            resumeBtn = TvUiKit.makeNavPill(this@MainActivity, "▶ 返回播放", selected = true) {
                PlayerBus.resumeLastSession(this@MainActivity)
            }
            val dismissBtn = TvUiKit.makeNavPill(this@MainActivity, "×") {
                PlayerBus.clearLastSession()
                refreshResumePill()
            }
            addView(resumeBtn)
            addView(dismissBtn, LinearLayout.LayoutParams(LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT).apply {
                leftMargin = d(6)
            })
        }
        topBar.addView(resumeBar, LinearLayout.LayoutParams(LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT).apply {
            rightMargin = d(16)
        })
        topBar.addView(searchBtn, LinearLayout.LayoutParams(d(44), d(44)))
        topBar.addView(settingsBtn, LinearLayout.LayoutParams(d(44), d(44)).apply { leftMargin = d(14) })
        outer.addView(topBar)

        // === SCROLLABLE BODY (fits cleanly in 720dp without cutting bottom row) ===
        val scroll = ScrollView(this).apply {
            isVerticalScrollBarEnabled = false
            clipChildren = false
            clipToPadding = false
        }
        val body = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            clipChildren = false
            clipToPadding = false
            setPadding(d(44), d(10), d(44), d(32))
        }

        // 1. FIVE BIG, UNMISTAKABLE, KID-AND-ELDER-FRIENDLY CARDS
        val mainRow = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            clipChildren = false
            clipToPadding = false
            setPadding(d(4), d(6), d(4), d(14))
        }

        val specs = listOf(
            CardSpec("看电视", R.drawable.bg_tile_live, R.drawable.ic_tv_live) {
                PlayerBus.launchLiveDirect(this)
            },
            CardSpec("动画片", R.drawable.bg_tile_kids, R.drawable.ic_kids_star) {
                openVod("kids", "动画片")
            },
            CardSpec("电影", R.drawable.bg_tile_movie, R.drawable.ic_movie_reel) {
                openVod("movie", "电影")
            },
            CardSpec("电视剧", R.drawable.bg_tile_series, R.drawable.ic_series_play) {
                openVod("tv", "电视剧")
            },
            CardSpec("手机投屏", R.drawable.bg_tile_cast, R.drawable.ic_cast_airplay) {
                startActivity(Intent(this, CastActivity::class.java))
            }
        )

        specs.forEachIndexed { idx, spec ->
            val card = buildPrimaryCard(spec)
            if (idx == 0) firstCard = card
            mainRow.addView(
                card,
                LinearLayout.LayoutParams(0, d(256), 1f).apply {
                    if (idx > 0) leftMargin = d(18)
                }
            )
        }
        body.addView(mainRow)

        // 2. ONE-CLICK FREQUENT LIVE CHANNELS (CCTV-1, CCTV-14 少儿, 湖南卫视, etc.)
        liveRail = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            clipChildren = false
            clipToPadding = false
            setPadding(d(4), d(6), d(4), d(10))
        }
        liveSection = buildRail("常看频道", liveRail)
        body.addView(liveSection)

        // 3. CONTINUE WATCHING (only shown if history exists)
        historyRail = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            clipChildren = false
            clipToPadding = false
            setPadding(d(4), d(6), d(4), d(10))
        }
        historySection = buildRail("接着看", historyRail)
        body.addView(historySection)

        // 4. POSTER RAIL (shown automatically once VOD/Alist sources are added)
        vodRail = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            clipChildren = false
            clipToPadding = false
            setPadding(d(4), d(6), d(4), d(10))
        }
        vodSection = buildRail("为你推荐", vodRail)
        body.addView(vodSection)

        scroll.addView(body)
        outer.addView(scroll, LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, 0, 1f))
        return outer
    }

    private data class CardSpec(
        val title: String,
        val bgRes: Int,
        val iconRes: Int,
        val onClick: () -> Unit
    )

    private fun buildPrimaryCard(spec: CardSpec): View {
        val d = { v: Int -> TvUiKit.dp(this, v) }
        return LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            gravity = Gravity.CENTER
            setPadding(d(16), d(24), d(16), d(24))
            setBackgroundResource(spec.bgRes)
            TvUiKit.attachFocusScale(this, 1.07f)

            val halo = FrameLayout(this@MainActivity).apply {
                background = GradientDrawable().apply {
                    shape = GradientDrawable.OVAL
                    setColor(Color.parseColor("#24FFFFFF"))
                }
                val icon = ImageView(this@MainActivity).apply {
                    setImageResource(spec.iconRes)
                    scaleType = ImageView.ScaleType.FIT_CENTER
                }
                addView(icon, FrameLayout.LayoutParams(d(54), d(54), Gravity.CENTER))
            }
            addView(halo, LinearLayout.LayoutParams(d(98), d(98)))

            addView(TextView(this@MainActivity).apply {
                text = spec.title
                setTextColor(Color.WHITE)
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 23f)
                typeface = Typeface.DEFAULT_BOLD
                gravity = Gravity.CENTER
                setPadding(0, d(24), 0, 0)
            })

            setOnClickListener { spec.onClick() }
        }
    }

    private fun buildRail(title: String, container: LinearLayout): LinearLayout {
        val d = { v: Int -> TvUiKit.dp(this, v) }
        return LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            clipChildren = false
            clipToPadding = false
            setPadding(0, d(18), 0, 0)
            addView(TextView(this@MainActivity).apply {
                text = title
                setTextColor(Color.parseColor("#A1A9BC"))
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 16f)
                typeface = Typeface.DEFAULT_BOLD
                setPadding(d(4), 0, 0, d(8))
            })
            val hs = HorizontalScrollView(this@MainActivity).apply {
                isHorizontalScrollBarEnabled = false
                clipChildren = false
                clipToPadding = false
                addView(container)
            }
            addView(hs)
            visibility = View.GONE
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

    private fun refreshResumePill() {
        val last = PlayerBus.lastSession
        if (last != null && last.title.isNotBlank()) {
            val shortTitle = if (last.title.length > 10) last.title.take(10) + "…" else last.title
            resumeBtn.text = "▶ 返回播放 · $shortTitle"
            resumeBar.visibility = View.VISIBLE
        } else {
            resumeBar.visibility = View.GONE
        }
    }

    private fun refreshRails() {
        refreshResumePill()
        val d = { v: Int -> TvUiKit.dp(this, v) }

        // 1. Curated quick live channels (prioritize CCTV-1, CCTV-14 少儿, 湖南卫视, CCTV-3, CCTV-8, CCTV-13)
        val allChannels = HomeCortexApp.instance.liveManager.channels
        liveRail.removeAllViews()
        if (allChannels.isNotEmpty()) {
            liveSection.visibility = View.VISIBLE
            val preferredKeywords = listOf("CCTV-1 ", "CCTV-14", "湖南卫视", "CCTV-3", "CCTV-8 ", "CCTV-13", "CCTV-2", "CCTV-15")
            val picked = linkedSetOf<LiveChannel>()
            for (kw in preferredKeywords) {
                allChannels.firstOrNull { it.name.contains(kw, ignoreCase = true) }?.let { picked.add(it) }
            }
            for (ch in allChannels) {
                if (picked.size >= 10) break
                picked.add(ch)
            }
            picked.forEachIndexed { idx, ch ->
                val globalIndex = allChannels.indexOf(ch).coerceAtLeast(0)
                val btn = TextView(this).apply {
                    text = ch.name
                    setTextColor(Color.WHITE)
                    setTextSize(TypedValue.COMPLEX_UNIT_SP, 16f)
                    typeface = Typeface.DEFAULT_BOLD
                    gravity = Gravity.CENTER
                    maxLines = 1
                    ellipsize = TextUtils.TruncateAt.END
                    setPadding(d(20), d(16), d(20), d(16))
                    setBackgroundResource(R.drawable.bg_card_selector)
                    TvUiKit.attachFocusScale(this, 1.05f)
                    setOnClickListener {
                        PlayerBus.launchPlayback(
                            this@MainActivity,
                            PlayRequest(
                                mode = "live",
                                title = ch.name,
                                url = ch.urls.first(),
                                headers = ch.headers,
                                liveChannels = allChannels,
                                liveIndex = globalIndex
                            )
                        )
                    }
                }
                liveRail.addView(
                    btn,
                    LinearLayout.LayoutParams(d(186), d(76)).apply { if (idx > 0) leftMargin = d(14) }
                )
            }
        } else {
            liveSection.visibility = View.GONE
        }

        // 2. Continue watching (clean title-only cards)
        val history = HomeCortexApp.instance.configStore.loadHistory().take(8)
        historyRail.removeAllViews()
        if (history.isNotEmpty()) {
            historySection.visibility = View.VISIBLE
            history.forEachIndexed { idx, item ->
                val label = if (item.episodeName.isNotBlank()) "${item.title} · ${item.episodeName}" else item.title
                val btn = TextView(this).apply {
                    text = label
                    setTextColor(Color.parseColor("#E2E8F0"))
                    setTextSize(TypedValue.COMPLEX_UNIT_SP, 15f)
                    typeface = Typeface.DEFAULT_BOLD
                    gravity = Gravity.CENTER_VERTICAL
                    maxLines = 1
                    ellipsize = TextUtils.TruncateAt.END
                    setPadding(d(20), d(16), d(20), d(16))
                    setBackgroundResource(R.drawable.bg_card_selector)
                    TvUiKit.attachFocusScale(this, 1.05f)
                    setOnClickListener {
                        if (item.mode == "live") {
                            PlayerBus.launchLiveDirect(this@MainActivity, item.title)
                        } else if (item.url.isNotBlank()) {
                            PlayerBus.launchPlayback(
                                this@MainActivity,
                                PlayRequest(
                                    mode = item.mode,
                                    title = item.title,
                                    url = item.url,
                                    startPositionMs = item.positionMs
                                )
                            )
                        }
                    }
                }
                historyRail.addView(
                    btn,
                    LinearLayout.LayoutParams(d(220), d(68)).apply { if (idx > 0) leftMargin = d(14) }
                )
            }
        } else {
            historySection.visibility = View.GONE
        }
        if (currentFocus == null && ::firstCard.isInitialized) {
            firstCard.requestFocus()
        }
    }

    private fun loadVodRail() {
        val cfg = HomeCortexApp.instance.configStore.load()
        if (cfg.vodSources.isEmpty()) return
        scope.launch {
            val items = HomeCortexApp.instance.vodManager.browseLatest(limitPerSource = 12)
            if (items.isEmpty()) return@launch
            val d = { v: Int -> TvUiKit.dp(this@MainActivity, v) }
            vodRail.removeAllViews()
            vodSection.visibility = View.VISIBLE
            items.take(14).forEachIndexed { idx, item ->
                val card = FrameLayout(this@MainActivity).apply {
                    setBackgroundResource(R.drawable.bg_card_selector)
                    clipToOutline = true
                    TvUiKit.attachFocusScale(this, 1.06f)

                    val img = ImageView(this@MainActivity).apply {
                        scaleType = ImageView.ScaleType.CENTER_CROP
                    }
                    if (item.cover.startsWith("http")) {
                        Glide.with(this@MainActivity).load(item.cover).centerCrop().into(img)
                    }
                    addView(img, FrameLayout.LayoutParams(FrameLayout.LayoutParams.MATCH_PARENT, FrameLayout.LayoutParams.MATCH_PARENT))

                    val scrim = View(this@MainActivity).apply {
                        background = GradientDrawable(
                            GradientDrawable.Orientation.TOP_BOTTOM,
                            intArrayOf(Color.TRANSPARENT, Color.parseColor("#E6080A10"))
                        )
                    }
                    addView(scrim, FrameLayout.LayoutParams(FrameLayout.LayoutParams.MATCH_PARENT, d(82), Gravity.BOTTOM))

                    addView(
                        TextView(this@MainActivity).apply {
                            text = item.title
                            setTextColor(Color.WHITE)
                            setTextSize(TypedValue.COMPLEX_UNIT_SP, 14f)
                            typeface = Typeface.DEFAULT_BOLD
                            maxLines = 1
                            ellipsize = TextUtils.TruncateAt.END
                            setPadding(d(12), d(8), d(12), d(12))
                        },
                        FrameLayout.LayoutParams(FrameLayout.LayoutParams.MATCH_PARENT, FrameLayout.LayoutParams.WRAP_CONTENT, Gravity.BOTTOM)
                    )

                    setOnClickListener {
                        val eps = item.allEpisodes()
                        if (eps.isNotEmpty()) {
                            PlayerBus.launchPlayback(
                                this@MainActivity,
                                PlayRequest(
                                    mode = "vod",
                                    title = item.title,
                                    url = eps.first().url,
                                    headers = item.headers,
                                    vodItem = item,
                                    vodEpisodes = eps,
                                    episodeIndex = 0
                                )
                            )
                        }
                    }
                }
                vodRail.addView(
                    card,
                    LinearLayout.LayoutParams(d(156), d(220)).apply { if (idx > 0) leftMargin = d(14) }
                )
            }
        }
    }
}
