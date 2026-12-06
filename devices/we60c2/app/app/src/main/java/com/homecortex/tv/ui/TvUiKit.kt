package com.homecortex.tv.ui

import android.content.Context
import android.graphics.Color
import android.graphics.Typeface
import android.graphics.drawable.GradientDrawable
import android.text.TextUtils
import android.util.TypedValue
import android.view.Gravity
import android.view.View
import android.widget.FrameLayout
import android.widget.ImageView
import android.widget.LinearLayout
import android.widget.TextView
import com.bumptech.glide.Glide
import com.bumptech.glide.load.engine.DiskCacheStrategy
import com.homecortex.tv.R
import com.homecortex.tv.model.VodItem

/**
 * HomeCortex TV 2.0 商业级影院设计系统（Apple TV+ / Infuse 极简暗色暖金风格）。
 */
object TvUiKit {
    const val COLOR_BG_DEEP = 0xFF0B0D12.toInt()
    const val COLOR_SURFACE = 0xFF161922.toInt()
    const val COLOR_GOLD = 0xFFE5A04B.toInt()
    const val COLOR_GOLD_SOFT = 0x2AE5A04B
    const val COLOR_TEXT_PRIMARY = 0xFFF3F5F8.toInt()
    const val COLOR_TEXT_MUTED = 0xFF8E97AB.toInt()
    const val COLOR_LIVE_RED = 0xFFEF4444.toInt()

    fun dp(ctx: Context, value: Int): Int =
        TypedValue.applyDimension(TypedValue.COMPLEX_UNIT_DIP, value.toFloat(), ctx.resources.displayMetrics).toInt()

    fun attachFocusScale(view: View, scale: Float = 1.05f, onFocused: ((Boolean) -> Unit)? = null) {
        view.isFocusable = true
        view.isFocusableInTouchMode = true
        view.setOnFocusChangeListener { v, hasFocus ->
            v.animate()
                .scaleX(if (hasFocus) scale else 1.0f)
                .scaleY(if (hasFocus) scale else 1.0f)
                .setDuration(135)
                .start()
            v.elevation = if (hasFocus) 20f else 2f
            onFocused?.invoke(hasFocus)
        }
    }

    /** 极简顶栏导航胶囊：纯白底黑字聚焦，暖金微光选中态 */
    fun makeNavPill(ctx: Context, text: String, selected: Boolean = false, onClick: () -> Unit): TextView {
        return TextView(ctx).apply {
            this.text = text
            isSelected = selected
            setTextColor(if (selected) COLOR_GOLD else Color.parseColor("#B6C0D2"))
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 15f)
            typeface = if (selected) Typeface.DEFAULT_BOLD else Typeface.DEFAULT
            gravity = Gravity.CENTER
            setPadding(dp(ctx, 18), dp(ctx, 8), dp(ctx, 18), dp(ctx, 8))
            setBackgroundResource(R.drawable.bg_nav_pill)
            attachFocusScale(this, 1.05f) { focused ->
                setTextColor(
                    when {
                        focused -> Color.parseColor("#0B0D12")
                        isSelected -> COLOR_GOLD
                        else -> Color.parseColor("#B6C0D2")
                    }
                )
            }
            setOnClickListener { onClick() }
        }
    }

    /** 影院风主/次胶囊 CTA 按钮（主按钮纯白高对比，次按钮半透明磨砂玻璃） */
    fun makeGlassCta(ctx: Context, text: String, primary: Boolean = false, onClick: () -> Unit): TextView {
        val defaultBg = GradientDrawable().apply {
            setColor(if (primary) Color.parseColor("#F4F6F9") else Color.parseColor("#24FFFFFF"))
            if (!primary) setStroke(dp(ctx, 1), Color.parseColor("#38FFFFFF"))
            cornerRadius = dp(ctx, 999).toFloat()
        }
        val focusBg = GradientDrawable().apply {
            setColor(if (primary) COLOR_GOLD else Color.WHITE)
            setStroke(dp(ctx, 2), Color.WHITE)
            cornerRadius = dp(ctx, 999).toFloat()
        }
        return TextView(ctx).apply {
            this.text = text
            setTextColor(if (primary) COLOR_BG_DEEP else Color.WHITE)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 15f)
            typeface = Typeface.DEFAULT_BOLD
            gravity = Gravity.CENTER
            setPadding(dp(ctx, 24), dp(ctx, 11), dp(ctx, 24), dp(ctx, 11))
            background = defaultBg
            attachFocusScale(this, 1.06f) { focused ->
                background = if (focused) focusBg else defaultBg
                setTextColor(if (focused || primary) COLOR_BG_DEEP else Color.WHITE)
            }
            setOnClickListener { onClick() }
        }
    }

    /** 顶栏圆形极简图标按钮 */
    fun makeIconButton(ctx: Context, iconRes: Int, onClick: () -> Unit): ImageView {
        val normalBg = GradientDrawable().apply {
            shape = GradientDrawable.OVAL
            setColor(Color.parseColor("#18FFFFFF"))
            setStroke(dp(ctx, 1), Color.parseColor("#18FFFFFF"))
        }
        val focusBg = GradientDrawable().apply {
            shape = GradientDrawable.OVAL
            setColor(Color.WHITE)
        }
        val pad = dp(ctx, 9)
        return ImageView(ctx).apply {
            setImageResource(iconRes)
            setColorFilter(Color.parseColor("#DCE3EE"))
            scaleType = ImageView.ScaleType.FIT_CENTER
            setPadding(pad, pad, pad, pad)
            background = normalBg
            attachFocusScale(this, 1.1f) { focused ->
                background = if (focused) focusBg else normalBg
                setColorFilter(if (focused) COLOR_BG_DEEP else Color.parseColor("#DCE3EE"))
            }
            setOnClickListener { onClick() }
        }
    }

    fun makePillButton(ctx: Context, text: String, onClick: () -> Unit): TextView =
        makeGlassCta(ctx, text, primary = false, onClick = onClick)

    fun makeBadge(ctx: Context, text: String, bgColor: Int, textColor: Int = Color.WHITE): TextView {
        val bg = GradientDrawable().apply {
            setColor(bgColor)
            cornerRadius = dp(ctx, 8).toFloat()
        }
        return TextView(ctx).apply {
            this.text = text
            setTextColor(textColor)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 11.5f)
            typeface = Typeface.DEFAULT_BOLD
            setPadding(dp(ctx, 9), dp(ctx, 3), dp(ctx, 9), dp(ctx, 3))
            background = bg
        }
    }

    /**
     * 商业级 2:3 电影海报卡片（Apple TV / Infuse 风格）：
     * 海报纯净完整显示，片名与年份优雅置于海报下方留白区；聚焦时仅海报亮白描边 + 轻微上浮。
     */
    fun buildCinemaPosterCard(
        ctx: Context,
        item: VodItem,
        posterWidthDp: Int = 148,
        posterHeightDp: Int = 212,
        onFocusChanged: ((Boolean) -> Unit)? = null,
        onClick: () -> Unit
    ): LinearLayout {
        val d = { v: Int -> dp(ctx, v) }
        val normalFrameBg = GradientDrawable().apply {
            setColor(COLOR_SURFACE)
            setStroke(d(1), Color.parseColor("#16FFFFFF"))
            cornerRadius = d(12).toFloat()
        }
        val focusFrameBg = GradientDrawable().apply {
            setColor(COLOR_SURFACE)
            setStroke(d(3), Color.WHITE)
            cornerRadius = d(12).toFloat()
        }

        val posterFrame = FrameLayout(ctx).apply {
            background = normalFrameBg
            clipToOutline = true
            setPadding(d(2), d(2), d(2), d(2))
        }

        val img = ImageView(ctx).apply {
            scaleType = ImageView.ScaleType.CENTER_CROP
            setBackgroundColor(COLOR_SURFACE)
        }
        if (item.cover.startsWith("http")) {
            Glide.with(ctx)
                .load(item.cover)
                .diskCacheStrategy(DiskCacheStrategy.ALL)
                .centerCrop()
                .into(img)
        } else {
            img.setImageResource(R.drawable.ic_movie_reel)
            img.scaleType = ImageView.ScaleType.CENTER_INSIDE
        }
        posterFrame.addView(
            img,
            FrameLayout.LayoutParams(FrameLayout.LayoutParams.MATCH_PARENT, FrameLayout.LayoutParams.MATCH_PARENT)
        )

        val rem = item.remarks.ifBlank { if (item.allEpisodes().size > 1) "${item.allEpisodes().size}集" else "" }
        if (rem.isNotBlank()) {
            val badge = TextView(ctx).apply {
                text = rem
                setTextColor(Color.WHITE)
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 10.5f)
                typeface = Typeface.DEFAULT_BOLD
                maxLines = 1
                ellipsize = TextUtils.TruncateAt.END
                setPadding(d(7), d(2), d(7), d(2))
                background = GradientDrawable().apply {
                    setColor(Color.parseColor("#BD0B0D12"))
                    cornerRadius = d(6).toFloat()
                }
            }
            posterFrame.addView(
                badge,
                FrameLayout.LayoutParams(
                    FrameLayout.LayoutParams.WRAP_CONTENT,
                    FrameLayout.LayoutParams.WRAP_CONTENT,
                    Gravity.TOP or Gravity.END
                ).apply { topMargin = d(7); rightMargin = d(7) }
            )
        }

        val titleTv = TextView(ctx).apply {
            text = item.title
            setTextColor(Color.parseColor("#D8DEE9"))
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 13.5f)
            typeface = Typeface.DEFAULT_BOLD
            maxLines = 1
            ellipsize = TextUtils.TruncateAt.END
            setPadding(d(2), d(8), d(2), 0)
        }

        val metaText = listOf(item.year, item.area).filter { it.isNotBlank() }.joinToString(" · ")
        val subTv = TextView(ctx).apply {
            text = metaText
            setTextColor(COLOR_TEXT_MUTED)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 11f)
            maxLines = 1
            ellipsize = TextUtils.TruncateAt.END
            setPadding(d(2), d(2), d(2), 0)
            visibility = if (metaText.isNotBlank()) View.VISIBLE else View.GONE
        }

        return LinearLayout(ctx).apply {
            orientation = LinearLayout.VERTICAL
            clipChildren = false
            clipToPadding = false
            addView(posterFrame, LinearLayout.LayoutParams(d(posterWidthDp), d(posterHeightDp)))
            addView(titleTv, LinearLayout.LayoutParams(d(posterWidthDp), LinearLayout.LayoutParams.WRAP_CONTENT))
            addView(subTv, LinearLayout.LayoutParams(d(posterWidthDp), LinearLayout.LayoutParams.WRAP_CONTENT))

            attachFocusScale(this, 1.06f) { focused ->
                posterFrame.background = if (focused) focusFrameBg else normalFrameBg
                titleTv.setTextColor(if (focused) Color.WHITE else Color.parseColor("#D8DEE9"))
                onFocusChanged?.invoke(focused)
            }
            setOnClickListener { onClick() }
        }
    }

    fun makeHeaderBar(
        ctx: Context,
        title: String,
        subtitle: String = "",
        rightContent: View? = null,
        onBack: (() -> Unit)? = null
    ): LinearLayout {
        return LinearLayout(ctx).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            clipChildren = false
            clipToPadding = false
            setPadding(dp(ctx, 36), dp(ctx, 20), dp(ctx, 36), dp(ctx, 12))

            if (onBack != null) {
                val backBtn = makeNavPill(ctx, "← 返回") { onBack() }
                val lp = LinearLayout.LayoutParams(
                    LinearLayout.LayoutParams.WRAP_CONTENT,
                    LinearLayout.LayoutParams.WRAP_CONTENT
                ).apply { rightMargin = dp(ctx, 14) }
                addView(backBtn, lp)
            }

            val titleBox = LinearLayout(ctx).apply {
                orientation = LinearLayout.VERTICAL
                addView(TextView(ctx).apply {
                    this.text = title
                    setTextColor(Color.WHITE)
                    setTextSize(TypedValue.COMPLEX_UNIT_SP, 22f)
                    typeface = Typeface.DEFAULT_BOLD
                })
                if (subtitle.isNotBlank()) {
                    addView(TextView(ctx).apply {
                        this.text = subtitle
                        setTextColor(COLOR_TEXT_MUTED)
                        setTextSize(TypedValue.COMPLEX_UNIT_SP, 12.5f)
                        setPadding(0, dp(ctx, 2), 0, 0)
                    })
                }
            }
            addView(titleBox, LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f))

            if (rightContent != null) {
                addView(rightContent)
            }
        }
    }
}
