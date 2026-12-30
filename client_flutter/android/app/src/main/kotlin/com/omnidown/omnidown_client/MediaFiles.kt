package com.omnidown.omnidown_client

import android.content.ContentValues
import android.content.Context
import android.content.Intent
import android.media.MediaScannerConnection
import android.net.Uri
import android.os.Build
import android.os.Environment
import android.provider.MediaStore
import android.provider.MediaStore.MediaColumns
import java.io.File
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit

internal class MediaFiles(private val context: Context) {
    private val resolver = context.contentResolver
    @Suppress("DEPRECATION")
    private val publicDir = File(Environment.getExternalStoragePublicDirectory(Environment.DIRECTORY_DOWNLOADS), "OmniDown")

    private fun privateDirs(): List<File> = listOfNotNull(
        context.getExternalFilesDir(null)?.let { File(it, "Downloads") },
        context.getExternalFilesDir(Environment.DIRECTORY_DOWNLOADS)?.let { File(it, "OmniDown") },
        File(context.filesDir, "OmniDown"),
        File(context.getDir("flutter", Context.MODE_PRIVATE), "OmniDown")
    )

    fun scan(path: String): Uri {
        val file = allowedFile(path, listOf(publicDir))
        val latch = CountDownLatch(1)
        var scanned: Uri? = null
        MediaScannerConnection.scanFile(context, arrayOf(file.path), null) { _, uri ->
            scanned = uri
            latch.countDown()
        }
        check(latch.await(30, TimeUnit.SECONDS)) { "Media scan timed out" }
        return checkNotNull(scanned) { "Media scan failed" }
    }

    private val journal = context.getSharedPreferences("media_exports", Context.MODE_PRIVATE)

    private fun identity(file: File): String {
        val stat = android.system.Os.lstat(file.path)
        require(android.system.OsConstants.S_ISREG(stat.st_mode))
        return "${stat.st_dev}:${stat.st_ino}"
    }

    fun register(path: String, key: String) {
        val staged = stageReceipt(path, privateDirs(), key, ::identity)
        val previous = receipt(key, path)
        if (previous == null) remember(key, staged)
        else check(previous.copy(uri = "") == staged)
    }

    private fun remember(key: String, receipt: Publication) {
        val record = org.json.JSONArray().put(receipt.path).put(receipt.uri)
            .put(receipt.size).put(receipt.stamp).put(receipt.identity)
        check(journal.edit().putString("$key:${receipt.path}", record.toString()).commit())
    }

    private fun receipt(key: String, path: String): Publication? {
        // Old installations stored one receipt per transfer, without the attempt path.
        val record = org.json.JSONArray(journal.getString("$key:$path", null)
            ?: journal.getString(key, null) ?: return null)
        if (record.getString(0) != path) return null
        return Publication(path, record.getString(1), record.getLong(2), record.getLong(3), record.optString(4, ""))
    }

    fun recover(path: String, key: String): String? {
        val record = receipt(key, path) ?: return null
        val saved = record.recover(path) { uri, size -> visible(Uri.parse(uri), size) } ?: return null
        record.release(path, privateDirs(), key, ::identity)
        return saved
    }

    fun discard(path: String, key: String) {
        receipt(key, path)?.release(path, privateDirs(), key, ::identity)
    }

    fun forget(path: String, key: String) {
        val edit = journal.edit().remove("$key:$path")
        journal.getString(key, null)?.let {
            if (org.json.JSONArray(it).getString(0) == path) edit.remove(key)
        }
        check(edit.commit())
    }

    fun export(path: String, key: String?): String {
        if (key != null) recover(path, key)?.let { return it }
        val staged = key?.let { receipt(it, path) }
        check(Build.VERSION.SDK_INT >= 29) { "MediaStore export requires Android 10" }
        val srcFile = allowedFile(path, privateDirs() + publicDir)
        val expected = srcFile.length()
        if (srcFile.path.startsWith(publicDir.canonicalPath + "/")) {
            val uri = scan(path)
            check(visible(uri, expected)) { "Public download is not visible" }
            return uri.toString()
        }
        val mime = mimeTypeForExtension(srcFile.extension)
        val (collection, relDir) = when {
            mime.startsWith("video/") -> Pair(
                MediaStore.Video.Media.EXTERNAL_CONTENT_URI,
                "${Environment.DIRECTORY_MOVIES}/OmniDown"
            )
            mime.startsWith("image/") -> Pair(
                MediaStore.Images.Media.EXTERNAL_CONTENT_URI,
                "${Environment.DIRECTORY_PICTURES}/OmniDown"
            )
            mime.startsWith("audio/") -> Pair(
                MediaStore.Audio.Media.EXTERNAL_CONTENT_URI,
                "${Environment.DIRECTORY_MUSIC}/OmniDown"
            )
            else -> Pair(
                MediaStore.Downloads.EXTERNAL_CONTENT_URI,
                "${Environment.DIRECTORY_DOWNLOADS}/OmniDown"
            )
        }

        val values = ContentValues().apply {
            put(MediaStore.MediaColumns.DISPLAY_NAME, srcFile.name)
            put(MediaStore.MediaColumns.MIME_TYPE, mime)
            put(MediaStore.MediaColumns.RELATIVE_PATH, relDir)
            put(MediaStore.MediaColumns.IS_PENDING, 1)
        }
        val stamp = srcFile.lastModified()
        val uri = checkNotNull(resolver.insert(collection, values)) { "MediaStore insert failed" }
        publish(expected, copy = {
            srcFile.inputStream().use { input ->
                check(input.channel.size() == expected)
                val copied = checkNotNull(resolver.openOutputStream(uri, "w")).use { output ->
                    input.copyTo(output, 64 * 1024)
                }
                check(input.channel.size() == expected && srcFile.length() == expected)
                copied
            }
        }, size = {
            checkNotNull(resolver.openFileDescriptor(uri, "r")).use { it.statSize }
        }, beforeCommit = {
            // A crash inside update() must leave a durable URI to query.
            if (key != null) {
                // An unregistered source can be published, but its URI is not proof of ownership.
                val record = staged ?: Publication(path, "", expected, stamp, "unowned")
                check(record.size == expected && record.stamp == stamp)
                remember(key, record.copy(uri = uri.toString()))
            }
        }, commit = {
            val done = ContentValues().apply { put(MediaColumns.IS_PENDING, 0) }
            resolver.update(uri, done, null, null)
        }, visible = { visible(uri, expected) }, rollback = {
            // An ambiguous update or query failure must never unlink a published item.
            resolver.delete(uri, "${MediaColumns.IS_PENDING}=1", null)
        })
        if (key != null) staged?.release(path, privateDirs(), key, ::identity)
        return uri.toString()
    }

    private fun visible(uri: Uri, expected: Long): Boolean {
        val columns = arrayOf(MediaColumns.IS_PENDING, MediaColumns.SIZE)
        return checkNotNull(resolver.query(uri, columns, null, null, null)).use {
            it.moveToFirst() && !it.isNull(0) && it.getInt(0) == 0 && it.getLong(1) == expected && expected > 0
        }
    }

    fun viewIntent(path: String): Intent {
        check(Build.VERSION.SDK_INT >= 29)
        val uri = Uri.parse(path)
        // Never forward a caller-supplied collection, filtered query or arbitrary provider URI.
        require(Regex("content://media/external(?:_primary)?/(?:(?:images|video|audio)/media|downloads|file)/[0-9]+")
            .matches(path)) { "Expected a MediaStore item URI" }
        val columns = arrayOf(MediaColumns.RELATIVE_PATH, MediaColumns.IS_PENDING, MediaColumns.MIME_TYPE)
        val mime = checkNotNull(resolver.query(uri, columns, null, null, null)).use {
            check(it.moveToFirst() && !it.isNull(1) && it.getInt(1) == 0)
            val dir = it.getString(0).orEmpty()
            require(listOf("Download", "Movies", "Music", "Pictures").any { name -> dir.startsWith("$name/OmniDown/") })
            it.getString(2) ?: "application/octet-stream"
        }
        return Intent(Intent.ACTION_VIEW).setDataAndType(uri, mime)
            .addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
    }

    private fun mimeTypeForExtension(ext: String): String {
        return when (ext.lowercase()) {
            "mp4" -> "video/mp4"
            "mov" -> "video/quicktime"
            "webm" -> "video/webm"
            "mkv" -> "video/x-matroska"
            "jpg", "jpeg" -> "image/jpeg"
            "png" -> "image/png"
            "webp" -> "image/webp"
            "gif" -> "image/gif"
            "mp3" -> "audio/mpeg"
            "m4a", "aac" -> "audio/mp4"
            "flac" -> "audio/flac"
            "wav" -> "audio/wav"
            "opus" -> "audio/ogg"
            "zip" -> "application/zip"
            "srt" -> "application/x-subrip"
            "vtt" -> "text/vtt"
            else -> "application/octet-stream"
        }
    }
}
