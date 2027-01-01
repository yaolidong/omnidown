package com.omnidown.omnidown_client

import android.content.Context
import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyProperties
import org.json.JSONObject
import java.io.File
import java.security.KeyStore
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey

/**
 * Hardware-backed AndroidKeyStore AES-256-GCM vault stored inside noBackupFilesDir
 * (never uploaded to Android Auto Backup, never stored in plaintext SharedPreferences).
 */
internal class SecureVault(
    private val dir: File,
    private val lookup: () -> SecretKey?,
    private val generate: () -> SecretKey,
    private val replace: (File, File) -> Boolean = File::renameTo
) {
    constructor(context: Context) : this(
        File(context.noBackupFilesDir, DIR_NAME), ::lookupKey, ::generateFreshKey
    )
    companion object {
        private const val KEYSTORE_PROVIDER = "AndroidKeyStore"
        private const val KEY_ALIAS = "omnidown_vault_v1"
        private const val DIR_NAME = "omnidown_vault"
        private const val PENDING_LOGIN_KEY = "omnidown_pending_web_login_v1"
        private val SAFE_KEY_RE = Regex("^[a-zA-Z0-9._-]{1,80}$")
        private val lock = Any()

        private fun generateFreshKey(): SecretKey {
            val gen = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, KEYSTORE_PROVIDER)
            val spec = KeyGenParameterSpec.Builder(
                KEY_ALIAS,
                KeyProperties.PURPOSE_ENCRYPT or KeyProperties.PURPOSE_DECRYPT
            )
                .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
                .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
                .setKeySize(256)
                .setRandomizedEncryptionRequired(true)
                .build()
            gen.init(spec)
            return gen.generateKey()
        }

        private fun lookupKey(): SecretKey? {
            val ks = KeyStore.getInstance(KEYSTORE_PROVIDER).apply { load(null) }
            val entry = ks.getEntry(KEY_ALIAS, null)
            if (entry == null) {
                check(!ks.containsAlias(KEY_ALIAS)) { "Vault key unavailable" }
                return null
            }
            check(entry is KeyStore.SecretKeyEntry) { "Unexpected vault key type" }
            return entry.secretKey
        }
    }

    private fun entries(): Array<File> {
        check(dir.isDirectory || dir.mkdirs()) { "Vault directory unavailable" }
        return checkNotNull(dir.listFiles()) { "Cannot list vault" }
    }

    private fun fileForKey(key: String): File {
        require(SAFE_KEY_RE.matches(key)) { "Invalid vault key" }
        return File(dir, "$key.bin")
    }

    fun read(key: String): String? = synchronized(lock) {
        val file = fileForKey(key)
        if (file !in entries()) return null
        val secret = checkNotNull(lookup()) { "Vault key unavailable" }
        VaultCipher.decrypt(file.readBytes(), secret).toString(Charsets.UTF_8)
    }

    fun write(key: String, value: String) = synchronized(lock) {
        val target = fileForKey(key)
        val files = entries()
        val secret = lookup() ?: run {
            check(files.isEmpty()) { "Vault key unavailable" }
            generate()
        }
        // Direct writes (including pending login) must also preserve unreadable data.
        if (target in files) VaultCipher.decrypt(target.readBytes(), secret)
        val blob = VaultCipher.encrypt(value.toByteArray(Charsets.UTF_8), secret)
        val tmp = File.createTempFile("vault-", ".tmp", dir)
        try {
            tmp.outputStream().use {
                it.write(blob)
                it.fd.sync()
            }
            check(replace(tmp, target)) { "Cannot replace vault file" }
        } finally {
            tmp.delete()
        }
    }

    fun delete(key: String) = synchronized(lock) {
        val file = fileForKey(key)
        if (file in entries()) check(file.delete()) { "Cannot delete vault file" }
    }

    fun deleteAll() = synchronized(lock) {
        entries().forEach { check(it.delete()) { "Cannot delete vault file" } }
    }

    fun savePendingLogin(platform: String, cookie: String, count: Int) {
        require(platform.isNotBlank() && cookie.isNotBlank()) { "Invalid pending login" }
        val payload = JSONObject()
            .put("platform", platform)
            .put("cookie", cookie)
            .put("count", count)
            .toString()
        write(PENDING_LOGIN_KEY, payload)
    }

    fun clearPendingLogin() {
        delete(PENDING_LOGIN_KEY)
    }

    fun consumePendingLogin(): Map<String, Any>? = synchronized(lock) {
        val raw = read(PENDING_LOGIN_KEY) ?: return null
        val obj = JSONObject(raw)
        val platform = obj.get("platform") as String
        val cookie = obj.get("cookie") as String
        val count = obj.optInt("count", 0)
        check(platform.isNotBlank() && cookie.isNotBlank()) { "Invalid pending login" }
        delete(PENDING_LOGIN_KEY)
        mapOf("platform" to platform, "cookie" to cookie, "count" to count)
    }
}
