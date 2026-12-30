package com.omnidown.omnidown_client

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.os.Build
import android.os.PowerManager
import android.util.Log

class DownloadService : Service() {
    // Service callbacks and the platform channel share the main looper. Only the
    // first transfer needs a service start (which may be forbidden in background).
    companion object {
        private const val CHANNEL = "omnidown_downloads"
        private const val ID = 2048
        private val tasks = Transfers()
        private var running: DownloadService? = null
        private val awaitingStart = mutableListOf<(Exception?) -> Unit>()

        internal fun update(context: Context, id: String?, task: Transfer, reply: (Exception?) -> Unit) {
            val previous = tasks.active[id]
            tasks.put(id, task)
            val service = running
            if (service != null) {
                try {
                    service.refresh()
                } catch (e: Exception) {
                    if (previous == null) tasks.finish(id) else tasks.put(id, previous)
                    reply(e)
                    return
                }
                reply(null)
                return
            }
            awaitingStart.add(reply)
            if (awaitingStart.size > 1) return
            try {
                val intent = Intent(context, DownloadService::class.java)
                val component = if (Build.VERSION.SDK_INT >= 26) context.startForegroundService(intent)
                    else context.startService(intent)
                checkNotNull(component) { "Download service unavailable" }
            } catch (e: Exception) {
                tasks.cancel(null)
                completeStart(e)
            }
        }

        private fun completeStart(error: Exception?) {
            val callbacks = awaitingStart.toList()
            awaitingStart.clear()
            callbacks.forEach { it(error) }
        }

        internal fun remove(id: String?, cancel: Boolean) {
            if (cancel) tasks.cancel(id) else tasks.finish(id)
            running?.refresh()
        }

        internal fun detach(owner: Any) {
            tasks.detach(owner)
            try {
                running?.refresh()
            } catch (e: Exception) {
                Log.w(CHANNEL, "Could not refresh remaining downloads", e)
            }
        }
    }

    private var wakeLock: PowerManager.WakeLock? = null

    override fun onBind(intent: Intent?) = null

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        try {
            val manager = getSystemService(NOTIFICATION_SERVICE) as NotificationManager
            if (Build.VERSION.SDK_INT >= 26) {
                manager.createNotificationChannel(NotificationChannel(
                    CHANNEL, "OmniDown 下载进度", NotificationManager.IMPORTANCE_LOW
                ).apply { setShowBadge(false) })
            }
            // Even an immediately cancelled start owes Android a foreground promotion.
            val notification = notification()
            if (Build.VERSION.SDK_INT >= 29) {
                startForeground(ID, notification, ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC)
            } else {
                startForeground(ID, notification)
            }
            running = this
            if (tasks.active.isEmpty()) shutdown() else acquireLock()
        } catch (e: Exception) {
            tasks.cancel(null)
            shutdown()
            completeStart(e)
            return START_NOT_STICKY
        }
        completeStart(null)
        return START_NOT_STICKY
    }

    private fun refresh() {
        if (tasks.active.isEmpty()) return shutdown()
        acquireLock()
        (getSystemService(NOTIFICATION_SERVICE) as NotificationManager).notify(ID, notification())
    }

    private fun notification(): Notification {
        val current = tasks.active.values.lastOrNull()
        val count = tasks.active.size
        val title = current?.title ?: "OmniDown"
        val progress = current?.progress?.coerceIn(0, 100) ?: 0
        val launch = packageManager.getLaunchIntentForPackage(packageName)
        @Suppress("DEPRECATION")
        val builder = if (Build.VERSION.SDK_INT >= 26) Notification.Builder(this, CHANNEL)
            else Notification.Builder(this)
        if (launch != null) {
            launch.addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP)
            builder.setContentIntent(PendingIntent.getActivity(this, 0, launch,
                PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE))
        }
        if (Build.VERSION.SDK_INT >= 31) builder.setForegroundServiceBehavior(Notification.FOREGROUND_SERVICE_IMMEDIATE)
        return builder.setSmallIcon(android.R.drawable.stat_sys_download)
            .setContentTitle(if (count > 1) "$count 个下载 · $title" else title)
            .setContentText(current?.status.orEmpty())
            .setProgress(100, progress, progress == 0)
            .setOngoing(true).setOnlyAlertOnce(true).build()
    }

    private fun acquireLock() {
        if (wakeLock?.isHeld == true) return
        val manager = getSystemService(POWER_SERVICE) as PowerManager
        val lock = manager.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "OmniDown::DownloadWakeLock")
        lock.setReferenceCounted(false)
        lock.acquire(10 * 60 * 1000L)
        wakeLock = lock
    }

    private fun releaseLock() {
        wakeLock?.let { if (it.isHeld) it.release() }
        wakeLock = null
    }

    @Suppress("DEPRECATION")
    private fun shutdown() {
        running = null
        releaseLock()
        stopForeground(true)
        stopSelf()
    }

    override fun onTimeout(startId: Int) = onTimeout(startId, 0)

    override fun onTimeout(startId: Int, fgsType: Int) {
        tasks.cancel(null)
        shutdown()
    }

    override fun onDestroy() {
        // A new start can already be queued behind the old instance's stop.
        if (running === this) {
            running = null
            tasks.cancel(null)
        }
        releaseLock()
        super.onDestroy()
    }
}
