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
import com.bumptech.glide.load.engine.DiskCacheStrategy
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
import org.json.JSONObject

/**
 * HomeCortex TV 2.0 极简影院点播页：
 * - 单行子分类 Tab + 可折叠「筛选（地区/年份）」抽屉，首屏完整呈现 6 列 2:3 电影海报墙
 * - 地区与年份直连云端 SQLite 片库索引（毫秒响应），配合本地磁盘缓存零等待
 * - 支持从首页海报直接打开全屏电影详情与选集
 */
class VodActivity : AppCompatActivity() {
    private val scope = CoroutineScope(Dispatchers.Main + Job())
    private var activeLoadJob: Job? = null

    private lateinit var rootFrame: FrameLayout
    private lateinit var browseContainer: LinearLayout
    private lateinit var sourceBtn: TextView
    private lateinit var filterToggleBtn: TextView
    private lateinit var searchBarContainer: LinearLayout
    private lateinit var searchInput: EditText
    private lateinit var genreBar: HorizontalScrollView
    private lateinit var genreRow: LinearLayout
    private lateinit var advancedFilterPanel: LinearLayout
    private lateinit var areaRow: LinearLayout
    private lateinit var yearRow: LinearLayout
    private lateinit var statusTv: TextView
    private lateinit var gridRv: RecyclerView

    private lateinit var detailOverlay: ScrollView
    private lateinit var detailBody: LinearLayout
    private var lastFocusedBeforeDetail: View? = null
    private var openedDirectDetailOnly: Boolean = false

    private var section: String = "movie"
    private var pageTitle: String = "电影"
    private var isSearchMode: Boolean = false
    private var isFilterExpanded: Boolean = false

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

        val directJson = intent.getStringExtra("direct_vod_json")
        if (!directJson.isNullOrBlank()) {
            try {
                val item = VodItem.fromFullJson(JSONObject(directJson))
                openedDirectDetailOnly = true
                openDetailOverlay(item)
                return
            } catch (_: Exception) {
            }
        }
        bootstrapSources()
    }

    override fun onDestroy() {
        activeLoadJob?.cancel()
        super.onDestroy()
    }

    @Deprecated("Handle detail overlay back cleanly")
    override fun onBackPressed() {
        if (detailOverlay.visibility == View.VISIBLE) {
            if (openedDirectDetailOnly) {
                finish()
                return
            }
            closeDetailOverlay()
            return
        }
        if (isFilterExpanded) {
            toggleAdvancedFilters(false)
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

        // ==================== 1. 极简顶栏（返回 + 分区 + 子分类Tab + 筛选 + 搜索） ====================
        val topBar = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            clipChildren = false
            clipToPadding = false
            setPadding(d(36), d(18), d(36), d(10))
        }

        val backBtn = TvUiKit.makeNavPill(this, "← 返回") { finish() }
        val titleTv = TextView(this).apply {
            text = pageTitle
            setTextColor(Color.WHITE)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 21f)
            typeface = Typeface.DEFAULT_BOLD
            setPadding(d(14), 0, d(18), 0)
        }

        genreRow = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            clipChildren = false
            clipToPadding = false
            setPadding(d(2), d(2), d(8), d(2))
        }
        genreBar = HorizontalScrollView(this).apply {
            isHorizontalScrollBarEnabled = false
            clipChildren = false
            clipToPadding = false
            visibility = if (isSearchMode) View.GONE else View.VISIBLE
            addView(genreRow)
        }

        filterToggleBtn = TvUiKit.makeNavPill(this, "筛选") {
            toggleAdvancedFilters(!isFilterExpanded)
        }.apply {
            visibility = if (isSearchMode) View.GONE else View.VISIBLE
        }

        sourceBtn = TvUiKit.makeNavPill(this, "片源") { showSourcePicker() }.apply {
            visibility = View.GONE // 仅在用户有多个自定义源（如 NAS/Alist）时才出现，平时彻底隐藏
        }

        val searchToggleBtn = TvUiKit.makeIconButton(this, R.drawable.ic_search) {
            if (searchBarContainer.visibility == View.VISIBLE) {
                searchBarContainer.visibility = View.GONE
                genreBar.visibility = View.VISIBLE
                filterToggleBtn.visibility = View.VISIBLE
                isSearchMode = false
                loadFilteredPage(reset = true)
            } else {
                searchBarContainer.visibility = View.VISIBLE
                genreBar.visibility = View.GONE
                filterToggleBtn.visibility = View.GONE
                toggleAdvancedFilters(false)
                isSearchMode = true
                searchInput.requestFocus()
            }
        }

        topBar.addView(backBtn)
        topBar.addView(titleTv)
        topBar.addView(genreBar, LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f))
        if (isSearchMode) {
            topBar.addView(View(this), LinearLayout.LayoutParams(0, 1, 1f))
        }
        topBar.addView(sourceBtn, LinearLayout.LayoutParams(LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT).apply {
            leftMargin = d(8)
        })
        topBar.addView(filterToggleBtn, LinearLayout.LayoutParams(LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT).apply {
            leftMargin = d(8)
        })
        topBar.addView(searchToggleBtn, LinearLayout.LayoutParams(d(38), d(38)).apply {
            leftMargin = d(10)
        })
        browseContainer.addView(topBar)

        // ==================== 2. 可折叠地区/年份筛选抽屉（平时隐藏，省出 100+dp 空间！） ====================
        advancedFilterPanel = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            clipChildren = false
            clipToPadding = false
            setPadding(d(36), d(8), d(36), d(10))
            background = GradientDrawable().apply {
                setColor(Color.parseColor("#131722"))
                setStroke(d(1), Color.parseColor("#14FFFFFF"))
            }
            visibility = View.GONE

            areaRow = LinearLayout(this@VodActivity).apply {
                orientation = LinearLayout.HORIZONTAL
                gravity = Gravity.CENTER_VERTICAL
            }
            yearRow = LinearLayout(this@VodActivity).apply {
                orientation = LinearLayout.HORIZONTAL
                gravity = Gravity.CENTER_VERTICAL
            }
            addView(buildLabeledFilterRow("地区", areaRow))
            addView(buildLabeledFilterRow("年份", yearRow).apply { setPadding(0, d(8), 0, 0) })
        }
        browseContainer.addView(advancedFilterPanel)

        // ==================== 3. 搜索栏（仅搜索模式显示） ====================
        searchBarContainer = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            clipChildren = false
            clipToPadding = false
            setPadding(d(36), d(4), d(36), d(10))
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

            val hotScroll = HorizontalScrollView(this@VodActivity).apply {
                isHorizontalScrollBarEnabled = false
                setPadding(0, d(10), 0, 0)
            }
            val hotRow = LinearLayout(this@VodActivity).apply { orientation = LinearLayout.HORIZONTAL }
            val hots = listOf("小猪佩奇", "汪汪队", "熊出没", "奥特曼", "三国演义", "西游记", "流浪地球", "甄嬛传", "庆余年")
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

        // ==================== 4. 轻量提示条（有内容时自动隐身，不占空间） ====================
        statusTv = TextView(this).apply {
            setTextColor(TvUiKit.COLOR_TEXT_MUTED)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12.5f)
            setPadding(d(38), d(2), d(38), d(4))
            visibility = View.GONE
        }
        browseContainer.addView(statusTv)

        // ==================== 5. 6 列影院海报墙（片名下置留白） ====================
        vodAdapter = VodAdapter(displayedItems)
        gridRv = RecyclerView(this).apply {
            layoutManager = GridLayoutManager(this@VodActivity, 6)
            adapter = vodAdapter
            setPadding(d(28), d(4), d(28), d(28))
            clipToPadding = false
            clipChildren = false
        }
        browseContainer.addView(gridRv, LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, 0, 1f))
        rootFrame.addView(browseContainer, FrameLayout.LayoutParams(FrameLayout.LayoutParams.MATCH_PARENT, FrameLayout.LayoutParams.MATCH_PARENT))

        // ==================== 6. 全屏影院详情覆盖层 ====================
        detailOverlay = ScrollView(this).apply {
            setBackgroundResource(R.drawable.bg_cinema_backdrop)
            isVerticalScrollBarEnabled = false
            visibility = View.GONE
            detailBody = LinearLayout(this@VodActivity).apply {
                orientation = LinearLayout.VERTICAL
                clipChildren = false
                clipToPadding = false
                setPadding(d(42), d(24), d(42), d(36))
            }
            addView(detailBody)
        }
        rootFrame.addView(detailOverlay, FrameLayout.LayoutParams(FrameLayout.LayoutParams.MATCH_PARENT, FrameLayout.LayoutParams.MATCH_PARENT))

        rebuildAreaAndYearRows()
        return rootFrame
    }

    private fun toggleAdvancedFilters(expand: Boolean) {
        isFilterExpanded = expand
        advancedFilterPanel.visibility = if (expand) View.VISIBLE else View.GONE
        updateFilterToggleLabel()
    }

    private fun updateFilterToggleLabel() {
        val activeTags = listOf(selectedArea, selectedYear).filter { it != "全部" }
        if (activeTags.isNotEmpty()) {
            filterToggleBtn.text = "筛选 · ${activeTags.joinToString("·")}"
            filterToggleBtn.isSelected = true
            filterToggleBtn.setTextColor(TvUiKit.COLOR_GOLD)
        } else {
            filterToggleBtn.text = if (isFilterExpanded) "收起筛选" else "筛选"
            filterToggleBtn.isSelected = isFilterExpanded
            filterToggleBtn.setTextColor(if (isFilterExpanded) TvUiKit.COLOR_GOLD else Color.parseColor("#B6C0D2"))
        }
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
                setTextColor(TvUiKit.COLOR_TEXT_MUTED)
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
            setColor(if (selected) TvUiKit.COLOR_GOLD_SOFT else Color.parseColor("#12FFFFFF"))
            if (selected) setStroke(d(1), Color.parseColor("#88E5A04B"))
            cornerRadius = d(999).toFloat()
        }
        val focusBg = GradientDrawable().apply {
            setColor(Color.WHITE)
            cornerRadius = d(999).toFloat()
        }
        return TextView(this).apply {
            this.text = text
            setTextColor(if (selected) TvUiKit.COLOR_GOLD else Color.parseColor("#CBD5E1"))
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
            typeface = if (selected) Typeface.DEFAULT_BOLD else Typeface.DEFAULT
            gravity = Gravity.CENTER
            setPadding(d(14), d(5), d(14), d(5))
            background = normalBg
            TvUiKit.attachFocusScale(this, 1.05f) { focused ->
                background = if (focused) focusBg else normalBg
                setTextColor(
                    when {
                        focused -> TvUiKit.COLOR_BG_DEEP
                        selected -> TvUiKit.COLOR_GOLD
                        else -> Color.parseColor("#CBD5E1")
                    }
                )
            }
            setOnClickListener { onClick() }
        }
    }

    private fun showStatus(msg: String?) {
        if (msg.isNullOrBlank()) {
            statusTv.visibility = View.GONE
        } else {
            statusTv.text = msg
            statusTv.visibility = View.VISIBLE
        }
    }

    private fun bootstrapSources() {
        // 先尝试 0.05s 秒显磁盘缓存的对应分区海报
        if (!isSearchMode) {
            val cached = HomeCortexApp.instance.vodManager.readDiskShelf("home:$section")
            if (cached.isNotEmpty()) {
                displayedItems.clear()
                displayedItems.addAll(cached)
                vodAdapter.notifyDataSetChanged()
            } else {
                showStatus("正在加载片单...")
            }
        } else {
            showStatus("请输入片名或点选热门词搜索")
        }

        scope.launch {
            val mgr = HomeCortexApp.instance.vodManager
            aliveSources = mgr.ensureProbed()
            if (aliveSources.isEmpty()) {
                showStatus("暂无可用点播源，请确认云端服务在线")
                return@launch
            }
            activeSource = mgr.getActiveSourceHealth() ?: aliveSources.first()
            sourceBtn.visibility = if (aliveSources.size > 1) View.VISIBLE else View.GONE
            if (aliveSources.size > 1) {
                sourceBtn.text = mgr.cleanSourceDisplayName(activeSource!!.source.name)
            }

            rebuildGenreRow()
            if (isSearchMode) {
                searchInput.requestFocus()
            } else {
                loadFilteredPage(reset = true)
            }
        }
    }

    private fun rebuildGenreRow() {
        val d = { v: Int -> TvUiKit.dp(this, v) }
        val health = activeSource ?: return
        sectionCategories = HomeCortexApp.instance.vodManager.categoriesForSection(health, section)
        if (selectedTypeId.isBlank() && sectionCategories.isNotEmpty()) {
            selectedTypeId = sectionCategories.first().id
            selectedGenreName = sectionCategories.first().name
        }
        genreRow.removeAllViews()
        sectionCategories.forEachIndexed { idx, cat ->
            val sel = (cat.id == selectedTypeId && cat.name == selectedGenreName)
            val chip = makeFilterChip(cat.name, selected = sel) {
                selectedTypeId = cat.id
                selectedGenreName = cat.name
                rebuildGenreRow()
                loadFilteredPage(reset = true)
            }
            genreRow.addView(
                chip,
                LinearLayout.LayoutParams(LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT).apply {
                    if (idx > 0) leftMargin = d(8)
                }
            )
        }
    }

    private fun rebuildAreaAndYearRows() {
        val d = { v: Int -> TvUiKit.dp(this, v) }
        areaRow.removeAllViews()
        areaOptions.forEachIndexed { idx, area ->
            val chip = makeFilterChip(area, selected = (area == selectedArea)) {
                selectedArea = area
                rebuildAreaAndYearRows()
                updateFilterToggleLabel()
                loadFilteredPage(reset = true)
            }
            areaRow.addView(
                chip,
                LinearLayout.LayoutParams(LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT).apply {
                    if (idx > 0) leftMargin = d(8)
                }
            )
        }
        yearRow.removeAllViews()
        yearOptions.forEachIndexed { idx, yr ->
            val chip = makeFilterChip(yr, selected = (yr == selectedYear)) {
                selectedYear = yr
                rebuildAreaAndYearRows()
                updateFilterToggleLabel()
                loadFilteredPage(reset = true)
            }
            yearRow.addView(
                chip,
                LinearLayout.LayoutParams(LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT).apply {
                    if (idx > 0) leftMargin = d(8)
                }
            )
        }
    }

    private fun loadFilteredPage(reset: Boolean) {
        val health = activeSource ?: return
        if (!reset && (isLoadingMore || !hasMorePages)) return

        if (reset) {
            activeLoadJob?.cancel()
            currentPage = 1
            isLoadingMore = true
            // 优先秒显对应筛选键的磁盘缓存
            val cleanArea = if (selectedArea == "全部") "" else selectedArea
            val cleanYear = if (selectedYear == "全部") "" else selectedYear
            val diskHit = HomeCortexApp.instance.vodManager.readDiskShelf(
                "browse:${health.cleanUrl}:$selectedTypeId:$cleanArea:$cleanYear"
            )
            if (diskHit.isNotEmpty()) {
                displayedItems.clear()
                displayedItems.addAll(diskHit)
                vodAdapter.notifyDataSetChanged()
                showStatus(null)
            } else if (displayedItems.isEmpty()) {
                showStatus("正在筛选片单...")
            }
        } else {
            isLoadingMore = true
            currentPage += 1
        }

        val fallbackSubIds = if (selectedGenreName == "全部") {
            sectionCategories.drop(1).map { it.id }
        } else emptyList()

        activeLoadJob = scope.launch {
            val res = HomeCortexApp.instance.vodManager.browseFiltered(
                health = health,
                typeId = selectedTypeId,
                area = selectedArea,
                year = selectedYear,
                page = currentPage,
                fallbackSubIds = fallbackSubIds
            )
            isLoadingMore = false
            hasMorePages = res.hasMore
            if (reset) {
                displayedItems.clear()
                displayedItems.addAll(res.items)
                vodAdapter.notifyDataSetChanged()
                if (displayedItems.isEmpty()) {
                    showStatus("当前筛选条件下暂无匹配影片，试试切换地区或年份")
                } else {
                    showStatus(null)
                }
            } else if (res.items.isNotEmpty()) {
                val existing = displayedItems.map { it.id + ":" + it.title }.toHashSet()
                val fresh = res.items.filter { (it.id + ":" + it.title) !in existing }
                if (fresh.isNotEmpty()) {
                    val startPos = displayedItems.size
                    displayedItems.addAll(fresh)
                    vodAdapter.notifyItemRangeInserted(startPos, fresh.size)
                }
            }
        }
    }

    private fun performKeywordSearch(raw: String) {
        val kw = raw.trim()
        if (kw.isEmpty()) return
        activeLoadJob?.cancel()
        showStatus("正在全网聚合搜索「$kw」...")
        displayedItems.clear()
        vodAdapter.notifyDataSetChanged()

        activeLoadJob = scope.launch {
            val items = HomeCortexApp.instance.vodManager.search(kw, categoryHint = section)
            displayedItems.clear()
            displayedItems.addAll(items)
            vodAdapter.notifyDataSetChanged()
            if (items.isEmpty()) {
                showStatus("未找到「$kw」相关可播片源")
            } else {
                showStatus("找到 ${items.size} 部与「$kw」相关的影片")
            }
        }
    }

    private fun showSourcePicker() {
        if (aliveSources.size <= 1) return
        val mgr = HomeCortexApp.instance.vodManager
        val labels = aliveSources.map { "${mgr.cleanSourceDisplayName(it.source.name)} (${it.latencyMs}ms)" }.toTypedArray()
        AlertDialog.Builder(this, android.R.style.Theme_Material_Dialog_Alert)
            .setTitle("切换片库")
            .setItems(labels) { _, which ->
                activeSource = aliveSources[which]
                mgr.preferredSourceUrl = activeSource!!.cleanUrl
                sourceBtn.text = mgr.cleanSourceDisplayName(activeSource!!.source.name)
                selectedTypeId = ""
                selectedGenreName = "全部"
                rebuildGenreRow()
                loadFilteredPage(reset = true)
            }
            .show()
    }

    // ==================== 全屏影院详情与选集 ====================

    private fun openDetailOverlay(item: VodItem) {
        lastFocusedBeforeDetail = currentFocus
        renderDetailOverlay(item, selectedLineKey = null, selectedRangeIdx = 0)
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

        val lineEntries = item.playGroups.entries.filter { it.value.isNotEmpty() }
        val activeLineKey = selectedLineKey?.takeIf { k -> lineEntries.any { it.key == k } }
            ?: lineEntries.firstOrNull { (_, eps) -> eps.any { it.url.contains("m3u8", true) } }?.key
            ?: lineEntries.firstOrNull()?.key
            ?: ""
        val episodes = item.playGroups[activeLineKey].orEmpty()

        val hist = HomeCortexApp.instance.configStore.findHistory("${item.sourceName}:${item.title}")
        val resumeIdx = (hist?.episodeIndex ?: 0).coerceIn(0, (episodes.size - 1).coerceAtLeast(0))

        // 顶部极简返回条
        val topBar = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setPadding(0, 0, 0, d(18))
            addView(TvUiKit.makeNavPill(this@VodActivity, "← 返回") {
                if (openedDirectDetailOnly) finish() else closeDetailOverlay()
            })
        }
        detailBody.addView(topBar)

        // Hero 电影详情行
        val heroRow = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            clipChildren = false
            clipToPadding = false
        }

        val posterFrame = FrameLayout(this).apply {
            background = GradientDrawable().apply {
                setColor(TvUiKit.COLOR_SURFACE)
                setStroke(d(1), Color.parseColor("#24FFFFFF"))
                cornerRadius = d(14).toFloat()
            }
            clipToOutline = true
            val img = ImageView(this@VodActivity).apply { scaleType = ImageView.ScaleType.CENTER_CROP }
            if (item.cover.startsWith("http")) {
                Glide.with(this@VodActivity).load(item.cover).diskCacheStrategy(DiskCacheStrategy.ALL).centerCrop().into(img)
            } else {
                img.setImageResource(R.drawable.ic_movie_reel)
            }
            addView(img, FrameLayout.LayoutParams(FrameLayout.LayoutParams.MATCH_PARENT, FrameLayout.LayoutParams.MATCH_PARENT))
        }
        heroRow.addView(posterFrame, LinearLayout.LayoutParams(d(184), d(266)))

        val infoCol = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            clipChildren = false
            clipToPadding = false
            setPadding(d(28), d(2), 0, 0)
        }
        infoCol.addView(TextView(this).apply {
            text = item.title
            setTextColor(Color.WHITE)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 28f)
            typeface = Typeface.DEFAULT_BOLD
        })

        val badgeRow = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            setPadding(0, d(10), 0, d(10))
        }
        listOf(item.category, item.year, item.area, item.remarks)
            .filter { it.isNotBlank() }
            .forEachIndexed { idx, txt ->
                val b = TvUiKit.makeBadge(
                    this,
                    txt,
                    if (idx == 0) TvUiKit.COLOR_GOLD_SOFT else Color.parseColor("#18FFFFFF"),
                    if (idx == 0) TvUiKit.COLOR_GOLD else Color.parseColor("#CBD5E1")
                )
                badgeRow.addView(b, LinearLayout.LayoutParams(LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT).apply {
                    if (idx > 0) leftMargin = d(8)
                })
            }
        infoCol.addView(badgeRow)

        val castInfo = listOf(
            if (item.director.isNotBlank()) "导演：${item.director}" else "",
            if (item.actors.isNotBlank()) "主演：${item.actors}" else ""
        ).filter { it.isNotBlank() }.joinToString("   ")
        if (castInfo.isNotBlank()) {
            infoCol.addView(TextView(this).apply {
                text = castInfo
                setTextColor(Color.parseColor("#9BA3B7"))
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
                maxLines = 2
                ellipsize = TextUtils.TruncateAt.END
            })
        }

        if (item.description.isNotBlank()) {
            infoCol.addView(TextView(this).apply {
                text = item.description
                setTextColor(Color.parseColor("#CBD5E1"))
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 13.5f)
                maxLines = 4
                ellipsize = TextUtils.TruncateAt.END
                setLineSpacing(d(3).toFloat(), 1.2f)
                setPadding(0, d(8), 0, 0)
            })
        }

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
                playVodEpisode(item, episodes, if (hist != null) resumeIdx else 0, activeLineKey)
            } else {
                Toast.makeText(this, "当前暂无可播线路", Toast.LENGTH_SHORT).show()
            }
        }
        btnRow.addView(playBtn)
        infoCol.addView(btnRow)

        heroRow.addView(infoCol, LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f))
        detailBody.addView(heroRow)

        // 云端多线路切换（播放失败也会自动无缝切，这里方便手动挑最快线路）
        if (lineEntries.size > 1) {
            val lineRow = LinearLayout(this).apply {
                orientation = LinearLayout.HORIZONTAL
                gravity = Gravity.CENTER_VERTICAL
                setPadding(0, d(20), 0, 0)
                addView(TextView(this@VodActivity).apply {
                    text = "线路 (${lineEntries.size})"
                    setTextColor(TvUiKit.COLOR_TEXT_MUTED)
                    setTextSize(TypedValue.COMPLEX_UNIT_SP, 13.5f)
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

        // 选集区
        if (episodes.size > 1) {
            val chunkSize = 32
            val totalRanges = (episodes.size + chunkSize - 1) / chunkSize
            val safeRange = selectedRangeIdx.coerceIn(0, (totalRanges - 1).coerceAtLeast(0))

            val epHeader = LinearLayout(this).apply {
                orientation = LinearLayout.HORIZONTAL
                gravity = Gravity.CENTER_VERTICAL
                setPadding(0, d(20), 0, d(10))
                addView(TextView(this@VodActivity).apply {
                    text = "选集（共 ${episodes.size} 集）"
                    setTextColor(Color.parseColor("#E2E8F0"))
                    setTextSize(TypedValue.COMPLEX_UNIT_SP, 15.5f)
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
                        leftMargin = d(8)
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
                    setTextColor(if (isLastWatched) TvUiKit.COLOR_GOLD else Color.WHITE)
                    setTextSize(TypedValue.COMPLEX_UNIT_SP, 13.5f)
                    typeface = Typeface.DEFAULT_BOLD
                    gravity = Gravity.CENTER
                    maxLines = 1
                    ellipsize = TextUtils.TruncateAt.END
                    setPadding(d(8), d(11), d(8), d(11))
                    setBackgroundResource(R.drawable.bg_card_selector)
                    TvUiKit.attachFocusScale(this, 1.05f)
                    setOnClickListener { playVodEpisode(item, episodes, idx, activeLineKey) }
                }
                rowLayout?.addView(
                    epBtn,
                    LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f).apply {
                        if ((idx - startIdx) % cols > 0) leftMargin = d(10)
                    }
                )
            }
            val rem = (endIdx - startIdx) % cols
            if (rem != 0 && rowLayout != null) {
                for (k in rem until cols) {
                    rowLayout.addView(View(this), LinearLayout.LayoutParams(0, 1, 1f).apply { leftMargin = d(10) })
                }
            }
        }

        playBtn.post { playBtn.requestFocus() }
    }

    private fun playVodEpisode(item: VodItem, eps: List<Episode>, index: Int, lineKey: String = "") {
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

    // ==================== 6 列商业级电影海报适配器（片名下置留白） ====================

    private inner class VodAdapter(private val items: List<VodItem>) : RecyclerView.Adapter<VodVH>() {
        override fun onCreateViewHolder(parent: ViewGroup, viewType: Int): VodVH {
            val d = { v: Int -> TvUiKit.dp(this@VodActivity, v) }
            val normalFrameBg = GradientDrawable().apply {
                setColor(TvUiKit.COLOR_SURFACE)
                setStroke(d(1), Color.parseColor("#16FFFFFF"))
                cornerRadius = d(12).toFloat()
            }
            val focusFrameBg = GradientDrawable().apply {
                setColor(TvUiKit.COLOR_SURFACE)
                setStroke(d(3), Color.WHITE)
                cornerRadius = d(12).toFloat()
            }

            val root = LinearLayout(this@VodActivity).apply {
                orientation = LinearLayout.VERTICAL
                clipChildren = false
                clipToPadding = false
                isFocusable = true
                isFocusableInTouchMode = true
                layoutParams = RecyclerView.LayoutParams(
                    RecyclerView.LayoutParams.MATCH_PARENT,
                    RecyclerView.LayoutParams.WRAP_CONTENT
                ).apply { setMargins(d(8), d(6), d(8), d(14)) }
            }

            val posterFrame = FrameLayout(this@VodActivity).apply {
                background = normalFrameBg
                clipToOutline = true
                setPadding(d(2), d(2), d(2), d(2))
            }
            val poster = ImageView(this@VodActivity).apply {
                scaleType = ImageView.ScaleType.CENTER_CROP
                setBackgroundColor(TvUiKit.COLOR_SURFACE)
            }
            val badge = TextView(this@VodActivity).apply {
                setTextColor(Color.WHITE)
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 10.5f)
                typeface = Typeface.DEFAULT_BOLD
                maxLines = 1
                ellipsize = TextUtils.TruncateAt.END
                setPadding(d(6), d(2), d(6), d(2))
                background = GradientDrawable().apply {
                    setColor(Color.parseColor("#BD0B0D12"))
                    cornerRadius = d(6).toFloat()
                }
            }
            posterFrame.addView(poster, FrameLayout.LayoutParams(FrameLayout.LayoutParams.MATCH_PARENT, FrameLayout.LayoutParams.MATCH_PARENT))
            posterFrame.addView(
                badge,
                FrameLayout.LayoutParams(FrameLayout.LayoutParams.WRAP_CONTENT, FrameLayout.LayoutParams.WRAP_CONTENT, Gravity.TOP or Gravity.END).apply {
                    topMargin = d(6); rightMargin = d(6)
                }
            )

            val title = TextView(this@VodActivity).apply {
                setTextColor(Color.parseColor("#D8DEE9"))
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 13.5f)
                typeface = Typeface.DEFAULT_BOLD
                maxLines = 1
                ellipsize = TextUtils.TruncateAt.END
                setPadding(d(2), d(7), d(2), 0)
            }
            val sub = TextView(this@VodActivity).apply {
                setTextColor(TvUiKit.COLOR_TEXT_MUTED)
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 11f)
                maxLines = 1
                ellipsize = TextUtils.TruncateAt.END
                setPadding(d(2), d(2), d(2), 0)
            }

            root.addView(posterFrame, LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, d(216)))
            root.addView(title)
            root.addView(sub)
            return VodVH(root, posterFrame, poster, title, sub, badge, normalFrameBg, focusFrameBg)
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
                Glide.with(this@VodActivity)
                    .load(item.cover)
                    .diskCacheStrategy(DiskCacheStrategy.ALL)
                    .centerCrop()
                    .into(holder.poster)
            } else {
                holder.poster.setImageResource(R.drawable.ic_movie_reel)
            }
            holder.itemView.setOnClickListener { openDetailOverlay(item) }
            holder.itemView.setOnFocusChangeListener { v, hasFocus ->
                v.animate().scaleX(if (hasFocus) 1.05f else 1.0f).scaleY(if (hasFocus) 1.05f else 1.0f).setDuration(130).start()
                v.elevation = if (hasFocus) 18f else 2f
                holder.posterFrame.background = if (hasFocus) holder.focusBg else holder.normalBg
                holder.title.setTextColor(if (hasFocus) Color.WHITE else Color.parseColor("#D8DEE9"))
                if (hasFocus && !isSearchMode && hasMorePages && position >= items.size - 12) {
                    loadFilteredPage(reset = false)
                }
            }
        }
    }

    private class VodVH(
        v: View,
        val posterFrame: FrameLayout,
        val poster: ImageView,
        val title: TextView,
        val sub: TextView,
        val badge: TextView,
        val normalBg: GradientDrawable,
        val focusBg: GradientDrawable
    ) : RecyclerView.ViewHolder(v)
}
