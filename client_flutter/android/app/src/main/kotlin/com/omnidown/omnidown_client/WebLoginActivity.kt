package com.omnidown.omnidown_client

import android.annotation.SuppressLint
import android.app.Activity
import android.app.AlertDialog
import android.content.Intent
import android.content.res.Configuration
import android.graphics.Color
import android.graphics.Typeface
import android.graphics.drawable.GradientDrawable
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.text.TextUtils
import android.util.TypedValue
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
import android.view.WindowInsets
import android.view.WindowInsetsController
import android.webkit.CookieManager
import android.webkit.WebChromeClient
import android.webkit.WebResourceRequest
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.LinearLayout
import android.widget.ProgressBar
import android.widget.TextView
import android.widget.Toast

/**
 * In-app WebView login activity for Android.
 * Uses Android's native CookieManager.getCookie() so HttpOnly authentication cookies
 * (e.g. X auth_token, Bilibili SESSDATA, Douyin sessionid, Xiaohongshu web_session)
 * are captured reliably without users ever manually copying cookie strings.
 */
class WebLoginActivity : Activity() {
    companion object {
        const val EXTRA_PLATFORM = "platform"
        const val EXTRA_TITLE = "title"
        const val EXTRA_LOGIN_URL = "login_url"
        const val EXTRA_COOKIE_DOMAINS = "cookie_domains"
        const val EXTRA_ROOT_DOMAINS = "root_domains"
        const val EXTRA_AUTH_COOKIE_NAMES = "auth_cookie_names"
        const val EXTRA_DESKTOP_MODE = "desktop_mode"
        const val RESULT_COOKIE = "cookie"
        const val RESULT_COUNT = "count"
        const val RESULT_PENDING_SAVED = "pending_saved"

        private const val MOBILE_CHROME_UA =
            "Mozilla/5.0 (Linux; Android 15; 25019PNF3C) AppleWebKit/537.36 " +
                "(KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36"
        private const val DESKTOP_CHROME_UA =
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 " +
                "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    }

    private lateinit var webView: WebView
    private lateinit var hostLabel: TextView
    private lateinit var uaToggleBtn: TextView
    private lateinit var doneBtn: TextView
    private lateinit var progressBar: ProgressBar
    private var desktopMode = false
    private var committing = false
    private var platformId: String = ""
    private var cookieDomains: List<String> = emptyList()
    private var rootDomains: List<String> = emptyList()
    private var authCookieNames: List<String> = emptyList()
    private var loginUrl: String = ""

    private fun dp(value: Int): Int =
        TypedValue.applyDimension(
            TypedValue.COMPLEX_UNIT_DIP,
            value.toFloat(),
            resources.displayMetrics
        ).toInt()

    @SuppressLint("SetJavaScriptEnabled")
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)

        platformId = intent.getStringExtra(EXTRA_PLATFORM) ?: ""
        val title = intent.getStringExtra(EXTRA_TITLE) ?: "站点"
        loginUrl = intent.getStringExtra(EXTRA_LOGIN_URL) ?: ""
        cookieDomains = intent.getStringArrayListExtra(EXTRA_COOKIE_DOMAINS) ?: emptyList()
        rootDomains = intent.getStringArrayListExtra(EXTRA_ROOT_DOMAINS) ?: emptyList()
        authCookieNames = intent.getStringArrayListExtra(EXTRA_AUTH_COOKIE_NAMES) ?: emptyList()
        desktopMode = intent.getBooleanExtra(EXTRA_DESKTOP_MODE, false)

        if (!loginUrl.startsWith("https://")) {
            setResult(RESULT_CANCELED)
            finish()
            return
        }

        val isDark = (resources.configuration.uiMode and Configuration.UI_MODE_NIGHT_MASK) ==
            Configuration.UI_MODE_NIGHT_YES
        val bgColor = if (isDark) Color.parseColor("#111317") else Color.parseColor("#F8F9FB")
        val barColor = if (isDark) Color.parseColor("#181B21") else Color.WHITE
        val textPrimary = if (isDark) Color.parseColor("#F3F4F6") else Color.parseColor("#111827")
        val textMuted = if (isDark) Color.parseColor("#9CA3AF") else Color.parseColor("#6B7280")
        val accentBg = Color.parseColor("#10B981")
        val pillBg = if (isDark) Color.parseColor("#262B35") else Color.parseColor("#ECEFF3")

        val root = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setBackgroundColor(bgColor)
            layoutParams = ViewGroup.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.MATCH_PARENT
            )
        }

        val topBar = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setBackgroundColor(barColor)
            setPadding(dp(12), dp(10), dp(12), dp(10))
        }

        val closeBtn = TextView(this).apply {
            text = "✕"
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 17f)
            setTextColor(textPrimary)
            gravity = Gravity.CENTER
            setPadding(dp(10), dp(6), dp(10), dp(6))
            setOnClickListener {
                if (committing) return@setOnClickListener
                setResult(RESULT_CANCELED)
                finish()
            }
        }

        val titleCol = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            layoutParams = LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f).apply {
                marginStart = dp(4)
                marginEnd = dp(8)
            }
        }
        val titleView = TextView(this).apply {
            text = "登录 $title"
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 15f)
            typeface = Typeface.DEFAULT_BOLD
            setTextColor(textPrimary)
            maxLines = 1
            ellipsize = TextUtils.TruncateAt.END
        }
        hostLabel = TextView(this).apply {
            text = Uri.parse(loginUrl).host ?: ""
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 11f)
            setTextColor(textMuted)
            maxLines = 1
            ellipsize = TextUtils.TruncateAt.END
        }
        titleCol.addView(titleView)
        titleCol.addView(hostLabel)

        uaToggleBtn = TextView(this).apply {
            text = if (desktopMode) "桌面版" else "手机版"
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
            setTextColor(textPrimary)
            setPadding(dp(10), dp(6), dp(10), dp(6))
            background = GradientDrawable().apply {
                setColor(pillBg)
                cornerRadius = dp(99).toFloat()
            }
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT,
                ViewGroup.LayoutParams.WRAP_CONTENT
            ).apply { marginEnd = dp(8) }
            setOnClickListener { toggleUserAgent() }
        }

        doneBtn = TextView(this).apply {
            text = "完成并提取"
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12.5f)
            typeface = Typeface.DEFAULT_BOLD
            setTextColor(Color.WHITE)
            setPadding(dp(12), dp(7), dp(12), dp(7))
            background = GradientDrawable().apply {
                setColor(accentBg)
                cornerRadius = dp(99).toFloat()
            }
            setOnClickListener { finishWithCookies() }
        }

        topBar.addView(closeBtn)
        topBar.addView(titleCol)
        topBar.addView(uaToggleBtn)
        topBar.addView(doneBtn)

        val hintStrip = TextView(this).apply {
            text = "在下方完成登录后，点击右上角「完成并提取」即可自动保存凭证，无需手动复制 Cookie。"
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 11.5f)
            setTextColor(textMuted)
            setBackgroundColor(barColor)
            setPadding(dp(16), 0, dp(16), dp(8))
        }

        progressBar = ProgressBar(this, null, android.R.attr.progressBarStyleHorizontal).apply {
            max = 100
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                dp(3)
            )
            visibility = View.GONE
        }

        webView = WebView(this).apply {
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                0,
                1f
            )
            settings.javaScriptEnabled = true
            settings.domStorageEnabled = true
            settings.databaseEnabled = true
            settings.allowFileAccess = false
            settings.allowContentAccess = false
            settings.useWideViewPort = true
            settings.loadWithOverviewMode = true
            settings.setSupportZoom(true)
            settings.builtInZoomControls = true
            settings.displayZoomControls = false
            settings.mixedContentMode = WebSettings.MIXED_CONTENT_NEVER_ALLOW
            settings.userAgentString = if (desktopMode) DESKTOP_CHROME_UA else MOBILE_CHROME_UA
        }

        val cm = CookieManager.getInstance()
        cm.setAcceptCookie(true)
        cm.setAcceptThirdPartyCookies(webView, true)

        webView.webChromeClient = object : WebChromeClient() {
            override fun onProgressChanged(view: WebView?, newProgress: Int) {
                if (newProgress in 1..99) {
                    progressBar.visibility = View.VISIBLE
                    progressBar.progress = newProgress
                } else {
                    progressBar.visibility = View.GONE
                }
            }
        }

        webView.webViewClient = object : WebViewClient() {
            override fun shouldOverrideUrlLoading(view: WebView?, request: WebResourceRequest?): Boolean {
                val uri = request?.url ?: return false
                val scheme = uri.scheme?.lowercase() ?: ""
                if (scheme == "https") {
                    return false
                }
                if (scheme == "http") {
                    // Upgrade cleartext top-level navigations to HTTPS; block cleartext subframes cleanly.
                    if (request.isForMainFrame) {
                        val upgraded = uri.buildUpon().scheme("https").build().toString()
                        view?.loadUrl(upgraded)
                    }
                    return true
                }
                if (scheme == "about" || scheme == "javascript" || scheme == "blob" || scheme == "data") {
                    return false
                }
                // Block deep-link redirects into native apps (snssdk://, xhsdiscover://, bilibili://, intent://).
                Toast.makeText(
                    this@WebLoginActivity,
                    "已拦截跳转外部 App，请继续在当前网页完成登录",
                    Toast.LENGTH_SHORT
                ).show()
                return true
            }

            override fun onPageFinished(view: WebView?, url: String?) {
                val host = url?.let { runCatching { Uri.parse(it).host }.getOrNull() }
                if (!host.isNullOrBlank()) {
                    hostLabel.text = host
                }
            }
        }

        root.addView(topBar)
        root.addView(hintStrip)
        root.addView(progressBar)
        root.addView(webView)

        // Respect Android 15+ edge-to-edge status bar, display cutout, navigation bar & IME keyboard insets.
        @Suppress("DEPRECATION")
        window.statusBarColor = barColor
        @Suppress("DEPRECATION")
        window.navigationBarColor = bgColor
        root.setOnApplyWindowInsetsListener { v, insets ->
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
                val sys = insets.getInsets(
                    WindowInsets.Type.systemBars() or
                        WindowInsets.Type.displayCutout() or
                        WindowInsets.Type.ime()
                )
                v.setPadding(sys.left, sys.top, sys.right, sys.bottom)
                val lightMask = WindowInsetsController.APPEARANCE_LIGHT_STATUS_BARS or
                    WindowInsetsController.APPEARANCE_LIGHT_NAVIGATION_BARS
                window.insetsController?.setSystemBarsAppearance(
                    if (isDark) 0 else lightMask,
                    lightMask
                )
                WindowInsets.CONSUMED
            } else {
                @Suppress("DEPRECATION")
                val top = insets.systemWindowInsetTop
                @Suppress("DEPRECATION")
                val bottom = insets.systemWindowInsetBottom
                v.setPadding(0, top, 0, bottom)
                insets
            }
        }

        setContentView(root)
        webView.loadUrl(loginUrl)
    }

    private fun toggleUserAgent() {
        desktopMode = !desktopMode
        uaToggleBtn.text = if (desktopMode) "桌面版" else "手机版"
        webView.settings.userAgentString = if (desktopMode) DESKTOP_CHROME_UA else MOBILE_CHROME_UA
        val current = webView.url
        webView.loadUrl(if (!current.isNullOrBlank() && current.startsWith("https://")) current else loginUrl)
    }

    private fun commitExtractedCookies(merged: String, count: Int) {
        if (committing) return
        committing = true
        doneBtn.isEnabled = false
        doneBtn.alpha = 0.6f
        val appCtx = applicationContext
        val pid = platformId
        Thread {
            val pendingSaved = pid.isNotBlank() && runCatching {
                // Persist immediately into SecureVault off the main thread so HyperOS/MIUI
                // killing MainActivity cannot drop the login without blocking UI rendering.
                SecureVault(appCtx).savePendingLogin(pid, merged, count)
            }.isSuccess
            runOnUiThread {
                val out = Intent().apply {
                    putExtra(RESULT_COOKIE, merged)
                    putExtra(RESULT_COUNT, count)
                    putExtra(RESULT_PENDING_SAVED, pendingSaved)
                }
                setResult(RESULT_OK, out)
                finish()
            }
        }.start()
    }

    private fun finishWithCookies() {
        val cm = CookieManager.getInstance()
        cm.flush()

        val rawList = mutableListOf<String?>()
        // cookieDomains are ordered lowest -> highest priority; currentUrl is appended last (highest).
        for (domainUrl in cookieDomains) {
            rawList.add(cm.getCookie(domainUrl))
        }
        val currentUrl = webView.url
        if (!currentUrl.isNullOrBlank() && currentUrl.startsWith("https://")) {
            val currentHost = runCatching { Uri.parse(currentUrl).host }.getOrNull()
            if (CookieMerger.hostMatchesAllowed(currentHost, cookieDomains, rootDomains)) {
                rawList.add(cm.getCookie(currentUrl))
            }
        }

        val (merged, count) = CookieMerger.merge(rawList)
        if (merged.isEmpty()) {
            Toast.makeText(
                this,
                "尚未读取到该站点的登录凭证，请先登录成功后再点击「完成并提取」",
                Toast.LENGTH_LONG
            ).show()
            return
        }
        if (!CookieMerger.isCompleteLogin(platformId, merged)) {
            Toast.makeText(
                this,
                "登录还没完成。请等 X 主页加载后再点「完成并提取」，已保存的账号不会被覆盖。",
                Toast.LENGTH_LONG
            ).show()
            return
        }
        if (authCookieNames.isNotEmpty() && !CookieMerger.hasAnyAuthCookie(merged, authCookieNames)) {
            AlertDialog.Builder(this)
                .setTitle("尚未检测到正式登录态")
                .setMessage("当前仅读取到访客 Cookie（$count 项），直接保存可能无法解锁受限内容或覆盖原有登录态。请确认您已在下方网页完成登录。")
                .setPositiveButton("继续登录", null)
                .setNegativeButton("仍要保存") { _, _ ->
                    commitExtractedCookies(merged, count)
                }
                .show()
            return
        }
        commitExtractedCookies(merged, count)
    }

    @Deprecated("Deprecated in Java")
    override fun onBackPressed() {
        if (committing) return
        if (::webView.isInitialized && webView.canGoBack()) {
            webView.goBack()
        } else {
            setResult(RESULT_CANCELED)
            @Suppress("DEPRECATION")
            super.onBackPressed()
        }
    }

    override fun onDestroy() {
        if (::webView.isInitialized) {
            webView.stopLoading()
            webView.destroy()
        }
        super.onDestroy()
    }
}
