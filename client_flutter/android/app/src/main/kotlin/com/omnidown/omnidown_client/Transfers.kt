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

// Public files and user-selected directories never enter the cleanup path.
internal fun releaseStagedCopy(file: File, roots: List<File>, expected: Long, stamp: Long) {
    runCatching {
        val staged = allowedFile(file.path, roots.map { File(it, ".exports") })
        if (staged.length() == expected && staged.lastModified() == stamp) staged.delete()
    }
}

internal fun publish(
    expected: Long, copy: () -> Long, size: () -> Long, commit: () -> Int,
    visible: () -> Boolean, rollback: () -> Int
) {
    try {
        check(expected > 0 && copy() == expected && size() == expected) { "Incomplete MediaStore copy" }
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
