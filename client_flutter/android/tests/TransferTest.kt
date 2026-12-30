package com.omnidown.omnidown_client

import java.io.File
import java.nio.file.Files

private fun fails(block: () -> Unit) = check(runCatching(block).isFailure)

fun main() {
    val tasks = Transfers()
    val first = Any()
    val second = Any()
    fun update(id: String?, owner: Any = first) = tasks.put(id, Transfer(owner, "title", "status", 40))
    update("a")
    update("b")
    update("a")
    tasks.finish("a")
    tasks.cancel("missing")
    check(tasks.active.keys.toList() == listOf("b"))
    update(null)
    tasks.finish(null)
    check(tasks.active.size == 1)
    update("b", second)
    update("c")
    tasks.detach(first)
    check(tasks.active["b"]?.owner === second && tasks.active.size == 1)
    tasks.cancel("b")
    check(tasks.active.isEmpty())
    update("a")
    update("b")
    tasks.cancel(null)
    check(tasks.active.isEmpty())

    val dir = Files.createTempDirectory("export").toFile()
    try {
        val root = File(dir, "Downloads").apply { mkdir() }
        val src = File(root, "test.mp4").apply { writeText("abcd") }
        val outside = File(dir, "DownloadsOther").apply { mkdir() }
        val secret = File(outside, "secret").apply { writeText("private") }
        check(allowedFile(src.path, listOf(root)) == src.canonicalFile)
        fails { allowedFile(secret.path, listOf(root)) }
        fails { allowedFile(File(root, "../DownloadsOther/secret").path, listOf(root)) }
        val link = Files.createSymbolicLink(File(root, "link").toPath(), secret.toPath())
        fails { allowedFile(link.toString(), listOf(root)) }
        val linkedRoot = Files.createSymbolicLink(File(dir, "linkedRoot").toPath(), outside.toPath()).toFile()
        fails { allowedFile(File(linkedRoot, "secret").path, listOf(linkedRoot)) }
        fails { allowedFile(File(root, "empty").apply { createNewFile() }.path, listOf(root)) }
        // Only delete the application's temporary copy after a verified publication.
        val staged = File(root, ".exports/clip.mp4").apply { checkNotNull(parentFile).mkdirs(); writeText("abcd") }
        val stamp = staged.lastModified()
        releaseStagedCopy(src, listOf(root), src.length(), src.lastModified())
        check(src.exists())
        releaseStagedCopy(staged, listOf(root), 3L, stamp)
        check(staged.exists())
        releaseStagedCopy(staged, listOf(root), 4L, stamp + 1)
        check(staged.exists())
        releaseStagedCopy(staged, listOf(root), 4L, stamp)
        check(!staged.exists())
        for (stage in listOf("write", "short", "size", "update", "pending", "rollback", "ok")) {
            var deleted = false
            var published = false
            val result = runCatching {
                publish(4, copy = {
                    check(stage != "write")
                    if (stage == "short") 3L else 4L
                }, size = { if (stage == "size") 3L else 4L }, commit = {
                    published = true
                    if (stage == "update") 0 else 1
                }, visible = { stage == "ok" }, rollback = {
                    deleted = true
                    if (stage == "rollback") 0 else 1
                })
            }
            check(result.isSuccess == (stage == "ok"))
            check(deleted == result.isFailure)
            check(published == (stage !in listOf("write", "short", "size")))
            if (stage == "rollback") check(result.exceptionOrNull()!!.suppressed.size == 1)
        }
    } finally {
        dir.deleteRecursively()
    }
    println("Transfer and export tests passed")
}
