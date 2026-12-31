package com.omnidown.omnidown_client

import android.media.MediaCodec
import android.media.MediaExtractor
import android.media.MediaFormat
import android.media.MediaMuxer
import java.io.File
import java.nio.ByteBuffer

/**
 * Zero-dependency native Android MediaMuxer for lossless standalone remuxing:
 *  - Bilibili DASH split video (.m4s/.mp4) + audio (.m4s/.m4a) -> .mp4
 *  - Unencrypted HLS concatenated TS/fMP4 stream -> .mp4
 */
internal object NativeMuxer {
    private const val INITIAL_BUFFER_BYTES = 1024 * 1024

    fun muxAudioVideo(videoPath: String, audioPath: String, outputPath: String) {
        val videoFile = File(videoPath)
        val audioFile = File(audioPath)
        val outFile = File(outputPath)
        require(videoFile.isFile && videoFile.length() > 0) { "视频轨文件缺失" }
        require(audioFile.isFile && audioFile.length() > 0) { "音频轨文件缺失" }
        outFile.parentFile?.mkdirs()

        val videoExtractor = MediaExtractor()
        val audioExtractor = MediaExtractor()
        var muxer: MediaMuxer? = null
        var started = false
        try {
            videoExtractor.setDataSource(videoFile.absolutePath)
            audioExtractor.setDataSource(audioFile.absolutePath)

            val vTrack = findTrackIndex(videoExtractor, "video/")
                ?: throw IllegalStateException("未在视频流中找到视频轨道")
            val aTrack = findTrackIndex(audioExtractor, "audio/")
                ?: throw IllegalStateException("未在音频流中找到音频轨道")

            videoExtractor.selectTrack(vTrack)
            audioExtractor.selectTrack(aTrack)

            val vFormat = videoExtractor.getTrackFormat(vTrack)
            val aFormat = audioExtractor.getTrackFormat(aTrack)

            muxer = MediaMuxer(outFile.absolutePath, MediaMuxer.OutputFormat.MUXER_OUTPUT_MPEG_4)
            val outVideoTrack = muxer.addTrack(vFormat)
            val outAudioTrack = muxer.addTrack(aFormat)
            muxer.start()
            started = true

            copySingleTrack(videoExtractor, muxer, outVideoTrack)
            copySingleTrack(audioExtractor, muxer, outAudioTrack)

            muxer.stop()
            started = false
            if (!outFile.isFile || outFile.length() == 0L) {
                throw IllegalStateException("合并后的 MP4 文件为空")
            }
        } catch (e: Exception) {
            runCatching { outFile.delete() }
            throw e
        } finally {
            runCatching { if (started) muxer?.stop() }
            runCatching { muxer?.release() }
            runCatching { videoExtractor.release() }
            runCatching { audioExtractor.release() }
        }
    }

    fun remuxStreamToMp4(inputPath: String, outputPath: String) {
        val inFile = File(inputPath)
        val outFile = File(outputPath)
        require(inFile.isFile && inFile.length() > 0) { "分片输入文件缺失" }
        outFile.parentFile?.mkdirs()

        val extractor = MediaExtractor()
        var muxer: MediaMuxer? = null
        var started = false
        try {
            extractor.setDataSource(inFile.absolutePath)
            muxer = MediaMuxer(outFile.absolutePath, MediaMuxer.OutputFormat.MUXER_OUTPUT_MPEG_4)

            val trackMap = HashMap<Int, Int>()
            val lastPts = HashMap<Int, Long>()
            for (i in 0 until extractor.trackCount) {
                val fmt = extractor.getTrackFormat(i)
                val mime = fmt.getString(MediaFormat.KEY_MIME)?.lowercase() ?: continue
                if (mime.startsWith("video/") || mime.startsWith("audio/")) {
                    val outIdx = runCatching { muxer.addTrack(fmt) }.getOrNull() ?: continue
                    trackMap[i] = outIdx
                    lastPts[i] = -1L
                    extractor.selectTrack(i)
                }
            }
            if (trackMap.isEmpty()) {
                throw IllegalStateException("未在流中识别到可封装的音视频轨道")
            }

            muxer.start()
            started = true

            var buffer = ByteBuffer.allocateDirect(INITIAL_BUFFER_BYTES)
            val info = MediaCodec.BufferInfo()
            while (true) {
                val trackIndex = extractor.sampleTrackIndex
                if (trackIndex < 0) break
                val outTrack = trackMap[trackIndex]
                if (outTrack == null) {
                    extractor.advance()
                    continue
                }
                val expected = extractor.sampleSize
                if (expected > buffer.capacity()) {
                    buffer = ByteBuffer.allocateDirect(expected.toInt() + 65536)
                }
                buffer.clear()
                val read = extractor.readSampleData(buffer, 0)
                if (read < 0) break
                val rawPts = extractor.sampleTime.coerceAtLeast(0L)
                val prev = lastPts[trackIndex] ?: -1L
                val safePts = if (rawPts <= prev) prev + 1L else rawPts
                lastPts[trackIndex] = safePts

                info.offset = 0
                info.size = read
                info.presentationTimeUs = safePts
                info.flags = mapFlags(extractor.sampleFlags)
                muxer.writeSampleData(outTrack, buffer, info)
                extractor.advance()
            }

            muxer.stop()
            started = false
            if (!outFile.isFile || outFile.length() == 0L) {
                throw IllegalStateException("封装后的 MP4 文件为空")
            }
        } catch (e: Exception) {
            runCatching { outFile.delete() }
            throw e
        } finally {
            runCatching { if (started) muxer?.stop() }
            runCatching { muxer?.release() }
            runCatching { extractor.release() }
        }
    }

    private fun findTrackIndex(extractor: MediaExtractor, mimePrefix: String): Int? {
        for (i in 0 until extractor.trackCount) {
            val mime = extractor.getTrackFormat(i).getString(MediaFormat.KEY_MIME)?.lowercase() ?: continue
            if (mime.startsWith(mimePrefix)) return i
        }
        return null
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

    private fun copySingleTrack(extractor: MediaExtractor, muxer: MediaMuxer, outTrack: Int) {
        var buffer = ByteBuffer.allocateDirect(INITIAL_BUFFER_BYTES)
        val info = MediaCodec.BufferInfo()
        var lastPts = -1L
        while (true) {
            val expected = extractor.sampleSize
            if (expected > buffer.capacity()) {
                buffer = ByteBuffer.allocateDirect(expected.toInt() + 65536)
            }
            buffer.clear()
            val read = extractor.readSampleData(buffer, 0)
            if (read < 0) break
            val rawPts = extractor.sampleTime.coerceAtLeast(0L)
            val safePts = if (rawPts <= lastPts) lastPts + 1L else rawPts
            lastPts = safePts

            info.offset = 0
            info.size = read
            info.presentationTimeUs = safePts
            info.flags = mapFlags(extractor.sampleFlags)
            muxer.writeSampleData(outTrack, buffer, info)
            extractor.advance()
        }
    }
}
