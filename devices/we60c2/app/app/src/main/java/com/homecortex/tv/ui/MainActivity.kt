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
import com.bumptech.glide.load.engine.DiskCacheStrategy
import com.homecortex.tv.HomeCortexApp
import com.homecortex.tv.R
import com.homecortex.tv.agent.CloudAgentService
import com.homecortex.tv.model.LiveChannel
import com.homecortex.tv.model.VodItem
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
 * HomeCortex TV 2.0 — Apple TV / Infuse 极简影院风大屏首页：
 * - 极简单行顶栏导航（首页 · 看电视 · 电影 · 电视剧 · 动画片 · 投屏）
 * - 首屏沉浸式 Hero 电影焦点横幅（随下方海报焦点动态平滑联动预览）
 * - 磁盘缓存 0.05s 秒开渲染，后台静默刷新最新片单与直播频道
 */
class MainActivity : AppCompatActivity() {
    private val scope = CoroutineScope(Dispatchers.Main + Job())
    private val handler = Handler(Looper.getMainLooper())
    private val timeFmt = SimpleDateFormat("HH:mm", Locale.CHINA)

    private lateinit var clockText: TextView
    private lateinit var resumeBar: LinearLayout
    private lateinit var resumeBtn: TextView
    private lateinit var firstFocusTarget: View

    // Hero Banner Views
    private lateinit var heroBgImg: ImageView
    private lateinit var heroTagTv: TextView
    private lateinit var heroTitleTv: TextView
    private lateinit var heroDescTv: TextView
    private lateinit var heroPlayBtn: TextView
    private lateinit var heroDetailBtn: TextView
    private var currentHeroItem: VodItem? = null

    // Rails
    private lateinit var liveSection: LinearLayout
    private lateinit var liveRail: LinearLayout
    private lateinit var historySection: LinearLayout
    private lateinit var historyRail: LinearLayout
    private lateinit var hotSection: LinearLayout
    private lateinit var hotRail: LinearLayout
    private lateinit var movieSection: LinearLayout
    private lateinit var movieRail: LinearLayout
    private lateinit var seriesSection: LinearLayout
    private lateinit var seriesRail: LinearLayout
    private lateinit var kidsSection: LinearLayout
    private lateinit var kidsRail: LinearLayout

    private val stateListener: () -> Unit = {
        handler.post { refreshLiveAndHistoryRails() }
    }

    private val clockTicker = object : Runnable {
        override fun run() {
            clockText.text = timeFmt.format(Date())
            handler.postDelayed(this, 15_000)
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        CloudAgentService.ensureStarted(this)
        setContentView(buildRootView())
        HomeCortexApp.instance.addStateListener(stateListener)
        handler.post(clockTicker)

        // 1. 瞬时从本地缓存渲染直播、历史与海报墙（零白屏等待）
        refreshLiveAndHistoryRails()
        hydrateShelvesFromDiskCache()
        firstFocusTarget.requestFocus()

        // 2. 后台静默刷新云端最新数据
        refreshVodShelvesFromCloud()
    }

    override fun onResume() {
        super.onResume()
        PlayerBus.updateState {
            if (PlayerBus.activePlayer == null) it.copy(mode = "home", playing = false) else it
        }
        refreshLiveAndHistoryRails()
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

        // ==================== 1. 极简顶部导航栏 ====================
        val topBar = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            clipChildren = false
            clipToPadding = false
            setPadding(d(40), d(18), d(40), d(12))
        }

        val navRow = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            clipChildren = false
            clipToPadding = false
        }

        val navSpecs = listOf(
            Triple("首页", true) { /* already home */ },
            Triple("看电视", false) { PlayerBus.launchLiveDirect(this) },
            Triple("电影", false) { openVod("movie", "电影") },
            Triple("电视剧", false) { openVod("tv", "电视剧") },
            Triple("动画片", false) { openVod("kids", "动画片") },
            Triple("投屏", false) { startActivity(Intent(this, CastActivity::class.java)) }
        )

        navSpecs.forEachIndexed { idx, (label, selected, action) ->
            val pill = TvUiKit.makeNavPill(this, label, selected = selected) { action() }
            if (idx == 0) firstFocusTarget = pill
            navRow.addView(
                pill,
                LinearLayout.LayoutParams(LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT).apply {
                    if (idx > 0) leftMargin = d(8)
                }
            )
        }
        topBar.addView(navRow, LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f))

        // 右侧：续播胶囊 + 搜索 + 设置 + 时钟
        resumeBar = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            clipChildren = false
            clipToPadding = false
            visibility = View.GONE
            resumeBtn = TvUiKit.makeNavPill(this@MainActivity, "▶ 返回播放", selected = true) {
                PlayerBus.resumeLastSession(this@MainActivity)
            }
            addView(resumeBtn)
        }
        topBar.addView(resumeBar, LinearLayout.LayoutParams(LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT).apply {
            rightMargin = d(12)
        })

        val searchBtn = TvUiKit.makeIconButton(this, R.drawable.ic_search) {
            openVod("search", "搜索")
        }
        val settingsBtn = TvUiKit.makeIconButton(this, R.drawable.ic_settings) {
            startActivity(Intent(this, SettingsActivity::class.java))
        }
        clockText = TextView(this).apply {
            setTextColor(Color.parseColor("#CBD5E1"))
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 20f)
            typeface = Typeface.create("sans-serif-light", Typeface.NORMAL)
            setPadding(d(16), 0, 0, 0)
        }
        topBar.addView(searchBtn, LinearLayout.LayoutParams(d(38), d(38)))
        topBar.addView(settingsBtn, LinearLayout.LayoutParams(d(38), d(38)).apply { leftMargin = d(10) })
        topBar.addView(clockText)
        outer.addView(topBar)

        // ==================== 2. 主滚动舞台 ====================
        val scroll = ScrollView(this).apply {
            isVerticalScrollBarEnabled = false
            clipChildren = false
            clipToPadding = false
        }
        val body = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            clipChildren = false
            clipToPadding = false
            setPadding(d(40), d(4), d(40), d(36))
        }

        // 2.1 首屏沉浸式电影 Hero 横幅（Apple TV+ 风格）
        body.addView(buildHeroBanner(), LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, d(270)))

        // 2.2 常看直播（紧凑精致玻璃胶囊，一键看台）
        liveRail = makeRailContainer()
        liveSection = buildSection("常看直播", liveRail, topPadDp = 18)
        body.addView(liveSection)

        // 2.3 接着看（带暖金进度条）
        historyRail = makeRailContainer()
        historySection = buildSection("接着看", historyRail, topPadDp = 18)
        body.addView(historySection)

        // 2.4 正在热播 / 精选电影 / 热门剧集 / 少儿动画
        hotRail = makeRailContainer()
        hotSection = buildSection("正在热播", hotRail, topPadDp = 18)
        body.addView(hotSection)

        movieRail = makeRailContainer()
        movieSection = buildSection("精选电影", movieRail, topPadDp = 20)
        body.addView(movieSection)

        seriesRail = makeRailContainer()
        seriesSection = buildSection("热门剧集", seriesRail, topPadDp = 20)
        body.addView(seriesSection)

        kidsRail = makeRailContainer()
        kidsSection = buildSection("少儿与动画", kidsRail, topPadDp = 20)
        body.addView(kidsSection)

        scroll.addView(body)
        outer.addView(scroll, LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, 0, 1f))
        return outer
    }

    private fun buildHeroBanner(): FrameLayout {
        val d = { v: Int -> TvUiKit.dp(this, v) }
        val card = FrameLayout(this).apply {
            background = GradientDrawable().apply {
                setColor(Color.parseColor("#131722"))
                setStroke(d(1), Color.parseColor("#1AFFFFFF"))
                cornerRadius = d(20).toFloat()
            }
            clipToOutline = true
        }

        heroBgImg = ImageView(this).apply {
            scaleType = ImageView.ScaleType.CENTER_CROP
            alpha = 0.88f
        }
        card.addView(
            heroBgImg,
            FrameLayout.LayoutParams(d(620), FrameLayout.LayoutParams.MATCH_PARENT, Gravity.END)
        )

        // 电影院横向渐隐暗角（左深右透，文字永不花眼）
        val leftScrim = View(this).apply {
            background = GradientDrawable(
                GradientDrawable.Orientation.LEFT_RIGHT,
                intArrayOf(
                    Color.parseColor("#FF10131C"),
                    Color.parseColor("#F510131C"),
                    Color.parseColor("#9910131C"),
                    Color.parseColor("#1510131C")
                )
            )
        }
        card.addView(leftScrim, FrameLayout.LayoutParams(FrameLayout.LayoutParams.MATCH_PARENT, FrameLayout.LayoutParams.MATCH_PARENT))

        val bottomScrim = View(this).apply {
            background = GradientDrawable(
                GradientDrawable.Orientation.TOP_BOTTOM,
                intArrayOf(Color.TRANSPARENT, Color.parseColor("#B80B0D12"))
            )
        }
        card.addView(bottomScrim, FrameLayout.LayoutParams(FrameLayout.LayoutParams.MATCH_PARENT, d(90), Gravity.BOTTOM))

        val infoCol = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            gravity = Gravity.CENTER_VERTICAL
            clipChildren = false
            clipToPadding = false
            setPadding(d(34), d(22), d(34), d(22))
        }

        heroTagTv = TextView(this).apply {
            text = "今日精选 · 电视直连"
            setTextColor(TvUiKit.COLOR_GOLD)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12.5f)
            typeface = Typeface.DEFAULT_BOLD
        }
        heroTitleTv = TextView(this).apply {
            text = "开启高清客厅影院"
            setTextColor(Color.WHITE)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 30f)
            typeface = Typeface.DEFAULT_BOLD
            maxLines = 1
            ellipsize = TextUtils.TruncateAt.END
            setPadding(0, d(6), 0, d(6))
        }
        heroDescTv = TextView(this).apply {
            text = "云端自动维护高清点播与国内直播源，按遥控器浏览下方电影、电视剧与少儿动画，或直接对小爱说你想看的节目。"
            setTextColor(Color.parseColor("#A7B1C4"))
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 13.5f)
            maxLines = 2
            ellipsize = TextUtils.TruncateAt.END
            setLineSpacing(d(3).toFloat(), 1.15f)
        }

        val btnRow = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            clipChildren = false
            clipToPadding = false
            setPadding(0, d(18), 0, 0)
        }
        heroPlayBtn = TvUiKit.makeGlassCta(this, "▶ 立即观看", primary = true) {
            val target = currentHeroItem
            if (target != null) {
                playVodItemDirectly(target)
            } else {
                PlayerBus.launchLiveDirect(this)
            }
        }
        heroDetailBtn = TvUiKit.makeGlassCta(this, "查看详情", primary = false) {
            val target = currentHeroItem
            if (target != null) {
                openVodDetail(target)
            } else {
                openVod("movie", "电影")
            }
        }
        btnRow.addView(heroPlayBtn)
        btnRow.addView(
            heroDetailBtn,
            LinearLayout.LayoutParams(LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT).apply {
                leftMargin = d(12)
            }
        )

        infoCol.addView(heroTagTv)
        infoCol.addView(heroTitleTv)
        infoCol.addView(heroDescTv, LinearLayout.LayoutParams(d(540), LinearLayout.LayoutParams.WRAP_CONTENT))
        infoCol.addView(btnRow)

        card.addView(infoCol, FrameLayout.LayoutParams(FrameLayout.LayoutParams.MATCH_PARENT, FrameLayout.LayoutParams.MATCH_PARENT))
        return card
    }

    private fun updateHero(item: VodItem) {
        if (currentHeroItem?.id == item.id && currentHeroItem?.title == item.title) return
        currentHeroItem = item
        val meta = listOf(item.category, item.year, item.area, item.remarks)
            .filter { it.isNotBlank() }
            .take(4)
            .joinToString("  ·  ")
        heroTagTv.text = if (meta.isNotBlank()) meta else "精选推荐"
        heroTitleTv.text = item.title
        heroDescTv.text = item.description.ifBlank {
            listOf(item.director, item.actors).filter { it.isNotBlank() }.joinToString(" · ")
                .ifBlank { "云端已匹配 ${item.playGroups.size.coerceAtLeast(1)} 条高速直连线路，点击立即播放。" }
        }
        heroPlayBtn.text = if (item.allEpisodes().size > 1) "▶ 播放第 1 集" else "▶ 立即播放"
        heroDetailBtn.text = "选集与详情"
        if (item.cover.startsWith("http")) {
            Glide.with(this)
                .load(item.cover)
                .diskCacheStrategy(DiskCacheStrategy.ALL)
                .centerCrop()
                .into(heroBgImg)
        }
    }

    private fun makeRailContainer(): LinearLayout {
        val d = { v: Int -> TvUiKit.dp(this, v) }
        return LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            clipChildren = false
            clipToPadding = false
            setPadding(d(4), d(6), d(16), d(10))
        }
    }

    private fun buildSection(title: String, container: LinearLayout, topPadDp: Int = 18): LinearLayout {
        val d = { v: Int -> TvUiKit.dp(this, v) }
        return LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            clipChildren = false
            clipToPadding = false
            setPadding(0, d(topPadDp), 0, 0)
            addView(TextView(this@MainActivity).apply {
                text = title
                setTextColor(Color.parseColor("#E5E9F0"))
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 16.5f)
                typeface = Typeface.DEFAULT_BOLD
                setPadding(d(4), 0, 0, d(6))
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

    private fun openVodDetail(item: VodItem) {
        startActivity(
            Intent(this, VodActivity::class.java).apply {
                putExtra("category", "movie")
                putExtra("title", item.title)
                putExtra("direct_vod_json", item.toFullJson().toString())
            }
        )
    }

    private fun playVodItemDirectly(item: VodItem) {
        val eps = item.allEpisodes()
        if (eps.isEmpty()) {
            openVodDetail(item)
            return
        }
        val hist = HomeCortexApp.instance.configStore.findHistory("${item.sourceName}:${item.title}")
        val idx = (hist?.episodeIndex ?: 0).coerceIn(0, eps.size - 1)
        val pos = if (hist != null && hist.episodeIndex == idx) hist.positionMs else 0L
        PlayerBus.launchPlayback(
            this,
            PlayRequest(
                mode = "vod",
                title = item.title,
                url = eps[idx].url,
                headers = item.headers,
                vodItem = item,
                vodEpisodes = eps,
                episodeIndex = idx,
                startPositionMs = pos
            )
        )
    }

    private fun refreshResumePill() {
        val last = PlayerBus.lastSession
        if (last != null && last.title.isNotBlank()) {
            val shortTitle = if (last.title.length > 9) last.title.take(9) + "…" else last.title
            resumeBtn.text = "▶ $shortTitle"
            resumeBar.visibility = View.VISIBLE
        } else {
            resumeBar.visibility = View.GONE
        }
    }

    private fun refreshLiveAndHistoryRails() {
        refreshResumePill()
        val d = { v: Int -> TvUiKit.dp(this, v) }

        // 1. 常看直播（精致深炭灰胶囊 + 红点 LIVE 标志）
        val allChannels = HomeCortexApp.instance.liveManager.channels
        liveRail.removeAllViews()
        if (allChannels.isNotEmpty()) {
            liveSection.visibility = View.VISIBLE
            val preferredKeywords = listOf("CCTV-1 ", "CCTV-14", "湖南卫视", "CCTV-3", "CCTV-6", "CCTV-8 ", "CCTV-13", "浙江卫视", "江苏卫视", "东方卫视")
            val picked = linkedSetOf<LiveChannel>()
            for (kw in preferredKeywords) {
                allChannels.firstOrNull { it.name.contains(kw, ignoreCase = true) }?.let { picked.add(it) }
            }
            for (ch in allChannels) {
                if (picked.size >= 12) break
                picked.add(ch)
            }
            picked.forEachIndexed { idx, ch ->
                val globalIndex = allChannels.indexOf(ch).coerceAtLeast(0)
                val tile = LinearLayout(this).apply {
                    orientation = LinearLayout.HORIZONTAL
                    gravity = Gravity.CENTER_VERTICAL
                    setPadding(d(16), d(12), d(16), d(12))
                    setBackgroundResource(R.drawable.bg_card_selector)
                    TvUiKit.attachFocusScale(this, 1.05f)

                    val dot = View(this@MainActivity).apply {
                        background = GradientDrawable().apply {
                            shape = GradientDrawable.OVAL
                            setColor(TvUiKit.COLOR_LIVE_RED)
                        }
                    }
                    addView(dot, LinearLayout.LayoutParams(d(7), d(7)).apply { rightMargin = d(10) })

                    addView(TextView(this@MainActivity).apply {
                        text = ch.name
                        setTextColor(Color.WHITE)
                        setTextSize(TypedValue.COMPLEX_UNIT_SP, 14.5f)
                        typeface = Typeface.DEFAULT_BOLD
                        maxLines = 1
                        ellipsize = TextUtils.TruncateAt.END
                    })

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
                    tile,
                    LinearLayout.LayoutParams(d(170), d(54)).apply { if (idx > 0) leftMargin = d(12) }
                )
            }
        } else {
            liveSection.visibility = View.GONE
        }

        // 2. 接着看（带底部暖琥珀金进度条）
        val history = HomeCortexApp.instance.configStore.loadHistory().take(8)
        historyRail.removeAllViews()
        if (history.isNotEmpty()) {
            historySection.visibility = View.VISIBLE
            history.forEachIndexed { idx, item ->
                val card = FrameLayout(this).apply {
                    setBackgroundResource(R.drawable.bg_card_selector)
                    clipToOutline = true
                    TvUiKit.attachFocusScale(this, 1.05f)

                    val inner = LinearLayout(this@MainActivity).apply {
                        orientation = LinearLayout.VERTICAL
                        gravity = Gravity.CENTER_VERTICAL
                        setPadding(d(16), d(12), d(16), d(14))
                        addView(TextView(this@MainActivity).apply {
                            text = item.title
                            setTextColor(Color.WHITE)
                            setTextSize(TypedValue.COMPLEX_UNIT_SP, 14.5f)
                            typeface = Typeface.DEFAULT_BOLD
                            maxLines = 1
                            ellipsize = TextUtils.TruncateAt.END
                        })
                        val sub = when {
                            item.mode == "live" -> "电视直播 · 点击继续观看"
                            item.episodeName.isNotBlank() -> "${item.episodeName} · 已看 ${item.positionMs / 60000} 分钟"
                            else -> "已看 ${item.positionMs / 60000} 分钟"
                        }
                        addView(TextView(this@MainActivity).apply {
                            text = sub
                            setTextColor(TvUiKit.COLOR_TEXT_MUTED)
                            setTextSize(TypedValue.COMPLEX_UNIT_SP, 11.5f)
                            maxLines = 1
                            ellipsize = TextUtils.TruncateAt.END
                            setPadding(0, d(4), 0, 0)
                        })
                    }
                    addView(inner, FrameLayout.LayoutParams(FrameLayout.LayoutParams.MATCH_PARENT, FrameLayout.LayoutParams.MATCH_PARENT))

                    if (item.mode == "vod" && item.durationMs > 0L) {
                        val ratio = (item.positionMs.toFloat() / item.durationMs.toFloat()).coerceIn(0.05f, 1f)
                        val track = FrameLayout(this@MainActivity).apply {
                            setBackgroundColor(Color.parseColor("#24FFFFFF"))
                            val bar = View(this@MainActivity).apply { setBackgroundColor(TvUiKit.COLOR_GOLD) }
                            addView(bar, FrameLayout.LayoutParams((d(220) * ratio).toInt(), FrameLayout.LayoutParams.MATCH_PARENT))
                        }
                        addView(track, FrameLayout.LayoutParams(FrameLayout.LayoutParams.MATCH_PARENT, d(3), Gravity.BOTTOM))
                    }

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
                    card,
                    LinearLayout.LayoutParams(d(220), d(70)).apply { if (idx > 0) leftMargin = d(12) }
                )
            }
        } else {
            historySection.visibility = View.GONE
        }
    }

    private fun hydrateShelvesFromDiskCache() {
        val mgr = HomeCortexApp.instance.vodManager
        val cachedLatest = mgr.readDiskShelf("home:latest")
        if (cachedLatest.isNotEmpty()) {
            renderPosterRail(hotSection, hotRail, cachedLatest, updateHeroFirst = true)
        }
        val cachedMovie = mgr.readDiskShelf("home:movie")
        if (cachedMovie.isNotEmpty()) {
            renderPosterRail(movieSection, movieRail, cachedMovie, updateHeroFirst = currentHeroItem == null)
        }
        val cachedSeries = mgr.readDiskShelf("home:tv")
        if (cachedSeries.isNotEmpty()) {
            renderPosterRail(seriesSection, seriesRail, cachedSeries, updateHeroFirst = false)
        }
        val cachedKids = mgr.readDiskShelf("home:kids")
        if (cachedKids.isNotEmpty()) {
            renderPosterRail(kidsSection, kidsRail, cachedKids, updateHeroFirst = false)
        }
    }

    private fun refreshVodShelvesFromCloud() {
        val cfg = HomeCortexApp.instance.configStore.load()
        if (cfg.vodSources.isEmpty()) return
        val mgr = HomeCortexApp.instance.vodManager

        scope.launch {
            val latest = mgr.browseLatest(limitPerSource = 14)
            if (latest.isNotEmpty()) {
                renderPosterRail(hotSection, hotRail, latest, updateHeroFirst = currentHeroItem == null)
            }
            val movies = mgr.browseSectionShelf("movie", limit = 14)
            if (movies.isNotEmpty()) {
                renderPosterRail(movieSection, movieRail, movies, updateHeroFirst = currentHeroItem == null)
            }
            val series = mgr.browseSectionShelf("tv", limit = 14)
            if (series.isNotEmpty()) {
                renderPosterRail(seriesSection, seriesRail, series, updateHeroFirst = false)
            }
            val kids = mgr.browseSectionShelf("kids", limit = 14)
            if (kids.isNotEmpty()) {
                renderPosterRail(kidsSection, kidsRail, kids, updateHeroFirst = false)
            }
        }
    }

    private fun renderPosterRail(
        section: LinearLayout,
        rail: LinearLayout,
        items: List<VodItem>,
        updateHeroFirst: Boolean
    ) {
        val d = { v: Int -> TvUiKit.dp(this, v) }
        rail.removeAllViews()
        if (items.isEmpty()) {
            section.visibility = View.GONE
            return
        }
        section.visibility = View.VISIBLE
        if (updateHeroFirst && items.isNotEmpty()) {
            updateHero(items.first())
        }
        items.take(14).forEachIndexed { idx, item ->
            val card = TvUiKit.buildCinemaPosterCard(
                ctx = this,
                item = item,
                posterWidthDp = 146,
                posterHeightDp = 208,
                onFocusChanged = { focused -> if (focused) updateHero(item) },
                onClick = { openVodDetail(item) }
            )
            rail.addView(
                card,
                LinearLayout.LayoutParams(
                    LinearLayout.LayoutParams.WRAP_CONTENT,
                    LinearLayout.LayoutParams.WRAP_CONTENT
                ).apply { if (idx > 0) leftMargin = d(16) }
            )
        }
    }
}
