package com.homecortex.tv.ui

import android.graphics.Color
import android.graphics.Typeface
import android.graphics.drawable.GradientDrawable
import android.os.Bundle
import android.util.TypedValue
import android.view.Gravity
import android.view.View
import android.widget.FrameLayout
import android.widget.ImageView
import android.widget.LinearLayout
import android.widget.TextView
import androidx.appcompat.app.AppCompatActivity
import com.homecortex.tv.HomeCortexApp
import com.homecortex.tv.R

class CastActivity : AppCompatActivity() {
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(buildView())
    }

    private fun buildView(): View {
        val d = { v: Int -> TvUiKit.dp(this, v) }
        val castName = HomeCortexApp.instance.configStore.load().dlnaName.ifBlank { "客厅电视" }

        val root = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setBackgroundResource(R.drawable.bg_cinema_backdrop)
        }
        root.addView(
            TvUiKit.makeHeaderBar(
                this,
                title = "手机投屏",
                onBack = { finish() }
            )
        )

        val stage = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            gravity = Gravity.CENTER
            setPadding(d(56), d(16), d(56), d(36))
        }

        val emblem = FrameLayout(this).apply {
            val outerRing = View(this@CastActivity).apply {
                background = GradientDrawable().apply {
                    shape = GradientDrawable.OVAL
                    setColor(Color.parseColor("#14E5A04B"))
                    setStroke(d(1), Color.parseColor("#33E5A04B"))
                }
            }
            val core = ImageView(this@CastActivity).apply {
                setImageResource(R.drawable.ic_cast_airplay)
                setPadding(d(26), d(26), d(26), d(26))
                background = GradientDrawable().apply {
                    shape = GradientDrawable.OVAL
                    setColor(Color.parseColor("#181C26"))
                    setStroke(d(2), Color.parseColor("#E5A04B"))
                }
            }
            addView(outerRing, FrameLayout.LayoutParams(d(146), d(146), Gravity.CENTER))
            addView(core, FrameLayout.LayoutParams(d(96), d(96), Gravity.CENTER))
        }
        stage.addView(emblem, LinearLayout.LayoutParams(d(152), d(152)))

        stage.addView(
            TextView(this).apply {
                text = castName
                setTextColor(Color.WHITE)
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 32f)
                typeface = Typeface.DEFAULT_BOLD
                gravity = Gravity.CENTER
                setPadding(0, d(18), 0, d(28))
            },
            LinearLayout.LayoutParams(LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT)
        )

        val guides = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER
        }

        val card1 = makeStepCard("视频软件投屏", "B 站、腾讯、爱奇艺、优酷、抖音、网盘点「TV 投屏」\n选择「$castName」")
        val card2 = makeStepCard("苹果屏幕镜像", "iPhone / iPad 控制中心点「屏幕镜像」\n选择「$castName」")

        guides.addView(card1, LinearLayout.LayoutParams(0, d(132), 1f))
        guides.addView(card2, LinearLayout.LayoutParams(0, d(132), 1f).apply { leftMargin = d(24) })
        stage.addView(guides, LinearLayout.LayoutParams(d(860), LinearLayout.LayoutParams.WRAP_CONTENT))

        root.addView(stage, LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, 0, 1f))
        return root
    }

    private fun makeStepCard(title: String, body: String): LinearLayout {
        val d = { v: Int -> TvUiKit.dp(this, v) }
        return LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            gravity = Gravity.CENTER_VERTICAL
            setPadding(d(24), d(20), d(24), d(20))
            background = GradientDrawable().apply {
                setColor(Color.parseColor("#171B28"))
                setStroke(d(1), Color.parseColor("#1FFFFFFF"))
                cornerRadius = d(18).toFloat()
            }
            addView(TextView(this@CastActivity).apply {
                text = title
                setTextColor(Color.WHITE)
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 18f)
                typeface = Typeface.DEFAULT_BOLD
            })
            addView(TextView(this@CastActivity).apply {
                text = body
                setTextColor(Color.parseColor("#9BA3B7"))
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 14f)
                setLineSpacing(d(4).toFloat(), 1.2f)
                setPadding(0, d(8), 0, 0)
            })
        }
    }
}
