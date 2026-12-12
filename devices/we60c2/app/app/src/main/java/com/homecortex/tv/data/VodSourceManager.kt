package com.homecortex.tv.data

import android.content.Context
import android.util.Log
import com.homecortex.tv.model.Episode
import com.homecortex.tv.model.VodCategory
import com.homecortex.tv.model.VodItem
import com.homecortex.tv.model.VodSource
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.async
import kotlinx.coroutines.awaitAll
import kotlinx.coroutines.cancelChildren
import kotlinx.coroutines.channels.Channel
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.launch
import kotlinx.coroutines.suspendCancellableCoroutine
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.withContext
import kotlinx.coroutines.withTimeoutOrNull
import okhttp3.Call
import okhttp3.Callback
import okhttp3.Credentials
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import okhttp3.Response
import org.json.JSONArray
import org.json.JSONObject
import org.xmlpull.v1.XmlPullParser
import org.xmlpull.v1.XmlPullParserFactory
import java.io.File
import java.io.IOException
import java.io.StringReader
import java.net.URLEncoder
import java.security.MessageDigest
import java.util.concurrent.ConcurrentHashMap
import kotlin.coroutines.resume

data class TvBoxImportResult(
    val liveUrls: List<String>,
    val vodSources: List<VodSource>
)

data class SourceHealth(
    val source: VodSource,
    val cleanUrl: String,
    val alive: Boolean,
    val latencyMs: Long,
    val categories: List<VodCategory>,
    val checkedAt: Long = System.currentTimeMillis()
)

data class BrowsePageResult(
    val items: List<VodItem>,
    val pageCount: Int,
    val source: VodSource,
    val hasMore: Boolean
)

/**
 * High-speed VOD manager inspired by FongMi/TV:
 * - Probes and ranks enabled sites in parallel, caching alive latency & CMS category trees.
 * - Automatically skips dead/broken sources (10-min cooldown) so UI and voice never stall.
 * - Single-active-site fast browsing with real server-side category IDs + area/year filtering + cache.
 * - Fast channel-race voice search returning the first strong playable hit in ~1 second.
 */
class VodSourceManager(
    private val context: Context,
    private val configStore: ConfigStore,
    private val http: OkHttpClient
) {
    private val videoExts = setOf("mp4", "mkv", "avi", "mov", "flv", "ts", "m3u8", "webm", "rmvb", "wmv")
    private val blockedCatKeywords = listOf("伦理", "福利", "里番", "写真", "擦边", "成人", "午夜", "美女", "情色", "av")

    private val diskCacheDir = File(context.cacheDir, "vod_disk_cache").apply { mkdirs() }
    private val healthMap = ConcurrentHashMap<String, SourceHealth>()
    private val pageCache = ConcurrentHashMap<String, Pair<Long, Pair<List<VodItem>, Int>>>()
    private val probeMutex = Mutex()

    @Volatile
    private var lastFullProbeAt: Long = 0L

    @Volatile
    var preferredSourceUrl: String = ""

    fun cleanBaseUrl(rawUrl: String): String {
        val trimmed = rawUrl.trim()
        val qIdx = trimmed.indexOf('?')
        if (qIdx < 0) return trimmed
        val path = trimmed.substring(0, qIdx)
        val query = trimmed.substring(qIdx + 1)
        val kept = query.split('&')
            .filter { part ->
                val k = part.substringBefore('=').lowercase()
                k.isNotBlank() && k != "ac" && k != "t" && k != "pg" && k != "wd" && k != "ids"
            }
        return if (kept.isEmpty()) path else "$path?${kept.joinToString("&")}"
    }

    fun isBlockedCategory(name: String): Boolean {
        val low = name.lowercase()
        return blockedCatKeywords.any { low.contains(it) }
    }

    fun cleanSourceDisplayName(raw: String): String {
        return raw.replace(Regex("[\\p{So}\\p{Cn}┃|\\[\\]()]"), " ")
            .replace("直连", "")
            .replace("切", "")
            .replace("采集", "")
            .replace("资源", "")
            .replace("影视", "")
            .replace(Regex("\\s+"), " ")
            .trim()
            .ifBlank { raw.take(8) }
    }

    /**
     * Probe all enabled sources in parallel (deduped by cleanBaseUrl) to discover alive latency and categories.
     * Reuses cached probe results for 10 minutes unless forced.
     */
    suspend fun ensureProbed(force: Boolean = false): List<SourceHealth> = withContext(Dispatchers.IO) {
        val now = System.currentTimeMillis()
        val cachedAlive = getAliveSources()
        val cacheTtlMs = if (cachedAlive.isNotEmpty()) 10 * 60_000L else 15_000L
        if (!force && lastFullProbeAt > 0 && now - lastFullProbeAt < cacheTtlMs && healthMap.isNotEmpty()) {
            return@withContext cachedAlive
        }
        probeMutex.withLock {
            val now2 = System.currentTimeMillis()
            val cachedAlive2 = getAliveSources()
            val cacheTtlMs2 = if (cachedAlive2.isNotEmpty()) 10 * 60_000L else 15_000L
            if (!force && lastFullProbeAt > 0 && now2 - lastFullProbeAt < cacheTtlMs2 && healthMap.isNotEmpty()) {
                return@withContext cachedAlive2
            }
            val rawSources = configStore.load().vodSources.filter { it.enabled && it.baseUrl.isNotBlank() }
            if (rawSources.isEmpty()) return@withContext emptyList()

            // Deduplicate by cleaned base URL so we never probe duplicates
            val deduped = linkedMapOf<String, VodSource>()
            for (s in rawSources) {
                val c = cleanBaseUrl(s.baseUrl)
                if (c !in deduped) deduped[c] = s
            }

            val probed = coroutineScope {
                deduped.entries.map { (cleanUrl, src) ->
                    async(Dispatchers.IO) {
                        probeSingleSource(src, cleanUrl)
                    }
                }.awaitAll()
            }
            healthMap.clear()
            probed.forEach { healthMap[it.cleanUrl] = it }
            lastFullProbeAt = System.currentTimeMillis()
            val alive = getAliveSources()
            Log.i("VodSourceManager", "Probed ${probed.size} unique VOD sources -> ${alive.size} alive")
            alive
        }
    }

    fun getAliveSources(): List<SourceHealth> {
        return healthMap.values
            .filter { it.alive }
            .sortedWith(
                compareBy<SourceHealth> {
                    if (it.source.type in setOf("alist", "emby", "jellyfin", "webdav")) 0 else 1
                }.thenBy { it.latencyMs }
            )
    }

    fun getActiveSourceHealth(): SourceHealth? {
        val alive = getAliveSources()
        if (alive.isEmpty()) return null
        if (preferredSourceUrl.isNotBlank()) {
            alive.firstOrNull { it.cleanUrl == preferredSourceUrl }?.let { return it }
        }
        return alive.first()
    }

    fun invalidateProbe() {
        lastFullProbeAt = 0L
        healthMap.clear()
        pageCache.clear()
    }

    private fun diskCacheFile(cacheKey: String): File {
        val digest = MessageDigest.getInstance("SHA-1").digest(cacheKey.toByteArray(Charsets.UTF_8))
        val hex = digest.joinToString("") { "%02x".format(it) }.take(24)
        return File(diskCacheDir, "$hex.json")
    }

    fun readDiskShelf(cacheKey: String, maxAgeMs: Long = 12 * 3600_000L): List<VodItem> {
        return try {
            val f = diskCacheFile(cacheKey)
            if (!f.exists()) return emptyList()
            if (System.currentTimeMillis() - f.lastModified() > maxAgeMs) return emptyList()
            val arr = JSONArray(f.readText(Charsets.UTF_8))
            val out = mutableListOf<VodItem>()
            for (i in 0 until arr.length()) {
                arr.optJSONObject(i)?.let { out.add(VodItem.fromFullJson(it)) }
            }
            out
        } catch (_: Exception) {
            emptyList()
        }
    }

    fun writeDiskShelf(cacheKey: String, items: List<VodItem>) {
        if (items.isEmpty()) return
        try {
            val arr = JSONArray()
            items.take(30).forEach { arr.put(it.toFullJson()) }
            val f = diskCacheFile(cacheKey)
            val tmp = File(diskCacheDir, "${f.name}.tmp")
            tmp.writeText(arr.toString(), Charsets.UTF_8)
            tmp.renameTo(f)
        } catch (_: Exception) {
        }
    }

    private suspend fun probeSingleSource(src: VodSource, cleanUrl: String): SourceHealth {
        val t0 = System.currentTimeMillis()
        return when (src.type) {
            "alist", "emby", "jellyfin", "webdav" -> {
                // Trust user-configured private NAS/cloud libraries immediately
                SourceHealth(src, cleanUrl, alive = true, latencyMs = 50L, categories = emptyList())
            }
            "cms_xml" -> {
                val sep = if (cleanUrl.contains('?')) '&' else '?'
                val body = fetchText("${cleanUrl}${sep}ac=list")
                val dt = System.currentTimeMillis() - t0
                if (body != null && body.contains("<rss", true)) {
                    val sample = fetchCmsXml(src, cleanUrl, keyword = "", typeId = "", page = 1, pageSize = 5)
                    val hasPlayable = sample.any { it.allEpisodes().isNotEmpty() }
                    val cats = parseXmlCategories(body)
                    SourceHealth(src, cleanUrl, alive = hasPlayable, latencyMs = dt, categories = cats)
                } else {
                    SourceHealth(src, cleanUrl, alive = false, latencyMs = dt, categories = emptyList())
                }
            }
            else -> {
                val sep = if (cleanUrl.contains('?')) '&' else '?'
                val body = fetchText("${cleanUrl}${sep}ac=list")
                val dt = System.currentTimeMillis() - t0
                if (body != null && body.trimStart().startsWith("{")) {
                    try {
                        val obj = JSONObject(body)
                        val clsArr = obj.optJSONArray("class")
                        val cats = mutableListOf<VodCategory>()
                        if (clsArr != null) {
                            for (i in 0 until clsArr.length()) {
                                val c = clsArr.optJSONObject(i) ?: continue
                                val cname = c.optString("type_name", "").trim()
                                val cid = c.optString("type_id", "").trim()
                                val cpid = c.optString("type_pid", "0").trim()
                                if (cid.isNotBlank() && cname.isNotBlank() && !isBlockedCategory(cname)) {
                                    cats.add(VodCategory(id = cid, pid = cpid, name = cname))
                                }
                            }
                        }
                        // Verify detail endpoint actually yields direct playable m3u8/mp4 streams (reject HTML 官源 sites!)
                        val (sampleItems, _) = fetchCmsJsonWithMeta(src, cleanUrl, keyword = "", typeId = "", page = 1, pageSize = 6)
                        val hasPlayable = sampleItems.any { it.allEpisodes().isNotEmpty() }
                        val valid = hasPlayable && (cats.isNotEmpty() || sampleItems.isNotEmpty())
                        SourceHealth(src, cleanUrl, alive = valid, latencyMs = dt, categories = cats)
                    } catch (_: Exception) {
                        SourceHealth(src, cleanUrl, alive = false, latencyMs = dt, categories = emptyList())
                    }
                } else {
                    SourceHealth(src, cleanUrl, alive = false, latencyMs = dt, categories = emptyList())
                }
            }
        }
    }

    /**
     * Extract relevant sub-categories for section: "movie" | "tv" | "kids" | "all".
     */
    fun categoriesForSection(health: SourceHealth, section: String): List<VodCategory> {
        val cats = health.categories.filterNot { isBlockedCategory(it.name) }
        if (cats.isEmpty()) return emptyList()

        return when (section) {
            "movie" -> {
                val parentIds = cats.filter {
                    val n = it.name
                    (n == "电影" || n == "电影片") && (it.pid == "0" || it.pid.isBlank())
                }.map { it.id }.toSet()
                val subs = cats.filter {
                    val n = it.name
                    (it.pid in parentIds && !n.contains("动漫") && !n.contains("动画")) ||
                        (n.endsWith("片") && n != "电影片" && n != "综艺片" && n != "动漫片" && n != "动画片" && n != "预告片")
                }
                val result = mutableListOf<VodCategory>()
                val mainId = parentIds.firstOrNull() ?: subs.firstOrNull()?.id ?: ""
                result.add(VodCategory(id = mainId, pid = "0", name = "全部"))
                subs.distinctBy { it.name }.forEach { result.add(it) }
                result
            }
            "tv" -> {
                val parentIds = cats.filter {
                    val n = it.name
                    (n == "电视剧" || n == "连续剧") && (it.pid == "0" || it.pid.isBlank())
                }.map { it.id }.toSet()
                val subs = cats.filter {
                    val n = it.name
                    (it.pid in parentIds) ||
                        (n.endsWith("剧") && !n.contains("短剧") && !n.contains("漫剧") && n != "电视剧" && n != "连续剧")
                }
                val result = mutableListOf<VodCategory>()
                val mainId = parentIds.firstOrNull() ?: subs.firstOrNull()?.id ?: ""
                result.add(VodCategory(id = mainId, pid = "0", name = "全部"))
                subs.distinctBy { it.name }.forEach { result.add(it) }
                result
            }
            "kids" -> {
                val parentIds = cats.filter {
                    val n = it.name
                    (n == "动漫" || n == "动漫片" || n == "动画片") && (it.pid == "0" || it.pid.isBlank())
                }.map { it.id }.toSet()
                val subs = cats.filter {
                    val n = it.name
                    it.pid in parentIds || n.contains("动漫") || n.contains("动画") || n.contains("少儿")
                }.filterNot { it.id in parentIds && (it.name == "动漫" || it.name == "动漫片") }
                val result = mutableListOf<VodCategory>()
                val mainId = parentIds.firstOrNull() ?: subs.firstOrNull()?.id ?: ""
                result.add(VodCategory(id = mainId, pid = "0", name = "全部"))
                subs.distinctBy { it.name }.forEach { result.add(it) }
                result
            }
            else -> {
                val result = mutableListOf(VodCategory(id = "", pid = "0", name = "全部"))
                cats.filter { it.pid == "0" || it.pid.isBlank() }.take(8).forEach { result.add(it) }
                result
            }
        }
    }

    /**
     * Fast single-source browse with server-side category ID (`typeId`), server-side + local area & year filters,
     * automatic multi-page top-up when filters narrow results, and L1 memory + L2 disk cache.
     */
    suspend fun browseFiltered(
        health: SourceHealth,
        typeId: String = "",
        area: String = "全部",
        year: String = "全部",
        page: Int = 1,
        fallbackSubIds: List<String> = emptyList()
    ): BrowsePageResult = withContext(Dispatchers.IO) {
        val cleanArea = if (area == "全部" || area == "全部地区") "" else area.trim()
        val cleanYear = if (year == "全部" || year == "全部年份") "" else year.trim()

        // Directly pass area & year to server (HomeCortex tv-source-hub resolves them in <30ms from SQLite index!)
        val (firstItems, firstPageCount) = fetchPageCached(health, typeId, page, cleanArea, cleanYear)
        var combined = firstItems.distinctBy { it.id + ":" + it.title }
        var maxPages = firstPageCount

        // Fallback for non-hub Apple CMS v10 sites that return 0 items on parent container type_ids
        if (combined.isEmpty() && fallbackSubIds.isNotEmpty()) {
            val subFetched = coroutineScope {
                fallbackSubIds.take(3).map { subId ->
                    async(Dispatchers.IO) {
                        fetchPageCached(health, subId, page, cleanArea, cleanYear)
                    }
                }.awaitAll()
            }
            val buckets = subFetched.map { it.first }
            val interleaved = mutableListOf<VodItem>()
            val maxLen = buckets.maxOfOrNull { it.size } ?: 0
            for (i in 0 until maxLen) {
                for (b in buckets) {
                    if (i < b.size) interleaved.add(b[i])
                }
            }
            combined = interleaved.distinctBy { it.id + ":" + it.title }
            maxPages = subFetched.maxOfOrNull { it.second } ?: page
        }

        val filtered = combined.filter { item ->
            !isBlockedCategory(item.category) && matchesArea(item, area) && matchesYear(item, year)
        }
        if (page == 1 && filtered.isNotEmpty()) {
            writeDiskShelf("browse:${health.cleanUrl}:$typeId:$cleanArea:$cleanYear", filtered)
        }
        BrowsePageResult(
            items = filtered,
            pageCount = maxPages,
            source = health.source,
            hasMore = page < maxPages
        )
    }

    private suspend fun fetchPageCached(
        health: SourceHealth,
        typeId: String,
        page: Int,
        area: String = "",
        year: String = ""
    ): Pair<List<VodItem>, Int> {
        val key = "${health.cleanUrl}|$typeId|$area|$year|$page"
        val now = System.currentTimeMillis()
        pageCache[key]?.let { (ts, pair) ->
            if (now - ts < 10 * 60_000L) return pair
        }
        val (items, pageCount) = when (health.source.type) {
            "cms_xml" -> fetchCmsXml(health.source, health.cleanUrl, keyword = "", typeId = typeId, page = page, pageSize = 24) to (page + 1)
            "alist" -> searchAlist(health.source, "") to 1
            "emby", "jellyfin" -> searchEmby(health.source, "") to 1
            "webdav" -> listWebDav(health.source, "") to 1
            else -> fetchCmsJsonWithMeta(
                health.source,
                health.cleanUrl,
                keyword = "",
                typeId = typeId,
                page = page,
                pageSize = 24,
                area = area,
                year = year
            )
        }
        val pair = items to pageCount
        if (items.isNotEmpty()) {
            pageCache[key] = now to pair
        }
        return pair
    }

    private fun matchesArea(item: VodItem, area: String): Boolean {
        if (area.isBlank() || area == "全部" || area == "全部地区") return true
        val a = (item.area + " " + item.category).lowercase()
        return when (area) {
            "大陆", "中国大陆" -> a.contains("大陆") || a.contains("内地") || a.contains("国产") || a == "中国" || a.contains("中国 ")
            "香港" -> a.contains("香港") || a.contains("港")
            "台湾" -> a.contains("台湾") || a.contains("台")
            "美国" -> a.contains("美国") || a.contains("欧美")
            "日本" -> a.contains("日本") || a.contains("日剧") || a.contains("日韩")
            "韩国" -> a.contains("韩国") || a.contains("韩剧") || a.contains("日韩")
            "欧洲" -> a.contains("英国") || a.contains("法国") || a.contains("德国") || a.contains("欧洲") || a.contains("欧美")
            "泰国" -> a.contains("泰国") || a.contains("泰")
            else -> a.contains(area.lowercase())
        }
    }

    private fun matchesYear(item: VodItem, year: String): Boolean {
        if (year.isBlank() || year == "全部" || year == "全部年份") return true
        val y = item.year.trim()
        if (year == "更早") {
            val num = y.take(4).toIntOrNull() ?: return false
            return num in 1950..2020
        }
        return y.startsWith(year)
    }

    /**
     * Quick home poster shelf with instant disk-cache fallback + live refresh.
     */
    suspend fun browseLatest(categoryKeyword: String = "", limitPerSource: Int = 16): List<VodItem> =
        withContext(Dispatchers.IO) {
            val alive = ensureProbed()
            val primary = alive.firstOrNull() ?: return@withContext emptyList()
            val res = browseFiltered(primary, typeId = "", page = 1)
            val list = res.items.take(limitPerSource)
            if (list.isNotEmpty()) writeDiskShelf("home:latest", list)
            list
        }

    suspend fun browseSectionShelf(section: String, limit: Int = 14): List<VodItem> =
        withContext(Dispatchers.IO) {
            val alive = ensureProbed()
            val primary = alive.firstOrNull() ?: return@withContext emptyList()
            val cats = categoriesForSection(primary, section)
            val mainId = cats.firstOrNull()?.id.orEmpty()
            val fallbackSubs = cats.drop(1).map { it.id }
            val res = browseFiltered(primary, typeId = mainId, page = 1, fallbackSubIds = fallbackSubs)
            val list = res.items.take(limit)
            if (list.isNotEmpty()) writeDiskShelf("home:$section", list)
            list
        }

    /**
     * Fast parallel search across ONLY verified alive sources (skips dead sites completely!).
     */
    suspend fun search(query: String, categoryHint: String = "any"): List<VodItem> = withContext(Dispatchers.IO) {
        val q = query.trim()
        if (q.isEmpty()) return@withContext browseLatest()
        val alive = ensureProbed()
        if (alive.isEmpty()) return@withContext emptyList()

        val all = coroutineScope {
            alive.take(8).map { h ->
                async(Dispatchers.IO) {
                    searchSingleSource(h, q)
                }
            }.awaitAll().flatten()
        }
        rankResults(all, q, categoryHint)
    }

    /**
     * Ultra-fast voice search for XiaoAi: races alive sources in parallel and returns as soon as
     * the first strong playable match arrives (~0.7-1.5s instead of waiting for slow/dead sites!).
     */
    suspend fun searchFastForVoice(query: String, categoryHint: String = "any"): List<VodItem> =
        withContext(Dispatchers.IO) {
            val q = query.trim()
            if (q.isEmpty()) return@withContext emptyList()
            var alive = ensureProbed()
            if (alive.isEmpty()) {
                alive = ensureProbed(force = true)
            }
            if (alive.isEmpty()) return@withContext emptyList()

            // Build primary + smart phrasing variants (e.g. "新版三国演义" -> also race "三国演义" / "新三国" immediately!)
            val queries = linkedSetOf(q)
            val stripped = q.removePrefix("新版").removePrefix("老版").removePrefix("最新")
                .removePrefix("电影").removePrefix("电视剧").removePrefix("动画片").trim()
            if (stripped.isNotBlank() && stripped != q) queries.add(stripped)
            if (q.contains("新版") && stripped.length >= 2) queries.add("新" + stripped.take(2))

            val hits = raceSourcesMulti(alive.take(6), queries.toList(), categoryHint)
            if (hits.isNotEmpty()) return@withContext hits
            emptyList()
        }

    private suspend fun raceSourcesMulti(
        targets: List<SourceHealth>,
        queries: List<String>,
        categoryHint: String
    ): List<VodItem> = coroutineScope {
        val ch = Channel<List<VodItem>>(Channel.UNLIMITED)
        val totalTasks = targets.size * queries.size
        val jobs = targets.flatMap { h ->
            queries.map { q ->
                launch(Dispatchers.IO) {
                    val res = searchSingleSource(h, q).filter { it.allEpisodes().isNotEmpty() && isRelevantTitle(it.title, q) }
                    ch.trySend(res)
                }
            }
        }
        val collected = mutableListOf<VodItem>()
        var received = 0
        withTimeoutOrNull(5200L) {
            while (received < totalTasks) {
                val batch = ch.receive()
                received++
                if (batch.isNotEmpty()) {
                    collected.addAll(batch)
                    withTimeoutOrNull(350L) {
                        while (received < totalTasks) {
                            val extra = ch.receive()
                            received++
                            if (extra.isNotEmpty()) collected.addAll(extra)
                        }
                    }
                    break
                }
            }
        }
        jobs.forEach { it.cancel() }
        coroutineContext.cancelChildren()
        val bestQ = queries.firstOrNull { cand -> collected.any { isRelevantTitle(it.title, cand) } } ?: queries.first()
        rankResults(collected, bestQ, categoryHint)
    }

    private suspend fun searchSingleSource(h: SourceHealth, q: String): List<VodItem> {
        return try {
            when (h.source.type) {
                "cms_json" -> fetchCmsJsonWithMeta(h.source, h.cleanUrl, keyword = q, typeId = "", page = 1, pageSize = 18).first
                "cms_xml" -> fetchCmsXml(h.source, h.cleanUrl, keyword = q, typeId = "", page = 1, pageSize = 18)
                "alist" -> searchAlist(h.source, keyword = q)
                "emby", "jellyfin" -> searchEmby(h.source, keyword = q)
                "webdav" -> listWebDav(h.source, keyword = q)
                else -> emptyList()
            }.filterNot { isBlockedCategory(it.category) }
        } catch (e: Exception) {
            Log.w("VodSourceManager", "Search ${h.source.name} failed: ${e.message}")
            emptyList()
        }
    }

    private fun isRelevantTitle(title: String, query: String): Boolean {
        val t = title.lowercase().replace(Regex("[\\s·:：,，.。!！?？《》()（）\\[\\]【】\\-]"), "")
        val q = query.lowercase().replace(Regex("[\\s·:：,，.。!！?？《》()（）\\[\\]【】\\-]"), "")
        if (q.isEmpty() || t.isEmpty()) return false
        if (t.contains(q) || q.contains(t)) return true
        // Count shared non-trivial characters (require >= 2 or >= 50% of query chars)
        val matched = q.count { it in t }
        return matched >= minOf(2, q.length) && matched * 2 >= q.length
    }

    private fun normalizeTitleKey(s: String): String {
        return s.lowercase().replace(Regex("[\\s·:：,，.。!！?？《》()（）\\[\\]【】\\-]"), "")
    }

    private fun extractSeasonNum(s: String): Int? {
        val m = Regex("第\\s*([0-9一二三四五六七八九十两]+)\\s*[季部]").find(s) ?: return null
        val raw = m.groupValues[1]
        raw.toIntOrNull()?.let { return it }
        return when (raw) {
            "一" -> 1; "二", "两" -> 2; "三" -> 3; "四" -> 4; "五" -> 5
            "六" -> 6; "七" -> 7; "八" -> 8; "九" -> 9; "十" -> 10
            "十一" -> 11; "十二" -> 12
            else -> null
        }
    }

    private fun rankResults(all: List<VodItem>, q: String, categoryHint: String): List<VodItem> {
        val qNorm = normalizeTitleKey(q)
        val wantSeason = extractSeasonNum(q)
        val relevant = all.filter { it.allEpisodes().isNotEmpty() && isRelevantTitle(it.title, q) }
        return relevant.sortedByDescending { item ->
            var score = 0
            if (item.allEpisodes().isNotEmpty()) score += 50
            val tNorm = normalizeTitleKey(item.title)
            if (tNorm == qNorm) score += 100
            else if (tNorm.startsWith(qNorm)) score += 60
            else if (tNorm.contains(qNorm)) score += 30

            if (wantSeason != null) {
                val itemSeason = extractSeasonNum(item.title)
                if (itemSeason == wantSeason) score += 80
                else if (itemSeason != null && itemSeason != wantSeason) score -= 40
            }

            val catLow = (item.category + " " + item.title + " " + item.remarks).lowercase()
            when (categoryHint) {
                "kids", "anime" -> if (catLow.contains("动漫") || catLow.contains("少儿") || catLow.contains("动画") || catLow.contains("儿童")) score += 35
                "movie" -> if (catLow.contains("电影") || catLow.contains("片")) score += 20
                "tv" -> if (catLow.contains("剧")) score += 20
            }
            if (item.sourceType in setOf("alist", "emby", "jellyfin", "webdav")) score += 15
            score
        }
    }

    /**
     * Parse standard TVBox JSON configuration URL to extract lives and standard CMS JSON/XML sites.
     */
    suspend fun importTvBoxConfig(url: String): TvBoxImportResult = withContext(Dispatchers.IO) {
        val raw = fetchText(url) ?: return@withContext TvBoxImportResult(emptyList(), emptyList())
        val cleaned = stripJsonComments(raw)
        val obj = try {
            JSONObject(cleaned)
        } catch (e: Exception) {
            Log.w("VodSourceManager", "Invalid TVBox JSON ($url): ${e.message}")
            return@withContext TvBoxImportResult(emptyList(), emptyList())
        }

        val liveUrls = linkedSetOf<String>()
        val livesArr = obj.optJSONArray("lives")
        if (livesArr != null) {
            for (i in 0 until livesArr.length()) {
                val item = livesArr.optJSONObject(i) ?: continue
                val u = item.optString("url", "").trim()
                if ((u.startsWith("http://", true) || u.startsWith("https://", true)) && !u.contains("127.0.0.1")) {
                    liveUrls.add(u)
                }
                val channels = item.optJSONArray("channels")
                if (channels != null) {
                    for (j in 0 until channels.length()) {
                        val ch = channels.optJSONObject(j) ?: continue
                        val urls = ch.optJSONArray("urls") ?: continue
                        for (k in 0 until urls.length()) {
                            val cu = urls.optString(k, "").trim()
                            if ((cu.startsWith("http://", true) || cu.startsWith("https://", true)) && !cu.contains("127.0.0.1")) {
                                liveUrls.add(cu)
                            }
                        }
                    }
                }
            }
        }

        val vodSources = mutableListOf<VodSource>()
        val sitesArr = obj.optJSONArray("sites")
        if (sitesArr != null) {
            for (i in 0 until sitesArr.length()) {
                val s = sitesArr.optJSONObject(i) ?: continue
                val type = s.optInt("type", -1)
                val api = s.optString("api", "").trim()
                val name = s.optString("name", "").ifBlank { s.optString("key", "影视源") }
                if ((type == 0 || type == 1) && (api.startsWith("http://", true) || api.startsWith("https://", true))) {
                    val vType = if (type == 0 || api.contains("/xml", true)) "cms_xml" else "cms_json"
                    vodSources.add(VodSource(name = name, type = vType, baseUrl = cleanBaseUrl(api)))
                }
            }
        }
        invalidateProbe()
        TvBoxImportResult(liveUrls.toList(), vodSources)
    }

    private suspend fun fetchCmsJsonWithMeta(
        src: VodSource,
        cleanUrl: String,
        keyword: String,
        typeId: String,
        page: Int,
        pageSize: Int,
        area: String = "",
        year: String = ""
    ): Pair<List<VodItem>, Int> {
        val sep = if (cleanUrl.contains('?')) '&' else '?'
        val sb = StringBuilder(cleanUrl).append(sep).append("ac=detail&pg=").append(page)
        if (keyword.isNotBlank()) {
            sb.append("&wd=").append(URLEncoder.encode(keyword, "UTF-8"))
        } else {
            if (typeId.isNotBlank()) sb.append("&t=").append(URLEncoder.encode(typeId, "UTF-8"))
            if (area.isNotBlank()) sb.append("&area=").append(URLEncoder.encode(area, "UTF-8"))
            if (year.isNotBlank()) sb.append("&year=").append(URLEncoder.encode(year, "UTF-8"))
        }
        val body = fetchText(sb.toString()) ?: return emptyList<VodItem>() to 1
        if (!body.trimStart().startsWith("{")) return emptyList<VodItem>() to 1
        val obj = JSONObject(body)
        val pageCount = obj.optInt("pagecount", page)
        val arr = obj.optJSONArray("list") ?: return emptyList<VodItem>() to pageCount
        val out = mutableListOf<VodItem>()
        val max = minOf(arr.length(), pageSize)
        for (i in 0 until max) {
            val v = arr.optJSONObject(i) ?: continue
            val cat = v.optString("type_name", "")
            if (isBlockedCategory(cat)) continue
            val playFrom = v.optString("vod_play_from", "").split("$$$")
            val playUrl = v.optString("vod_play_url", "").split("$$$")
            val groups = parseCmsPlayGroups(playFrom, playUrl)
            out.add(
                VodItem(
                    id = v.optString("vod_id", i.toString()),
                    sourceName = cleanSourceDisplayName(src.name),
                    sourceType = src.type,
                    sourceUrl = cleanUrl,
                    title = v.optString("vod_name", "未命名"),
                    cover = v.optString("vod_pic", ""),
                    remarks = v.optString("vod_remarks", ""),
                    category = cat,
                    area = v.optString("vod_area", "").trim(),
                    year = v.optString("vod_year", "").trim(),
                    actors = v.optString("vod_actor", "").trim(),
                    director = v.optString("vod_director", "").trim(),
                    description = v.optString("vod_content", "").replace(Regex("<[^>]+>"), "").trim(),
                    playGroups = groups
                )
            )
        }
        return out to pageCount
    }

    private fun parseXmlCategories(body: String): List<VodCategory> {
        val cats = mutableListOf<VodCategory>()
        try {
            val parser = XmlPullParserFactory.newInstance().newPullParser()
            parser.setInput(StringReader(body))
            var event = parser.eventType
            while (event != XmlPullParser.END_DOCUMENT) {
                if (event == XmlPullParser.START_TAG && parser.name.equals("ty", true)) {
                    val id = parser.getAttributeValue(null, "id") ?: ""
                    val name = parser.nextText()?.trim().orEmpty()
                    if (id.isNotBlank() && name.isNotBlank() && !isBlockedCategory(name)) {
                        cats.add(VodCategory(id = id, pid = "0", name = name))
                    }
                }
                event = parser.next()
            }
        } catch (_: Exception) {
        }
        return cats
    }

    private suspend fun fetchCmsXml(
        src: VodSource,
        cleanUrl: String,
        keyword: String,
        typeId: String,
        page: Int,
        pageSize: Int
    ): List<VodItem> {
        val sep = if (cleanUrl.contains('?')) '&' else '?'
        val sb = StringBuilder(cleanUrl).append(sep).append("ac=videolist&pg=").append(page)
        if (keyword.isNotBlank()) {
            sb.append("&wd=").append(URLEncoder.encode(keyword, "UTF-8"))
        } else if (typeId.isNotBlank()) {
            sb.append("&t=").append(URLEncoder.encode(typeId, "UTF-8"))
        }
        val body = fetchText(sb.toString()) ?: return emptyList()
        val out = mutableListOf<VodItem>()
        val parser = XmlPullParserFactory.newInstance().newPullParser()
        parser.setInput(StringReader(body))
        var event = parser.eventType

        var inVideo = false
        var tag = ""
        var id = ""
        var title = ""
        var cover = ""
        var remarks = ""
        var category = ""
        var area = ""
        var year = ""
        var desc = ""
        var ddFlag = ""
        val playGroups = linkedMapOf<String, List<Episode>>()

        while (event != XmlPullParser.END_DOCUMENT && out.size < pageSize) {
            when (event) {
                XmlPullParser.START_TAG -> {
                    tag = parser.name.lowercase()
                    if (tag == "video") {
                        inVideo = true
                        id = ""; title = ""; cover = ""; remarks = ""; category = ""; area = ""; year = ""; desc = ""
                        playGroups.clear()
                    } else if (tag == "dd" && inVideo) {
                        ddFlag = parser.getAttributeValue(null, "flag") ?: "线路${playGroups.size + 1}"
                    }
                }
                XmlPullParser.TEXT -> if (inVideo) {
                    val txt = parser.text ?: ""
                    when (tag) {
                        "id" -> id += txt
                        "name" -> title += txt
                        "pic" -> cover += txt
                        "note" -> remarks += txt
                        "type" -> category += txt
                        "area" -> area += txt
                        "year" -> year += txt
                        "des" -> desc += txt
                        "dd" -> {
                            val eps = parseEpisodeSegment(txt.trim())
                            if (eps.isNotEmpty()) playGroups[ddFlag] = eps
                        }
                    }
                }
                XmlPullParser.END_TAG -> {
                    if (parser.name.equals("video", true) && inVideo) {
                        inVideo = false
                        if (title.isNotBlank() && !isBlockedCategory(category)) {
                            out.add(
                                VodItem(
                                    id = id.trim(),
                                    sourceName = cleanSourceDisplayName(src.name),
                                    sourceType = src.type,
                                    sourceUrl = cleanUrl,
                                    title = title.trim(),
                                    cover = cover.trim(),
                                    remarks = remarks.trim(),
                                    category = category.trim(),
                                    area = area.trim(),
                                    year = year.trim(),
                                    description = desc.replace(Regex("<[^>]+>"), "").trim(),
                                    playGroups = playGroups.toMap()
                                )
                            )
                        }
                    }
                    tag = ""
                }
            }
            event = parser.next()
        }
        return out
    }

    private fun parseCmsPlayGroups(froms: List<String>, urls: List<String>): Map<String, List<Episode>> {
        val map = linkedMapOf<String, List<Episode>>()
        for (idx in urls.indices) {
            val lineName = froms.getOrNull(idx)?.trim().orEmpty().ifBlank { "线路${idx + 1}" }
            val eps = parseEpisodeSegment(urls[idx])
            if (eps.isNotEmpty()) map[lineName] = eps
        }
        return map
    }

    private fun parseEpisodeSegment(seg: String): List<Episode> {
        val eps = mutableListOf<Episode>()
        val parts = seg.split('#')
        for ((i, p) in parts.withIndex()) {
            val trimmed = p.trim()
            if (trimmed.isEmpty()) continue
            val dollar = trimmed.indexOf('$')
            val epName: String
            val epUrl: String
            if (dollar >= 0) {
                epName = trimmed.substring(0, dollar).trim().ifBlank { "第${i + 1}集" }
                epUrl = trimmed.substring(dollar + 1).trim()
            } else {
                epName = "第${i + 1}集"
                epUrl = trimmed
            }
            if (isDirectPlayableStreamUrl(epUrl)) {
                eps.add(Episode(epName, epUrl))
            }
        }
        return eps
    }

    private fun isDirectPlayableStreamUrl(url: String): Boolean {
        val u = url.trim().lowercase()
        if (!u.startsWith("http://") && !u.startsWith("https://")) return false
        // Reject official website HTML pages and /share/ wrappers
        if (u.contains(".html") || u.contains(".htm") || u.contains(".shtml") || u.contains("/share/") || u.contains("/vodplay/")) return false
        val webHosts = listOf("v.qq.com", "iqiyi.com", "youku.com", "mgtv.com", "bilibili.com", "sohu.com", "le.com", "ixigua.com")
        if (webHosts.any { u.contains(it) }) return false
        return u.contains(".m3u8") || u.contains(".mp4") || u.contains(".mkv") ||
            u.contains(".flv") || u.contains(".ts") || u.contains(".webm") ||
            u.contains("m3u8") || u.contains("/d/") || u.contains("/stream")
    }

    private suspend fun searchAlist(src: VodSource, keyword: String): List<VodItem> {
        val base = src.baseUrl.trimEnd('/')
        val jsonMedia = "application/json; charset=utf-8".toMediaType()
        val reqBody = if (keyword.isNotBlank()) {
            JSONObject().apply {
                put("parent", "/")
                put("keywords", keyword)
                put("scope", 0)
                put("page", 1)
                put("per_page", 24)
            }.toString()
        } else {
            JSONObject().apply {
                put("path", "/")
                put("page", 1)
                put("per_page", 24)
                put("refresh", false)
            }.toString()
        }
        val endpoint = if (keyword.isNotBlank()) "$base/api/fs/search" else "$base/api/fs/list"
        val rb = Request.Builder().url(endpoint).post(reqBody.toRequestBody(jsonMedia))
        if (src.token.isNotBlank()) rb.header("Authorization", src.token)
        val respText = executeCallText(rb.build())
            ?: return emptyList()
        val data = JSONObject(respText).optJSONObject("data") ?: return emptyList()
        val content = data.optJSONArray("content") ?: return emptyList()

        val folderGroups = linkedMapOf<String, MutableList<Episode>>()
        for (i in 0 until content.length()) {
            val f = content.optJSONObject(i) ?: continue
            if (f.optBoolean("is_dir", false)) continue
            val name = f.optString("name", "")
            val ext = name.substringAfterLast('.', "").lowercase()
            if (ext !in videoExts) continue
            val parent = f.optString("parent", "/")
            val fullPath = if (parent.endsWith("/")) "$parent$name" else "$parent/$name"
            val encPath = fullPath.split('/').joinToString("/") { URLEncoder.encode(it, "UTF-8").replace("+", "%20") }
            val playUrl = "$base/d$encPath"
            val groupKey = parent.trimEnd('/').substringAfterLast('/').ifBlank { name.substringBeforeLast('.') }
            folderGroups.getOrPut(groupKey) { mutableListOf() }
                .add(Episode(name.substringBeforeLast('.'), playUrl))
        }

        return folderGroups.entries.map { (folder, eps) ->
            val sortedEps = eps.sortedBy { naturalSortKey(it.name) }
            VodItem(
                id = "alist:$folder",
                sourceName = src.name,
                sourceType = "alist",
                sourceUrl = base,
                title = folder,
                remarks = "网盘 · 共${sortedEps.size}集",
                category = "网盘片库",
                playGroups = mapOf("Alist 直链" to sortedEps)
            )
        }
    }

    private suspend fun searchEmby(src: VodSource, keyword: String): List<VodItem> {
        val base = src.baseUrl.trimEnd('/')
        val enc = URLEncoder.encode(keyword, "UTF-8")
        val path = if (src.userId.isNotBlank()) "/Users/${src.userId}/Items" else "/Items"
        val url = "$base$path?Recursive=true&IncludeItemTypes=Movie,Episode,Video&Limit=24" +
            (if (keyword.isNotBlank()) "&SearchTerm=$enc" else "&SortBy=DateCreated&SortOrder=Descending") +
            (if (src.token.isNotBlank()) "&api_key=${URLEncoder.encode(src.token, "UTF-8")}" else "")
        val text = fetchText(url) ?: return emptyList()
        val items = JSONObject(text).optJSONArray("Items") ?: return emptyList()

        val seriesMap = linkedMapOf<String, MutableList<Episode>>()
        val coverMap = mutableMapOf<String, String>()
        val catMap = mutableMapOf<String, String>()

        for (i in 0 until items.length()) {
            val it = items.optJSONObject(i) ?: continue
            val itemId = it.optString("Id", "")
            if (itemId.isBlank()) continue
            val name = it.optString("Name", "未命名")
            val seriesName = it.optString("SeriesName", "").ifBlank { name }
            val streamUrl = "$base/Videos/$itemId/stream?static=true" +
                (if (src.token.isNotBlank()) "&api_key=${URLEncoder.encode(src.token, "UTF-8")}" else "")
            val imgUrl = "$base/Items/$itemId/Images/Primary?maxWidth=400"
            seriesMap.getOrPut(seriesName) { mutableListOf() }.add(Episode(name, streamUrl))
            coverMap.putIfAbsent(seriesName, imgUrl)
            catMap.putIfAbsent(seriesName, it.optString("Type", "NAS"))
        }

        return seriesMap.entries.map { (title, eps) ->
            val sortedEps = eps.sortedBy { naturalSortKey(it.name) }
            VodItem(
                id = "emby:$title",
                sourceName = src.name,
                sourceType = src.type,
                sourceUrl = base,
                title = title,
                cover = coverMap[title].orEmpty(),
                remarks = "${src.type.uppercase()} · ${sortedEps.size}集",
                category = catMap[title].orEmpty(),
                playGroups = mapOf("原画直链" to sortedEps)
            )
        }
    }

    private suspend fun listWebDav(src: VodSource, keyword: String): List<VodItem> {
        val base = src.baseUrl.trimEnd('/')
        val reqBuilder = Request.Builder()
            .url("$base/")
            .method("PROPFIND", "".toRequestBody("text/xml".toMediaType()))
            .header("Depth", "1")
        val headers = mutableMapOf<String, String>()
        if (src.username.isNotBlank()) {
            val cred = Credentials.basic(src.username, src.password)
            reqBuilder.header("Authorization", cred)
            headers["Authorization"] = cred
        }
        val body = executeCallText(reqBuilder.build())
            ?: return emptyList()
        val hrefRegex = Regex("""<[^:>]*:?href[^>]*>([^<]+)</[^:>]*:?href>""", RegexOption.IGNORE_CASE)
        val out = mutableListOf<VodItem>()
        for (m in hrefRegex.findAll(body)) {
            val href = m.groupValues[1].trim()
            val fileName = java.net.URLDecoder.decode(href.trimEnd('/').substringAfterLast('/'), "UTF-8")
            val ext = fileName.substringAfterLast('.', "").lowercase()
            if (ext !in videoExts) continue
            if (keyword.isNotBlank() && !fileName.contains(keyword, ignoreCase = true)) continue
            val fullUrl = if (href.startsWith("http", true)) href else {
                val origin = Regex("""^(https?://[^/]+)""").find(base)?.groupValues?.get(1) ?: base
                origin + (if (href.startsWith("/")) href else "/$href")
            }
            val title = fileName.substringBeforeLast('.')
            out.add(
                VodItem(
                    id = "webdav:$fullUrl",
                    sourceName = src.name,
                    sourceType = "webdav",
                    sourceUrl = base,
                    title = title,
                    remarks = "WebDAV",
                    category = "局域网/NAS",
                    playGroups = mapOf("WebDAV" to listOf(Episode(title, fullUrl))),
                    headers = headers
                )
            )
        }
        return out
    }

    private suspend fun executeCallText(req: Request): String? {
        return try {
            suspendCancellableCoroutine { cont ->
                val call = http.newCall(req)
                cont.invokeOnCancellation {
                    try {
                        call.cancel()
                    } catch (_: Exception) {
                    }
                }
                call.enqueue(object : Callback {
                    override fun onFailure(call: Call, e: IOException) {
                        if (!cont.isActive) return
                        if (!call.isCanceled()) {
                            Log.w("VodSourceManager", "HTTP failed (${req.url}): ${e.message}")
                        }
                        cont.resume(null)
                    }

                    override fun onResponse(call: Call, response: Response) {
                        val text = try {
                            response.use { resp ->
                                if (!resp.isSuccessful) null else resp.body?.string()
                            }
                        } catch (e: Exception) {
                            if (!call.isCanceled()) {
                                Log.w("VodSourceManager", "HTTP read failed (${req.url}): ${e.message}")
                            }
                            null
                        }
                        if (cont.isActive) {
                            cont.resume(text)
                        }
                    }
                })
            }
        } catch (e: Exception) {
            if (e is kotlinx.coroutines.CancellationException) throw e
            Log.w("VodSourceManager", "HTTP error (${req.url}): ${e.message}")
            null
        }
    }

    private suspend fun fetchText(url: String): String? {
        val req = try {
            Request.Builder()
                .url(url)
                .header("User-Agent", "Mozilla/5.0 (Linux; Android 7.1.2; TV) AppleWebKit/537.36")
                .build()
        } catch (e: Exception) {
            Log.w("VodSourceManager", "Bad URL ($url): ${e.message}")
            return null
        }
        return executeCallText(req)
    }

    private fun stripJsonComments(raw: String): String {
        val sb = StringBuilder()
        for (line in raw.lineSequence()) {
            val trimmed = line.trimStart()
            if (trimmed.startsWith("//") || trimmed.startsWith("#")) continue
            sb.append(line).append('\n')
        }
        return sb.toString().trim()
    }

    private fun naturalSortKey(s: String): String {
        return Regex("""\d+""").replace(s) { it.value.padStart(6, '0') }.lowercase()
    }
}
