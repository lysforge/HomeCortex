package com.homecortex.tv.player

import android.content.Context
import android.content.Intent
import android.media.AudioManager
import android.os.Handler
import android.os.Looper
import android.os.PowerManager
import com.homecortex.tv.HomeCortexApp
import com.homecortex.tv.model.Episode
import com.homecortex.tv.model.LiveChannel
import com.homecortex.tv.model.PlayHistoryItem
import com.homecortex.tv.model.PlaybackState
import com.homecortex.tv.model.VodItem
import com.homecortex.tv.ui.PlayerActivity

data class PlayRequest(
    val mode: String, // "live" | "vod" | "cast" | "url"
    val title: String,
    val url: String = "",
    val headers: Map<String, String> = emptyMap(),
    val liveChannels: List<LiveChannel> = emptyList(),
    val liveIndex: Int = 0,
    val vodItem: VodItem? = null,
    val vodEpisodes: List<Episode> = emptyList(),
    val episodeIndex: Int = 0,
    val startPositionMs: Long = 0L,
    val voiceBanner: String = ""
)

interface ActivePlayerControl {
    fun loadRequest(req: PlayRequest)
    fun pausePlayback()
    fun resumePlayback()
    fun stopPlayback()
    fun seekBySeconds(deltaSec: Long)
    fun seekToSeconds(targetSec: Long)
    fun switchEpisode(delta: Int): String?
    fun switchChannel(delta: Int): String?
    fun showVoiceToast(text: String)
}

object PlayerBus {
    private val mainHandler = Handler(Looper.getMainLooper())

    @Volatile
    var pendingRequest: PlayRequest? = null

    @Volatile
    var lastSession: PlayRequest? = null

    @Volatile
    var activePlayer: ActivePlayerControl? = null

    @Suppress("DEPRECATION")
    fun wakeScreenNow(context: Context) {
        try {
            val pm = context.getSystemService(Context.POWER_SERVICE) as? PowerManager ?: return
            val wl = pm.newWakeLock(
                PowerManager.SCREEN_BRIGHT_WAKE_LOCK or
                    PowerManager.ACQUIRE_CAUSES_WAKEUP or
                    PowerManager.ON_AFTER_RELEASE,
                "HomeCortexTV::ScreenWake"
            )
            wl.acquire(5000L)
        } catch (_: Exception) {
        }
    }

    fun launchPlayback(context: Context, req: PlayRequest) {
        pendingRequest = req
        lastSession = req
        if (req.voiceBanner.isNotBlank()) {
            HomeCortexApp.instance.lastVoiceBanner = req.voiceBanner
        }
        val pm = context.getSystemService(Context.POWER_SERVICE) as? PowerManager
        val wasAsleep = pm != null && !pm.isInteractive
        if (wasAsleep) {
            wakeScreenNow(context)
            try {
                val proc = Runtime.getRuntime().exec(arrayOf("su", "0", "input", "keyevent", "224"))
                if (Looper.myLooper() != Looper.getMainLooper()) {
                    proc.waitFor(700L, java.util.concurrent.TimeUnit.MILLISECONDS)
                }
            } catch (_: Exception) {
            }
        }
        val openAction = Runnable {
            val active = activePlayer
            if (active != null) {
                active.loadRequest(req)
                if (req.voiceBanner.isNotBlank()) active.showVoiceToast(req.voiceBanner)
            } else {
                val intent = Intent(context, PlayerActivity::class.java).apply {
                    addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_SINGLE_TOP)
                }
                context.startActivity(intent)
            }
        }
        if (wasAsleep) {
            mainHandler.postDelayed(openAction, 350L)
        } else {
            mainHandler.post(openAction)
        }
    }

    fun resumeLastSession(context: Context): Boolean {
        val req = lastSession ?: return false
        launchPlayback(context, req.copy(voiceBanner = ""))
        return true
    }

    fun clearLastSession() {
        lastSession = null
        HomeCortexApp.instance.notifyStateChanged()
    }

    fun launchLiveDirect(context: Context, preferredChannelQuery: String = "") {
        val app = HomeCortexApp.instance
        val channels = app.liveManager.channels
        if (channels.isEmpty()) return
        val target = when {
            preferredChannelQuery.isNotBlank() -> app.liveManager.findChannel(preferredChannelQuery)
            else -> {
                val lastLive = app.configStore.loadHistory().firstOrNull { it.mode == "live" }
                lastLive?.let { h -> channels.firstOrNull { it.name == h.title } }
                    ?: app.liveManager.findChannel("CCTV1")
                    ?: channels.first()
            }
        } ?: channels.first()
        val idx = channels.indexOf(target).coerceAtLeast(0)
        launchPlayback(
            context,
            PlayRequest(
                mode = "live",
                title = target.name,
                url = target.urls.first(),
                headers = target.headers,
                liveChannels = channels,
                liveIndex = idx
            )
        )
    }

    fun getVolumePercent(context: Context): Int {
        val am = context.getSystemService(Context.AUDIO_SERVICE) as? AudioManager ?: return 50
        val max = am.getStreamMaxVolume(AudioManager.STREAM_MUSIC).coerceAtLeast(1)
        val cur = am.getStreamVolume(AudioManager.STREAM_MUSIC)
        return ((cur * 100f) / max).toInt().coerceIn(0, 100)
    }

    fun setVolumePercent(context: Context, percent: Int): Int {
        val am = context.getSystemService(Context.AUDIO_SERVICE) as? AudioManager ?: return 50
        val max = am.getStreamMaxVolume(AudioManager.STREAM_MUSIC).coerceAtLeast(1)
        val clamped = percent.coerceIn(0, 100)
        val target = Math.round((clamped / 100f) * max).coerceIn(0, max)
        if (target > 0) {
            try {
                am.adjustStreamVolume(AudioManager.STREAM_MUSIC, AudioManager.ADJUST_UNMUTE, 0)
            } catch (_: Exception) {
            }
        }
        try {
            am.setStreamVolume(AudioManager.STREAM_MUSIC, target, AudioManager.FLAG_SHOW_UI)
        } catch (_: SecurityException) {
            // Android 7.1.2 blocks setStreamVolume(0) under Do Not Disturb policy
            try {
                am.setStreamVolume(AudioManager.STREAM_MUSIC, target.coerceAtLeast(1), AudioManager.FLAG_SHOW_UI)
            } catch (_: Exception) {
            }
        }
        val actual = Math.round((target * 100f) / max).coerceIn(0, 100)
        updateState { it.copy(volume = actual) }
        return actual
    }

    fun adjustVolume(context: Context, deltaPercent: Int): Int {
        val am = context.getSystemService(Context.AUDIO_SERVICE) as? AudioManager ?: return 50
        val max = am.getStreamMaxVolume(AudioManager.STREAM_MUSIC).coerceAtLeast(1)
        val curLevel = am.getStreamVolume(AudioManager.STREAM_MUSIC)
        val stepRaw = Math.round((deltaPercent / 100f) * max)
        val step = when {
            deltaPercent > 0 -> stepRaw.coerceAtLeast(1)
            deltaPercent < 0 -> stepRaw.coerceAtMost(-1)
            else -> 0
        }
        val targetLevel = (curLevel + step).coerceIn(0, max)
        if (targetLevel > 0) {
            try {
                am.adjustStreamVolume(AudioManager.STREAM_MUSIC, AudioManager.ADJUST_UNMUTE, 0)
            } catch (_: Exception) {
            }
        }
        try {
            am.setStreamVolume(AudioManager.STREAM_MUSIC, targetLevel, AudioManager.FLAG_SHOW_UI)
        } catch (_: SecurityException) {
            try {
                am.setStreamVolume(AudioManager.STREAM_MUSIC, targetLevel.coerceAtLeast(1), AudioManager.FLAG_SHOW_UI)
            } catch (_: Exception) {
            }
        }
        val actual = Math.round((targetLevel * 100f) / max).coerceIn(0, 100)
        updateState { it.copy(volume = actual) }
        return actual
    }

    fun setMute(context: Context, mute: Boolean) {
        val am = context.getSystemService(Context.AUDIO_SERVICE) as? AudioManager ?: return
        if (mute) {
            am.setStreamVolume(AudioManager.STREAM_MUSIC, 0, AudioManager.FLAG_SHOW_UI)
            updateState { it.copy(volume = 0) }
        } else if (getVolumePercent(context) == 0) {
            setVolumePercent(context, 45)
        }
    }

    fun updateState(transform: (PlaybackState) -> PlaybackState) {
        val app = HomeCortexApp.instance
        val cfg = app.configStore.load()
        val updated = transform(app.playbackState).copy(
            channelsCount = app.liveManager.channels.size,
            vodSourcesCount = cfg.vodSources.size
        )
        app.playbackState = updated
        app.notifyStateChanged()
    }

    fun saveVodHistory(
        item: VodItem,
        episodeIndex: Int,
        episodeName: String,
        url: String,
        posMs: Long,
        durMs: Long,
        lineKey: String = ""
    ) {
        HomeCortexApp.instance.configStore.upsertHistory(
            PlayHistoryItem(
                key = "${item.sourceName}:${item.title}",
                mode = "vod",
                title = item.title,
                episodeName = episodeName,
                episodeIndex = episodeIndex,
                url = url,
                positionMs = posMs,
                durationMs = durMs,
                lineKey = lineKey,
                vodItemJson = try { item.toFullJson().toString() } catch (_: Exception) { "" }
            )
        )
    }
}
