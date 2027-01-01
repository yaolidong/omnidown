package com.omnidown.omnidown_client

import java.nio.ByteBuffer
import java.security.GeneralSecurityException
import javax.crypto.Cipher
import javax.crypto.SecretKey
import javax.crypto.spec.GCMParameterSpec

/** Pure-JVM helpers compiled & unit-tested directly by android/tests/run.sh. */
internal object VaultCipher {
    private const val VERSION: Byte = 1
    private const val IV_LEN = 12
    private const val TAG_BITS = 128

    fun encrypt(plaintext: ByteArray, key: SecretKey, iv: ByteArray? = null): ByteArray {
        val cipher = Cipher.getInstance("AES/GCM/NoPadding")
        if (iv != null) {
            require(iv.size == IV_LEN) { "GCM IV must be 12 bytes" }
            cipher.init(Cipher.ENCRYPT_MODE, key, GCMParameterSpec(TAG_BITS, iv))
        } else {
            cipher.init(Cipher.ENCRYPT_MODE, key)
        }
        val usedIv = cipher.iv
        require(usedIv.size == IV_LEN) { "Unexpected GCM IV size: ${usedIv.size}" }
        val ciphertext = cipher.doFinal(plaintext)
        return ByteBuffer.allocate(1 + IV_LEN + ciphertext.size)
            .put(VERSION)
            .put(usedIv)
            .put(ciphertext)
            .array()
    }

    fun decrypt(blob: ByteArray, key: SecretKey): ByteArray {
        if (blob.size < 1 + IV_LEN + 16) {
            throw GeneralSecurityException("Vault blob too short")
        }
        if (blob[0] != VERSION) {
            throw GeneralSecurityException("Unsupported vault version")
        }
        val iv = blob.copyOfRange(1, 1 + IV_LEN)
        val ciphertext = blob.copyOfRange(1 + IV_LEN, blob.size)
        val cipher = Cipher.getInstance("AES/GCM/NoPadding")
        cipher.init(Cipher.DECRYPT_MODE, key, GCMParameterSpec(TAG_BITS, iv))
        return cipher.doFinal(ciphertext)
    }
}

internal object CookieMerger {
    /**
     * Merges cookies in ascending priority order (later headers override earlier ones).
     * Callers must place secondary domains first and the primary login domain / currentUrl last.
     */
    fun merge(rawHeaders: List<String?>): Pair<String, Int> {
        val map = LinkedHashMap<String, String>()
        for (raw in rawHeaders) {
            if (raw.isNullOrBlank()) continue
            val cleaned = raw.replace("\r", "").replace("\n", "").replace("\t", " ")
            for (part in cleaned.split(';')) {
                val item = part.trim()
                val eq = item.indexOf('=')
                if (eq <= 0) continue
                val name = item.substring(0, eq).trim()
                val value = item.substring(eq + 1).trim()
                if (name.isEmpty() || value.isEmpty()) continue
                map[name] = value
            }
        }
        val header = map.entries.joinToString("; ") { "${it.key}=${it.value}" }
        return header to map.size
    }

    fun hasAnyAuthCookie(cookieHeader: String, requiredNames: List<String>): Boolean {
        if (requiredNames.isEmpty()) return cookieHeader.isNotBlank()
        val wanted = requiredNames.toSet()
        for (part in cookieHeader.split(';')) {
            val item = part.trim()
            val eq = item.indexOf('=')
            if (eq <= 0) continue
            val name = item.substring(0, eq).trim()
            val value = item.substring(eq + 1).trim()
            if (value.isNotEmpty() && name in wanted) return true
        }
        return false
    }

    // The first-party X request requires both the authenticated session and
    // its CSRF value. A guest session must not replace an existing login.
    fun isCompleteLogin(platformId: String, cookieHeader: String): Boolean =
        cookieHeader.isNotBlank() && (platformId != "twitter_x" ||
            (hasAnyAuthCookie(cookieHeader, listOf("auth_token")) &&
                hasAnyAuthCookie(cookieHeader, listOf("ct0"))))

    fun hostMatchesAllowed(
        currentHost: String?,
        allowedDomains: List<String>,
        explicitRoots: List<String> = emptyList()
    ): Boolean {
        val host = currentHost?.trim()?.lowercase()?.trimEnd('.') ?: return false
        if (host.isEmpty()) return false
        if (explicitRoots.isNotEmpty()) {
            for (rawRoot in explicitRoots) {
                val root = rawRoot.trim().lowercase().trimStart('.').trimEnd('.')
                if (root.isNotEmpty() && root.contains('.') && (host == root || host.endsWith(".$root"))) {
                    return true
                }
            }
            return false
        }
        for (raw in allowedDomains) {
            val dom = raw.trim().lowercase()
                .removePrefix("https://")
                .removePrefix("http://")
                .substringBefore('/')
                .substringBefore(':')
                .removePrefix("www.")
                .removePrefix("m.")
                .removePrefix("api.")
                .removePrefix("app.")
                .trimStart('.')
                .trimEnd('.')
            if (dom.isNotEmpty() && dom.contains('.') && (host == dom || host.endsWith(".$dom"))) {
                return true
            }
        }
        return false
    }
}
