package com.omnidown.omnidown_client

import android.media.MediaCodec
import android.media.MediaExtractor
import android.media.MediaFormat
import android.media.MediaMuxer
import android.os.Build
import java.io.File
import java.nio.ByteBuffer
import java.util.concurrent.CancellationException
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.atomic.AtomicBoolean

/**
 * Zero-dependency native Android MediaMuxer for lossless standalone remuxing:
 *  - Bilibili DASH split video (.m4s/.mp4) + audio (.m4s/.m4a) -> interleaved .mp4
 *  - Unencrypted HLS concatenated TS/fMP4 stream -> .mp4
 *
 * Preserves B-frame presentation timestamps (for proper ctts generation), copies
 * video rotation metadata, interleaves audio/video samples, handles API < 28 / -1
 * sampleSize safely, and supports cooperative cancellation by opId.
 */
internal object NativeMuxer {
    private const val INITIAL_BUFFER_BYTES = 1024 * 1024
    private const val MAX_BUFFER_BYTES = 16 * 1024 * 1024
    private val activeOps = ConcurrentHashMap<String, AtomicBoolean>()

    fun prepareOp(opId: String?) {
        if (!opId.isNullOrBlank()) {
            activeOps.putIfAbsent(opId, AtomicBoolean(false))
        }
    }

    fun clearOp(opId: String?) {
        unregisterOp(opId)
    }

    fun cancel(opId: String?) {
        if (opId.isNullOrBlank()) return
        activeOps[opId]?.set(true)
    }

    private fun registerOp(opId: String?): AtomicBoolean {
        if (opId.isNullOrBlank()) return AtomicBoolean(false)
        return activeOps.computeIfAbsent(opId) { AtomicBoolean(false) }
    }

    private fun unregisterOp(opId: String?) {
        if (!opId.isNullOrBlank()) {
            activeOps.remove(opId)
        }
    }

    private fun checkCancelled(flag: AtomicBoolean) {
        if (flag.get() || Thread.currentThread().isInterrupted) {
            throw CancellationException("已取消本机音视频合并")
        }
    }

    fun muxAudioVideo(
        videoPath: String,
        audioPath: String,
        outputPath: String,
        opId: String? = null
    ) {
        val cancelFlag = registerOp(opId)
        val outFile = File(outputPath)
        val videoExtractor = MediaExtractor()
        val audioExtractor = MediaExtractor()
        var muxer: MediaMuxer? = null
        var started = false
        try {
            val videoFile = File(videoPath)
            val audioFile = File(audioPath)
            require(videoFile.isFile && videoFile.length() > 0) { "视频轨文件缺失" }
            require(audioFile.isFile && audioFile.length() > 0) { "音频轨文件缺失" }
            outFile.parentFile?.mkdirs()
            checkCancelled(cancelFlag)
            videoExtractor.setDataSource(videoFile.absolutePath)
            audioExtractor.setDataSource(audioFile.absolutePath)

            val vTrack = findBestTrackIndex(videoExtractor, "video/")
                ?: throw IllegalStateException("未在视频流中找到视频轨道")
            val aTrack = findBestTrackIndex(audioExtractor, "audio/")
                ?: throw IllegalStateException("未在音频流中找到音频轨道")

            videoExtractor.selectTrack(vTrack)
            audioExtractor.selectTrack(aTrack)

            val vFormat = videoExtractor.getTrackFormat(vTrack)
            val aFormat = audioExtractor.getTrackFormat(aTrack)

            muxer = MediaMuxer(outFile.absolutePath, MediaMuxer.OutputFormat.MUXER_OUTPUT_MPEG_4)
            applyOrientationHint(muxer, vFormat)
            val outVideoTrack = muxer.addTrack(vFormat)
            val outAudioTrack = muxer.addTrack(aFormat)
            muxer.start()
            started = true

            // Compute unified base offset so relative A/V sync is preserved without negative PTS.
            val vFirst = if (videoExtractor.sampleTrackIndex >= 0) videoExtractor.sampleTime else Long.MIN_VALUE
            val aFirst = if (audioExtractor.sampleTrackIndex >= 0) audioExtractor.sampleTime else Long.MIN_VALUE
            val baseOffsetUs = MuxTiming.computeBaseOffsetUs(listOf(vFirst, aFirst))

            var vBuf = ByteBuffer.allocateDirect(INITIAL_BUFFER_BYTES)
            var aBuf = ByteBuffer.allocateDirect(INITIAL_BUFFER_BYTES)
            val info = MediaCodec.BufferInfo()
            var lastVideoExactPts = Long.MIN_VALUE
            var lastAudioPts = -1L
            val video = MuxTiming.WrittenTrack()
            val audio = MuxTiming.WrittenTrack()
            var videoDone = false
            var audioDone = false

            // Write video & audio samples interleaved in timestamp order for smooth streaming playback.
            while (true) {
                checkCancelled(cancelFlag)
                val hasVideo = !videoDone && videoExtractor.sampleTrackIndex >= 0
                val hasAudio = !audioDone && audioExtractor.sampleTrackIndex >= 0
                if (!hasVideo && !hasAudio) break

                val pickVideo = when {
                    hasVideo && !hasAudio -> true
                    !hasVideo && hasAudio -> false
                    else -> videoExtractor.sampleTime <= audioExtractor.sampleTime
                }

                if (pickVideo) {
                    val (buf, read) = readSampleSafe(videoExtractor, vBuf)
                    vBuf = buf
                    if (read <= 0) {
                        if (!videoExtractor.advance()) videoDone = true
                        continue
                    }
                    val pts = MuxTiming.normalizeVideoPts(
                        videoExtractor.sampleTime,
                        baseOffsetUs,
                        lastVideoExactPts
                    )
                    lastVideoExactPts = pts
                    info.offset = 0
                    info.size = read
                    info.presentationTimeUs = pts
                    info.flags = mapFlags(videoExtractor.sampleFlags)
                    muxer.writeSampleData(outVideoTrack, vBuf, info)
                    video.record(pts)
                    if (!videoExtractor.advance()) videoDone = true
                } else {
                    val (buf, read) = readSampleSafe(audioExtractor, aBuf)
                    aBuf = buf
                    if (read <= 0) {
                        if (!audioExtractor.advance()) audioDone = true
                        continue
                    }
                    val pts = MuxTiming.normalizeAudioPts(
                        audioExtractor.sampleTime,
                        baseOffsetUs,
                        lastAudioPts
                    )
                    lastAudioPts = pts
                    info.offset = 0
                    info.size = read
                    info.presentationTimeUs = pts
                    info.flags = mapFlags(audioExtractor.sampleFlags)
                    muxer.writeSampleData(outAudioTrack, aBuf, info)
                    audio.record(pts)
                    if (!audioExtractor.advance()) audioDone = true
                }
            }

            checkCancelled(cancelFlag)
            MuxTiming.validateTracks(video, audio)
            muxer.stop()
            started = false
            checkCancelled(cancelFlag)
            if (!outFile.isFile || outFile.length() == 0L) {
                throw IllegalStateException("合并后的 MP4 文件为空")
            }
        } catch (e: Exception) {
            runCatching { outFile.delete() }
            throw e
        } finally {
            unregisterOp(opId)
            runCatching { if (started) muxer?.stop() }
            runCatching { muxer?.release() }
            runCatching { videoExtractor.release() }
            runCatching { audioExtractor.release() }
        }
    }

    fun remuxStreamToMp4(inputPath: String, outputPath: String, opId: String? = null) {
        val cancelFlag = registerOp(opId)
        val outFile = File(outputPath)
        val extractor = MediaExtractor()
        var muxer: MediaMuxer? = null
        var started = false
        try {
            val inFile = File(inputPath)
            require(inFile.isFile && inFile.length() > 0) { "分片输入文件缺失" }
            outFile.parentFile?.mkdirs()
            checkCancelled(cancelFlag)
            extractor.setDataSource(inFile.absolutePath)
            muxer = MediaMuxer(outFile.absolutePath, MediaMuxer.OutputFormat.MUXER_OUTPUT_MPEG_4)

            val videoIn = findBestTrackIndex(extractor, "video/")
            val audioIn = findBestTrackIndex(extractor, "audio/")
            if (videoIn == null && audioIn == null) {
                throw IllegalStateException("未在流中识别到可封装的音视频轨道")
            }

            val video = videoIn?.let { MuxTiming.WrittenTrack() }
            val audio = audioIn?.let { MuxTiming.WrittenTrack() }
            val trackMap = HashMap<Int, Int>()
            if (videoIn != null) {
                val vFmt = extractor.getTrackFormat(videoIn)
                applyOrientationHint(muxer, vFmt)
                trackMap[videoIn] = muxer.addTrack(vFmt)
                extractor.selectTrack(videoIn)
            }
            if (audioIn != null) {
                val aFmt = extractor.getTrackFormat(audioIn)
                // Never silently drop an existing audio track to produce a mute MP4.
                trackMap[audioIn] = muxer.addTrack(aFmt)
                extractor.selectTrack(audioIn)
            }

            muxer.start()
            started = true

            // Probe initial PTS across all selected tracks (including early B-frames and
            // earlier audio packets) using an independent extractor so the primary extractor
            // never needs an unreliable seekTo(0) on MPEG-TS streams.
            val baseOffsetUs = probeInitialBaseOffsetUs(
                inFile.absolutePath,
                trackMap.keys
            )

            var buffer = ByteBuffer.allocateDirect(INITIAL_BUFFER_BYTES)
            val info = MediaCodec.BufferInfo()
            var lastVideoExactPts = Long.MIN_VALUE
            var lastAudioPts = -1L

            while (true) {
                checkCancelled(cancelFlag)
                val trackIndex = extractor.sampleTrackIndex
                if (trackIndex < 0) break
                val outTrack = trackMap[trackIndex]
                if (outTrack == null) {
                    if (!extractor.advance()) break
                    continue
                }
                val (nextBuf, read) = readSampleSafe(extractor, buffer)
                buffer = nextBuf
                if (read < 0) break
                if (read == 0) {
                    if (!extractor.advance()) break
                    continue
                }

                val pts = if (trackIndex == videoIn) {
                    val p = MuxTiming.normalizeVideoPts(
                        extractor.sampleTime,
                        baseOffsetUs,
                        lastVideoExactPts
                    )
                    lastVideoExactPts = p
                    p
                } else {
                    val p = MuxTiming.normalizeAudioPts(
                        extractor.sampleTime,
                        baseOffsetUs,
                        lastAudioPts
                    )
                    lastAudioPts = p
                    p
                }

                info.offset = 0
                info.size = read
                info.presentationTimeUs = pts
                info.flags = mapFlags(extractor.sampleFlags)
                muxer.writeSampleData(outTrack, buffer, info)
                if (trackIndex == videoIn) video?.record(pts) else audio?.record(pts)
                if (!extractor.advance()) break
            }

            checkCancelled(cancelFlag)
            MuxTiming.validateTracks(video, audio)
            muxer.stop()
            started = false
            checkCancelled(cancelFlag)
            if (!outFile.isFile || outFile.length() == 0L) {
                throw IllegalStateException("封装后的 MP4 文件为空")
            }
        } catch (e: Exception) {
            runCatching { outFile.delete() }
            throw e
        } finally {
            unregisterOp(opId)
            runCatching { if (started) muxer?.stop() }
            runCatching { muxer?.release() }
            runCatching { extractor.release() }
        }
    }

    private fun probeInitialBaseOffsetUs(path: String, selectedTracks: Set<Int>): Long {
        val probe = MediaExtractor()
        return try {
            probe.setDataSource(path)
            for (t in selectedTracks) {
                probe.selectTrack(t)
            }
            val ptsList = mutableListOf<Long>()
            val seenTracks = HashSet<Int>()
            var scanned = 0
            while (scanned < 32 && (seenTracks.size < selectedTracks.size || scanned < 8)) {
                val ti = probe.sampleTrackIndex
                if (ti < 0) break
                if (selectedTracks.contains(ti)) {
                    val st = probe.sampleTime
                    // MediaExtractor returns -1L when no sample is available; preserve valid negative elst PTS.
                    if (st != -1L) {
                        ptsList.add(st)
                        seenTracks.add(ti)
                    }
                }
                scanned++
                if (!probe.advance()) break
            }
            MuxTiming.computeBaseOffsetUs(ptsList)
        } catch (_: Exception) {
            0L
        } finally {
            runCatching { probe.release() }
        }
    }

    private fun applyOrientationHint(muxer: MediaMuxer, format: MediaFormat) {
        if (format.containsKey(MediaFormat.KEY_ROTATION)) {
            val deg = runCatching { format.getInteger(MediaFormat.KEY_ROTATION) }.getOrNull()
            if (deg != null && deg in setOf(0, 90, 180, 270)) {
                runCatching { muxer.setOrientationHint(deg) }
            }
        }
    }

    private fun findBestTrackIndex(extractor: MediaExtractor, mimePrefix: String): Int? {
        var fallback: Int? = null
        for (i in 0 until extractor.trackCount) {
            val fmt = extractor.getTrackFormat(i)
            val mime = fmt.getString(MediaFormat.KEY_MIME)?.lowercase() ?: continue
            if (!mime.startsWith(mimePrefix)) continue
            if (mimePrefix == "video/") {
                // Skip still-image cover art streams when a real video stream exists.
                if (mime == "video/mjpeg" || mime.contains("jpeg") || mime.contains("png")) {
                    fallback = fallback ?: i
                    continue
                }
            }
            return i
        }
        return fallback
    }

    private fun readSampleSafe(
        extractor: MediaExtractor,
        current: ByteBuffer
    ): Pair<ByteBuffer, Int> {
        var buf = current
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.P) {
            val expected = extractor.sampleSize
            if (expected > buf.capacity()) {
                if (expected > MAX_BUFFER_BYTES) {
                    throw IllegalStateException("单帧体积超出安全上限（$expected bytes）")
                }
                val newCap = (expected.toInt() + 65536).coerceAtMost(MAX_BUFFER_BYTES)
                buf = ByteBuffer.allocateDirect(newCap)
            }
        }
        while (true) {
            buf.clear()
            try {
                val read = extractor.readSampleData(buf, 0)
                return buf to read
            } catch (e: IllegalArgumentException) {
                // On MPEG-TS or API < 28, sampleSize can be -1; grow buffer on demand.
                val nextCap = (buf.capacity() * 2).coerceAtMost(MAX_BUFFER_BYTES)
                if (nextCap <= buf.capacity()) throw e
                buf = ByteBuffer.allocateDirect(nextCap)
            }
        }
    }

    private fun mapFlags(extractorFlags: Int): Int {
        var flags = 0
        if ((extractorFlags and MediaExtractor.SAMPLE_FLAG_SYNC) != 0) {
            flags = flags or MediaCodec.BUFFER_FLAG_KEY_FRAME
        }
        if ((extractorFlags and MediaExtractor.SAMPLE_FLAG_PARTIAL_FRAME) != 0) {
            flags = flags or MediaCodec.BUFFER_FLAG_PARTIAL_FRAME
        }
        return flags
    }
}
