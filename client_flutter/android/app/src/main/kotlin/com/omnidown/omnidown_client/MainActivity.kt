package com.omnidown.omnidown_client

import android.content.Intent
import android.content.pm.PackageManager
import android.os.Build
import android.os.Bundle
import io.flutter.embedding.android.FlutterActivity
import io.flutter.embedding.engine.FlutterEngine
import io.flutter.plugin.common.MethodChannel

class MainActivity : FlutterActivity() {
    companion object {
        private const val SHARE_CHANNEL = "com.omnidown.app/share"
        private const val MEDIA_CHANNEL = "com.omnidown.app/media"
        private const val MAX_SHARED_TEXT_LEN = 20000
    }

    private var initialSharedText: String? = null
    private var shareChannel: MethodChannel? = null
    private val owner = Any()
    private var mediaChannel: MethodChannel? = null

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        initialSharedText = extractSafeSharedText(intent)
    }

    override fun cleanUpFlutterEngine(flutterEngine: FlutterEngine) {
        mediaChannel?.setMethodCallHandler(null)
        shareChannel?.setMethodCallHandler(null)
        mediaChannel = null
        shareChannel = null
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
