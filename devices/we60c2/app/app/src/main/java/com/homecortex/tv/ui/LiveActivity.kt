package com.homecortex.tv.ui

import android.os.Bundle
import androidx.appcompat.app.AppCompatActivity
import com.homecortex.tv.player.PlayerBus

/**
 * Legacy redirect: opening Live TV jumps straight into full-screen playback
 * with the translucent left-side channel drawer (FongMi/TV & MyTV-Android UX).
 */
class LiveActivity : AppCompatActivity() {
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        PlayerBus.launchLiveDirect(this)
        finish()
    }
}
