package com.omnidown.omnidown_client

import java.io.File
import java.nio.file.Files
import javax.crypto.KeyGenerator

private fun vaultAndCookieTests() {
    val gen = KeyGenerator.getInstance("AES").apply { init(256) }
    val key = gen.generateKey()
    val secret = """{"twitter_x":"auth_token=xyz; ct0=abc"}""".toByteArray(Charsets.UTF_8)
    val blob1 = VaultCipher.encrypt(secret, key)
    val blob2 = VaultCipher.encrypt(secret, key)
    // Randomized IV guarantees distinct ciphertexts for identical plaintext.
    check(!blob1.contentEquals(blob2)) { "GCM IV must be unique per encryption" }
    check(VaultCipher.decrypt(blob1, key).contentEquals(secret))
    check(VaultCipher.decrypt(blob2, key).contentEquals(secret))
    // Flipping any ciphertext byte must fail GCM authentication.
    val tampered = blob1.copyOf()
    tampered[tampered.size - 1] = (tampered[tampered.size - 1].toInt() xor 0xFF).toByte()
    fails { VaultCipher.decrypt(tampered, key) }
    fails { VaultCipher.decrypt(byteArrayOf(1, 2, 3), key) }

    val (merged, count) = CookieMerger.merge(listOf("a=1; b=old; bad", "b=new; c=3=4\r\n; d=5", null))
    check(merged == "a=1; b=new; c=3=4; d=5") { "Unexpected merged cookies: $merged" }
    check(count == 4)
    check(CookieMerger.hostMatchesAllowed("api.x.com", listOf("https://x.com", "https://twitter.com")))
    check(CookieMerger.hostMatchesAllowed("www.bilibili.com", listOf("https://www.bilibili.com")))
    check(CookieMerger.hostMatchesAllowed("passport.bilibili.com", emptyList(), listOf("bilibili.com")))
    check(!CookieMerger.hostMatchesAllowed("evil-bilibili.com", emptyList(), listOf("bilibili.com")))
    check(!CookieMerger.hostMatchesAllowed("evil-x.com", listOf("https://x.com")))
    check(!CookieMerger.hostMatchesAllowed("accounts.google.com", listOf("https://www.youtube.com")))
    check(!CookieMerger.hasAnyAuthCookie("guest_id=1; ct0=abc", listOf("auth_token")))
    check(CookieMerger.hasAnyAuthCookie("guest_id=1; auth_token=tok; ct0=abc", listOf("auth_token")))
    check(CookieMerger.isCompleteLogin("twitter_x", "ct0=a; auth_token=b"))
    for (partial in listOf("guest_id=1", "ct0=a", "auth_token=b", "ct0=; auth_token=b")) {
        check(!CookieMerger.isCompleteLogin("twitter_x", partial))
    }
    check(CookieMerger.isCompleteLogin("weibo", "SUBP=fixture"))

    // B-frame PTS order (I=0, P=100ms, B=33ms, B=66ms) must be preserved for valid MP4 ctts boxes.
    val base = MuxTiming.computeBaseOffsetUs(listOf(10_000_000L, 10_020_000L))
    check(base == 10_000_000L)
    var prevV = Long.MIN_VALUE
    val videoOut = listOf(10_000_000L, 10_100_000L, 10_033_333L, 10_066_666L).map { raw ->
        val p = MuxTiming.normalizeVideoPts(raw, base, prevV)
        prevV = p
        p
    }
    check(videoOut == listOf(0L, 100_000L, 33_333L, 66_666L)) { "B-frame PTS corrupted: $videoOut" }
    // Audio stays monotonic and preserves initial 20ms offset relative to video.
    val a1 = MuxTiming.normalizeAudioPts(10_020_000L, base, -1L)
    val a2 = MuxTiming.normalizeAudioPts(10_020_000L, base, a1)
    check(a1 == 20_000L && a2 == 20_001L)
    // Negative elst offset shifts both tracks cleanly above 0.
    val negBase = MuxTiming.computeBaseOffsetUs(listOf(-40_000L, 0L))
    check(negBase == -40_000L)
    check(MuxTiming.normalizeVideoPts(-40_000L, negBase, Long.MIN_VALUE) == 0L)
    check(MuxTiming.normalizeAudioPts(0L, negBase, -1L) == 40_000L)
}

private fun fails(block: () -> Unit) = check(runCatching(block).isFailure)

private fun storage351() {
    val dir = Files.createTempDirectory("storage351").toFile().canonicalFile
    try {
        val root = File(dir, "Downloads").apply { mkdir() }
        val real = File(dir, "other/.exports").apply { mkdirs() }
        val secret = File(real, "clip.mp4").apply { writeText("keep") }
        val alias = Files.createSymbolicLink(File(dir, "alias").toPath(), real.parentFile!!.toPath()).toFile()
        releaseStagedCopy(File(alias, ".exports/clip.mp4"), listOf(alias), 4, secret.lastModified())
        check(secret.exists()) { "linked parent escaped staging" }
        val key = "a".repeat(32) + "/album/0"
        val stage = File(root, ".exports/${key.replace('/', '-')}/${"b".repeat(32)}/clip.mp4")
        stage.parentFile!!.mkdirs()
        stage.writeText("data")
        check(ownedStage(stage.path, listOf(root), key) == stage)
        check(ownedStage(stage.path, listOf(root), key + "1") == null)
        check(ownedStage(secret.path, listOf(root), key) == null)
        check(ownedStage(stage.path.replace("clip", "../clip"), listOf(root), key) == null)
        val link = Files.createSymbolicLink(File(stage.parentFile, "other").toPath(), secret.toPath())
        check(ownedStage(link.toString(), listOf(root), key) == null)
        val receipt = Publication(stage.path, "content://media/external/video/media/7", 4, stage.lastModified())
        check(receipt.recover(stage.path) { _, _ -> false } == null)
        check(receipt.recover(stage.path + "new") { _, _ -> true } == null)
        check(stage.exists())
        var durable: Publication? = null
        var visible = false
        fails {
            publish(4, { 4 }, { 4 }, { visible = true; 1 }, { true }, { 1 },
                beforeCommit = { error("disk full") })
        }
        check(!visible && stage.exists())
        fails {
            publish(4, { 4 }, { 4 }, {
                check(durable == receipt)
                visible = true
                error("interrupted after update")
            }, { true }, { if (visible) 0 else 1 }, beforeCommit = { durable = receipt })
        }
        check(durable?.recover(stage.path) { _, _ -> visible } == receipt.uri)
        val roots = listOf(root)
        receipt.release(stage.path, roots, key + "1")
        receipt.copy(path = secret.path).release(stage.path, roots, key)
        receipt.copy(stamp = receipt.stamp + 1).release(stage.path, roots, key)
        check(stage.exists() && secret.exists())
        val failed = receipt.copy(uri = "")
        check(failed.recover(stage.path) { _, _ -> error("unpublished") } == null)
        failed.release(stage.path, roots, key)
        check(secret.exists())
        check(!stage.exists())
        check(receipt.recover(stage.path) { uri, size -> uri == receipt.uri && size == 4L } == receipt.uri)
    } finally { dir.deleteRecursively() }
}

private fun preExport351() {
    val root = Files.createTempDirectory("preexport351").toFile().canonicalFile
    try {
        val base = File(root, ".exports/platform").apply { mkdirs() }
        for (suffix in listOf("", "/album/2")) {
            val key = "c".repeat(32) + suffix
            val owner = File(base, key.replace('/', '-'))
            val attempt = File(owner, "d".repeat(32))
            val file = File(attempt, "clip.mp4")
            for (uri in listOf("", "content://media/external/video/media/7")) {
                attempt.mkdirs()
                file.writeText("data")
                val roots = listOf(root)
                val external = File(root, "ordinary.mp4").apply { writeText("keep") }
                fails { stageReceipt(external.path, roots, key) }
                fails { stageReceipt(file.path, roots, key + "1") }
                val record = stageReceipt(file.path, roots, key) { "original" }.copy(uri = uri)
                record.release(file.path, roots, key) { "replacement" }
                check(file.exists() && external.readText() == "keep")
                val sibling = File(attempt, "other.mp4").apply { writeText("keep") }
                record.release(file.path, roots, key) { "original" }
                check(!file.exists() && sibling.readText() == "keep")
                sibling.delete()
                file.writeText("data")
                stageReceipt(file.path, roots, key) { "original" }.copy(uri = uri)
                    .release(file.path, roots, key) { "original" }
                check(!file.exists() && !attempt.exists() && !owner.exists() && base.exists()) {
                    "staging directories survived release"
                }
            }
        }
    } finally { root.deleteRecursively() }
}

private fun stageUnderSystemAlias() {
    // Android can expose the same application directory via /data/user/0 and /data/data.
    val dir = Files.createTempDirectory("stage-alias").toFile().canonicalFile
    try {
        val privateFiles = File(dir, "app/files").apply { mkdirs() }
        val alias = Files.createSymbolicLink(File(dir, "user0").toPath(), privateFiles.toPath()).toFile()
        val root = File(alias, "OmniDown")
        val roots = listOf(root)
        val key = "c".repeat(32)
        val stage = File(root, ".exports/$key/${"a".repeat(32)}/frame.png")
        for (uri in listOf("", "content://media/external/images/media/17")) {
            check(stage.parentFile!!.mkdirs())
            stage.writeText("data")
            check(stage.path != stage.canonicalPath && ownedStage(stage.path, roots, key) == stage.canonicalFile)
            val record = stageReceipt(stage.path, roots, key) { "original" }.copy(uri = uri)
            record.release(stage.path, roots, key) { "replaced" }
            check(stage.isFile)
            record.release(stage.path, roots, key) { "original" }
            check(!stage.exists() && !stage.parentFile!!.exists()) { "Verified stage survived parent alias" }
        }
    } finally { dir.deleteRecursively() }
}

private fun muxTrackTests() {
    fun track(vararg pts: Long) = MuxTiming.WrittenTrack().apply {
        pts.forEach { record(it) }
    }
    fun rejected(video: MuxTiming.WrittenTrack?, audio: MuxTiming.WrittenTrack?) {
        val error = runCatching { MuxTiming.validateTracks(video, audio) }.exceptionOrNull()
        check(error is IllegalStateException && error !is java.util.concurrent.CancellationException)
    }

    // ffprobe packet PTS extrema (µs), 25 fps H.264 and 48 kHz AAC in MPEG-TS.
    val video = track(1_480_000, 7_440_000, 7_400_000)
    val audio = track(1_458_667, 7_474_667)
    rejected(video, track(1_458_667, 3_464_000))
    rejected(track(1_480_000, 3_440_000), audio)
    MuxTiming.validateTracks(video, track(1_458_667, 7_261_333))
    MuxTiming.validateTracks(video, audio)
    MuxTiming.validateTracks(video, null)
    MuxTiming.validateTracks(null, audio)
    rejected(track(), audio)
    rejected(video, track())
    rejected(null, track())
    rejected(track(), null)
    rejected(track(0), audio)

    // Different origins, reordered video, and inclusive 1 s / 5% limits.
    val reordered = track(3_100_000, 3_000_000, 9_000_000, 8_960_000)
    MuxTiming.validateTracks(reordered, track(0, 7_000_000))
    rejected(reordered, track(0, 7_000_001))
    rejected(track(0, 6_000_000), track(4_000_000, 6_000_000))
    MuxTiming.validateTracks(track(0, 40_000_000), track(0, 38_000_000))
    rejected(track(0, 40_000_000), track(0, 37_999_999))
}

fun main() {
    muxTrackTests()
    storage351()
    preExport351()
    stageUnderSystemAlias()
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
    vaultAndCookieTests()
    println("Transfer, vault, and export tests passed")
}
