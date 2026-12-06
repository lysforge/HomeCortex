package com.homecortex.tv.data

import android.content.Context
import com.homecortex.tv.model.PlayHistoryItem
import com.homecortex.tv.model.TvConfig
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.net.Inet4Address
import java.net.NetworkInterface

class ConfigStore(private val context: Context) {
    private val configFile = File(context.filesDir, "config.json")
    private val historyFile = File(context.filesDir, "history.json")
    private val lock = Any()

    @Volatile
    private var cachedConfig: TvConfig? = null

    fun load(): TvConfig = synchronized(lock) {
        cachedConfig?.let { return it }
        if (!configFile.exists()) {
            val def = TvConfig()
            save(def)
            return def
        }
        return try {
            val cfg = TvConfig.fromJson(JSONObject(configFile.readText(Charsets.UTF_8)))
            cachedConfig = cfg
            cfg
        } catch (_: Exception) {
            TvConfig()
        }
    }

    fun save(config: TvConfig) = synchronized(lock) {
        cachedConfig = config
        configFile.writeText(config.toJson().toString(2), Charsets.UTF_8)
    }

    fun loadHistory(): List<PlayHistoryItem> = synchronized(lock) {
        if (!historyFile.exists()) return emptyList()
        return try {
            val arr = JSONArray(historyFile.readText(Charsets.UTF_8))
            val out = mutableListOf<PlayHistoryItem>()
            for (i in 0 until arr.length()) {
                val o = arr.optJSONObject(i) ?: continue
                out.add(PlayHistoryItem.fromJson(o))
            }
            out.sortedByDescending { it.updatedAt }
        } catch (_: Exception) {
            emptyList()
        }
    }

    fun upsertHistory(item: PlayHistoryItem) = synchronized(lock) {
        val list = loadHistory().filterNot { existing ->
            existing.key == item.key ||
                (item.mode == "vod" && existing.mode == "vod" && existing.title.equals(item.title, ignoreCase = true))
        }.toMutableList()
        list.add(0, item.copy(updatedAt = System.currentTimeMillis()))
        val trimmed = list.take(40)
        val arr = JSONArray()
        trimmed.forEach { arr.put(it.toJson()) }
        historyFile.writeText(arr.toString(2), Charsets.UTF_8)
    }

    fun findHistory(key: String, title: String = ""): PlayHistoryItem? {
        val all = loadHistory()
        all.firstOrNull { it.key == key }?.let { return it }
        if (title.isNotBlank()) {
            all.firstOrNull { it.mode == "vod" && it.title.equals(title, ignoreCase = true) }?.let { return it }
        }
        return null
    }

    companion object {
        fun getLocalIpAddress(): String {
            try {
                val interfaces = NetworkInterface.getNetworkInterfaces() ?: return "127.0.0.1"
                var fallback = "127.0.0.1"
                for (intf in interfaces) {
                    if (!intf.isUp || intf.isLoopback) continue
                    val addrs = intf.inetAddresses
                    while (addrs.hasMoreElements()) {
                        val addr = addrs.nextElement()
                        if (addr is Inet4Address && !addr.isLoopbackAddress) {
                            val ip = addr.hostAddress ?: continue
                            if (ip.startsWith("192.168.") || ip.startsWith("10.") || ip.startsWith("172.")) {
                                return ip
                            }
                            fallback = ip
                        }
                    }
                }
                return fallback
            } catch (_: Exception) {
                return "127.0.0.1"
            }
        }
    }
}
