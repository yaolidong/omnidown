package com.omnidown.omnidown_client

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.media.MediaScannerConnection
import android.os.Build
import android.os.Bundle
import android.os.PowerManager
import io.flutter.embedding.android.FlutterActivity
import io.flutter.embedding.engine.FlutterEngine
import io.flutter.plugin.common.MethodChannel

class MainActivity : FlutterActivity() {
    companion object {
        private const val SHARE_CHANNEL = "com.omnidown.app/share"
        private const val MEDIA_CHANNEL = "com.omnidown.app/media"
        private const val NOTIF_CHANNEL_ID = "omnidown_downloads"
        private const val NOTIF_ID = 2048
        private const val MAX_SHARED_TEXT_LEN = 20000
    }

    private var initialSharedText: String? = null
    private var shareChannel: MethodChannel? = null
    private var wakeLock: PowerManager.WakeLock? = null

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        initialSharedText = extractSafeSharedText(intent)
        ensureNotificationChannel()
    }

    override fun onDestroy() {
        releaseDownloadWakeLock()
        super.onDestroy()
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

        MethodChannel(flutterEngine.dartExecutor.binaryMessenger, MEDIA_CHANNEL).setMethodCallHandler { call, result ->
            when (call.method) {
                "scanMediaFile" -> {
                    val path = call.argument<String>("path")
                    val mime = call.argument<String>("mimeType")
                    if (path.isNullOrBlank()) {
                        result.success(false)
                    } else {
                        val mimes = if (mime.isNullOrBlank()) null else arrayOf(mime)
                        MediaScannerConnection.scanFile(
                            applicationContext,
                            arrayOf(path),
                            mimes
                        ) { _, _ -> }
                        result.success(true)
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
                "updateDownloadNotification" -> {
                    val title = call.argument<String>("title") ?: "OmniDown 正在下载"
                    val status = call.argument<String>("status") ?: ""
                    val progress = call.argument<Int>("progress") ?: 0
                    val ongoing = call.argument<Boolean>("ongoing") ?: true
                    if (ongoing) {
                        acquireDownloadWakeLock()
                    } else {
                        releaseDownloadWakeLock()
                    }
                    postDownloadNotification(title, status, progress, ongoing)
                    result.success(true)
                }
                "cancelDownloadNotification" -> {
                    releaseDownloadWakeLock()
                    val nm = getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
                    nm.cancel(NOTIF_ID)
                    result.success(true)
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

    private fun ensureNotificationChannel() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            val nm = getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
            val channel = NotificationChannel(
                NOTIF_CHANNEL_ID,
                "OmniDown 下载进度",
                NotificationManager.IMPORTANCE_LOW
            ).apply {
                description = "显示视频与图集的后台下载进度"
                setShowBadge(false)
            }
            nm.createNotificationChannel(channel)
        }
    }

    private fun postDownloadNotification(title: String, status: String, progress: Int, ongoing: Boolean) {
        try {
            val nm = getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
            val launchIntent = Intent(this, MainActivity::class.java).apply {
                flags = Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP
            }
            val piFlags = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M) {
                PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
            } else {
                PendingIntent.FLAG_UPDATE_CURRENT
            }
            val contentIntent = PendingIntent.getActivity(this, 0, launchIntent, piFlags)

            val builder = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                Notification.Builder(this, NOTIF_CHANNEL_ID)
            } else {
                @Suppress("DEPRECATION")
                Notification.Builder(this)
            }

            builder
                .setSmallIcon(android.R.drawable.stat_sys_download_done.takeIf { !ongoing }
                    ?: android.R.drawable.stat_sys_download)
                .setContentTitle(title)
                .setContentText(status)
                .setContentIntent(contentIntent)
                .setOngoing(ongoing)
                .setOnlyAlertOnce(true)
                .setAutoCancel(!ongoing)

            if (ongoing) {
                val indeterminate = progress <= 0
                builder.setProgress(100, progress.coerceIn(0, 100), indeterminate)
            } else {
                builder.setProgress(0, 0, false)
            }

            nm.notify(NOTIF_ID, builder.build())
        } catch (_: Exception) {
        }
    }

    private fun acquireDownloadWakeLock() {
        try {
            if (wakeLock?.isHeld == true) return
            val pm = getSystemService(Context.POWER_SERVICE) as PowerManager
            wakeLock = pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "OmniDown::DownloadWakeLock").apply {
                setReferenceCounted(false)
                acquire(10 * 60 * 1000L) // auto-expire after 10 minutes max
            }
        } catch (_: Exception) {
        }
    }

    private fun releaseDownloadWakeLock() {
        try {
            if (wakeLock?.isHeld == true) {
                wakeLock?.release()
            }
            wakeLock = null
        } catch (_: Exception) {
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
