package com.omnidown.omnidown_client

import java.io.File

internal data class Transfer(val owner: Any, val title: String, val status: String, val progress: Int)

// All mutations are on the main thread. null is the legacy notification slot.
internal class Transfers {
    private val entries = linkedMapOf<String?, Transfer>()
    val active: Map<String?, Transfer> get() = entries

    fun put(id: String?, task: Transfer) {
        entries.remove(id)
        entries[id] = task
    }

    fun finish(id: String?) { entries.remove(id) }
    fun cancel(id: String?) { if (id == null) entries.clear() else finish(id) }
    fun detach(owner: Any) { entries.values.removeAll { it.owner === owner } }
}

internal fun allowedFile(path: String, roots: List<File>): File {
    val file = File(path)
    require(file.isAbsolute && '\u0000' !in path && path.split('/').none { it == ".." || it == "." })
    val canonical = file.canonicalFile
    require(roots.any { root ->
        file.path.startsWith(root.path + "/") &&
            root.canonicalFile == File(root.parentFile!!.canonicalFile, root.name) &&
            canonical.path == root.canonicalPath + file.path.removePrefix(root.path)
    }) { "Outside download directories or symbolic link" }
    require(canonical.isFile && canonical.length() > 0) { "Missing or empty download" }
    return canonical
}

internal fun stageReceipt(path: String, roots: List<File>, key: String,
                          identity: (File) -> String = { "" }): Publication {
    val file = requireNotNull(ownedStage(path, roots, key))
    return Publication(path, "", file.length(), file.lastModified(), identity(file))
}

internal data class Publication(val path: String, val uri: String, val size: Long, val stamp: Long,
                                val identity: String = "") {
    fun release(source: String, roots: List<File>, key: String, identify: (File) -> String = { "" }) {
        if (source != path) return
        val file = ownedStage(source, roots, key) ?: return
        if (identity.isNotEmpty() && runCatching { identify(file) }.getOrNull() != identity) return
        // Keep the same spelling as the registered root when checking the path again.
        // Android may canonicalize /data/user/0 to /data/data above the private root.
        if (!releaseStagedCopy(File(source), roots, size, stamp, file)) return
        // Only the nonce and transfer directories belong to this staging layout.
        // A sibling download or any unrelated entry keeps its directory alive.
        runCatching {
            val attempt = file.parentFile ?: return
            val owner = attempt.parentFile ?: return
            if (attempt.isDirectory && attempt.canonicalFile == attempt && attempt.delete() &&
                owner.isDirectory && owner.canonicalFile == owner) owner.delete()
        }
    }

    fun recover(source: String, visible: (String, Long) -> Boolean): String? =
        uri.takeIf { source == path && uri.isNotEmpty() && size > 0 && visible(uri, size) }
}

internal fun ownedStage(path: String, roots: List<File>, key: String): File? {
    if (!Regex("[a-f0-9]{32}(/album/[0-9]+)?").matches(key)) return null
    val attempt = File(path).parentFile ?: return null
    if (!Regex("[a-f0-9]{32}").matches(attempt.name) ||
        attempt.parentFile?.name != key.replace('/', '-')) return null
    return runCatching { strictStage(path, roots) }.getOrNull()
}

private fun strictStage(path: String, roots: List<File>): File {
    val root = roots.first { path.startsWith(it.path + "/.exports/") }
    require(root.canonicalFile == File(root.parentFile!!.canonicalFile, root.name))
    val file = allowedFile(path, listOf(File(root, ".exports")))
    require(File(path).path == path && file.path == root.canonicalPath + path.removePrefix(root.path))
    return file
}

// Public files and user-selected directories never enter the cleanup path.
internal fun releaseStagedCopy(file: File, roots: List<File>, expected: Long, stamp: Long,
                               verified: File? = null): Boolean =
    runCatching {
        val staged = strictStage(file.path, roots)
        (verified == null || staged == verified) && staged.length() == expected &&
            staged.lastModified() == stamp && staged.delete()
    }.getOrDefault(false)

internal fun publish(
    expected: Long, copy: () -> Long, size: () -> Long, commit: () -> Int,
    visible: () -> Boolean, rollback: () -> Int, beforeCommit: () -> Unit = {}
) {
    try {
        check(expected > 0 && copy() == expected && size() == expected) { "Incomplete MediaStore copy" }
        beforeCommit()
        check(commit() == 1 && visible()) { "MediaStore publication failed" }
    } catch (failure: Throwable) {
        try {
            check(rollback() == 1) { "MediaStore rollback failed" }
        } catch (cleanup: Throwable) {
            failure.addSuppressed(cleanup)
        }
        throw failure
    }
}
