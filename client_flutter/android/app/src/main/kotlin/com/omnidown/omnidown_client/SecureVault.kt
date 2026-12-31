package com.omnidown.omnidown_client

import android.content.Context
import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyProperties
import java.io.File
import java.security.KeyStore
import java.security.SecureRandom
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey

/**
 * Hardware-backed AndroidKeyStore AES-256-GCM vault stored inside noBackupFilesDir
 * (never uploaded to Android Auto Backup, never stored in plaintext SharedPreferences).
 */
internal class SecureVault(private val context: Context) {
    companion object {
        private const val KEYSTORE_PROVIDER = "AndroidKeyStore"
        private const val KEY_ALIAS = "omnidown_vault_v1"
        private const val DIR_NAME = "omnidown_vault"
        private val SAFE_KEY_RE = Regex("^[a-zA-Z0-9._-]{1,80}$")
    }

    private val lock = Any()

    private fun vaultDir(): File {
        val dir = File(context.noBackupFilesDir, DIR_NAME)
        if (!dir.exists()) dir.mkdirs()
        return dir
    }

    private fun fileForKey(key: String): File {
        require(SAFE_KEY_RE.matches(key)) { "Invalid vault key" }
        return File(vaultDir(), "$key.bin")
    }

    private fun getOrCreateKey(): SecretKey {
        val ks = KeyStore.getInstance(KEYSTORE_PROVIDER).apply { load(null) }
        val existing = ks.getEntry(KEY_ALIAS, null) as? KeyStore.SecretKeyEntry
        if (existing != null) return existing.secretKey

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

    fun read(key: String): String? = synchronized(lock) {
        val file = fileForKey(key)
        if (!file.isFile) return null
        try {
            val blob = file.readBytes()
            val plain = VaultCipher.decrypt(blob, getOrCreateKey())
            String(plain, Charsets.UTF_8)
        } catch (_: Exception) {
            runCatching { file.delete() }
            null
        }
    }

    fun write(key: String, value: String) = synchronized(lock) {
        val target = fileForKey(key)
        val blob = VaultCipher.encrypt(value.toByteArray(Charsets.UTF_8), getOrCreateKey())
        val tmp = File(vaultDir(), ".${key}_${SecureRandom().nextLong().toString(16)}.tmp")
        try {
            tmp.writeBytes(blob)
            if (!tmp.renameTo(target)) {
                target.writeBytes(blob)
                tmp.delete()
            }
        } finally {
            if (tmp.exists()) runCatching { tmp.delete() }
        }
    }

    fun delete(key: String) = synchronized(lock) {
        runCatching { fileForKey(key).delete() }
        Unit
    }

    fun deleteAll() = synchronized(lock) {
        vaultDir().listFiles()?.forEach { runCatching { it.delete() } }
        Unit
    }
}
