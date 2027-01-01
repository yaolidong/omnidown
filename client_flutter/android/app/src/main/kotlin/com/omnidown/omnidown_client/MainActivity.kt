package com.omnidown.omnidown_client

import android.app.Activity
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.webkit.CookieManager
import android.webkit.WebStorage
import io.flutter.embedding.android.FlutterActivity
import io.flutter.embedding.engine.FlutterEngine
import io.flutter.plugin.common.MethodChannel
import java.util.concurrent.Executors

class MainActivity : FlutterActivity() {
    companion object {
        private const val SHARE_CHANNEL = "com.omnidown.app/share"
        private const val MEDIA_CHANNEL = "com.omnidown.app/media"
        private const val VAULT_CHANNEL = "com.omnidown.app/vault"
        private const val AUTH_CHANNEL = "com.omnidown.app/auth"
        private const val REQ_WEB_LOGIN = 4201
        private const val MAX_SHARED_TEXT_LEN = 20000
    }

    private var initialSharedText: String? = null
    private var shareChannel: MethodChannel? = null
    private val owner = Any()
    private var mediaChannel: MethodChannel? = null
    private var vaultChannel: MethodChannel? = null
    private var authChannel: MethodChannel? = null
    private var pendingLoginResult: MethodChannel.Result? = null
    private val vaultExecutor = Executors.newSingleThreadExecutor()

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        initialSharedText = extractSafeSharedText(intent)
    }

    override fun cleanUpFlutterEngine(flutterEngine: FlutterEngine) {
        mediaChannel?.setMethodCallHandler(null)
        shareChannel?.setMethodCallHandler(null)
        vaultChannel?.setMethodCallHandler(null)
        authChannel?.setMethodCallHandler(null)
        mediaChannel = null
        shareChannel = null
        vaultChannel = null
        authChannel = null
        pendingLoginResult?.success(null)
        pendingLoginResult = null
        DownloadService.detach(owner)
        super.cleanUpFlutterEngine(flutterEngine)
    }

    override fun configureFlutterEngine(flutterEngine: FlutterEngine) {
        super.configureFlutterEngine(flutterEngine)
        shareChannel = MethodChannel(flutterEngine.dartExecutor.binaryMessenger, SHARE_CHANNEL).apply {
            setMethodCallHandler { call, result ->
                when (call.method) {
                    "getInitialSharedText" -> {
                        val value = initialSharedText
                        initialSharedText = null
                        result.success(value)
                    }
                    else -> result.notImplemented()
                }
            }
        }

        mediaChannel = MethodChannel(flutterEngine.dartExecutor.binaryMessenger, MEDIA_CHANNEL)
        mediaChannel?.setMethodCallHandler { call, result ->
            when (call.method) {
                "scanMediaFile", "exportToPublicMediaStore", "openMedia",
                "registerExport", "recoverExport", "discardExport", "forgetExport" -> {
                    val path = call.argument<String>("path")
                        ?: if (call.method == "openMedia") call.argument<String>("uri") else null
                    if (path.isNullOrBlank()) {
                        result.error("invalid_path", "Missing media path", null)
                        return@setMethodCallHandler
                    }
                    val key = call.argument<String>("transferKey")
                    val context = applicationContext
                    Thread {
                        val outcome = runCatching {
                            val media = MediaFiles(context)
                            when (call.method) {
                                "openMedia" -> media.viewIntent(path)
                                "scanMediaFile" -> { media.scan(path); true }
                                else -> synchronized(MediaFiles::class.java) {
                                    when (call.method) {
                                        "registerExport" -> { media.register(path, requireNotNull(key)); true }
                                        "recoverExport" -> media.recover(path, requireNotNull(key))
                                        "discardExport" -> { media.discard(path, requireNotNull(key)); true }
                                        "forgetExport" -> { media.forget(path, requireNotNull(key)); true }
                                        else -> media.export(path, key)
                                    }
                                }
                            }
                        }
                        runOnUiThread {
                            if (mediaChannel == null) return@runOnUiThread
                            try {
                                val value = outcome.getOrThrow()
                                if (value is Intent) {
                                    startActivity(value)
                                    result.success(true)
                                } else result.success(value)
                            } catch (e: Exception) {
                                result.error("media_failed", e.message ?: e.toString(),
                                    e.suppressed.map { it.toString() })
                            }
                        }
                    }.start()
                }
                "getAndroidSdkInt" -> {
                    result.success(Build.VERSION.SDK_INT)
                }
                "cancelMux" -> {
                    val opId = call.argument<String>("opId")
                    NativeMuxer.cancel(opId)
                    result.success(true)
                }
                "muxAudioVideo" -> {
                    val videoPath = call.argument<String>("videoPath")
                    val audioPath = call.argument<String>("audioPath")
                    val outputPath = call.argument<String>("outputPath")
                    val opId = call.argument<String>("opId")
                    if (videoPath.isNullOrBlank() || audioPath.isNullOrBlank() || outputPath.isNullOrBlank()) {
                        result.error("invalid_mux_args", "Missing mux path", null)
                        return@setMethodCallHandler
                    }
                    // Pre-register opId synchronously on UI thread so cancelMux can never race ahead of worker startup.
                    NativeMuxer.prepareOp(opId)
                    try {
                        Thread {
                            val outcome = runCatching {
                                NativeMuxer.muxAudioVideo(videoPath, audioPath, outputPath, opId)
                                true
                            }
                            runOnUiThread {
                                if (mediaChannel == null) return@runOnUiThread
                                outcome.onSuccess { result.success(it) }
                                    .onFailure { result.error("mux_failed", it.message ?: it.toString(), null) }
                            }
                        }.start()
                    } catch (e: Throwable) {
                        NativeMuxer.clearOp(opId)
                        result.error("mux_failed", e.message ?: e.toString(), null)
                    }
                }
                "remuxStreamToMp4" -> {
                    val inputPath = call.argument<String>("inputPath")
                    val outputPath = call.argument<String>("outputPath")
                    val opId = call.argument<String>("opId")
                    if (inputPath.isNullOrBlank() || outputPath.isNullOrBlank()) {
                        result.error("invalid_mux_args", "Missing remux path", null)
                        return@setMethodCallHandler
                    }
                    NativeMuxer.prepareOp(opId)
                    try {
                        Thread {
                            val outcome = runCatching {
                                NativeMuxer.remuxStreamToMp4(inputPath, outputPath, opId)
                                true
                            }
                            runOnUiThread {
                                if (mediaChannel == null) return@runOnUiThread
                                outcome.onSuccess { result.success(it) }
                                    .onFailure { result.error("remux_failed", it.message ?: it.toString(), null) }
                            }
                        }.start()
                    } catch (e: Throwable) {
                        NativeMuxer.clearOp(opId)
                        result.error("remux_failed", e.message ?: e.toString(), null)
                    }
                }
                "requestNotificationPermission" -> {
                    if (Build.VERSION.SDK_INT >= 33) {
                        if (checkSelfPermission("android.permission.POST_NOTIFICATIONS") != PackageManager.PERMISSION_GRANTED) {
                            requestPermissions(arrayOf("android.permission.POST_NOTIFICATIONS"), 1001)
                        }
                    }
                    result.success(true)
                }
                "updateDownloadNotification", "cancelDownloadNotification" -> {
                    val id = call.argument<Any>("taskId")
                    if (id != null && (id !is String || id.isBlank())) {
                        result.error("invalid_task", "Expected a non-empty taskId", null)
                        return@setMethodCallHandler
                    }
                    val cancel = call.method == "cancelDownloadNotification"
                    try {
                        if (cancel || call.argument<Boolean>("ongoing") == false) {
                            DownloadService.remove(id as String?, cancel)
                            result.success(true)
                        } else {
                            val task = Transfer(owner, call.argument<String>("title") ?: "OmniDown 正在下载",
                                call.argument<String>("status").orEmpty(), call.argument<Number>("progress")?.toInt() ?: 0)
                            DownloadService.update(applicationContext, id as String?, task) { failure ->
                                if (mediaChannel != null) {
                                    if (failure == null) result.success(true)
                                    else result.error("foreground_failed", failure.toString(), null)
                                }
                            }
                        }
                    } catch (e: Exception) {
                        result.error("foreground_failed", e.toString(), null)
                    }
                }
                else -> result.notImplemented()
            }
        }

        val vault = SecureVault(applicationContext)
        vaultChannel = MethodChannel(flutterEngine.dartExecutor.binaryMessenger, VAULT_CHANNEL).apply {
            setMethodCallHandler { call, result ->
                val key = call.argument<String>("key")
                val value = call.argument<String>("value")
                vaultExecutor.execute {
                    val outcome = runCatching {
                        when (call.method) {
                            "read" -> vault.read(requireNotNull(key))
                            "write" -> {
                                vault.write(requireNotNull(key), requireNotNull(value))
                                true
                            }
                            "delete" -> {
                                vault.delete(requireNotNull(key))
                                true
                            }
                            "deleteAll" -> {
                                vault.deleteAll()
                                true
                            }
                            else -> Unit
                        }
                    }
                    runOnUiThread {
                        if (vaultChannel == null) return@runOnUiThread
                        if (call.method !in setOf("read", "write", "delete", "deleteAll")) {
                            result.notImplemented()
                            return@runOnUiThread
                        }
                        outcome.onSuccess { result.success(it) }
                            .onFailure { result.error("vault_failed", it.message, null) }
                    }
                }
            }
        }

        authChannel = MethodChannel(flutterEngine.dartExecutor.binaryMessenger, AUTH_CHANNEL).apply {
            setMethodCallHandler { call, result ->
                when (call.method) {
                    "openWebLogin" -> {
                        if (pendingLoginResult != null) {
                            result.error("login_busy", "已有登录窗口打开", null)
                            return@setMethodCallHandler
                        }
                        val platform = call.argument<String>("platform") ?: ""
                        val loginUrl = call.argument<String>("loginUrl") ?: ""
                        val title = call.argument<String>("title") ?: "站点"
                        val domains = ArrayList(call.argument<List<String>>("cookieDomains") ?: emptyList())
                        val rootDomains = ArrayList(call.argument<List<String>>("rootDomains") ?: emptyList())
                        val authCookieNames = ArrayList(call.argument<List<String>>("authCookieNames") ?: emptyList())
                        val desktopMode = call.argument<Boolean>("desktopMode") ?: false
                        if (!loginUrl.startsWith("https://")) {
                            result.error("invalid_url", "仅支持 HTTPS 登录页", null)
                            return@setMethodCallHandler
                        }
                        pendingLoginResult = result
                        val loginIntent = Intent(this@MainActivity, WebLoginActivity::class.java).apply {
                            putExtra(WebLoginActivity.EXTRA_PLATFORM, platform)
                            putExtra(WebLoginActivity.EXTRA_TITLE, title)
                            putExtra(WebLoginActivity.EXTRA_LOGIN_URL, loginUrl)
                            putStringArrayListExtra(WebLoginActivity.EXTRA_COOKIE_DOMAINS, domains)
                            putStringArrayListExtra(WebLoginActivity.EXTRA_ROOT_DOMAINS, rootDomains)
                            putStringArrayListExtra(WebLoginActivity.EXTRA_AUTH_COOKIE_NAMES, authCookieNames)
                            putExtra(WebLoginActivity.EXTRA_DESKTOP_MODE, desktopMode)
                        }
                        @Suppress("DEPRECATION")
                        startActivityForResult(loginIntent, REQ_WEB_LOGIN)
                    }
                    "consumePendingWebLogin" -> {
                        vaultExecutor.execute {
                            val pending = runCatching { vault.consumePendingLogin() }
                            runOnUiThread {
                                if (authChannel == null) return@runOnUiThread
                                pending.onSuccess { result.success(it) }
                                    .onFailure { result.error("vault_failed", it.message, null) }
                            }
                        }
                    }
                    "clearWebCookies" -> {
                        val domains = call.argument<List<String>>("cookieDomains") ?: emptyList()
                        val rootDomains = call.argument<List<String>>("rootDomains") ?: emptyList()
                        val loginUrl = call.argument<String>("loginUrl") ?: ""
                        try {
                            val cm = CookieManager.getInstance()
                            val storage = WebStorage.getInstance()
                            val targets = LinkedHashSet<String>()
                            targets.addAll(domains)
                            if (loginUrl.startsWith("https://")) {
                                targets.add(loginUrl)
                            }
                            for (root in rootDomains) {
                                val clean = root.trim().lowercase().trimStart('.').trimEnd('.')
                                if (clean.isNotEmpty()) {
                                    targets.add("https://$clean")
                                    targets.add("https://www.$clean")
                                }
                            }
                            val cookieNames = LinkedHashSet<String>()
                            for (dom in targets) {
                                val raw = cm.getCookie(dom) ?: continue
                                for (part in raw.split(';')) {
                                    val name = part.substringBefore('=').trim()
                                    if (name.isNotEmpty()) cookieNames.add(name)
                                }
                            }
                            for (dom in targets) {
                                val host = runCatching { Uri.parse(dom).host }.getOrNull()?.lowercase() ?: ""
                                for (name in cookieNames) {
                                    cm.setCookie(dom, "$name=; Max-Age=0; Expires=Thu, 01 Jan 1970 00:00:00 GMT; Path=/; Secure")
                                    cm.setCookie(dom, "$name=; Max-Age=0; Expires=Thu, 01 Jan 1970 00:00:00 GMT; Path=/")
                                    if (host.isNotEmpty()) {
                                        cm.setCookie(dom, "$name=; Domain=$host; Max-Age=0; Expires=Thu, 01 Jan 1970 00:00:00 GMT; Path=/; Secure")
                                    }
                                    for (root in rootDomains) {
                                        val clean = root.trim().lowercase().trimStart('.').trimEnd('.')
                                        if (clean.isNotEmpty()) {
                                            cm.setCookie(dom, "$name=; Domain=.$clean; Max-Age=0; Expires=Thu, 01 Jan 1970 00:00:00 GMT; Path=/; Secure")
                                            cm.setCookie(dom, "$name=; Domain=.$clean; Max-Age=0; Expires=Thu, 01 Jan 1970 00:00:00 GMT; Path=/")
                                        }
                                    }
                                }
                                runCatching { storage.deleteOrigin(dom) }
                            }
                            cm.flush()
                            result.success(true)
                        } catch (e: Exception) {
                            result.error("clear_cookies_failed", e.message, null)
                        }
                    }
                    "clearAllWebCookies" -> {
                        try {
                            val cm = CookieManager.getInstance()
                            runCatching { WebStorage.getInstance().deleteAllData() }
                            cm.removeAllCookies {
                                runCatching { cm.flush() }
                                runOnUiThread {
                                    if (authChannel != null) {
                                        result.success(true)
                                    }
                                }
                            }
                        } catch (e: Exception) {
                            result.error("clear_all_cookies_failed", e.message, null)
                        }
                    }
                    else -> result.notImplemented()
                }
            }
        }
    }

    @Deprecated("Deprecated in Java")
    override fun onActivityResult(requestCode: Int, resultCode: Int, data: Intent?) {
        if (requestCode == REQ_WEB_LOGIN) {
            val callback = pendingLoginResult
            pendingLoginResult = null
            if (callback != null) {
                if (resultCode == Activity.RESULT_OK && data != null) {
                    val cookie = data.getStringExtra(WebLoginActivity.RESULT_COOKIE)
                    val count = data.getIntExtra(WebLoginActivity.RESULT_COUNT, 0)
                    if (!cookie.isNullOrBlank()) {
                        // Delivered normally; clear the crash-recovery slot so it isn't replayed.
                        if (data.getBooleanExtra(WebLoginActivity.RESULT_PENDING_SAVED, false)) {
                            vaultExecutor.execute {
                                runCatching { SecureVault(applicationContext).clearPendingLogin() }
                            }
                        }
                        callback.success(mapOf("cookie" to cookie, "count" to count))
                        return
                    }
                }
                callback.success(null)
            }
            return
        }
        @Suppress("DEPRECATION")
        super.onActivityResult(requestCode, resultCode, data)
    }

    override fun onDestroy() {
        vaultExecutor.shutdown()
        super.onDestroy()
    }

    override fun onNewIntent(newIntent: Intent) {
        super.onNewIntent(newIntent)
        setIntent(newIntent)
        val text = extractSafeSharedText(newIntent)
        if (text != null) {
            val ch = shareChannel
            if (ch != null) {
                ch.invokeMethod("onSharedText", text)
            } else {
                initialSharedText = text
            }
        }
    }

    private fun extractSafeSharedText(incoming: Intent?): String? {
        if (incoming == null) return null
        if (incoming.action != Intent.ACTION_SEND) return null
        val mime = incoming.type ?: return null
        if (!mime.startsWith("text/")) return null
        val raw = try {
            incoming.getStringExtra(Intent.EXTRA_TEXT)
        } catch (_: Exception) {
            null
        } ?: return null
        val trimmed = raw.trim()
        if (trimmed.isEmpty()) return null
        return if (trimmed.length > MAX_SHARED_TEXT_LEN) {
            trimmed.substring(0, MAX_SHARED_TEXT_LEN)
        } else {
            trimmed
        }
    }
}
