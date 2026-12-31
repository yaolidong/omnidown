package com.omnidown.omnidown_client

/**
 * Pure-JVM timestamp helpers for lossless Android MediaMuxer remuxing.
 * Preserves B-frame out-of-order PTS (so MPEG4Writer emits valid ctts boxes)
 * while keeping audio monotonic and normalizing negative/MPEG-TS base offsets.
 */
internal object MuxTiming {
    /**
     * Computes a common base offset from the earliest sample timestamps across tracks
     * so relative audio/video sync is preserved and timestamps start near 0.
     */
    fun computeBaseOffsetUs(initialTimestampsUs: List<Long>): Long {
        val valid = initialTimestampsUs.filter { it != Long.MIN_VALUE }
        if (valid.isEmpty()) return 0L
        val minPts = valid.min()
        // Shift negative offsets (elst) up to 0, or large MPEG-TS PCR offsets (> 1s) down to 0.
        return if (minPts < 0L || minPts > 1_000_000L) minPts else 0L
    }

    /**
     * Normalizes a video sample PTS WITHOUT monotonic clamping so B-frames
     * (decoded after their reference P-frame but displayed before it) keep true order.
     */
    fun normalizeVideoPts(rawPtsUs: Long, baseOffsetUs: Long, lastExactPtsUs: Long): Long {
        val shifted = (rawPtsUs - baseOffsetUs).coerceAtLeast(0L)
        return if (shifted == lastExactPtsUs) shifted + 1L else shifted
    }

    /** Normalizes an audio sample PTS with strict monotonic non-decreasing guarantee. */
    fun normalizeAudioPts(rawPtsUs: Long, baseOffsetUs: Long, lastAudioPtsUs: Long): Long {
        val shifted = (rawPtsUs - baseOffsetUs).coerceAtLeast(0L)
        return if (shifted <= lastAudioPtsUs) lastAudioPtsUs + 1L else shifted
    }
}
