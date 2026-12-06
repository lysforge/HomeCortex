package com.homecortex.tv.ui

import android.app.AlertDialog
import android.graphics.Color
import android.graphics.Typeface
import android.graphics.drawable.GradientDrawable
import android.os.Bundle
import android.text.TextUtils
import android.util.TypedValue
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
import android.view.WindowManager
import android.view.inputmethod.EditorInfo
import android.widget.EditText
import android.widget.FrameLayout
import android.widget.HorizontalScrollView
import android.widget.ImageView
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import android.widget.Toast
import androidx.appcompat.app.AppCompatActivity
import androidx.recyclerview.widget.GridLayoutManager
import androidx.recyclerview.widget.RecyclerView
import com.bumptech.glide.Glide
import com.homecortex.tv.HomeCortexApp
import com.homecortex.tv.R
import com.homecortex.tv.data.SourceHealth
import com.homecortex.tv.model.Episode
import com.homecortex.tv.model.VodCategory
import com.homecortex.tv.model.VodItem
import com.homecortex.tv.player.PlayRequest
import com.homecortex.tv.player.PlayerBus
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.launch

/**
 * Fast, FongMi/TV-inspired VOD browser for 电影 / 电视剧 / 动画片 / 搜索:
 * - Queries ONLY the fastest verified alive source (~0.6s) with instant 5-min caching.
 * - Compact Genre (类型) / Area (地区) / Year (年份) filter strip + 1-click Source Switcher.
 * - Infinite scroll pagination.
 * - Full-screen Cinema Detail & Episode Grid overlay with 1-click resume and cross-site source switch.
 */
class VodActivity : AppCompatActivity() {
    private val scope = CoroutineScope(Dispatchers.Main + Job())
    private var activeLoadJob: Job? = null

    private lateinit var rootFrame: FrameLayout
    private lateinit var browseContainer: LinearLayout
    private lateinit var sourceBtn: TextView
    private lateinit var searchBarContainer: LinearLayout
    private lateinit var searchInput: EditText
    private lateinit var filterPanel: LinearLayout
    private lateinit var genreRow: LinearLayout
    private lateinit var areaRow: LinearLayout
    private lateinit var yearRow: LinearLayout
    private lateinit var statusTv: TextView
    private lateinit var gridRv: RecyclerView

    // Full-screen Cinema Detail overlay
    private lateinit var detailOverlay: ScrollView
    private lateinit var detailBody: LinearLayout
    private var lastFocusedBeforeDetail: View? = null

    private var section: String = "movie" // "movie" | "tv" | "kids" | "search"
    private var pageTitle: String = "电影"
    private var isSearchMode: Boolean = false

    private var aliveSources: List<SourceHealth> = emptyList()
    private var activeSource: SourceHealth? = null
    private var sectionCategories: List<VodCategory> = emptyList()

    private var selectedTypeId: String = ""
    private var selectedGenreName: String = "全部"
    private var selectedArea: String = "全部"
    private var selectedYear: String = "全部"
    private var currentPage: Int = 1
    private var hasMorePages: Boolean = false
    private var isLoadingMore: Boolean = false

    private val displayedItems = mutableListOf<VodItem>()
    private lateinit var vodAdapter: VodAdapter

    private val areaOptions = listOf("全部", "大陆", "香港", "台湾", "美国", "日本", "韩国", "欧洲", "泰国")
    private val yearOptions = listOf("全部", "2026", "2025", "2024", "2023", "2022", "2021", "更早")

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        window.setSoftInputMode(WindowManager.LayoutParams.SOFT_INPUT_STATE_ALWAYS_HIDDEN)
        section = intent.getStringExtra("category") ?: "movie"
        pageTitle = intent.getStringExtra("title") ?: when (section) {
            "kids" -> "动画片"
            "tv" -> "电视剧"
            "search", "all" -> "搜索"
            else -> "电影"
        }
        isSearchMode = (section == "search" || section == "all")

        setContentView(buildRootView())
        bootstrapSources()
    }

    override fun onDestroy() {
        activeLoadJob?.cancel()
        super.onDestroy()
    }

    @Deprecated("Handle detail overlay back cleanly")
    override fun onBackPressed() {
        if (detailOverlay.visibility == View.VISIBLE) {
            closeDetailOverlay()
            return
        }
        super.onBackPressed()
    }

    private fun buildRootView(): View {
        val d = { v: Int -> TvUiKit.dp(this, v) }
        rootFrame = FrameLayout(this).apply {
            setBackgroundResource(R.drawable.bg_cinema_backdrop)
        }

        browseContainer = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            clipChildren = false
            clipToPadding = false
        }

        // === TOP HEADER ===
        val rightActions = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            clipChildren = false
            clipToPadding = false
        }
        sourceBtn = TvUiKit.makeNavPill(this, "片源加载中...") {
            showSourcePicker()
        }
        val toggleSearchBtn = TvUiKit.makeNavPill(this, if (isSearchMode) "分类" else "搜索") {
            if (searchBarContainer.visibility == View.VISIBLE) {
                searchBarContainer.visibility = View.GONE
                filterPanel.visibility = View.VISIBLE
                isSearchMode = false
                loadFilteredPage(reset = true)
            } else {
                searchBarContainer.visibility = View.VISIBLE
                filterPanel.visibility = View.GONE
                isSearchMode = true
                searchInput.requestFocus()
            }
        }
        rightActions.addView(sourceBtn)
        rightActions.addView(
            toggleSearchBtn,
            LinearLayout.LayoutParams(LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT).apply {
                leftMargin = d(10)
            }
        )
        browseContainer.addView(
            TvUiKit.makeHeaderBar(
                this,
                title = pageTitle,
                rightContent = rightActions,
                onBack = { finish() }
            )
        )

        // === OPTIONAL SEARCH BAR (shown in Search mode or when Search button clicked) ===
        searchBarContainer = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            clipChildren = false
            clipToPadding = false
            setPadding(d(36), 0, d(36), d(8))
            visibility = if (isSearchMode) View.VISIBLE else View.GONE

            val row = LinearLayout(this@VodActivity).apply {
                orientation = LinearLayout.HORIZONTAL
                gravity = Gravity.CENTER_VERTICAL
                clipChildren = false
                clipToPadding = false
            }
            searchInput = EditText(this@VodActivity).apply {
                hint = "输入电影、电视剧或动画片名称..."
                setHintTextColor(Color.parseColor("#64748B"))
                setTextColor(Color.WHITE)
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 15f)
                setSingleLine(true)
                imeOptions = EditorInfo.IME_ACTION_SEARCH
                setPadding(d(18), d(10), d(18), d(10))
                setBackgroundResource(R.drawable.bg_card_selector)
                setOnEditorActionListener { _, _, _ ->
                    performKeywordSearch(text.toString())
                    true
                }
            }
            val goBtn = TvUiKit.makeGlassCta(this@VodActivity, "搜索", primary = true) {
                performKeywordSearch(searchInput.text.toString())
            }
            row.addView(searchInput, LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f))
            row.addView(goBtn, LinearLayout.LayoutParams(LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT).apply {
                leftMargin = d(12)
            })
            addView(row)

            // Quick hot keywords for kids & family
            val hotScroll = HorizontalScrollView(this@VodActivity).apply {
                isHorizontalScrollBarEnabled = false
                setPadding(0, d(8), 0, 0)
            }
            val hotRow = LinearLayout(this@VodActivity).apply { orientation = LinearLayout.HORIZONTAL }
            val hots = listOf("小猪佩奇", "汪汪队", "熊出没", "猫和老鼠", "奥特曼", "三国演义", "西游记", "甄嬛传", "庆余年")
            hots.forEachIndexed { i, kw ->
                val p = makeFilterChip(kw, selected = false) {
                    searchInput.setText(kw)
                    performKeywordSearch(kw)
                }
                hotRow.addView(p, LinearLayout.LayoutParams(LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT).apply {
                    if (i > 0) leftMargin = d(8)
                })
            }
            hotScroll.addView(hotRow)
            addView(hotScroll)
        }
        browseContainer.addView(searchBarContainer)

        // === COMPACT 3-ROW FILTER BAR: 类型 / 地区 / 年份 ===
        filterPanel = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            clipChildren = false
            clipToPadding = false
            setPadding(d(36), 0, d(36), d(6))
            visibility = if (isSearchMode) View.GONE else View.VISIBLE

            genreRow = LinearLayout(this@VodActivity).apply {
                orientation = LinearLayout.HORIZONTAL
                gravity = Gravity.CENTER_VERTICAL
            }
            areaRow = LinearLayout(this@VodActivity).apply {
                orientation = LinearLayout.HORIZONTAL
                gravity = Gravity.CENTER_VERTICAL
            }
            yearRow = LinearLayout(this@VodActivity).apply {
                orientation = LinearLayout.HORIZONTAL
                gravity = Gravity.CENTER_VERTICAL
            }

            addView(buildLabeledFilterRow("类型", genreRow))
            addView(buildLabeledFilterRow("地区", areaRow).apply { setPadding(0, d(5), 0, 0) })
            addView(buildLabeledFilterRow("年份", yearRow).apply { setPadding(0, d(5), 0, 0) })
        }
        browseContainer.addView(filterPanel)

        // === STATUS LINE ===
        statusTv = TextView(this).apply {
            setTextColor(Color.parseColor("#8B9BB4"))
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
            setPadding(d(38), d(2), d(38), d(4))
        }
        browseContainer.addView(statusTv)

        // === 5-COLUMN POSTER GRID ===
        vodAdapter = VodAdapter(displayedItems)
        gridRv = RecyclerView(this).apply {
            layoutManager = GridLayoutManager(this@VodActivity, 5)
            adapter = vodAdapter
            setPadding(d(30), d(2), d(30), d(24))
            clipToPadding = false
            clipChildren = false
        }
        browseContainer.addView(gridRv, LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, 0, 1f))
        rootFrame.addView(browseContainer, FrameLayout.LayoutParams(FrameLayout.LayoutParams.MATCH_PARENT, FrameLayout.LayoutParams.MATCH_PARENT))

        // === FULL-SCREEN CINEMA DETAIL & EPISODE OVERLAY ===
        detailOverlay = ScrollView(this).apply {
            setBackgroundResource(R.drawable.bg_cinema_backdrop)
            isVerticalScrollBarEnabled = false
            visibility = View.GONE
            detailBody = LinearLayout(this@VodActivity).apply {
                orientation = LinearLayout.VERTICAL
                clipChildren = false
                clipToPadding = false
                setPadding(d(42), d(26), d(42), d(36))
            }
            addView(detailBody)
        }
        rootFrame.addView(detailOverlay, FrameLayout.LayoutParams(FrameLayout.LayoutParams.MATCH_PARENT, FrameLayout.LayoutParams.MATCH_PARENT))

        rebuildAreaAndYearRows()
        return rootFrame
    }

    private fun buildLabeledFilterRow(label: String, container: LinearLayout): LinearLayout {
        val d = { v: Int -> TvUiKit.dp(this, v) }
        return LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            clipChildren = false
            clipToPadding = false
            addView(TextView(this@VodActivity).apply {
                text = label
                setTextColor(Color.parseColor("#7E8CA4"))
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
                typeface = Typeface.DEFAULT_BOLD
                setPadding(0, 0, d(12), 0)
            })
            val hs = HorizontalScrollView(this@VodActivity).apply {
                isHorizontalScrollBarEnabled = false
                clipChildren = false
                clipToPadding = false
                addView(container)
            }
            addView(hs, LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f))
        }
    }

    private fun makeFilterChip(text: String, selected: Boolean, onClick: () -> Unit): TextView {
        val d = { v: Int -> TvUiKit.dp(this, v) }
        val normalBg = GradientDrawable().apply {
            setColor(if (selected) Color.parseColor("#2B38BDF8") else Color.parseColor("#12FFFFFF"))
            if (selected) setStroke(d(1), Color.parseColor("#6638BDF8"))
            cornerRadius = d(999).toFloat()
        }
        val focusBg = GradientDrawable().apply {
            setColor(Color.WHITE)
            cornerRadius = d(999).toFloat()
        }
        return TextView(this).apply {
            this.text = text
            setTextColor(if (selected) Color.parseColor("#7DD3FC") else Color.parseColor("#CBD5E1"))
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
            typeface = if (selected) Typeface.DEFAULT_BOLD else Typeface.DEFAULT
            gravity = Gravity.CENTER
            setPadding(d(14), d(5), d(14), d(5))
            background = normalBg
            TvUiKit.attachFocusScale(this, 1.05f) { focused ->
                background = if (focused) focusBg else normalBg
                setTextColor(
                    when {
                        focused -> Color.parseColor("#080C16")
                        selected -> Color.parseColor("#7DD3FC")
                        else -> Color.parseColor("#CBD5E1")
                    }
                )
            }
            setOnClickListener { onClick() }
        }
    }

    private fun rebuildGenreRow() {
        val d = { v: Int -> TvUiKit.dp(this, v) }
        genreRow.removeAllViews()
        val cats = sectionCategories.ifEmpty { listOf(VodCategory("", "0", "全部")) }
        cats.forEachIndexed { i, cat ->
            val chip = makeFilterChip(cat.name, selected = (cat.name == selectedGenreName)) {
                selectedGenreName = cat.name
                selectedTypeId = cat.id
                rebuildGenreRow()
                loadFilteredPage(reset = true)
            }
            genreRow.addView(chip, LinearLayout.LayoutParams(LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT).apply {
                if (i > 0) leftMargin = d(7)
            })
        }
    }

    private fun rebuildAreaAndYearRows() {
        val d = { v: Int -> TvUiKit.dp(this, v) }
        areaRow.removeAllViews()
        areaOptions.forEachIndexed { i, a ->
            val chip = makeFilterChip(a, selected = (a == selectedArea)) {
                selectedArea = a
                rebuildAreaAndYearRows()
                loadFilteredPage(reset = true)
            }
            areaRow.addView(chip, LinearLayout.LayoutParams(LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT).apply {
                if (i > 0) leftMargin = d(7)
            })
        }
        yearRow.removeAllViews()
        yearOptions.forEachIndexed { i, y ->
            val chip = makeFilterChip(y, selected = (y == selectedYear)) {
                selectedYear = y
                rebuildAreaAndYearRows()
                loadFilteredPage(reset = true)
            }
            yearRow.addView(chip, LinearLayout.LayoutParams(LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT).apply {
                if (i > 0) leftMargin = d(7)
            })
        }
    }

    private fun bootstrapSources() {
        statusTv.text = "正在连接片源..."
        scope.launch {
            val vm = HomeCortexApp.instance.vodManager
            aliveSources = vm.ensureProbed()
            if (aliveSources.isEmpty()) {
                sourceBtn.text = "无可用片源"
                statusTv.text = "暂未找到可用片源，可在后台管理页添加"
                return@launch
            }
            selectSource(vm.getActiveSourceHealth() ?: aliveSources.first(), triggerLoad = !isSearchMode)
            if (isSearchMode) {
                statusTv.text = "输入片名或选择热门词开始搜索"
                searchInput.requestFocus()
            }
        }
    }

    private fun selectSource(health: SourceHealth, triggerLoad: Boolean) {
        val vm = HomeCortexApp.instance.vodManager
        activeSource = health
        vm.preferredSourceUrl = health.cleanUrl
        sourceBtn.text = "${vm.cleanSourceDisplayName(health.source.name)} ▾"

        sectionCategories = vm.categoriesForSection(health, section)
        val firstCat = sectionCategories.firstOrNull()
        selectedGenreName = firstCat?.name ?: "全部"
        selectedTypeId = firstCat?.id ?: ""
        selectedArea = "全部"
        selectedYear = "全部"
        rebuildGenreRow()
        rebuildAreaAndYearRows()
        if (triggerLoad) {
            loadFilteredPage(reset = true)
        }
    }

    private fun showSourcePicker() {
        if (aliveSources.isEmpty()) return
        val vm = HomeCortexApp.instance.vodManager
        val labels = aliveSources.map {
            val sec = String.format("%.1fs", it.latencyMs / 1000.0)
            "${vm.cleanSourceDisplayName(it.source.name)}  ($sec)"
        }.toTypedArray()
        val curIdx = aliveSources.indexOfFirst { it.cleanUrl == activeSource?.cleanUrl }.coerceAtLeast(0)
        AlertDialog.Builder(this, android.R.style.Theme_Material_Dialog_Alert)
            .setTitle("切换片源（仅显示可用高速站）")
            .setSingleChoiceItems(labels, curIdx) { dialog, which ->
                selectSource(aliveSources[which], triggerLoad = !isSearchMode)
                dialog.dismiss()
            }
            .show()
    }

    private fun loadFilteredPage(reset: Boolean) {
        val src = activeSource ?: return
        if (reset) {
            activeLoadJob?.cancel()
            currentPage = 1
            hasMorePages = false
            isLoadingMore = false
            statusTv.text = "加载中..."
        } else {
            if (isLoadingMore || !hasMorePages) return
            isLoadingMore = true
            currentPage++
        }

        val targetPage = currentPage
        val fallbackSubs = if (selectedGenreName == "全部") {
            sectionCategories.drop(1).map { it.id }.filter { it.isNotBlank() }
        } else {
            emptyList()
        }
        activeLoadJob = scope.launch {
            val res = HomeCortexApp.instance.vodManager.browseFiltered(
                health = src,
                typeId = selectedTypeId,
                area = selectedArea,
                year = selectedYear,
                page = targetPage,
                fallbackSubIds = fallbackSubs
            )
            hasMorePages = res.hasMore
            isLoadingMore = false

            if (reset) {
                displayedItems.clear()
                displayedItems.addAll(res.items)
                vodAdapter.notifyDataSetChanged()
                gridRv.scrollToPosition(0)
                if (displayedItems.isNotEmpty() && currentFocus !is EditText) {
                    gridRv.post {
                        gridRv.findViewHolderForAdapterPosition(0)?.itemView?.requestFocus()
                    }
                }
            } else if (res.items.isNotEmpty()) {
                val start = displayedItems.size
                val existingIds = displayedItems.map { it.id }.toSet()
                val added = res.items.filterNot { it.id in existingIds }
                displayedItems.addAll(added)
                vodAdapter.notifyItemRangeInserted(start, added.size)
            }

            statusTv.text = if (displayedItems.isEmpty()) {
                "当前筛选暂无匹配作品，可切换地区、年份或右上角换源"
            } else {
                val filterDesc = listOfNotNull(
                    selectedGenreName.takeIf { it != "全部" },
                    selectedArea.takeIf { it != "全部" },
                    selectedYear.takeIf { it != "全部" }
                ).joinToString(" · ")
                val suffix = if (hasMorePages) " · 向下翻页自动加载更多" else ""
                if (filterDesc.isBlank()) "共 ${displayedItems.size} 部$suffix" else "$filterDesc · 共 ${displayedItems.size} 部$suffix"
            }
        }
    }

    private fun performKeywordSearch(query: String) {
        val q = query.trim()
        if (q.isEmpty()) {
            loadFilteredPage(reset = true)
            return
        }
        activeLoadJob?.cancel()
        hasMorePages = false
        statusTv.text = "正在全站快速搜索「$q」..."
        activeLoadJob = scope.launch {
            val items = HomeCortexApp.instance.vodManager.search(q, categoryHint = section)
            displayedItems.clear()
            displayedItems.addAll(items)
            vodAdapter.notifyDataSetChanged()
            statusTv.text = if (items.isEmpty()) "未找到《$q》，换个关键词试试" else "找到 ${items.size} 部相关作品"
            if (items.isNotEmpty()) {
                gridRv.post {
                    gridRv.findViewHolderForAdapterPosition(0)?.itemView?.requestFocus()
                }
            }
        }
    }

    // ==================== CINEMA DETAIL & EPISODE OVERLAY ====================

    private fun openDetailOverlay(item: VodItem) {
        lastFocusedBeforeDetail = currentFocus
        renderDetailOverlay(item)
        detailOverlay.visibility = View.VISIBLE
        detailOverlay.scrollTo(0, 0)
    }

    private fun closeDetailOverlay() {
        detailOverlay.visibility = View.GONE
        lastFocusedBeforeDetail?.requestFocus()
    }

    private fun renderDetailOverlay(item: VodItem, selectedLineKey: String? = null, selectedRangeIdx: Int = 0) {
        val d = { v: Int -> TvUiKit.dp(this, v) }
        detailBody.removeAllViews()

        // Top back row
        val backRow = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setPadding(0, 0, 0, d(18))
            addView(TvUiKit.makeNavPill(this@VodActivity, "← 返回列表") { closeDetailOverlay() })
        }
        detailBody.addView(backRow)

        // Hero Row: Poster + Info + CTAs
        val heroRow = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            clipChildren = false
            clipToPadding = false
        }

        val posterFrame = FrameLayout(this).apply {
            background = GradientDrawable().apply {
                setColor(Color.parseColor("#161D2E"))
                cornerRadius = d(16).toFloat()
            }
            clipToOutline = true
            val img = ImageView(this@VodActivity).apply {
                scaleType = ImageView.ScaleType.CENTER_CROP
            }
            if (item.cover.startsWith("http")) {
                Glide.with(this@VodActivity).load(item.cover).centerCrop().into(img)
            }
            addView(img, FrameLayout.LayoutParams(FrameLayout.LayoutParams.MATCH_PARENT, FrameLayout.LayoutParams.MATCH_PARENT))
        }
        heroRow.addView(posterFrame, LinearLayout.LayoutParams(d(185), d(258)))

        val infoCol = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            clipChildren = false
            clipToPadding = false
            setPadding(d(28), d(4), 0, 0)
        }
        infoCol.addView(TextView(this).apply {
            text = item.title
            setTextColor(Color.WHITE)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 28f)
            typeface = Typeface.DEFAULT_BOLD
            maxLines = 2
            ellipsize = TextUtils.TruncateAt.END
        })

        val metaParts = listOf(item.year, item.area, item.category, item.remarks, item.sourceName)
            .filter { it.isNotBlank() }
        if (metaParts.isNotEmpty()) {
            infoCol.addView(TextView(this).apply {
                text = metaParts.joinToString("  ·  ")
                setTextColor(Color.parseColor("#93C5FD"))
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 15f)
                typeface = Typeface.DEFAULT_BOLD
                setPadding(0, d(10), 0, 0)
            })
        }

        if (item.actors.isNotBlank()) {
            infoCol.addView(TextView(this).apply {
                text = "主演：${item.actors}"
                setTextColor(Color.parseColor("#94A3B8"))
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
                maxLines = 1
                ellipsize = TextUtils.TruncateAt.END
                setPadding(0, d(8), 0, 0)
            })
        }

        if (item.description.isNotBlank()) {
            infoCol.addView(TextView(this).apply {
                text = item.description
                setTextColor(Color.parseColor("#CBD5E1"))
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 14f)
                maxLines = 3
                ellipsize = TextUtils.TruncateAt.END
                setLineSpacing(d(4).toFloat(), 1.0f)
                setPadding(0, d(10), 0, 0)
            })
        }

        // Determine active line (prefer m3u8)
        val lineEntries = item.playGroups.entries.toList()
        val preferredEntry = when {
            selectedLineKey != null -> lineEntries.firstOrNull { it.key == selectedLineKey }
            else -> lineEntries.firstOrNull { (_, eps) ->
                eps.any { it.url.contains(".m3u8", true) || it.url.contains(".mp4", true) }
            }
        } ?: lineEntries.firstOrNull()
        val activeLineKey = preferredEntry?.key.orEmpty()
        val episodes = preferredEntry?.value ?: emptyList()

        // History lookup for 1-click resume
        val hist = HomeCortexApp.instance.configStore.findHistory("${item.sourceName}:${item.title}")
        val resumeIdx = hist?.episodeIndex?.coerceIn(0, (episodes.size - 1).coerceAtLeast(0)) ?: 0
        val playLabel = when {
            episodes.isEmpty() -> "暂无可播线路"
            hist != null && hist.positionMs > 5000L -> "▶ 继续观看 · ${episodes[resumeIdx].name}"
            episodes.size > 1 -> "▶ 播放 ${episodes.first().name}"
            else -> "▶ 立即播放"
        }

        val btnRow = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            clipChildren = false
            clipToPadding = false
            setPadding(0, d(18), 0, 0)
        }
        val playBtn = TvUiKit.makeGlassCta(this, playLabel, primary = true) {
            if (episodes.isNotEmpty()) {
                playVodEpisode(item, episodes, if (hist != null) resumeIdx else 0)
            } else {
                Toast.makeText(this, "当前站暂无可播线路，请点右侧全站换源", Toast.LENGTH_SHORT).show()
            }
        }
        val altSourceBtn = TvUiKit.makeGlassCta(this, "全站换源", primary = false) {
            searchAlternateSources(item.title)
        }
        btnRow.addView(playBtn)
        btnRow.addView(altSourceBtn, LinearLayout.LayoutParams(LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT).apply {
            leftMargin = d(14)
        })
        infoCol.addView(btnRow)

        heroRow.addView(infoCol, LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f))
        detailBody.addView(heroRow)

        // Line selector (if >1 line)
        if (lineEntries.size > 1) {
            val lineRow = LinearLayout(this).apply {
                orientation = LinearLayout.HORIZONTAL
                gravity = Gravity.CENTER_VERTICAL
                setPadding(0, d(20), 0, 0)
                addView(TextView(this@VodActivity).apply {
                    text = "线路"
                    setTextColor(Color.parseColor("#8B9BB4"))
                    setTextSize(TypedValue.COMPLEX_UNIT_SP, 14f)
                    typeface = Typeface.DEFAULT_BOLD
                    setPadding(0, 0, d(12), 0)
                })
            }
            lineEntries.forEachIndexed { i, (k, _) ->
                val chip = makeFilterChip(k, selected = (k == activeLineKey)) {
                    renderDetailOverlay(item, selectedLineKey = k, selectedRangeIdx = 0)
                }
                lineRow.addView(chip, LinearLayout.LayoutParams(LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT).apply {
                    if (i > 0) leftMargin = d(8)
                })
            }
            detailBody.addView(lineRow)
        }

        // Episode Grid (with range tabs when > 32 episodes)
        if (episodes.size > 1) {
            val chunkSize = 32
            val totalRanges = (episodes.size + chunkSize - 1) / chunkSize
            val safeRange = selectedRangeIdx.coerceIn(0, (totalRanges - 1).coerceAtLeast(0))

            val epHeader = LinearLayout(this).apply {
                orientation = LinearLayout.HORIZONTAL
                gravity = Gravity.CENTER_VERTICAL
                setPadding(0, d(22), 0, d(10))
                addView(TextView(this@VodActivity).apply {
                    text = "选集（共 ${episodes.size} 集）"
                    setTextColor(Color.parseColor("#CBD5E1"))
                    setTextSize(TypedValue.COMPLEX_UNIT_SP, 16f)
                    typeface = Typeface.DEFAULT_BOLD
                })
            }
            if (totalRanges > 1) {
                for (r in 0 until totalRanges) {
                    val s = r * chunkSize + 1
                    val e = minOf((r + 1) * chunkSize, episodes.size)
                    val tab = makeFilterChip("$s-$e", selected = (r == safeRange)) {
                        renderDetailOverlay(item, selectedLineKey = activeLineKey, selectedRangeIdx = r)
                    }
                    epHeader.addView(tab, LinearLayout.LayoutParams(LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT).apply {
                        leftMargin = d(10)
                    })
                }
            }
            detailBody.addView(epHeader)

            val startIdx = safeRange * chunkSize
            val endIdx = minOf(startIdx + chunkSize, episodes.size)
            val cols = 8
            var rowLayout: LinearLayout? = null
            for (idx in startIdx until endIdx) {
                if ((idx - startIdx) % cols == 0) {
                    rowLayout = LinearLayout(this).apply {
                        orientation = LinearLayout.HORIZONTAL
                        clipChildren = false
                        clipToPadding = false
                        setPadding(0, d(4), 0, d(6))
                    }
                    detailBody.addView(rowLayout)
                }
                val ep = episodes[idx]
                val isLastWatched = (hist != null && hist.episodeIndex == idx)
                val epBtn = TextView(this).apply {
                    text = ep.name
                    setTextColor(if (isLastWatched) Color.parseColor("#38BDF8") else Color.WHITE)
                    setTextSize(TypedValue.COMPLEX_UNIT_SP, 14f)
                    typeface = Typeface.DEFAULT_BOLD
                    gravity = Gravity.CENTER
                    maxLines = 1
                    ellipsize = TextUtils.TruncateAt.END
                    setPadding(d(8), d(11), d(8), d(11))
                    setBackgroundResource(R.drawable.bg_card_selector)
                    TvUiKit.attachFocusScale(this, 1.05f)
                    setOnClickListener { playVodEpisode(item, episodes, idx) }
                }
                rowLayout?.addView(
                    epBtn,
                    LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f).apply {
                        if ((idx - startIdx) % cols > 0) leftMargin = d(10)
                    }
                )
            }
            // Pad trailing slots so last row columns align cleanly
            val rem = (endIdx - startIdx) % cols
            if (rem != 0 && rowLayout != null) {
                for (k in rem until cols) {
                    rowLayout.addView(View(this), LinearLayout.LayoutParams(0, 1, 1f).apply { leftMargin = d(10) })
                }
            }
        }

        playBtn.post { playBtn.requestFocus() }
    }

    private fun searchAlternateSources(title: String) {
        Toast.makeText(this, "正在其他可用源查找《$title》...", Toast.LENGTH_SHORT).show()
        scope.launch {
            val matches = HomeCortexApp.instance.vodManager.search(title, categoryHint = section)
                .filter { it.allEpisodes().isNotEmpty() }
            if (matches.isEmpty()) {
                Toast.makeText(this@VodActivity, "未找到其他片源", Toast.LENGTH_SHORT).show()
                return@launch
            }
            val labels = matches.take(10).map {
                "${it.sourceName} · ${it.title} (${it.remarks.ifBlank { "${it.allEpisodes().size}集" }})"
            }.toTypedArray()
            AlertDialog.Builder(this@VodActivity, android.R.style.Theme_Material_Dialog_Alert)
                .setTitle("选择其他片源")
                .setItems(labels) { _, which ->
                    renderDetailOverlay(matches[which])
                }
                .show()
        }
    }

    private fun playVodEpisode(item: VodItem, eps: List<Episode>, index: Int) {
        val hist = HomeCortexApp.instance.configStore.findHistory("${item.sourceName}:${item.title}")
        val startMs = if (hist != null && hist.episodeIndex == index) hist.positionMs else 0L
        PlayerBus.launchPlayback(
            this,
            PlayRequest(
                mode = "vod",
                title = item.title,
                url = eps[index].url,
                headers = item.headers,
                vodItem = item,
                vodEpisodes = eps,
                episodeIndex = index,
                startPositionMs = startMs
            )
        )
    }

    private inner class VodAdapter(private val items: List<VodItem>) : RecyclerView.Adapter<VodVH>() {
        override fun onCreateViewHolder(parent: ViewGroup, viewType: Int): VodVH {
            val d = { v: Int -> TvUiKit.dp(this@VodActivity, v) }
            val card = FrameLayout(this@VodActivity).apply {
                setBackgroundResource(R.drawable.bg_card_selector)
                clipToOutline = true
                TvUiKit.attachFocusScale(this, 1.05f)
                layoutParams = RecyclerView.LayoutParams(
                    RecyclerView.LayoutParams.MATCH_PARENT,
                    d(226)
                ).apply { setMargins(d(7), d(6), d(7), d(8)) }
            }
            val poster = ImageView(this@VodActivity).apply {
                scaleType = ImageView.ScaleType.CENTER_CROP
                setBackgroundColor(Color.parseColor("#111827"))
            }
            val scrim = View(this@VodActivity).apply {
                background = GradientDrawable(
                    GradientDrawable.Orientation.TOP_BOTTOM,
                    intArrayOf(Color.TRANSPARENT, Color.parseColor("#EB060912"))
                )
            }
            val badge = TextView(this@VodActivity).apply {
                setTextColor(Color.WHITE)
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 11f)
                typeface = Typeface.DEFAULT_BOLD
                setPadding(d(7), d(3), d(7), d(3))
                background = GradientDrawable().apply {
                    setColor(Color.parseColor("#B30F172A"))
                    cornerRadius = d(7).toFloat()
                }
            }
            val title = TextView(this@VodActivity).apply {
                setTextColor(Color.WHITE)
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 14f)
                typeface = Typeface.DEFAULT_BOLD
                maxLines = 1
                ellipsize = TextUtils.TruncateAt.END
            }
            val sub = TextView(this@VodActivity).apply {
                setTextColor(Color.parseColor("#94A3B8"))
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 11f)
                maxLines = 1
                ellipsize = TextUtils.TruncateAt.END
                setPadding(0, d(2), 0, 0)
            }
            val bottomBox = LinearLayout(this@VodActivity).apply {
                orientation = LinearLayout.VERTICAL
                setPadding(d(10), d(6), d(10), d(10))
                addView(title)
                addView(sub)
            }
            card.addView(poster, FrameLayout.LayoutParams(FrameLayout.LayoutParams.MATCH_PARENT, FrameLayout.LayoutParams.MATCH_PARENT))
            card.addView(scrim, FrameLayout.LayoutParams(FrameLayout.LayoutParams.MATCH_PARENT, d(94), Gravity.BOTTOM))
            card.addView(
                badge,
                FrameLayout.LayoutParams(FrameLayout.LayoutParams.WRAP_CONTENT, FrameLayout.LayoutParams.WRAP_CONTENT, Gravity.TOP or Gravity.END).apply {
                    topMargin = d(7); rightMargin = d(7)
                }
            )
            card.addView(bottomBox, FrameLayout.LayoutParams(FrameLayout.LayoutParams.MATCH_PARENT, FrameLayout.LayoutParams.WRAP_CONTENT, Gravity.BOTTOM))
            return VodVH(card, poster, title, sub, badge)
        }

        override fun getItemCount() = items.size

        override fun onBindViewHolder(holder: VodVH, position: Int) {
            val item = items[position]
            holder.title.text = item.title
            val meta = listOf(item.year, item.area).filter { it.isNotBlank() }.joinToString(" · ")
            if (meta.isNotBlank()) {
                holder.sub.text = meta
                holder.sub.visibility = View.VISIBLE
            } else {
                holder.sub.visibility = View.GONE
            }
            val rem = item.remarks.ifBlank { if (item.allEpisodes().size > 1) "${item.allEpisodes().size}集" else "" }
            if (rem.isNotBlank()) {
                holder.badge.text = rem
                holder.badge.visibility = View.VISIBLE
            } else {
                holder.badge.visibility = View.GONE
            }
            if (item.cover.startsWith("http")) {
                Glide.with(this@VodActivity).load(item.cover).centerCrop().into(holder.poster)
            } else {
                holder.poster.setImageResource(R.drawable.ic_movie_reel)
            }
            holder.itemView.setOnClickListener { openDetailOverlay(item) }
            // Trigger infinite scroll when user focuses near the bottom row
            holder.itemView.setOnFocusChangeListener { v, hasFocus ->
                v.animate().scaleX(if (hasFocus) 1.05f else 1.0f).scaleY(if (hasFocus) 1.05f else 1.0f).setDuration(130).start()
                v.elevation = if (hasFocus) 16f else 2f
                if (hasFocus && !isSearchMode && hasMorePages && position >= items.size - 10) {
                    loadFilteredPage(reset = false)
                }
            }
        }
    }

    private class VodVH(v: View, val poster: ImageView, val title: TextView, val sub: TextView, val badge: TextView) :
        RecyclerView.ViewHolder(v)
}
