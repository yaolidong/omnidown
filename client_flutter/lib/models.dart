import 'dart:convert';
import 'dart:math' as math;

import 'package:crypto/crypto.dart';

String _newQueueId() {
  final random = math.Random.secure();
  return List.generate(
    16,
    (_) => random.nextInt(256).toRadixString(16).padLeft(2, '0'),
  ).join();
}

class MediaVariant {
  final String? memberId;
  final String id;
  final String label;
  final String format;
  final String quality;
  final int? width;
  final int? height;
  final int? filesize;
  final String? vcodec;
  final String? audioId;

  String? get outputAudioId {
    if (audioId != null) return audioId;
    final path = Uri.tryParse(dashAudioUrl ?? '')?.path;
    if (path == null || path.isEmpty) return null;
    return 'dash:${sha256.convert(utf8.encode(path))}';
  }
  final bool isAudioOnly;
  final bool isGifSource;
  final String downloadUrl;
  final String? dashAudioUrl;
  final bool isHls;

  const MediaVariant({
    this.memberId,
    required this.id,
    required this.label,
    required this.format,
    required this.quality,
    this.width,
    this.height,
    this.filesize,
    this.vcodec,
    this.audioId,
    required this.isAudioOnly,
    this.isGifSource = false,
    required this.downloadUrl,
    this.dashAudioUrl,
    this.isHls = false,
  });

  factory MediaVariant.fromJson(Map<String, dynamic> json) {
    return MediaVariant(
      memberId: json['member_id'] as String?,
      id: (json['id'] ?? '').toString(),
      label: (json['label'] ?? 'MP4').toString(),
      format: (json['format'] ?? 'mp4').toString(),
      // Legacy HD/SD choices sometimes carry the quality only in the ID.
      quality: (json['quality'] ?? (json['id'] == 'sd' ? 'SD' : 'HD')).toString(),
      width: json['width'] is int ? json['width'] as int : null,
      height: json['height'] is int ? json['height'] as int : null,
      filesize: json['filesize'] is int ? json['filesize'] as int : null,
      vcodec: json['vcodec']?.toString(),
      audioId: json['audio_id'] as String?,
      isAudioOnly: json['is_audio_only'] == true,
      isGifSource: json['is_gif_source'] == true,
      downloadUrl: (json['download_url'] ?? '').toString(),
      dashAudioUrl: json['dash_audio_url'] as String?,
      isHls: json['is_hls'] == true,
    );
  }

  Map<String, dynamic> toJson() => {
    'member_id': memberId,
    'id': id,
    'label': label,
    'format': format,
    'quality': quality,
    'width': width,
    'height': height,
    'filesize': filesize,
    'vcodec': vcodec,
    if (audioId != null) 'audio_id': audioId,
    'is_audio_only': isAudioOnly,
    'is_gif_source': isGifSource,
    'download_url': downloadUrl,
    if (dashAudioUrl != null) 'dash_audio_url': dashAudioUrl,
    if (isHls) 'is_hls': true,
  };
}

class SubtitleTrack {
  final String lang;
  final String label;
  final String ext;
  final bool isAuto;
  final String? token;
  final String downloadUrl;

  const SubtitleTrack({
    required this.lang,
    required this.label,
    required this.ext,
    required this.isAuto,
    this.token,
    required this.downloadUrl,
  });

  factory SubtitleTrack.fromJson(Map<String, dynamic> json) {
    return SubtitleTrack(
      lang: (json['lang'] ?? 'und').toString(),
      label: (json['label'] ?? 'SRT').toString(),
      ext: (json['ext'] ?? 'srt').toString(),
      isAuto: json['is_auto'] == true,
      token: json['token']?.toString(),
      downloadUrl: (json['download_url'] ?? '').toString(),
    );
  }

  Map<String, dynamic> toJson() => {
    'lang': lang,
    'label': label,
    'ext': ext,
    'is_auto': isAuto,
    'token': token,
    'download_url': downloadUrl,
  };
}

class ChapterItem {
  final String title;
  final double startSeconds;
  final double endSeconds;

  const ChapterItem({
    required this.title,
    required this.startSeconds,
    required this.endSeconds,
  });

  factory ChapterItem.fromJson(Map<String, dynamic> json) {
    return ChapterItem(
      title: (json['title'] ?? '章节').toString(),
      startSeconds: (json['start_seconds'] as num?)?.toDouble() ?? 0.0,
      endSeconds: (json['end_seconds'] as num?)?.toDouble() ?? 0.0,
    );
  }

  Map<String, dynamic> toJson() => {
    'title': title,
    'start_seconds': startSeconds,
    'end_seconds': endSeconds,
  };
}

class SponsorSegment {
  final String category;
  final double startSeconds;
  final double endSeconds;

  const SponsorSegment({
    required this.category,
    required this.startSeconds,
    required this.endSeconds,
  });

  factory SponsorSegment.fromJson(Map<String, dynamic> json) {
    return SponsorSegment(
      category: (json['category'] ?? 'sponsor').toString(),
      startSeconds: (json['start_seconds'] as num?)?.toDouble() ?? 0.0,
      endSeconds: (json['end_seconds'] as num?)?.toDouble() ?? 0.0,
    );
  }

  Map<String, dynamic> toJson() => {
    'category': category,
    'start_seconds': startSeconds,
    'end_seconds': endSeconds,
  };
}

class GalleryItem {
  final String? memberId;

  // Direct extraction has stable CDN paths rather than server-side member IDs.
  String? get identity {
    if (memberId?.isNotEmpty == true) return memberId;
    final photo = Uri.tryParse(downloadUrl);
    final live = liveVideoUrl == null ? null : Uri.tryParse(liveVideoUrl!);
    if (photo == null ||
        !photo.hasAuthority ||
        photo.path.isEmpty ||
        (live != null && (!live.hasAuthority || live.path.isEmpty))) {
      return null;
    }
    return sha256
        .convert(
          utf8.encode(
            jsonEncode([photo.host, photo.path, live?.host, live?.path]),
          ),
        )
        .toString();
  }

  final int index;
  final String previewUrl;
  final String downloadUrl;
  final String? liveVideoUrl;

  const GalleryItem({
    this.memberId,
    required this.index,
    required this.previewUrl,
    required this.downloadUrl,
    this.liveVideoUrl,
  });

  factory GalleryItem.fromJson(Map<String, dynamic> json) {
    return GalleryItem(
      memberId: json['member_id'] as String?,
      index: (json['index'] ?? 1) as int,
      previewUrl: (json['preview_url'] ?? '').toString(),
      downloadUrl: (json['download_url'] ?? '').toString(),
      liveVideoUrl: json['live_video_url']?.toString(),
    );
  }

  Map<String, dynamic> toJson() => {
    'member_id': memberId,
    'index': index,
    'preview_url': previewUrl,
    'download_url': downloadUrl,
    'live_video_url': liveVideoUrl,
  };
}

typedef DownloadChoice = ({
  int index,
  String label,
  String url,
  String suffix,
  String quality,
  bool isVideo,
});

class ExtractedMedia {
  final String taskId;
  // A site can give a repeated extraction the same task ID.
  String queueId = _newQueueId();
  final String platform;
  final String platformLabel;
  final String sourceUrl;
  final String resolvedUrl;

  // Keep the live share link available to the extractor, but persist only
  // the note identity. Media URLs and other platforms have different rules.
  static String _historyPage(String raw) {
    try {
      final uri = Uri.parse(raw);
      if (!const {'http', 'https'}.contains(uri.scheme) ||
          !const ['xiaohongshu.com', 'rednote.com', 'xhslink.com', 'xhslink.cn']
              .any((d) => uri.host == d || uri.host.endsWith('.$d'))) {
        return raw;
      }
      var id = RegExp(r'^/(?:explore|discovery/item|item|user/profile/[^/]+)/([^/]+)/?$')
          .firstMatch(uri.path)?.group(1);
      if (RegExp(r'^/user/profile/[^/]+/?$').hasMatch(uri.path)) {
        final fields = uri.queryParametersAll;
        id = [...?fields['noteId'], ...?fields['note_id']].singleOrNull;
      }
      if (id != null && RegExp(r'^[a-fA-F0-9]{16,32}$').hasMatch(id)) {
        return 'https://www.xiaohongshu.com/explore/${id.toLowerCase()}';
      }
      return '${uri.origin}${uri.path}';
    } on FormatException {
      return raw.toLowerCase().contains('xsec_token') ? '' : raw;
    }
  }

  late final String historySourceUrl = _historyPage(sourceUrl);
  late final String _historyResolvedUrl = _historyPage(resolvedUrl);

  final String title;
  final String author;
  final String? authorHandle;
  String? coverUrl;
  final double? durationSeconds;
  final String mediaKind;
  List<MediaVariant> variants;
  List<SubtitleTrack> subtitles;
  final List<ChapterItem> chapters;
  final List<SponsorSegment> sponsorSegments;
  List<GalleryItem> gallery;
  String? audioExtractUrl;
  String? gifConvertUrl;
  String? zipDownloadUrl;
  String? danmakuUrl;
  bool alreadyDownloaded;
  final Set<String> archivedOutputs = {};
  String extractorEngine;
  // Parsing owns the URLs. A later download attempt cannot establish their origin.
  String? parsedService;

  bool get isDirectCard => parsedService == null && extractorEngine.startsWith('offline_');

  bool matchesService(String base) {
    if (isDirectCard) {
      // Legacy direct cards must never resolve relative tokens against a new server.
      return <String?>[
        coverUrl, audioExtractUrl, gifConvertUrl, zipDownloadUrl, danmakuUrl,
        ...variants.map((v) => v.downloadUrl),
        ...variants.map((v) => v.dashAudioUrl),
        ...subtitles.map((s) => s.downloadUrl),
        for (final g in gallery) ...[g.previewUrl, g.downloadUrl, g.liveVideoUrl],
      ].whereType<String>().where((url) => url.isNotEmpty).every((url) {
        final uri = Uri.tryParse(url);
        return uri != null && ['http', 'https'].contains(uri.scheme) && uri.host.isNotEmpty;
      });
    }
    String clean(String value) => value.trim().replaceFirst(RegExp(r'/+$'), '');
    return clean(base).isNotEmpty && clean(base) == clean(parsedService ?? '');
  }
  Map<String, String>? directHeaders;

  // Client download lifecycle state
  bool isDownloading = false;
  bool isPaused = false;
  bool isQueued = false;
  bool isCompleted = false;
  double progress = 0;
  String statusText = '';
  String? savedPath;
  String? activeDownloadUrl;
  bool activeIsVideo = true;
  bool activeForceH264 = false;
  bool isFailed = false;
  bool cancelPending = false;
  bool lastPauseResumable = true;
  final Map<String, String> _delivered = {};

  bool canResumeOn(String currentBase) {
    if (activeDownloadUrl == null || activeSuffix == null) return false;
    String clean(String value) => value.trim().replaceFirst(RegExp(r'/+$'), '');
    if (activeService != null && clean(activeService!) != clean(currentBase)) {
      return false;
    }
    return matchesService(currentBase);
  }
  String? jobId;
  String? requestId;
  String? activeRelativePath;
  String? activeService;
  int? selectedIndex;
  bool savingGallery = false;
  int galleryCursor = 0;
  String? pendingExport;
  bool get hasPendingWork =>
      isPaused ||
      isDownloading ||
      isQueued ||
      isFailed ||
      pendingExport != null;
  String? activeSuffix;
  String? activeQuality;
  Map<String, dynamic>? activeJobPayload;

  String get transferKey =>
      savingGallery ? '$queueId/album/$galleryCursor' : queueId;

  List<DownloadChoice> get albumOutputs => [
    for (final g in gallery) ...[
      (
        index: g.index,
        label: '图片',
        url: g.downloadUrl,
        suffix: '_${g.index.toString().padLeft(2, '0')}.jpg',
        quality: 'IMG${g.index}',
        isVideo: false,
      ),
      if (g.liveVideoUrl?.isNotEmpty == true)
        (
          index: g.index,
          label: '实况',
          url: g.liveVideoUrl!,
          suffix: '_live_${g.index.toString().padLeft(2, '0')}.mp4',
          quality: 'LIVE${g.index}',
          isVideo: true,
        ),
    ],
  ];

  // Multiple DASH renditions can share one video URL. Always use the same
  // choice when fetching, refreshing and recording delivery after a restart.
  MediaVariant? variantForUrl(String url) {
    final selected = selectedIndex;
    if (selected != null && selected >= 0 && selected < variants.length) {
      final choice = variants[selected];
      if (choice.downloadUrl == url) return choice;
    }
    return variants.where((v) => v.downloadUrl == url).firstOrNull;
  }

  // Validate the entire replacement before dropping expired URLs and job IDs.
  bool refreshOutput(ExtractedMedia fresh) {
    final old = activeDownloadUrl;
    if (old == null ||
        old.isEmpty ||
        sourceUrl != fresh.sourceUrl ||
        platform != fresh.platform ||
        mediaKind != fresh.mediaKind) {
      return false;
    }
    // Never mix a previously saved part of an album with a changed collection.
    if (gallery.isNotEmpty || fresh.gallery.isNotEmpty) {
      if (gallery.length != fresh.gallery.length) return false;
      for (var i = 0; i < gallery.length; i++) {
        final identity = gallery[i].identity;
        if (identity == null ||
            identity != fresh.gallery[i].identity ||
            gallery[i].index != fresh.gallery[i].index ||
            (gallery[i].liveVideoUrl == null) !=
                (fresh.gallery[i].liveVideoUrl == null)) {
          return false;
        }
      }
    }
    final members = _requiredMembers;
    final nextMembers = fresh._requiredMembers;
    if (members.length != nextMembers.length ||
        !members.containsAll(nextMembers)) {
      return false;
    }
    MediaVariant? variant(MediaVariant v) {
      final matches = fresh.variants.where(
        (n) =>
            n.memberId == v.memberId &&
            n.format == v.format &&
            n.quality == v.quality &&
            n.isAudioOnly == v.isAudioOnly &&
            n.height == v.height &&
            n.width == v.width &&
            n.outputAudioId == v.outputAudioId &&
            n.vcodec == v.vcodec,
      );
      final exact = matches.where((n) => n.id == v.id);
      // Numeric clip positions are not an identity. Never substitute a matching quality.
      return exact.singleOrNull ??
          (v.memberId != null ? matches.singleOrNull : null);
    }

    SubtitleTrack? subtitle(SubtitleTrack v) => fresh.subtitles
        .where(
          (n) => n.lang == v.lang && n.ext == v.ext && n.isAuto == v.isAuto,
        )
        .singleOrNull;
    final video = variantForUrl(old);
    final sub = subtitles.where((s) => s.downloadUrl == old).firstOrNull;
    String? url;
    if (old == zipDownloadUrl) {
      url = fresh.zipDownloadUrl;
    } else if (old == audioExtractUrl) {
      url = fresh.audioExtractUrl;
    } else if (old == gifConvertUrl) {
      url = fresh.gifConvertUrl;
    } else if (sub != null) {
      url = subtitle(sub)?.downloadUrl;
    } else if (video != null && !savingGallery) {
      url = variant(video)?.downloadUrl;
    } else {
      final before = albumOutputs;
      final after = fresh.albumOutputs;
      if (before.length != after.length) return false;
      for (var i = 0; i < before.length; i++) {
        if (before[i].quality != after[i].quality) return false;
        if (before[i].url == old && (!savingGallery || i == galleryCursor)) {
          url = after[i].url;
        }
      }
    }
    if (url == null || url.isEmpty) return false;
    if (activeForceH264 && (fresh.extractorEngine.startsWith('offline_') ||
        !isConversionStream(url, activeService ?? ''))) {
      return false;
    }
    final job = activeJobPayload;
    if (job != null) {
      final token = Uri.tryParse(url)?.queryParameters['token'];
      if (token == null || token.isEmpty) return false;
      String? replacement;
      if (job['subtitle_token'] != null) {
        final track = subtitles
            .where((s) => s.token == job['subtitle_token'])
            .singleOrNull;
        if (track == null || (replacement = subtitle(track)?.token) == null) {
          return false;
        }
      }
      activeJobPayload = {
        ...job,
        'token': token,
        'subtitle_token': ?replacement,
      };
    }
    final selected = selectedIndex;
    if (selected != null && selected >= 0) {
      final match = selected < variants.length
          ? variant(variants[selected])
          : null;
      selectedIndex = match == null ? null : fresh.variants.indexOf(match);
    }
    _clipCount = math.max(_clipCount, fresh._clipCount);
    extractorEngine = fresh.extractorEngine;
    parsedService = fresh.extractorEngine.startsWith('offline_') ? null : activeService;
    variants = fresh.variants;
    subtitles = fresh.subtitles;
    gallery = fresh.gallery;
    audioExtractUrl = fresh.audioExtractUrl;
    gifConvertUrl = fresh.gifConvertUrl;
    zipDownloadUrl = fresh.zipDownloadUrl;
    danmakuUrl = fresh.danmakuUrl;
    directHeaders = fresh.directHeaders;
    coverUrl = fresh.coverUrl;
    activeDownloadUrl = url;
    jobId = requestId = null;
    return true;
  }

  bool get canClearHistory => isCompleted && !hasPendingWork;

  String _member(MediaVariant v) {
    if (v.memberId?.isNotEmpty == true) return 'media:${v.memberId}';
    if (platform == 'twitter_x' &&
        (v.id.startsWith('off_x_') || v.id.startsWith('x_vx_'))) {
      return 'media:${v.id}';
    }
    return 'media:main';
  }

  int _clipCount = 0;

  bool get _ambiguousMembers {
    if (mediaKind == 'gallery') return false;
    final primary = variants.where((v) => mediaKind == 'audio' || !v.isAudioOnly);
    if (_clipCount > primary.map(_member).toSet().length) return true;
    if (primary.every((v) => v.memberId?.isNotEmpty == true)) return false;
    // Local Bilibili extraction builds all these variants from a single CID.
    if (extractorEngine == 'offline_dart_bilibili' &&
        primary.every((v) => v.memberId == null &&
            (v.id.startsWith('off_bili_dash_') || v.id == 'off_bili_mp4'))) {
      return false;
    }
    return primary.any((v) => v.id.startsWith('#')) ||
        (primary.length > 1 &&
            (primary.any((v) => v.memberId?.isNotEmpty == true) ||
                platform == 'twitter_x' ||
                primary.map((v) => v.quality).toSet().length != primary.length));
  }

  Set<String> get _requiredMembers => {
    if (gallery.isNotEmpty || mediaKind == 'gallery') 'gallery',
    if (mediaKind != 'gallery')
      for (final v in variants)
        if (!v.isAudioOnly || mediaKind == 'audio') _member(v),
  };

  String? _outputMember(String url) {
    if (url == zipDownloadUrl) return 'gallery';
    if (mediaKind == 'gallery') return null;
    final v = variantForUrl(url);
    if (v == null || (v.isAudioOnly && mediaKind != 'audio')) return null;
    return _member(v);
  }

  bool isWholeOutput(String url, {bool customJob = false}) {
    final part = _outputMember(url);
    return !customJob &&
        !_ambiguousMembers &&
        part != null &&
        _requiredMembers.length == 1 &&
        _requiredMembers.contains(part);
  }

  // Called only after all bytes and any requested MediaStore export are confirmed.
  String? confirmDelivery() {
    if (_ambiguousMembers || activeJobPayload != null || activeDownloadUrl == null) return null;
    final part = savingGallery ? 'gallery' : _outputMember(activeDownloadUrl!);
    if (part == null || !_requiredMembers.contains(part)) return null;
    final variant = variantForUrl(activeDownloadUrl!);
    _delivered[part] = _spec(part, variant, savingGallery, activeForceH264);
    return _deliveryKey;
  }

  String _spec(String part, MediaVariant? variant, bool savingGallery, bool activeForceH264) {
    final codec = activeForceH264 ? '' : variant?.vcodec?.trim().toLowerCase() ?? '';
    final audio = variant?.outputAudioId;
    final photos = [...gallery]
      ..sort(
        (a, b) => (a.identity ?? a.index.toString()).compareTo(
          b.identity ?? b.index.toString(),
        ),
      );
    return jsonEncode(
      part == 'gallery'
          ? [
              savingGallery ? 'album' : 'zip',
              [
                for (final photo in photos)
                  [
                    photo.identity ?? photo.index,
                    photo.liveVideoUrl?.isNotEmpty == true,
                  ],
              ],
            ]
          : [
              activeForceH264 ? 'mp4' : variant?.format,
              variant?.quality,
              activeForceH264 ? 'h264' : 'source',
              if (codec.isNotEmpty || audio != null) codec,
              ?audio,
            ],
    );
  }

  String? get _deliveryKey {
    if (_ambiguousMembers || !_requiredMembers.every(_delivered.containsKey)) return null;
    final parts = _requiredMembers.toList()..sort();
    return jsonEncode([
      for (final id in parts) [id, jsonDecode(_delivered[id]!)],
    ]);
  }

  bool shouldSkipOutput(String preset, {
    bool explicit = false,
    bool forceH264 = false,
    bool album = false,
    Iterable<ExtractedMedia> history = const [],
  }) {
    if (explicit || selectedIndex != null || preset == 'manual' ||
        _ambiguousMembers || _requiredMembers.length != 1) {
      return false;
    }
    final part = _requiredMembers.single;
    MediaVariant? variant;
    if (part == 'gallery') {
      if (selectedIndex != null || preset == 'audio' || gallery.isEmpty ||
          gallery.any((g) => g.identity == null)) {
        return false;
      }
      album = album || zipDownloadUrl == null;
    } else {
      final choice = selectedOutput(preset, selectedIndex);
      if (choice == null || choice.index < 0 || _outputMember(choice.url) != part) return false;
      variant = variants[choice.index];
      forceH264 = forceH264 && choice.isVideo;
    }
    final key = jsonEncode([[part, jsonDecode(_spec(part, variant, album, forceH264))]]);
    if (archivedOutputs.contains(key)) return true;
    return historySourceUrl.isNotEmpty && history.any((old) =>
      old.platform == platform && old.historySourceUrl == historySourceUrl &&
      old._historyResolvedUrl == _historyResolvedUrl && old._deliveryKey == key);
  }

  static bool isConversionStream(String url, String base) {
    final uri = Uri.tryParse(url);
    final endpoint = Uri.tryParse('${base.replaceFirst(RegExp(r'/+$'), '')}/api/v1/stream');
    if (uri == null || uri.userInfo.isNotEmpty ||
        uri.queryParameters['token']?.trim().isNotEmpty != true) {
      return false;
    }
    if (!uri.hasAuthority && !uri.hasScheme) return uri.path == '/api/v1/stream';
    return endpoint != null && uri.scheme == endpoint.scheme &&
        uri.host == endpoint.host && uri.port == endpoint.port &&
        uri.path == endpoint.path;
  }

  List<DownloadChoice> get outputChoices => [
    for (final (i, v) in variants.indexed)
      (
        index: i,
        label: v.label,
        url: v.downloadUrl,
        suffix: '.${v.format}',
        quality: v.quality,
        isVideo: !v.isAudioOnly,
      ),
    if (audioExtractUrl != null &&
        !variants.any((v) => v.isAudioOnly && v.format == 'mp3'))
      (
        index: -1,
        label: 'MP3 音频',
        url: audioExtractUrl!,
        suffix: '.mp3',
        quality: 'MP3',
        isVideo: false,
      ),
  ];

  DownloadChoice? selectedOutput(String preset, int? selected) {
    final choices = outputChoices;
    final manual = choices.where((c) => c.index == selected).firstOrNull;
    if (manual != null) return manual;
    if (preset == 'audio') {
      final audio = choices.where((c) => !c.isVideo);
      return audio.where((c) => c.suffix == '.mp3').firstOrNull ??
          audio.firstOrNull;
    }
    return choices.where((c) => c.isVideo).firstOrNull ?? choices.firstOrNull;
  }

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
    this.chapters = const [],
    this.sponsorSegments = const [],
    required this.gallery,
    this.audioExtractUrl,
    this.gifConvertUrl,
    this.zipDownloadUrl,
    this.danmakuUrl,
    this.alreadyDownloaded = false,
    required this.extractorEngine,
    this.directHeaders,
    this.isCompleted = false,
    this.savedPath,
    this.statusText = '',
  });

  factory ExtractedMedia.fromJson(Map<String, dynamic> json) {
    Map<String, String>? parsedHeaders;
    if (json['direct_headers'] is Map) {
      parsedHeaders = (json['direct_headers'] as Map).map(
        (k, v) => MapEntry(k.toString(), v.toString()),
      );
    }

    final media = ExtractedMedia(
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
      chapters: (json['chapters'] as List<dynamic>? ?? [])
          .whereType<Map<String, dynamic>>()
          .map(ChapterItem.fromJson)
          .toList(),
      sponsorSegments: (json['sponsor_segments'] as List<dynamic>? ?? [])
          .whereType<Map<String, dynamic>>()
          .map(SponsorSegment.fromJson)
          .toList(),
      gallery: (json['gallery'] as List<dynamic>? ?? [])
          .whereType<Map<String, dynamic>>()
          .map(GalleryItem.fromJson)
          .toList(),
      audioExtractUrl: json['audio_extract_url']?.toString(),
      gifConvertUrl: json['gif_convert_url']?.toString(),
      zipDownloadUrl: json['zip_download_url']?.toString(),
      danmakuUrl: json['danmaku_url']?.toString(),
      alreadyDownloaded: json['already_downloaded'] == true,
      extractorEngine: (json['extractor_engine'] ?? '').toString(),
      directHeaders: parsedHeaders,
      isCompleted: json['is_completed'] == true,
      savedPath: json['saved_path']?.toString(),
      statusText: (json['status_text'] ?? '').toString(),
    );
    final metadata = json['raw_metadata'];
    if (metadata is Map && metadata['clip_count'] is int) {
      media._clipCount = metadata['clip_count'] as int;
    }
    media.parsedService = json['parsed_service'] as String?;
    final archived = json['archived_outputs'];
    if (archived is List) media.archivedOutputs.addAll(archived.whereType<String>());
    final deliveries = json['delivered'];
    if (deliveries is Map<String, dynamic>) {
      for (final key in media._requiredMembers) {
        final raw = deliveries[key];
        if (raw is String) {
          try {
            if (jsonDecode(raw) is List) media._delivered[key] = raw;
          } on FormatException {
            continue;
          }
        }
      }
    }
    final queueId = json['queue_id'];
    if (queueId is String && RegExp(r'^[a-f0-9]{32}$').hasMatch(queueId)) {
      media.queueId = queueId;
    }
    media.selectedIndex = json['selected_index'] as int?;
    final work = json['transfer'];
    if (work is Map<String, dynamic>) {
      media.activeDownloadUrl = work['url'] as String?;
      media.activeRelativePath = work['target'] as String?;
      media.activeService = work['service'] as String?;
      media.activeQuality = work['quality'] as String?;
      media.activeSuffix = work['suffix'] as String?;
      media.activeIsVideo = work['video'] != false;
      media.activeForceH264 = work['h264'] == true;
      media.activeJobPayload = work['job'] as Map<String, dynamic>?;
      media.jobId = work['job_id'] as String?;
      media.requestId = work['request_id'] as String?;
      media.galleryCursor = work['gallery_cursor'] as int? ?? 0;
      media.savingGallery = work['gallery'] == true;
      media.pendingExport = work['pending_export'] as String?;
      media.progress = (work['progress'] as num?)?.toDouble() ?? 0;
      media.cancelPending = work['cancel_pending'] == true;
      media.lastPauseResumable = work['resumable'] != false;
      media.isFailed = work['failed'] == true || media.cancelPending;
      media.isPaused = !media.isFailed && !media.isCompleted;
      if (media.isPaused) {
        media.statusText = media.lastPauseResumable
            ? '已暂停，继续时将核对进度与文件'
            : '已暂停（该站点不支持断点续传，恢复将重新下载）';
      }
    }
    return media;
  }

  Map<String, dynamic> toJson() => {
    'task_id': taskId,
    'queue_id': queueId,
    'delivered': _delivered,
    if (_clipCount > 0) 'raw_metadata': {'clip_count': _clipCount},
    'platform': platform,
    'platform_label': platformLabel,
    'source_url': historySourceUrl,
    'resolved_url': _historyResolvedUrl,
    'title': title,
    'author': author,
    'author_handle': authorHandle,
    'cover_url': coverUrl,
    'duration_seconds': durationSeconds,
    'media_kind': mediaKind,
    'variants': variants.map((v) => v.toJson()).toList(),
    'subtitles': subtitles.map((s) => s.toJson()).toList(),
    'chapters': chapters.map((c) => c.toJson()).toList(),
    'sponsor_segments': sponsorSegments.map((s) => s.toJson()).toList(),
    'gallery': gallery.map((g) => g.toJson()).toList(),
    'audio_extract_url': audioExtractUrl,
    'gif_convert_url': gifConvertUrl,
    'zip_download_url': zipDownloadUrl,
    if (danmakuUrl != null) 'danmaku_url': danmakuUrl,
    'already_downloaded': alreadyDownloaded,
    'extractor_engine': extractorEngine,
    if (parsedService != null) 'parsed_service': parsedService,
    if (directHeaders != null)
      'direct_headers': {
        for (final h in directHeaders!.entries)
          if (const {
            'referer',
            'origin',
            'user-agent',
          }.contains(h.key.toLowerCase()))
            h.key: h.key.toLowerCase() == 'referer'
                ? h.value.split('?').first
                : h.value,
      },
    'selected_index': selectedIndex,
    if (hasPendingWork)
      'transfer': {
        'url': activeDownloadUrl,
        'target': activeRelativePath,
        'service': activeService,
        'quality': activeQuality,
        'suffix': activeSuffix,
        'video': activeIsVideo,
        'h264': activeForceH264,
        'job': activeJobPayload,
        'job_id': jobId,
        'request_id': requestId,
        'progress': progress,
        'failed': isFailed,
        'cancel_pending': cancelPending,
        'resumable': lastPauseResumable,
        'gallery_cursor': galleryCursor,
        'gallery': savingGallery,
        'pending_export': pendingExport,
      },
    'is_completed': isCompleted,
    'saved_path': savedPath,
    'status_text': savedPath != null || isFailed ? statusText : '',
  };
}

class NasTaskItem {
  final String id;
  final String platform;
  final String platformLabel;
  final String title;
  final String author;
  final String status;
  final int progressPct;
  final String stage;
  final String? relPath;
  final int sizeBytes;
  final String? error;
  final String? streamUrl;

  const NasTaskItem({
    required this.id,
    required this.platform,
    required this.platformLabel,
    required this.title,
    required this.author,
    required this.status,
    required this.progressPct,
    required this.stage,
    this.relPath,
    this.sizeBytes = 0,
    this.error,
    this.streamUrl,
  });

  factory NasTaskItem.fromJson(Map<String, dynamic> json) {
    return NasTaskItem(
      id: (json['id'] ?? '').toString(),
      platform: (json['platform'] ?? 'universal').toString(),
      platformLabel: (json['platform_label'] ?? '通用站点').toString(),
      title: (json['title'] ?? 'NAS 任务').toString(),
      author: (json['author'] ?? '').toString(),
      status: (json['status'] ?? 'queued').toString(),
      progressPct: (json['progress_pct'] is num)
          ? (json['progress_pct'] as num).toInt()
          : 0,
      stage: (json['stage'] ?? '').toString(),
      relPath: json['rel_path']?.toString(),
      sizeBytes: (json['size_bytes'] is num)
          ? (json['size_bytes'] as num).toInt()
          : 0,
      error: json['error']?.toString(),
      streamUrl: json['stream_url']?.toString(),
    );
  }
}

class PlaylistEntryItem {
  final int index;
  final String id;
  final String title;
  final String url;
  final double? durationSeconds;
  final bool alreadyDownloaded;
  bool selected;

  PlaylistEntryItem({
    required this.index,
    required this.id,
    required this.title,
    required this.url,
    this.durationSeconds,
    this.alreadyDownloaded = false,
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
      alreadyDownloaded: json['already_downloaded'] == true,
      selected: json['already_downloaded'] != true,
    );
  }
}

class PlaylistInspectResult {
  final bool isPlaylist;
  final String playlistTitle;
  final String? uploader;
  final int totalCount;
  final int skippedArchivedCount;
  final List<PlaylistEntryItem> entries;

  const PlaylistInspectResult({
    required this.isPlaylist,
    required this.playlistTitle,
    this.uploader,
    required this.totalCount,
    this.skippedArchivedCount = 0,
    required this.entries,
  });

  factory PlaylistInspectResult.fromJson(Map<String, dynamic> json) {
    return PlaylistInspectResult(
      isPlaylist: json['is_playlist'] == true,
      playlistTitle: (json['playlist_title'] ?? '播放列表').toString(),
      uploader: json['uploader']?.toString(),
      totalCount: (json['total_count'] ?? 0) as int,
      skippedArchivedCount: (json['skipped_archived_count'] ?? 0) as int,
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
  // Evidence about this attempt only. Never accept it from a server response
  // or retain it after a restart, when the saved account may have changed.
  final bool localLoginRejected;

  const ExtractErrorItem({
    required this.url,
    required this.platform,
    required this.error,
    this.hint,
    this.localLoginRejected = false,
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
  final bool usedOfflineEngine;

  const ExtractBatchResult({
    required this.detectedUrls,
    required this.items,
    required this.errors,
    this.usedOfflineEngine = false,
  });
}
