package com.homecortex.tv.ui

import android.content.Context
import android.graphics.Color
import android.graphics.Typeface
import android.graphics.drawable.GradientDrawable
import android.util.TypedValue
import android.view.Gravity
import android.view.View
import android.widget.ImageView
import android.widget.LinearLayout
import android.widget.TextView
import com.homecortex.tv.R

object TvUiKit {
    fun dp(ctx: Context, value: Int): Int =
        TypedValue.applyDimension(TypedValue.COMPLEX_UNIT_DIP, value.toFloat(), ctx.resources.displayMetrics).toInt()

    fun attachFocusScale(view: View, scale: Float = 1.06f, onFocused: ((Boolean) -> Unit)? = null) {
        view.isFocusable = true
        view.isFocusableInTouchMode = true
        view.setOnFocusChangeListener { v, hasFocus ->
            v.animate()
                .scaleX(if (hasFocus) scale else 1.0f)
                .scaleY(if (hasFocus) scale else 1.0f)
                .setDuration(140)
                .start()
            v.elevation = if (hasFocus) 18f else 2f
            onFocused?.invoke(hasFocus)
        }
    }

    /** Apple TV style nav pill: white fill + dark ink on focus, translucent glass when selected */
    fun makeNavPill(ctx: Context, text: String, selected: Boolean = false, onClick: () -> Unit): TextView {
        return TextView(ctx).apply {
            this.text = text
            isSelected = selected
            setTextColor(if (selected) Color.WHITE else Color.parseColor("#B8C4D8"))
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 15f)
            typeface = if (selected) Typeface.DEFAULT_BOLD else Typeface.DEFAULT
            gravity = Gravity.CENTER
            setPadding(dp(ctx, 18), dp(ctx, 8), dp(ctx, 18), dp(ctx, 8))
            setBackgroundResource(R.drawable.bg_nav_pill)
            attachFocusScale(this, 1.05f) { focused ->
                setTextColor(
                    when {
                        focused -> Color.parseColor("#090E1A")
                        isSelected -> Color.WHITE
                        else -> Color.parseColor("#B8C4D8")
                    }
                )
            }
            setOnClickListener { onClick() }
        }
    }

    /** Sleek frosted pill CTA button (turns solid white with dark ink when focused) */
    fun makeGlassCta(ctx: Context, text: String, primary: Boolean = false, onClick: () -> Unit): TextView {
        val defaultBg = GradientDrawable().apply {
            setColor(if (primary) Color.parseColor("#F8FAFC") else Color.parseColor("#28FFFFFF"))
            if (!primary) setStroke(dp(ctx, 1), Color.parseColor("#44FFFFFF"))
            cornerRadius = dp(ctx, 999).toFloat()
        }
        val focusBg = GradientDrawable().apply {
            setColor(Color.WHITE)
            setStroke(dp(ctx, 2), Color.parseColor("#38BDF8"))
            cornerRadius = dp(ctx, 999).toFloat()
        }
        return TextView(ctx).apply {
            this.text = text
            setTextColor(if (primary) Color.parseColor("#0B1020") else Color.WHITE)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 15f)
            typeface = Typeface.DEFAULT_BOLD
            gravity = Gravity.CENTER
            setPadding(dp(ctx, 24), dp(ctx, 11), dp(ctx, 24), dp(ctx, 11))
            background = defaultBg
            attachFocusScale(this, 1.06f) { focused ->
                background = if (focused) focusBg else defaultBg
                setTextColor(if (focused || primary) Color.parseColor("#0B1020") else Color.WHITE)
            }
            setOnClickListener { onClick() }
        }
    }

    /** Circular minimalist icon button for top bar (Search / Settings) */
    fun makeIconButton(ctx: Context, iconRes: Int, onClick: () -> Unit): ImageView {
        val normalBg = GradientDrawable().apply {
            shape = GradientDrawable.OVAL
            setColor(Color.parseColor("#1AFFFFFF"))
        }
        val focusBg = GradientDrawable().apply {
            shape = GradientDrawable.OVAL
            setColor(Color.WHITE)
        }
        val pad = dp(ctx, 9)
        return ImageView(ctx).apply {
            setImageResource(iconRes)
            setColorFilter(Color.parseColor("#E2E8F0"))
            scaleType = ImageView.ScaleType.FIT_CENTER
            setPadding(pad, pad, pad, pad)
            background = normalBg
            attachFocusScale(this, 1.12f) { focused ->
                background = if (focused) focusBg else normalBg
                setColorFilter(if (focused) Color.parseColor("#090E1A") else Color.parseColor("#E2E8F0"))
            }
            setOnClickListener { onClick() }
        }
    }

    fun makePillButton(ctx: Context, text: String, onClick: () -> Unit): TextView =
        makeGlassCta(ctx, text, primary = false, onClick = onClick)

    fun makeBadge(ctx: Context, text: String, bgColor: Int, textColor: Int = Color.WHITE): TextView {
        val bg = GradientDrawable().apply {
            setColor(bgColor)
            cornerRadius = dp(ctx, 99).toFloat()
        }
        return TextView(ctx).apply {
            this.text = text
            setTextColor(textColor)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
            typeface = Typeface.DEFAULT_BOLD
            setPadding(dp(ctx, 10), dp(ctx, 4), dp(ctx, 10), dp(ctx, 4))
            background = bg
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
            setPadding(dp(ctx, 36), dp(ctx, 22), dp(ctx, 36), dp(ctx, 14))

            if (onBack != null) {
                val backBtn = makeNavPill(ctx, "← 返回") { onBack() }
                val lp = LinearLayout.LayoutParams(
                    LinearLayout.LayoutParams.WRAP_CONTENT,
                    LinearLayout.LayoutParams.WRAP_CONTENT
                ).apply { rightMargin = dp(ctx, 16) }
                addView(backBtn, lp)
            }

            val titleBox = LinearLayout(ctx).apply {
                orientation = LinearLayout.VERTICAL
                addView(TextView(ctx).apply {
                    this.text = title
                    setTextColor(Color.WHITE)
                    setTextSize(TypedValue.COMPLEX_UNIT_SP, 24f)
                    typeface = Typeface.DEFAULT_BOLD
                })
                if (subtitle.isNotBlank()) {
                    addView(TextView(ctx).apply {
                        this.text = subtitle
                        setTextColor(Color.parseColor("#8B9BB4"))
                        setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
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
