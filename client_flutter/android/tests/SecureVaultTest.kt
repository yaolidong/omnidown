package com.omnidown.omnidown_client

import java.io.File
import java.nio.file.Files
import java.security.InvalidKeyException
import java.security.ProviderException
import java.security.UnrecoverableKeyException
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey

fun main() {
    val dir = Files.createTempDirectory("vault-test").toFile()
    try {
        var key: SecretKey? = null
        var generated = 0
        var failure: Exception? = null
        var rename = true
        val vault = SecureVault(dir, {
            failure?.let { throw it }
            key
        }, {
            generated++
            KeyGenerator.getInstance("AES").apply { init(256) }.generateKey().also { key = it }
        }, { source, target -> rename && source.renameTo(target) })
        check(vault.read("a") == null && generated == 0)
        vault.write("a", "first")
        vault.write("b", "second")
        val original = key
        val file = File(dir, "a.bin")
        val bytes = file.readBytes()
        val sibling = File(dir, "b.bin").readBytes()
        fun preserved(expected: ByteArray = bytes) {
            check(generated == 1 && file.readBytes().contentEquals(expected))
            check(File(dir, "b.bin").readBytes().contentEquals(sibling))
        }
        for (bad in listOf(bytes.copyOf(3), bytes.clone().apply { this[0] = 2 },
            bytes.clone().apply { this[lastIndex] = (last().toInt() xor 1).toByte() })) {
            file.writeBytes(bad)
            check(runCatching { vault.read("a") }.isFailure) { "Corruption reported as absence" }
            check(runCatching { vault.write("a", "overwrite") }.isFailure)
            preserved(bad)
            file.writeBytes(bytes)
            check(vault.read("a") == "first")
        }
        for (error in listOf(ProviderException(), InvalidKeyException(), UnrecoverableKeyException(), null)) {
            failure = error
            key = null
            check(runCatching { vault.read("a") }.isFailure)
            check(runCatching { vault.write("a", "overwrite") }.isFailure)
            check(runCatching { vault.write("c", "new") }.isFailure)
            preserved()
            failure = null
            key = original
            check(vault.read("a") == "first" && vault.read("b") == "second")
        }
        rename = false
        check(runCatching { vault.write("a", "overwrite") }.isFailure)
        preserved()
        check(dir.list()!!.size == 2)
        rename = true
        vault.write("a", "updated")
        check(vault.read("a") == "updated")
        vault.delete("a")
        check(vault.read("a") == null && vault.read("b") == "second")
        check(file.mkdir())
        check(runCatching { vault.read("a") }.isFailure)
        File(file, "child").createNewFile()
        check(runCatching { vault.delete("a") }.isFailure)
        check(file.deleteRecursively())
        vault.deleteAll()
        check(dir.list()!!.isEmpty())
        println("SecureVault recovery tests passed")
    } finally {
        dir.deleteRecursively()
    }
}
