class MediaVariant {
  final String id;
  final String label;
  final String format;
  final String quality;
  final int? width;
  final int? height;
  final int? filesize;
  final String? vcodec;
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
    this.vcodec,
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
      vcodec: json['vcodec']?.toString(),
      isAudioOnly: json['is_audio_only'] == true,
      downloadUrl: (json['download_url'] ?? '').toString(),
    );
  }

  Map<String, dynamic> toJson() => {
        'id': id,
        'label': label,
        'format': format,
        'quality': quality,
        'width': width,
        'height': height,
        'filesize': filesize,
        'vcodec': vcodec,
        'is_audio_only': isAudioOnly,
        'download_url': downloadUrl,
      };
}

class SubtitleTrack {
  final String lang;
  final String label;
  final String ext;
  final bool isAuto;
  final String downloadUrl;

  const SubtitleTrack({
    required this.lang,
    required this.label,
    required this.ext,
    required this.isAuto,
    required this.downloadUrl,
  });

  factory SubtitleTrack.fromJson(Map<String, dynamic> json) {
    return SubtitleTrack(
      lang: (json['lang'] ?? 'und').toString(),
      label: (json['label'] ?? 'SRT').toString(),
      ext: (json['ext'] ?? 'srt').toString(),
      isAuto: json['is_auto'] == true,
      downloadUrl: (json['download_url'] ?? '').toString(),
    );
  }

  Map<String, dynamic> toJson() => {
        'lang': lang,
        'label': label,
        'ext': ext,
        'is_auto': isAuto,
        'download_url': downloadUrl,
      };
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

  Map<String, dynamic> toJson() => {
        'index': index,
        'preview_url': previewUrl,
        'download_url': downloadUrl,
        'live_video_url': liveVideoUrl,
      };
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
  final List<SubtitleTrack> subtitles;
  final List<GalleryItem> gallery;
  final String? audioExtractUrl;
  final String? zipDownloadUrl;
  final String extractorEngine;

  // Client download lifecycle state
  bool isDownloading = false;
  bool isPaused = false;
  bool isQueued = false;
  bool isCompleted = false;
  double progress = 0;
  String statusText = '';
  String? savedPath;
  String? activeDownloadUrl;
  String? activeSuffix;
  String? activeQuality;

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
    required this.subtitles,
    required this.gallery,
    this.audioExtractUrl,
    this.zipDownloadUrl,
    required this.extractorEngine,
    this.isCompleted = false,
    this.savedPath,
    this.statusText = '',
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
      subtitles: (json['subtitles'] as List<dynamic>? ?? [])
          .whereType<Map<String, dynamic>>()
          .map(SubtitleTrack.fromJson)
          .toList(),
      gallery: (json['gallery'] as List<dynamic>? ?? [])
          .whereType<Map<String, dynamic>>()
          .map(GalleryItem.fromJson)
          .toList(),
      audioExtractUrl: json['audio_extract_url']?.toString(),
      zipDownloadUrl: json['zip_download_url']?.toString(),
      extractorEngine: (json['extractor_engine'] ?? '').toString(),
      isCompleted: json['is_completed'] == true,
      savedPath: json['saved_path']?.toString(),
      statusText: (json['status_text'] ?? '').toString(),
    );
  }

  Map<String, dynamic> toJson() => {
        'task_id': taskId,
        'platform': platform,
        'platform_label': platformLabel,
        'source_url': sourceUrl,
        'resolved_url': resolvedUrl,
        'title': title,
        'author': author,
        'author_handle': authorHandle,
        'cover_url': coverUrl,
        'duration_seconds': durationSeconds,
        'media_kind': mediaKind,
        'variants': variants.map((v) => v.toJson()).toList(),
        'subtitles': subtitles.map((s) => s.toJson()).toList(),
        'gallery': gallery.map((g) => g.toJson()).toList(),
        'audio_extract_url': audioExtractUrl,
        'zip_download_url': zipDownloadUrl,
        'extractor_engine': extractorEngine,
        'is_completed': isCompleted,
        'saved_path': savedPath,
        'status_text': isCompleted ? statusText : '',
      };
}

class PlaylistEntryItem {
  final int index;
  final String id;
  final String title;
  final String url;
  final double? durationSeconds;
  bool selected;

  PlaylistEntryItem({
    required this.index,
    required this.id,
    required this.title,
    required this.url,
    this.durationSeconds,
    this.selected = true,
  });

  factory PlaylistEntryItem.fromJson(Map<String, dynamic> json) {
    return PlaylistEntryItem(
      index: (json['index'] ?? 1) as int,
      id: (json['id'] ?? '').toString(),
      title: (json['title'] ?? '').toString(),
      url: (json['url'] ?? '').toString(),
      durationSeconds: (json['duration_seconds'] is num)
          ? (json['duration_seconds'] as num).toDouble()
          : null,
    );
  }
}

class PlaylistInspectResult {
  final bool isPlaylist;
  final String playlistTitle;
  final String? uploader;
  final int totalCount;
  final List<PlaylistEntryItem> entries;

  const PlaylistInspectResult({
    required this.isPlaylist,
    required this.playlistTitle,
    this.uploader,
    required this.totalCount,
    required this.entries,
  });

  factory PlaylistInspectResult.fromJson(Map<String, dynamic> json) {
    return PlaylistInspectResult(
      isPlaylist: json['is_playlist'] == true,
      playlistTitle: (json['playlist_title'] ?? '播放列表').toString(),
      uploader: json['uploader']?.toString(),
      totalCount: (json['total_count'] ?? 0) as int,
      entries: (json['entries'] as List<dynamic>? ?? [])
          .whereType<Map<String, dynamic>>()
          .map(PlaylistEntryItem.fromJson)
          .toList(),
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
