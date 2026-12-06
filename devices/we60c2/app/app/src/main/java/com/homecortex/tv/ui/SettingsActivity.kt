package com.homecortex.tv.ui

import android.content.Intent
import android.graphics.Color
import android.graphics.Typeface
import android.os.Bundle
import android.provider.Settings
import android.util.TypedValue
import android.view.View
import android.widget.LinearLayout
import android.widget.TextView
import android.widget.Toast
import androidx.appcompat.app.AppCompatActivity
import com.homecortex.tv.HomeCortexApp
import com.homecortex.tv.R
import com.homecortex.tv.agent.CloudAgentService
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.launch
import java.io.File

class SettingsActivity : AppCompatActivity() {
    private val scope = CoroutineScope(Dispatchers.Main + Job())

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(buildView())
    }

    private fun buildView(): View {
        val d = { v: Int -> TvUiKit.dp(this, v) }
        val root = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setBackgroundResource(R.drawable.bg_cinema_backdrop)
        }
        root.addView(
            TvUiKit.makeHeaderBar(
                this,
                title = "设置",
                onBack = { finish() }
            )
        )

        val list = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            clipChildren = false
            clipToPadding = false
            setPadding(d(48), d(20), d(48), d(24))
        }

        val items = listOf(
            "刷新频道与片源" to {
                scope.launch {
                    val cnt = HomeCortexApp.instance.liveManager.refresh()
                    val aliveVods = HomeCortexApp.instance.vodManager.ensureProbed(force = true)
                    Toast.makeText(this@SettingsActivity, "已刷新 $cnt 个频道 · ${aliveVods.size} 个高速片源", Toast.LENGTH_SHORT).show()
                }
                Unit
            },
            "清空本地缓存与观看记录" to {
                File(filesDir, "history.json").delete()
                File(cacheDir, "vod_disk_cache").deleteRecursively()
                HomeCortexApp.instance.vodManager.invalidateProbe()
                Toast.makeText(this, "已清空本地缓存与观看记录", Toast.LENGTH_SHORT).show()
            },
            "Wi-Fi 网络" to {
                try {
                    startActivity(Intent(Settings.ACTION_WIFI_SETTINGS))
                } catch (_: Exception) {
                    Toast.makeText(this, "无法打开网络设置", Toast.LENGTH_SHORT).show()
                }
            },
            "重连语音控制" to {
                val i = Intent(this, CloudAgentService::class.java).apply {
                    action = CloudAgentService.ACTION_RECONNECT
                }
                startService(i)
                Toast.makeText(this, "已重连", Toast.LENGTH_SHORT).show()
            }
        )

        items.forEachIndexed { idx, (title, onClick) ->
            val row = TextView(this).apply {
                text = title
                setTextColor(TvUiKit.COLOR_TEXT_PRIMARY)
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 18f)
                typeface = Typeface.DEFAULT_BOLD
                setPadding(d(24), d(18), d(24), d(18))
                setBackgroundResource(R.drawable.bg_card_selector)
                TvUiKit.attachFocusScale(this, 1.02f)
                setOnClickListener { onClick() }
            }
            list.addView(
                row,
                LinearLayout.LayoutParams(d(520), LinearLayout.LayoutParams.WRAP_CONTENT).apply {
                    if (idx > 0) topMargin = d(14)
                }
            )
            if (idx == 0) row.requestFocus()
        }

        root.addView(list)
        return root
    }
}
