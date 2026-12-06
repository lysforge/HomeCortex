package com.homecortex.tv.model

import org.json.JSONArray
import org.json.JSONObject

data class VodSource(
    val name: String,
    val type: String, // "cms_json" | "cms_xml" | "alist" | "emby" | "jellyfin" | "webdav"
    val baseUrl: String,
    val token: String = "",
    val username: String = "",
    val password: String = "",
    val userId: String = "",
    val enabled: Boolean = true
) {
    fun toJson(): JSONObject = JSONObject().apply {
        put("name", name)
        put("type", type)
        put("base_url", baseUrl)
        put("token", token)
        put("username", username)
        put("password", password)
        put("user_id", userId)
        put("enabled", enabled)
    }

    companion object {
        fun fromJson(o: JSONObject): VodSource = VodSource(
            name = o.optString("name", "未命名片源"),
            type = o.optString("type", "cms_json"),
            baseUrl = o.optString("base_url", "").trim(),
            token = o.optString("token", "").trim(),
            username = o.optString("username", "").trim(),
            password = o.optString("password", "").trim(),
            userId = o.optString("user_id", "").trim(),
            enabled = o.optBoolean("enabled", true)
        )
    }
}

data class TvConfig(
    val deviceName: String = "客厅电视",
    val deviceId: String = "we60c2-livingroom",
    val cloudWssUrl: String = "",
    val cloudToken: String = "",
    val liveSourceUrls: List<String> = emptyList(),
    val tvboxConfigUrls: List<String> = emptyList(),
    val vodSources: List<VodSource> = emptyList(),
    val dlnaEnabled: Boolean = true,
    val dlnaName: String = "客厅电视",
    val webPort: Int = 8765
) {
    fun toJson(): JSONObject = JSONObject().apply {
        put("device_name", deviceName)
        put("device_id", deviceId)
        put("cloud_wss_url", cloudWssUrl)
        put("cloud_token", cloudToken)
        put("live_source_urls", JSONArray(liveSourceUrls))
        put("tvbox_config_urls", JSONArray(tvboxConfigUrls))
        put("vod_sources", JSONArray().apply { vodSources.forEach { put(it.toJson()) } })
        put("dlna_enabled", dlnaEnabled)
        put("dlna_name", dlnaName)
        put("web_port", webPort)
    }

    companion object {
        fun fromJson(o: JSONObject): TvConfig {
            val lives = mutableListOf<String>()
            val la = o.optJSONArray("live_source_urls")
            if (la != null) {
                for (i in 0 until la.length()) {
                    val s = la.optString(i).trim()
                    if (s.isNotEmpty()) lives.add(s)
                }
            }
            val tvbox = mutableListOf<String>()
            val ta = o.optJSONArray("tvbox_config_urls")
            if (ta != null) {
                for (i in 0 until ta.length()) {
                    val s = ta.optString(i).trim()
                    if (s.isNotEmpty()) tvbox.add(s)
                }
            }
            val vods = mutableListOf<VodSource>()
            val va = o.optJSONArray("vod_sources")
            if (va != null) {
                for (i in 0 until va.length()) {
                    val vo = va.optJSONObject(i) ?: continue
                    val vs = VodSource.fromJson(vo)
                    if (vs.baseUrl.isNotEmpty()) vods.add(vs)
                }
            }
            return TvConfig(
                deviceName = o.optString("device_name", "客厅电视").ifBlank { "客厅电视" },
                deviceId = o.optString("device_id", "we60c2-livingroom").ifBlank { "we60c2-livingroom" },
                cloudWssUrl = o.optString("cloud_wss_url", "").trim(),
                cloudToken = o.optString("cloud_token", "").trim(),
                liveSourceUrls = lives,
                tvboxConfigUrls = tvbox,
                vodSources = vods,
                dlnaEnabled = o.optBoolean("dlna_enabled", true),
                dlnaName = o.optString("dlna_name", "HomeCortex 客厅电视").ifBlank { "HomeCortex 客厅电视" },
                webPort = o.optInt("web_port", 8765)
            )
        }
    }
}

data class LiveChannel(
    val name: String,
    val group: String,
    val urls: List<String>,
    val logo: String = "",
    val headers: Map<String, String> = emptyMap()
) {
    fun toJson(): JSONObject = JSONObject().apply {
        put("name", name)
        put("group", group)
        put("urls", JSONArray(urls))
        put("logo", logo)
    }
}

data class Episode(
    val name: String,
    val url: String
)

data class VodCategory(
    val id: String,
    val pid: String = "0",
    val name: String
)

data class VodItem(
    val id: String,
    val sourceName: String,
    val sourceType: String,
    val sourceUrl: String,
    val title: String,
    val cover: String = "",
    val remarks: String = "",
    val category: String = "",
    val area: String = "",
    val year: String = "",
    val actors: String = "",
    val director: String = "",
    val description: String = "",
    val playGroups: Map<String, List<Episode>> = emptyMap(),
    val headers: Map<String, String> = emptyMap()
) {
    fun allEpisodes(): List<Episode> {
        if (playGroups.isEmpty()) return emptyList()
        // Prefer m3u8 / direct playable lines first
        val preferred = playGroups.entries.firstOrNull { (_, eps) ->
            eps.any {
                it.url.contains(".m3u8", true) ||
                    it.url.contains("m3u8", true) ||
                    it.url.contains(".mp4", true) ||
                    it.url.contains(".mkv", true)
            }
        }
        return (preferred ?: playGroups.entries.first()).value
    }

    fun toFullJson(): JSONObject = JSONObject().apply {
        put("id", id)
        put("source_name", sourceName)
        put("source_type", sourceType)
        put("source_url", sourceUrl)
        put("title", title)
        put("cover", cover)
        put("remarks", remarks)
        put("category", category)
        put("area", area)
        put("year", year)
        put("actors", actors)
        put("director", director)
        put("description", description)
        val pgObj = JSONObject()
        playGroups.forEach { (line, eps) ->
            val arr = JSONArray()
            eps.forEach { ep ->
                arr.put(JSONObject().apply {
                    put("n", ep.name)
                    put("u", ep.url)
                })
            }
            pgObj.put(line, arr)
        }
        put("play_groups", pgObj)
    }

    companion object {
        fun fromFullJson(o: JSONObject): VodItem {
            val pgMap = linkedMapOf<String, List<Episode>>()
            val pgObj = o.optJSONObject("play_groups")
            if (pgObj != null) {
                val keys = pgObj.keys()
                while (keys.hasNext()) {
                    val k = keys.next()
                    val arr = pgObj.optJSONArray(k) ?: continue
                    val list = mutableListOf<Episode>()
                    for (i in 0 until arr.length()) {
                        val eo = arr.optJSONObject(i) ?: continue
                        val u = eo.optString("u", "").trim()
                        if (u.isNotEmpty()) list.add(Episode(eo.optString("n", "第${i + 1}集"), u))
                    }
                    if (list.isNotEmpty()) pgMap[k] = list
                }
            }
            return VodItem(
                id = o.optString("id", ""),
                sourceName = o.optString("source_name", ""),
                sourceType = o.optString("source_type", "cms_json"),
                sourceUrl = o.optString("source_url", ""),
                title = o.optString("title", "未命名"),
                cover = o.optString("cover", ""),
                remarks = o.optString("remarks", ""),
                category = o.optString("category", ""),
                area = o.optString("area", ""),
                year = o.optString("year", ""),
                actors = o.optString("actors", ""),
                director = o.optString("director", ""),
                description = o.optString("description", ""),
                playGroups = pgMap
            )
        }
    }

    fun toSummaryJson(): JSONObject = JSONObject().apply {
        put("id", id)
        put("source_name", sourceName)
        put("source_type", sourceType)
        put("title", title)
        put("cover", cover)
        put("remarks", remarks)
        put("category", category)
        put("area", area)
        put("year", year)
        put("episodes_count", allEpisodes().size)
    }
}

data class PlayHistoryItem(
    val key: String,
    val mode: String, // "live" | "vod" | "cast"
    val title: String,
    val episodeName: String = "",
    val episodeIndex: Int = 0,
    val url: String = "",
    val positionMs: Long = 0L,
    val durationMs: Long = 0L,
    val lineKey: String = "",
    val vodItemJson: String = "",
    val updatedAt: Long = System.currentTimeMillis()
) {
    fun toJson(): JSONObject = JSONObject().apply {
        put("key", key)
        put("mode", mode)
        put("title", title)
        put("episode_name", episodeName)
        put("episode_index", episodeIndex)
        put("url", url)
        put("position_ms", positionMs)
        put("duration_ms", durationMs)
        put("line_key", lineKey)
        if (vodItemJson.isNotBlank()) put("vod_item_json", vodItemJson)
        put("updated_at", updatedAt)
    }

    companion object {
        fun fromJson(o: JSONObject): PlayHistoryItem = PlayHistoryItem(
            key = o.optString("key"),
            mode = o.optString("mode", "vod"),
            title = o.optString("title"),
            episodeName = o.optString("episode_name"),
            episodeIndex = o.optInt("episode_index", 0),
            url = o.optString("url"),
            positionMs = o.optLong("position_ms", 0L),
            durationMs = o.optLong("duration_ms", 0L),
            lineKey = o.optString("line_key", ""),
            vodItemJson = o.optString("vod_item_json", ""),
            updatedAt = o.optLong("updated_at", 0L)
        )
    }
}

data class PlaybackState(
    val mode: String = "home", // "home" | "live" | "vod" | "cast" | "url"
    val title: String = "",
    val channel: String = "",
    val group: String = "",
    val episode: String = "",
    val episodeIndex: Int = 0,
    val totalEpisodes: Int = 0,
    val playing: Boolean = false,
    val positionSec: Long = 0L,
    val durationSec: Long = 0L,
    val volume: Int = 50,
    val url: String = "",
    val channelsCount: Int = 0,
    val vodSourcesCount: Int = 0
) {
    fun toJson(): JSONObject = JSONObject().apply {
        put("mode", mode)
        put("title", title)
        put("channel", channel)
        put("group", group)
        put("episode", episode)
        put("episode_index", episodeIndex)
        put("total_episodes", totalEpisodes)
        put("playing", playing)
        put("position_sec", positionSec)
        put("duration_sec", durationSec)
        put("volume", volume)
        put("url", url)
        put("channels_count", channelsCount)
        put("vod_sources_count", vodSourcesCount)
    }
}
