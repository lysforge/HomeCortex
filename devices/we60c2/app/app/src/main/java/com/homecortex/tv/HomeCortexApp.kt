package com.homecortex.tv

import android.app.Application
import com.homecortex.tv.data.ConfigStore
import com.homecortex.tv.data.LiveSourceManager
import com.homecortex.tv.data.VodSourceManager
import com.homecortex.tv.model.PlaybackState
import okhttp3.ConnectionPool
import okhttp3.OkHttpClient
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.TimeUnit

class HomeCortexApp : Application() {
    lateinit var configStore: ConfigStore
        private set
    lateinit var httpClient: OkHttpClient
        private set
    lateinit var playerHttpClient: OkHttpClient
        private set
    lateinit var vodHttpClient: OkHttpClient
        private set
    lateinit var liveManager: LiveSourceManager
        private set
    lateinit var vodManager: VodSourceManager
        private set

    @Volatile
    var playbackState: PlaybackState = PlaybackState()

    @Volatile
    var cloudConnected: Boolean = false

    @Volatile
    var cloudStatusText: String = "未配置云端大脑"

    @Volatile
    var lastVoiceBanner: String = ""

    private val stateListeners = CopyOnWriteArrayList<() -> Unit>()

    override fun onCreate() {
        super.onCreate()
        instance = this
        configStore = ConfigStore(this)
        // General + WebSocket client
        httpClient = OkHttpClient.Builder()
            .connectTimeout(10, TimeUnit.SECONDS)
            .readTimeout(15, TimeUnit.SECONDS)
            .writeTimeout(10, TimeUnit.SECONDS)
            .followRedirects(true)
            .followSslRedirects(true)
            .pingInterval(20, TimeUnit.SECONDS)
            .build()
        // Dedicated high-throughput streaming client for ExoPlayer (inspired by FongMi/TV)
        playerHttpClient = OkHttpClient.Builder()
            .connectionPool(ConnectionPool(12, 5, TimeUnit.MINUTES))
            .connectTimeout(8, TimeUnit.SECONDS)
            .readTimeout(15, TimeUnit.SECONDS)
            .writeTimeout(10, TimeUnit.SECONDS)
            .retryOnConnectionFailure(true)
            .followRedirects(true)
            .followSslRedirects(true)
            .build()
        // Fast-fail client for CMS/VOD discovery & search so dead sites never stall UI or voice
        vodHttpClient = OkHttpClient.Builder()
            .connectionPool(ConnectionPool(16, 3, TimeUnit.MINUTES))
            .connectTimeout(4000, TimeUnit.MILLISECONDS)
            .readTimeout(6500, TimeUnit.MILLISECONDS)
            .callTimeout(8000, TimeUnit.MILLISECONDS)
            .followRedirects(true)
            .followSslRedirects(true)
            .build()

        liveManager = LiveSourceManager(this, configStore, httpClient)
        vodManager = VodSourceManager(this, configStore, vodHttpClient)
    }

    fun addStateListener(listener: () -> Unit) {
        stateListeners.addIfAbsent(listener)
    }

    fun removeStateListener(listener: () -> Unit) {
        stateListeners.remove(listener)
    }

    fun notifyStateChanged() {
        for (l in stateListeners) {
            try {
                l.invoke()
            } catch (_: Exception) {
            }
        }
    }

    companion object {
        lateinit var instance: HomeCortexApp
            private set
    }
}
