package com.omnidown.omnidown_client

import android.app.Activity
import android.app.Instrumentation
import android.content.ContentResolver
import android.content.ContentUris
import android.net.Uri
import android.os.Bundle
import android.os.Process
import android.provider.MediaStore
import android.provider.MediaStore.MediaColumns
import android.util.Base64
import java.io.File

class StorageCheck : Instrumentation() {
    private lateinit var phase: String
    private lateinit var key: String
    private val png = Base64.decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGPwVfwPAAIsAW5w0Bu0AAAAAElFTkSuQmCC",
        Base64.DEFAULT
    )

    override fun onCreate(arguments: Bundle?) {
        super.onCreate(arguments)
        requireNotNull(arguments)
        phase = checkNotNull(arguments.getString("phase"))
        key = checkNotNull(arguments.getString("key"))
        require(key.matches(Regex("[a-f0-9]{32}")))
        start()
    }

    override fun onStart() {
        val result = Bundle()
        try {
            runPhase()
            result.putString("passed", phase)
            finish(Activity.RESULT_OK, result)
        } catch (failure: Throwable) {
            result.putString("failure", failure.stackTraceToString())
            finish(Activity.RESULT_CANCELED, result)
        }
    }

    private fun runPhase() {
        val media = MediaFiles(targetContext)
        val root = File(targetContext.filesDir, "OmniDown/.exports/$key")
        val source = File(root, "${"1".repeat(32)}/$key.png")
        val canceled = File(root, "${"2".repeat(32)}/$key-cancel.png")
        // Keep only independent expectations here. MediaFiles owns the actual receipt.
        val expected = File(targetContext.filesDir, "$key.expected")
        when (phase) {
            "publish" -> {
                check(rows().isEmpty())
                for (file in listOf(source, canceled)) {
                    check(file.parentFile!!.mkdirs())
                    file.writeBytes(png)
                    media.register(file.path, key)
                }
                val uri = media.export(source.path, key)
                check(!source.exists())
                verify(uri)
                expected.writeText("${Process.myPid()}\n$uri")
            }
            "recover" -> {
                val (pid, uri) = expected.readLines()
                check(pid.toInt() != Process.myPid()) { "Publisher process reused" }
                check(!source.exists() && canceled.isFile)
                media.discard(canceled.path, key)
                check(!canceled.exists()) { "Canceled stage survived" }
                check(media.recover(canceled.path, key) == null)
                media.forget(canceled.path, key)
                verify(uri)
                check(media.recover(source.path, key) == uri) { "Lost published receipt" }
                check(media.export(source.path, key) == uri) { "Retry changed URI" }
                media.discard(source.path, key)
                verify(uri)
            }
            "cleanup" -> {
                for (file in listOf(source, canceled)) media.forget(file.path, key)
                check(root.deleteRecursively())
                check(!expected.exists() || expected.delete())
                for (id in rows()) {
                    val item = ContentUris.withAppendedId(MediaStore.Files.getContentUri("external"), id)
                    check(targetContext.contentResolver.delete(item, null, null) == 1)
                }
                check(rows().isEmpty())
            }
            else -> error("Unknown phase $phase")
        }
    }

    // Include pending rows and Android's auto-renamed duplicates such as <key> (1).png.
    private fun rows(): List<Long> {
        val args = Bundle().apply {
            putString(ContentResolver.QUERY_ARG_SQL_SELECTION, "${MediaColumns.DISPLAY_NAME} LIKE ?")
            putStringArray(ContentResolver.QUERY_ARG_SQL_SELECTION_ARGS, arrayOf("$key%"))
            putInt(MediaStore.QUERY_ARG_MATCH_PENDING, MediaStore.MATCH_INCLUDE)
        }
        return checkNotNull(targetContext.contentResolver.query(
            MediaStore.Files.getContentUri("external"), arrayOf(MediaColumns._ID), args, null
        )).use { cursor -> buildList { while (cursor.moveToNext()) add(cursor.getLong(0)) } }
    }

    private fun verify(value: String) {
        val uri = Uri.parse(value)
        check(MediaFiles(targetContext).viewIntent(value).type == "image/png")
        check(uri.pathSegments.drop(1).dropLast(1) == listOf("images", "media"))
        val ids = rows()
        check(ids == listOf(ContentUris.parseId(uri))) { "Unexpected MediaStore rows $ids for $uri" }
        val resolver = targetContext.contentResolver
        val columns = arrayOf(MediaColumns.IS_PENDING, MediaColumns.SIZE, MediaColumns.DISPLAY_NAME)
        checkNotNull(resolver.query(uri, columns, null, null, null)).use {
            check(it.moveToFirst() && !it.isNull(0) && it.getInt(0) == 0)
            check(it.getLong(1) == png.size.toLong() && it.getString(2) == "$key.png")
        }
        check(checkNotNull(resolver.openInputStream(uri)).use { it.readBytes() }.contentEquals(png))
    }
}
