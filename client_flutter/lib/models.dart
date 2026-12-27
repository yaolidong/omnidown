class MediaVariant {
  final String id;
  final String label;
  final String format;
  final String quality;
  final int? width;
  final int? height;
  final int? filesize;
  final bool isAudioOnly;
  final String downloadUrl;

  const MediaVariant({
    required this.id,
    required this.label,
    required this.format,
    required this.quality,
    this.width,
    this.height,
    this.filesize,
    required this.isAudioOnly,
    required this.downloadUrl,
  });

  factory MediaVariant.fromJson(Map<String, dynamic> json) {
    return MediaVariant(
      id: (json['id'] ?? '').toString(),
      label: (json['label'] ?? 'MP4').toString(),
      format: (json['format'] ?? 'mp4').toString(),
      quality: (json['quality'] ?? 'HD').toString(),
      width: json['width'] is int ? json['width'] as int : null,
      height: json['height'] is int ? json['height'] as int : null,
      filesize: json['filesize'] is int ? json['filesize'] as int : null,
      isAudioOnly: json['is_audio_only'] == true,
      downloadUrl: (json['download_url'] ?? '').toString(),
    );
  }
}

class GalleryItem {
  final int index;
  final String previewUrl;
  final String downloadUrl;
  final String? liveVideoUrl;

  const GalleryItem({
    required this.index,
    required this.previewUrl,
    required this.downloadUrl,
    this.liveVideoUrl,
  });

  factory GalleryItem.fromJson(Map<String, dynamic> json) {
    return GalleryItem(
      index: (json['index'] ?? 1) as int,
      previewUrl: (json['preview_url'] ?? '').toString(),
      downloadUrl: (json['download_url'] ?? '').toString(),
      liveVideoUrl: json['live_video_url']?.toString(),
    );
  }
}

class ExtractedMedia {
  final String taskId;
  final String platform;
  final String platformLabel;
  final String sourceUrl;
  final String resolvedUrl;
  final String title;
  final String author;
  final String? authorHandle;
  final String? coverUrl;
  final double? durationSeconds;
  final String mediaKind;
  final List<MediaVariant> variants;
  final List<GalleryItem> gallery;
  final String? audioExtractUrl;
  final String? zipDownloadUrl;
  final String extractorEngine;

  // Client download state
  bool isDownloading = false;
  bool isCompleted = false;
  double progress = 0;
  String statusText = '';
  String? savedPath;

  ExtractedMedia({
    required this.taskId,
    required this.platform,
    required this.platformLabel,
    required this.sourceUrl,
    required this.resolvedUrl,
    required this.title,
    required this.author,
    this.authorHandle,
    this.coverUrl,
    this.durationSeconds,
    required this.mediaKind,
    required this.variants,
    required this.gallery,
    this.audioExtractUrl,
    this.zipDownloadUrl,
    required this.extractorEngine,
  });

  factory ExtractedMedia.fromJson(Map<String, dynamic> json) {
    return ExtractedMedia(
      taskId: (json['task_id'] ?? '').toString(),
      platform: (json['platform'] ?? 'universal').toString(),
      platformLabel: (json['platform_label'] ?? '通用站点').toString(),
      sourceUrl: (json['source_url'] ?? '').toString(),
      resolvedUrl: (json['resolved_url'] ?? '').toString(),
      title: (json['title'] ?? 'Untitled Media').toString(),
      author: (json['author'] ?? 'Unknown').toString(),
      authorHandle: json['author_handle']?.toString(),
      coverUrl: json['cover_url']?.toString(),
      durationSeconds: (json['duration_seconds'] is num)
          ? (json['duration_seconds'] as num).toDouble()
          : null,
      mediaKind: (json['media_kind'] ?? 'video').toString(),
      variants: (json['variants'] as List<dynamic>? ?? [])
          .whereType<Map<String, dynamic>>()
          .map(MediaVariant.fromJson)
          .toList(),
      gallery: (json['gallery'] as List<dynamic>? ?? [])
          .whereType<Map<String, dynamic>>()
          .map(GalleryItem.fromJson)
          .toList(),
      audioExtractUrl: json['audio_extract_url']?.toString(),
      zipDownloadUrl: json['zip_download_url']?.toString(),
      extractorEngine: (json['extractor_engine'] ?? '').toString(),
    );
  }
}

class ExtractErrorItem {
  final String url;
  final String platform;
  final String error;
  final String? hint;

  const ExtractErrorItem({
    required this.url,
    required this.platform,
    required this.error,
    this.hint,
  });

  factory ExtractErrorItem.fromJson(Map<String, dynamic> json) {
    return ExtractErrorItem(
      url: (json['url'] ?? '').toString(),
      platform: (json['platform'] ?? 'universal').toString(),
      error: (json['error'] ?? 'Unknown error').toString(),
      hint: json['hint']?.toString(),
    );
  }
}

class ExtractBatchResult {
  final List<String> detectedUrls;
  final List<ExtractedMedia> items;
  final List<ExtractErrorItem> errors;

  const ExtractBatchResult({
    required this.detectedUrls,
    required this.items,
    required this.errors,
  });
}
