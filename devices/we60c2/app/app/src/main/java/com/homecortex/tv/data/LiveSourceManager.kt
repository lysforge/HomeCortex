package com.homecortex.tv.data

import android.content.Context
import android.util.Log
import com.homecortex.tv.model.LiveChannel
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.async
import kotlinx.coroutines.awaitAll
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.withContext
import okhttp3.OkHttpClient
import okhttp3.Request
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.util.Locale
import java.util.concurrent.TimeUnit

class LiveSourceManager(
    private val context: Context,
    private val configStore: ConfigStore,
    private val http: OkHttpClient
) {
    private val cacheFile = File(context.filesDir, "channels_cache.json")

    @Volatile
    var channels: List<LiveChannel> = emptyList()
        private set

    init {
        loadCache()
    }

    fun groups(): List<String> {
        val g = linkedSetOf("全部")
        channels.forEach { if (it.group.isNotBlank()) g.add(it.group) }
        return g.toList()
    }

    fun channelsByGroup(group: String): List<LiveChannel> {
        if (group.isBlank() || group == "全部") return channels
        return channels.filter { it.group == group }
    }

    private fun loadCache() {
        if (!cacheFile.exists()) {
            channels = defaultSampleChannels()
            return
        }
        try {
            val arr = JSONArray(cacheFile.readText(Charsets.UTF_8))
            val out = mutableListOf<LiveChannel>()
            for (i in 0 until arr.length()) {
                val o = arr.optJSONObject(i) ?: continue
                val urlsArr = o.optJSONArray("urls") ?: continue
                val urls = mutableListOf<String>()
                for (j in 0 until urlsArr.length()) {
                    val u = urlsArr.optString(j).trim()
                    if (u.isNotEmpty()) urls.add(u)
                }
                if (urls.isNotEmpty()) {
                    out.add(
                        LiveChannel(
                            name = o.optString("name", "未知频道"),
                            group = o.optString("group", "默认分组"),
                            urls = urls,
                            logo = o.optString("logo", "")
                        )
                    )
                }
            }
            channels = if (out.isNotEmpty()) out else defaultSampleChannels()
        } catch (_: Exception) {
            channels = defaultSampleChannels()
        }
    }

    private fun saveCache(list: List<LiveChannel>) {
        try {
            val arr = JSONArray()
            list.forEach { arr.put(it.toJson()) }
            cacheFile.writeText(arr.toString(), Charsets.UTF_8)
        } catch (_: Exception) {
        }
    }

    suspend fun refresh(extraLiveUrls: List<String> = emptyList()): Int = withContext(Dispatchers.IO) {
        val cfg = configStore.load()
        val allUrls = linkedSetOf<String>()
        allUrls.addAll(cfg.liveSourceUrls)
        allUrls.addAll(extraLiveUrls)

        if (allUrls.isEmpty()) {
            if (channels.isEmpty()) channels = defaultSampleChannels()
            return@withContext channels.size
        }

        val fastHttp = http.newBuilder()
            .connectTimeout(5, TimeUnit.SECONDS)
            .readTimeout(7, TimeUnit.SECONDS)
            .callTimeout(9, TimeUnit.SECONDS)
            .build()

        val fetched = coroutineScope {
            allUrls.map { srcUrl ->
                async(Dispatchers.IO) { srcUrl to fetchText(fastHttp, srcUrl) }
            }.awaitAll()
        }

        val merged = linkedMapOf<String, MutableChannelBuilder>()
        val hasIpv6 = hasGlobalIpv6()
        for ((_, raw) in fetched) {
            if (raw != null) parseInto(raw, merged, hasIpv6)
        }

        val result = merged.values
            .filter { it.urls.isNotEmpty() }
            .map {
                LiveChannel(
                    name = it.name,
                    group = it.group,
                    urls = prioritizeLiveUrls(it.urls.toList()),
                    logo = it.logo,
                    headers = it.headers
                )
            }
            .sortedBy { groupRank(it.group) }
        if (result.isNotEmpty()) {
            channels = result
            saveCache(result)
        } else if (channels.isEmpty()) {
            channels = defaultSampleChannels()
        }
        channels.size
    }

    private class MutableChannelBuilder(
        val name: String,
        var group: String,
        var logo: String,
        val urls: LinkedHashSet<String> = linkedSetOf(),
        val headers: MutableMap<String, String> = mutableMapOf()
    )

    private fun fetchText(client: OkHttpClient, url: String): String? {
        return try {
            val req = Request.Builder()
                .url(url)
                .header("User-Agent", "Mozilla/5.0 (Linux; Android 7.1.2; HomeCortexTV) AppleWebKit/537.36")
                .build()
            client.newCall(req).execute().use { resp ->
                if (!resp.isSuccessful) return null
                resp.body?.string()
            }
        } catch (e: Exception) {
            Log.w("LiveSourceManager", "Fetch live source failed ($url): ${e.message}")
            null
        }
    }

    private fun parseInto(rawText: String, target: MutableMap<String, MutableChannelBuilder>, hasIpv6: Boolean) {
        val text = rawText.trim().removePrefix("\uFEFF")
        if (text.isEmpty()) return
        if (text.contains("#EXTM3U", ignoreCase = true) || text.contains("#EXTINF", ignoreCase = true)) {
            parseM3u(text, target, hasIpv6)
        } else {
            parseTxt(text, target, hasIpv6)
        }
    }

    private fun isPlayableUrl(url: String, hasIpv6: Boolean): Boolean {
        val u = url.trim()
        if (!u.startsWith("http://", true) && !u.startsWith("https://", true) &&
            !u.startsWith("rtmp://", true) && !u.startsWith("rtsp://", true)
        ) return false
        if (u.contains("127.0.0.1") || u.contains("localhost")) return false
        if (!hasIpv6 && Regex("""^https?://\[[0-9a-fA-F:]+\]""").containsMatchIn(u)) return false
        return true
    }

    private fun hasGlobalIpv6(): Boolean {
        return try {
            val ifaces = java.net.NetworkInterface.getNetworkInterfaces() ?: return false
            for (i in ifaces) {
                if (!i.isUp || i.isLoopback) continue
                for (a in i.inetAddresses) {
                    if (a is java.net.Inet6Address && !a.isLinkLocalAddress && !a.isLoopbackAddress && !a.isSiteLocalAddress) {
                        return true
                    }
                }
            }
            false
        } catch (_: Exception) {
            false
        }
    }

    private fun groupRank(group: String): Int {
        val g = group.lowercase()
        return when {
            g.contains("央视") && !g.contains("ipv6") -> 0
            g.contains("少儿") || g.contains("动画") -> 1
            g.contains("卫视") && !g.contains("ipv6") -> 2
            g.contains("地方") || g.contains("综合") -> 3
            g.contains("影视") || g.contains("电影") -> 4
            g.contains("4k") || g.contains("8k") -> 5
            g.contains("纪录") -> 6
            else -> 10
        }
    }

    private fun prioritizeLiveUrls(urls: List<String>): List<String> {
        return urls.sortedBy { u ->
            val low = u.lowercase()
            when {
                // Verified fast IPv4 streams first (mgtv CDN + verified public IPv4 relays)
                low.contains("mgtv.com") -> 0
                low.contains("173.208.212.130") -> 1
                low.contains("74.91.26.218") || low.contains("192.151.150.154") -> 2
                low.contains("live.php") || low.contains("39.134.") || low.contains("139.227.") || low.contains("221.213.") -> 5
                else -> 3
            }
        }
    }

    private fun parseM3u(text: String, target: MutableMap<String, MutableChannelBuilder>, hasIpv6: Boolean) {
        var pendingName = ""
        var pendingGroup = "直播频道"
        var pendingLogo = ""
        val pendingHeaders = mutableMapOf<String, String>()

        for (rawLine in text.lineSequence()) {
            val line = rawLine.trim()
            if (line.isEmpty()) continue
            when {
                line.startsWith("#EXTINF", ignoreCase = true) -> {
                    pendingGroup = normalizeGroupName(extractAttr(line, "group-title").ifBlank { "直播频道" })
                    pendingLogo = extractAttr(line, "tvg-logo")
                    val commaIdx = line.lastIndexOf(',')
                    pendingName = if (commaIdx >= 0 && commaIdx + 1 < line.length) {
                        line.substring(commaIdx + 1).trim()
                    } else {
                        extractAttr(line, "tvg-name").ifBlank { "未知频道" }
                    }
                    pendingHeaders.clear()
                }
                line.startsWith("#EXTVLCOPT:http-user-agent=", ignoreCase = true) -> {
                    pendingHeaders["User-Agent"] = line.substringAfter('=').trim()
                }
                line.startsWith("#EXTVLCOPT:http-referrer=", ignoreCase = true) -> {
                    pendingHeaders["Referer"] = line.substringAfter('=').trim()
                }
                line.startsWith("#") -> Unit
                isPlayableUrl(line, hasIpv6) -> {
                    val name = pendingName.ifBlank { "未知频道" }
                    val key = canonicalChannelKey(name)
                    val b = target.getOrPut(key) {
                        MutableChannelBuilder(name, pendingGroup, pendingLogo)
                    }
                    if (b.logo.isEmpty() && pendingLogo.isNotEmpty()) b.logo = pendingLogo
                    b.urls.add(line)
                    b.headers.putAll(pendingHeaders)
                }
            }
        }
    }

    private fun parseTxt(text: String, target: MutableMap<String, MutableChannelBuilder>, hasIpv6: Boolean) {
        var currentGroup = "直播频道"
        for (rawLine in text.lineSequence()) {
            val line = rawLine.trim()
            if (line.isEmpty() || line.startsWith("#") || line.startsWith("//")) continue
            if (line.contains(",#genre#", ignoreCase = true)) {
                val rawG = line.substringBefore(",#genre#").trim().ifBlank { "直播频道" }
                currentGroup = if (!hasIpv6 && rawG.contains("ipv6", ignoreCase = true)) "__SKIP_IPV6__" else normalizeGroupName(rawG)
                continue
            }
            if (currentGroup == "__SKIP_IPV6__") continue
            val comma = line.indexOf(',')
            if (comma <= 0 || comma + 1 >= line.length) continue
            val name = line.substring(0, comma).trim()
            val urlPart = line.substring(comma + 1).trim()
            for (u in urlPart.split('#')) {
                val cleanUrl = u.trim()
                if (isPlayableUrl(cleanUrl, hasIpv6)) {
                    val key = canonicalChannelKey(name)
                    val b = target.getOrPut(key) {
                        MutableChannelBuilder(name, currentGroup, "")
                    }
                    b.urls.add(cleanUrl)
                }
            }
        }
    }

    private fun normalizeGroupName(raw: String): String {
        val g = raw.trim()
        val low = g.lowercase()
        return when {
            low == "央视ipv4" || low == "央视频道" || low == "央视" -> "央视频道"
            low == "卫视ipv4" || low == "卫视频道" || low == "卫视" -> "卫视频道"
            low == "少儿频道" || low == "少儿动画" || low == "少儿" -> "少儿动画"
            else -> g
        }
    }

    private fun canonicalChannelKey(name: String): String {
        val norm = normalizeName(name)
        val cctv = Regex("""^(cctv\d+\+?)""").find(norm)?.groupValues?.getOrNull(1)
        if (cctv != null && !norm.contains("8k") && !norm.contains("4k")) return cctv
        return norm
    }

    private fun extractAttr(line: String, attr: String): String {
        val regex = Regex("""$attr\s*=\s*"([^"]*)"""", RegexOption.IGNORE_CASE)
        return regex.find(line)?.groupValues?.getOrNull(1)?.trim() ?: ""
    }

    fun findChannel(query: String): LiveChannel? {
        val qRaw = query.trim()
        if (qRaw.isEmpty() || channels.isEmpty()) return null

        val aliasTarget = applyAlias(qRaw)
        val qNorm = normalizeName(aliasTarget)

        // 1. Exact normalized match
        channels.firstOrNull { normalizeName(it.name) == qNorm }?.let { return it }

        // 2. StartsWith match (e.g. "CCTV-1" matches "CCTV-1 综合")
        channels.firstOrNull { normalizeName(it.name).startsWith(qNorm) }?.let { return it }

        // 3. Contains match (prefer shortest channel name to avoid CCTV-1 matching CCTV-10)
        val candidates = channels.filter {
            val n = normalizeName(it.name)
            n.contains(qNorm) && !(qNorm.matches(Regex("^cctv\\d$")) && n.matches(Regex("^${qNorm}\\d.*")))
        }
        if (candidates.isNotEmpty()) {
            return candidates.minByOrNull { it.name.length }
        }

        // 4. Reverse contains or group match (e.g. "少儿频道")
        channels.firstOrNull { normalizeName(it.group).contains(qNorm) }?.let { return it }
        return null
    }

    private fun applyAlias(raw: String): String {
        val s = raw.trim()
            .replace("中央电视", "CCTV")
            .replace("中央台", "CCTV")
            .replace("中央", "CCTV")
            .replace("央视", "CCTV")
            .replace("芒果台", "湖南卫视")
            .replace("番茄台", "东方卫视")
            .replace("荔枝台", "江苏卫视")
            .replace("蓝莓台", "浙江卫视")
            .replace("电影频道", "CCTV6")
            .replace("体育频道", "CCTV5")
            .replace("新闻频道", "CCTV13")
            .replace("少儿频道", "CCTV14")
            .replace("音乐频道", "CCTV15")
            .replace("戏曲频道", "CCTV11")
            .replace("科教频道", "CCTV10")
            .replace("纪录频道", "CCTV9")
            .replace("电视剧频道", "CCTV8")
            .replace("综艺频道", "CCTV3")
            .replace("财经频道", "CCTV2")
            .replace("综合频道", "CCTV1")

        // Convert Chinese numerals after CCTV: 一套/1套 -> 1, 十四 -> 14, etc.
        val map = listOf(
            "十七" to "17", "十六" to "16", "十五" to "15", "十四" to "14",
            "十三" to "13", "十二" to "12", "十一" to "11", "十" to "10",
            "九" to "9", "八" to "8", "七" to "7", "六" to "6",
            "五" to "5", "四" to "4", "三" to "3", "二" to "2", "一" to "1"
        )
        var out = s
        if (out.contains("CCTV", ignoreCase = true)) {
            for ((cn, num) in map) {
                out = out.replace(cn, num)
            }
            out = out.replace("套", "").replace("台", "")
        }
        return out
    }

    private fun normalizeName(name: String): String {
        return name.lowercase(Locale.ROOT)
            .replace(Regex("""[\s\-_·•\[\]()（）【】hd超清高清标清4k]+"""), "")
    }

    private fun defaultSampleChannels(): List<LiveChannel> = listOf(
        LiveChannel(
            name = "示例高清测试台 (HLS)",
            group = "系统测试",
            urls = listOf(
                "https://devstreaming-cdn.apple.com/videos/streaming/examples/img_bipbop_adv_example_fmp4/master.m3u8",
                "https://test-streams.mux.dev/x36xhzz/x36xhzz.m3u8"
            )
        )
    )
}
