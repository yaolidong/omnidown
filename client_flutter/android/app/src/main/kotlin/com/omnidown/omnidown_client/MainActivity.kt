package com.omnidown.omnidown_client

import android.content.Intent
import android.os.Bundle
import io.flutter.embedding.android.FlutterActivity
import io.flutter.embedding.engine.FlutterEngine
import io.flutter.plugin.common.MethodChannel

class MainActivity : FlutterActivity() {
    companion object {
        private const val SHARE_CHANNEL = "com.omnidown.app/share"
        private const val MAX_SHARED_TEXT_LEN = 20000
    }

    private var initialSharedText: String? = null
    private var shareChannel: MethodChannel? = null

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        initialSharedText = extractSafeSharedText(intent)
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
