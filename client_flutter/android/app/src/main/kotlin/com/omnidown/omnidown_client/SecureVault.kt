package com.omnidown.omnidown_client

import android.content.Context
import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyPermanentlyInvalidatedException
import android.security.keystore.KeyProperties
import org.json.JSONObject
import java.io.File
import java.security.GeneralSecurityException
import java.security.InvalidKeyException
import java.security.KeyStore
import java.security.ProviderException
import java.security.SecureRandom
import java.security.UnrecoverableKeyException
import javax.crypto.AEADBadTagException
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
        private const val PENDING_LOGIN_KEY = "omnidown_pending_web_login_v1"
        private val SAFE_KEY_RE = Regex("^[a-zA-Z0-9._-]{1,80}$")
        private val lock = Any()
    }

    private fun vaultDir(): File {
        val dir = File(context.noBackupFilesDir, DIR_NAME)
        if (!dir.exists()) dir.mkdirs()
        return dir
    }

    private fun fileForKey(key: String): File {
        require(SAFE_KEY_RE.matches(key)) { "Invalid vault key" }
        return File(vaultDir(), "$key.bin")
    }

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

    private fun getOrCreateKey(): SecretKey {
        val ks = KeyStore.getInstance(KEYSTORE_PROVIDER).apply { load(null) }
        val existing = runCatching { ks.getEntry(KEY_ALIAS, null) as? KeyStore.SecretKeyEntry }.getOrNull()
        if (existing != null) return existing.secretKey
        return generateFreshKey()
    }

    private fun resetCorruptedKeyAndBlobs(): SecretKey {
        runCatching {
            val ks = KeyStore.getInstance(KEYSTORE_PROVIDER).apply { load(null) }
            if (ks.containsAlias(KEY_ALIAS)) {
                ks.deleteEntry(KEY_ALIAS)
            }
        }
        vaultDir().listFiles()?.forEach { runCatching { it.delete() } }
        return generateFreshKey()
    }

    private fun isKeyInvalidationError(e: Throwable): Boolean =
        e is KeyPermanentlyInvalidatedException ||
            e is UnrecoverableKeyException ||
            e is InvalidKeyException ||
            e is ProviderException

    fun read(key: String): String? = synchronized(lock) {
        val file = fileForKey(key)
        if (!file.isFile) return null
        try {
            val blob = file.readBytes()
            val plain = VaultCipher.decrypt(blob, getOrCreateKey())
            String(plain, Charsets.UTF_8)
        } catch (e: AEADBadTagException) {
            runCatching { file.delete() }
            null
        } catch (e: KeyPermanentlyInvalidatedException) {
            resetCorruptedKeyAndBlobs()
            null
        } catch (e: GeneralSecurityException) {
            // Definitive blob format corruption (truncated / wrong version / invalid tag).
            if (e.message?.contains("Vault blob") == true ||
                e.message?.contains("Unsupported vault") == true
            ) {
                runCatching { file.delete() }
                return null
            }
            // Transient keystore/crypto failure: preserve ciphertext and propagate error so Dart
            // refuses read-modify-write overwrite of other entries.
            throw e
        }
    }

    fun write(key: String, value: String) = synchronized(lock) {
        val target = fileForKey(key)
        val plainBytes = value.toByteArray(Charsets.UTF_8)
        val blob = try {
            VaultCipher.encrypt(plainBytes, getOrCreateKey())
        } catch (e: Exception) {
            if (!isKeyInvalidationError(e)) throw e
            val freshKey = resetCorruptedKeyAndBlobs()
            VaultCipher.encrypt(plainBytes, freshKey)
        }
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

    fun savePendingLogin(platform: String, cookie: String, count: Int) {
        if (platform.isBlank() || cookie.isBlank()) return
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

    fun consumePendingLogin(): Map<String, Any>? {
        val raw = read(PENDING_LOGIN_KEY) ?: return null
        delete(PENDING_LOGIN_KEY)
        return runCatching {
            val obj = JSONObject(raw)
            val platform = obj.optString("platform", "")
            val cookie = obj.optString("cookie", "")
            val count = obj.optInt("count", 0)
            if (platform.isBlank() || cookie.isBlank()) null
            else mapOf("platform" to platform, "cookie" to cookie, "count" to count)
        }.getOrNull()
    }
}
