import 'dart:async';
import 'dart:convert';
import 'dart:io';
import 'dart:math' as math;
import 'dart:typed_data';

import 'package:crypto/crypto.dart';
import 'package:flutter/foundation.dart';
import 'package:flutter/services.dart'
    show MethodChannel, MissingPluginException, PlatformException;
import 'package:http/http.dart' as http;
import 'package:path/path.dart' as paths;
import 'package:path_provider/path_provider.dart';
import 'package:url_launcher/url_launcher.dart';

import 'models.dart';
import 'offline_extractor.dart';

part 'transfer_io.dart';
part 'parallel_ranges.dart';
part 'mux_resume.dart';

class DownloadPausedException implements Exception {
  final int bytesSaved;
  final bool resumable;
  const DownloadPausedException(this.bytesSaved, {this.resumable = true});
}

class DownloadCanceledException implements Exception {
  const DownloadCanceledException();
}

class DownloadCancelToken {
  bool _paused = false;
  bool _canceled = false;

  bool get isPaused => _paused;
  bool get isCanceled => _canceled;

  final Set<void Function()> _interrupts = <void Function()>{};

  void addInterrupt(void Function() cb) {
    if (_paused || _canceled) {
      cb();
      return;
    }
    _interrupts.add(cb);
  }

  void removeInterrupt(void Function() cb) {
    _interrupts.remove(cb);
  }

  void _fireInterrupts() {
    for (final cb in List<void Function()>.from(_interrupts)) {
      try {
        cb();
      } catch (_) {}
    }
  }

  void pause() {
    _paused = true;
    _fireInterrupts();
  }

  void cancel() {
    _canceled = true;
    _fireInterrupts();
  }

  void check([int bytes = 0, bool resumable = true]) {
    if (_canceled) throw const DownloadCanceledException();
    if (_paused) throw DownloadPausedException(bytes, resumable: resumable);
  }

  // Closing a client alone doesn't wake every pending send or stream.
  // Supports multiple concurrent waiters (e.g. parallel HLS segment fetches).
  Future<T> _wait<T>(Future<T> work) async {
    final stopped = Completer<T>();
    void onStop() {
      if (!stopped.isCompleted) {
        stopped.completeError(
          _canceled
              ? const DownloadCanceledException()
              : const DownloadPausedException(0),
        );
      }
    }
    _interrupts.add(onStop);
    try {
      if (_paused || _canceled) onStop();
      return await Future.any([work, stopped.future]);
    } finally {
      _interrupts.remove(onStop);
    }
  }

  Future<void> _delay(Duration duration) async {
    check();
    final done = Completer<void>();
    final timer = Timer(duration, done.complete);
    try {
      await _wait(done.future);
    } finally {
      timer.cancel();
    }
  }
}

class OmniDownApiService {
  String baseUrl;
  String? customSaveDir;
  String? apiKey;
  Map<String, String> localCookies;

  OmniDownApiService(
    this.baseUrl, {
    this.customSaveDir,
    this.apiKey,
    Map<String, String>? localCookies,
  }) : localCookies = localCookies ?? <String, String>{};

  static String defaultBaseUrl() {
    if (!kIsWeb && Platform.isAndroid) {
      // Real Android phones default to 0-latency standalone direct extraction mode
      // (user can optionally configure a PC LAN IP or cloud OmniDown server in Settings).
      return '';
    }
    return 'http://127.0.0.1:8080';
  }

  String _cleanBase() {
    var s = baseUrl.trim();
    // Migrate legacy emulator default 10.0.2.2 on physical phones unless reachable
    while (s.endsWith('/')) {
      s = s.substring(0, s.length - 1);
    }
    return s;
  }

  bool get isStandaloneMode => _cleanBase().isEmpty;

  bool get isLocalSidecarUrl {
    final uri = Uri.tryParse(_cleanBase());
    if (uri == null) return false;
    final h = uri.host.toLowerCase();
    return h == '127.0.0.1' || h == 'localhost' || h == '::1';
  }

  String resolveUrl(String pathOrUrl) {
    final base = _cleanBase();
    final uri = Uri.tryParse(pathOrUrl);
    if (base.isEmpty || uri == null || uri.hasScheme) return pathOrUrl;
    if (uri.hasAuthority) return '${Uri.tryParse(base)?.scheme}:$pathOrUrl';
    return pathOrUrl.startsWith('/') ? '$base$pathOrUrl' : '$base/$pathOrUrl';
  }

  bool isServiceUrl(String url) {
    final base = Uri.tryParse(_cleanBase());
    final uri = Uri.tryParse(resolveUrl(url));
    return base != null &&
        uri != null &&
        (base.scheme == 'http' || base.scheme == 'https') &&
        base.host.isNotEmpty &&
        base.userInfo.isEmpty &&
        !base.hasQuery &&
        !base.hasFragment &&
        uri.userInfo.isEmpty &&
        uri.scheme == base.scheme &&
        uri.host == base.host &&
        uri.port == base.port;
  }

  Map<String, String> headersFor(String url) {
    final key = apiKey?.trim() ?? '';
    return {if (key.isNotEmpty && isServiceUrl(url)) 'X-OmniDown-Key': key};
  }

  Uri _endpoint(String path) {
    final url = resolveUrl('/api/v1/$path');
    if (!isServiceUrl(url)) throw const DownloadFailure('请检查服务地址');
    return Uri.parse(url);
  }

  Future<Map<String, dynamic>> _api(
    String path, {
    String method = 'GET',
    Map<String, dynamic>? body,
    int seconds = 15,
    DownloadCancelToken? token,
  }) async {
    token?.check();
    final uri = _endpoint(path);
    final client = http.Client();
    try {
      final request = http.Request(method, uri)
        ..followRedirects = false
        ..headers.addAll(headersFor(uri.toString()));
      if (body != null) {
        request.headers['Content-Type'] = 'application/json';
        request.bodyBytes = utf8.encode(jsonEncode(body));
      }
      final work = client
          .send(request)
          .then((response) async {
            if (response.statusCode < 200 || response.statusCode >= 300) {
              String? serverDetail;
              try {
                final buf = BytesBuilder(copy: false);
                final sub = StreamIterator(response.stream);
                try {
                  while (buf.length < 4096 &&
                      await sub.moveNext().timeout(const Duration(seconds: 3))) {
                    final chunk = sub.current;
                    final take = math.min(chunk.length, 4096 - buf.length);
                    buf.add(take == chunk.length ? chunk : chunk.sublist(0, take));
                  }
                } finally {
                  unawaited(sub.cancel());
                }
                final errBytes = buf.takeBytes();
                if (errBytes.isNotEmpty) {
                  final parsed = jsonDecode(utf8.decode(errBytes, allowMalformed: true));
                  if (parsed is Map && parsed['detail'] is String) {
                    final d = (parsed['detail'] as String).trim();
                    if (d.isNotEmpty && d.length <= 240) serverDetail = d;
                  }
                }
              } catch (_) {}
              final baseErr = DownloadFailure.response(
                response.statusCode,
                response.headers,
              );
              if (serverDetail != null &&
                  response.statusCode != 401 &&
                  response.statusCode != 429) {
                throw DownloadFailure(
                  serverDetail,
                  status: baseErr.status,
                  retryAfter: baseErr.retryAfter,
                );
              }
              throw baseErr;
            }
            final bytes = await response.stream.toBytes();
            if (bytes.isEmpty) return <String, dynamic>{};
            return jsonDecode(utf8.decode(bytes)) as Map<String, dynamic>;
          })
          .timeout(Duration(seconds: seconds));
      return await (token == null ? work : token._wait(work));
    } catch (error) {
      token?.check();
      throw _safeFailure(error);
    } finally {
      client.close();
    }
  }

  Future<Map<String, dynamic>> diagnostics() => _api('system/diagnostics');

  Future<bool> _quickTcpProbe(Uri uri, Duration timeout) async {
    if (!kIsWeb && Platform.environment.containsKey('FLUTTER_TEST')) {
      return true;
    }
    try {
      final port = uri.hasPort ? uri.port : (uri.scheme == 'https' ? 443 : 80);
      final sock = await Socket.connect(uri.host, port, timeout: timeout);
      sock.destroy();
      return true;
    } catch (_) {
      return false;
    }
  }

  Future<Map<String, dynamic>> checkHealth() async {
    if (isStandaloneMode) {
      throw const SocketException('Standalone direct mode enabled');
    }
    return _api('health', seconds: 4);
  }

  Future<ExtractBatchResult> _runOfflineFallback(String text) async {
    final off = await OfflineExtractor.extractBatchOffline(
      text,
      cookies: localCookies,
    );
    return ExtractBatchResult(
      detectedUrls: off.detectedUrls,
      items: off.items,
      errors: off.errors,
      usedOfflineEngine: true,
    );
  }

  Future<ExtractBatchResult> extract(
    String text, {
    String preset = 'best',
    bool forceH264 = false,
    Map<String, String>? scopedCookies,
  }) async {
    if (isStandaloneMode) {
      return _runOfflineFallback(text);
    }

    final uri = _endpoint('extract');
    final probeTimeout = uri.host == '10.0.2.2'
        ? const Duration(milliseconds: 900)
        : const Duration(milliseconds: 2200);
    if (!await _quickTcpProbe(uri, probeTimeout)) {
      return _runOfflineFallback(text);
    }
    final Map<String, dynamic> decoded;
    try {
      decoded = await _api(
        'extract',
        method: 'POST',
        seconds: 45,
        body: {
          'text': text,
          'quality_preset': preset,
          'force_h264': forceH264,
          if (scopedCookies != null && scopedCookies.isNotEmpty)
            'cookies': scopedCookies,
        },
      );
    } on DownloadFailure catch (error) {
      if (error.status == 408) {
        throw const DownloadFailure(
          '服务端解析超时，请稍后重试或检查服务端网络',
          status: 408,
        );
      }
      if (error.network) {
        return _runOfflineFallback(text);
      }
      rethrow;
    }

    final urls = (decoded['detected_urls'] as List<dynamic>? ?? [])
        .map((e) => e.toString())
        .toList();
    final items = (decoded['items'] as List<dynamic>? ?? [])
        .whereType<Map<String, dynamic>>()
        .map(ExtractedMedia.fromJson)
        .toList();
    final errors = (decoded['errors'] as List<dynamic>? ?? [])
        .whereType<Map<String, dynamic>>()
        .map(ExtractErrorItem.fromJson)
        .toList();
    return ExtractBatchResult(detectedUrls: urls, items: items, errors: errors);
  }

  Future<PlaylistInspectResult> inspectPlaylist(
    String url, {
    int limit = 50,
  }) async {
    return PlaylistInspectResult.fromJson(
      await _api(
        'playlist/inspect',
        method: 'POST',
        seconds: 25,
        body: {'url': url, 'limit': limit},
      ),
    );
  }

  Future<ExtractedMedia> ugeSniff(String url) async {
    return ExtractedMedia.fromJson(
      await _api(
        'uge/sniff',
        method: 'POST',
        seconds: 30,
        body: {'url': url, 'wait_ms': 3500},
      ),
    );
  }

  Future<Map<String, dynamic>> hotUpdateYtDlp() =>
      _api('system/update-ytdlp', method: 'POST', seconds: 50);

  Future<NasTaskItem> saveToNas({
    String? token,
    String? taskId,
    String? url,
    String mode = 'direct',
    String namingTemplate = '{platform}/{author}/{date}_{title}',
    String? startTime,
    String? endTime,
    String? subtitleToken,
    String? secondarySubtitleToken,
    bool removeSponsor = false,
    List<Map<String, dynamic>>? sponsorSegments,
    bool includeNfo = true,
    bool includeCover = true,
    bool includeSubtitles = true,
    bool includeDanmaku = true,
  }) async {
    final res = await _api(
      'nas/save',
      method: 'POST',
      seconds: 20,
      body: {
        if (token != null && token.isNotEmpty) 'token': token,
        if (taskId != null && taskId.isNotEmpty) 'task_id': taskId,
        if (url != null && url.isNotEmpty) 'url': url,
        'mode': mode,
        'naming_template': namingTemplate,
        if (startTime != null && startTime.isNotEmpty) 'start_time': startTime,
        if (endTime != null && endTime.isNotEmpty) 'end_time': endTime,
        if (subtitleToken != null && subtitleToken.isNotEmpty)
          'subtitle_token': subtitleToken,
        if (secondarySubtitleToken != null && secondarySubtitleToken.isNotEmpty)
          'secondary_subtitle_token': secondarySubtitleToken,
        if (removeSponsor) 'remove_sponsor': true,
        if (removeSponsor && sponsorSegments != null && sponsorSegments.isNotEmpty)
          'sponsor_segments': sponsorSegments,
        'include_nfo': includeNfo,
        'include_cover': includeCover,
        'include_subtitles': includeSubtitles,
        'include_danmaku': includeDanmaku,
      },
    );
    return NasTaskItem.fromJson(res);
  }

  Future<List<NasTaskItem>> fetchNasTasks({int limit = 100}) async {
    final res = await _api('nas/tasks?limit=$limit', seconds: 10);
    return (res['items'] as List<dynamic>? ?? const [])
        .whereType<Map<String, dynamic>>()
        .map(NasTaskItem.fromJson)
        .toList();
  }

  Future<NasTaskItem> retryNasTask(String nasId) async {
    final res = await _api('nas/tasks/$nasId/retry', method: 'POST', seconds: 15);
    return NasTaskItem.fromJson(res);
  }

  Future<void> deleteNasTask(String nasId, {bool deleteFiles = false}) async {
    await _api(
      'nas/tasks/$nasId?delete_files=${deleteFiles ? 'true' : 'false'}',
      method: 'DELETE',
      seconds: 15,
    );
  }

  Future<Map<String, dynamic>> importLocalBrowserCookies(String browser) =>
      _api(
        'settings/browser-cookies/import',
        method: 'POST',
        seconds: 20,
        body: {'browser': browser},
      );

  Future<Map<String, dynamic>> fetchCookieStatus() =>
      _api('settings/cookies', seconds: 6);

  Future<Map<String, dynamic>> saveServerCookie(
    String platform,
    String cookie,
  ) =>
      _api(
        'settings/cookies',
        method: 'POST',
        seconds: 10,
        body: {'platform': platform, 'cookie': cookie},
      );

  Future<Map<String, dynamic>> deleteServerCookie(String platform) =>
      _api('settings/cookies/$platform', method: 'DELETE', seconds: 10);

  Future<void> saveCookie(String platform, String cookie) async {
    if (cookie.isEmpty) {
      localCookies.remove(platform);
    } else {
      localCookies[platform] = cookie;
    }
  }

  static String formatRelativePathFromTemplate({
    required String template,
    required ExtractedMedia item,
    required String suffix,
    String quality = 'HD',
    bool organizeByPlatform = false,
  }) {
    final tpl = template.trim().isEmpty ? '{author}_{title}' : template.trim();
    final today = DateTime.now().toIso8601String().substring(0, 10);
    final rendered = tpl
        .replaceAll('{platform}', _sanitizeSegment(item.platformLabel, 24))
        .replaceAll('{author}', _sanitizeSegment(item.author, 32))
        .replaceAll('{title}', _sanitizeSegment(item.title, 56))
        .replaceAll('{quality}', _sanitizeSegment(quality, 16))
        .replaceAll('{date}', today);

    final parts = rendered
        .split(RegExp(r'[\\/]+'))
        .map((p) => _sanitizeSegment(p, 72))
        .where((p) => p.isNotEmpty && p != '.' && p != '..')
        .toList();

    if (parts.isEmpty) {
      parts.add('omnidown_media');
    }
    if (organizeByPlatform && parts.length == 1) {
      parts.insert(0, _sanitizeSegment(item.platformLabel, 24));
    }
    final last = parts.removeLast();
    parts.add('$last$suffix');
    return parts.join(Platform.pathSeparator);
  }

  Future<void> markArchived(ExtractedMedia item, {String? outputKey}) async {
    if (isStandaloneMode) return;
    await _api(
      'archive/mark',
      method: 'POST',
      seconds: 6,
      body: {
        'output_key': ?outputKey,
        'source_url': item.historySourceUrl,
        'platform': item.platform,
        'title': item.title,
        'author': item.author,
      },
    );
  }

  Future<Uint8List> thumbnail(String url) async {
    final uri = Uri.tryParse(resolveUrl(url));
    if (uri == null ||
        !isServiceUrl(url) ||
        uri.path != _endpoint('thumb').path) {
      throw const DownloadFailure('缩略图地址无效');
    }
    final client = http.Client();
    try {
      final request = http.Request('GET', uri)
        ..followRedirects = false
        ..headers.addAll(headersFor(url));
      final response = await client
          .send(request)
          .timeout(const Duration(seconds: 20));
      if (response.statusCode != 200) {
        throw DownloadFailure.response(response.statusCode, response.headers);
      }
      if (!(response.headers['content-type'] ?? '').toLowerCase().startsWith(
        'image/',
      )) {
        throw const DownloadFailure('缩略图格式无效');
      }
      final bytes = BytesBuilder(copy: false);
      await for (final chunk in response.stream.timeout(
        const Duration(seconds: 15),
      )) {
        if (bytes.length + chunk.length > 10 * 1024 * 1024) {
          throw const DownloadFailure('缩略图过大');
        }
        bytes.add(chunk);
      }
      return bytes.takeBytes();
    } catch (error) {
      throw _safeFailure(error);
    } finally {
      client.close();
    }
  }

  final _active =
      <String, (DownloadCancelToken, Future<void>, Future<void> Function()?)>{};

  Future<void> _deleteJob(String? id) async {
    if (id == null) return;
    if (isStandaloneMode || !_validJob(id)) {
      throw const DownloadFailure('无法取消远端任务，请检查服务地址和任务编号');
    }
    await _api('jobs/$id', method: 'DELETE', seconds: 6);
  }

  bool _validJob(String id) => RegExp(r'^[a-zA-Z0-9_-]{1,128}$').hasMatch(id);

  Future<void> cancelTransfer(ExtractedMedia item, String transferKey) async {
    final running = _active[transferKey];
    if (running != null) {
      running.$1.cancel();
      await running.$2;
    }
    final relative = item.activeRelativePath;
    final id = item.jobId ?? item.requestId;
    try {
      if (relative != null && relative.isNotEmpty) {
        final custom = customSaveDir?.trim() ?? '';
        final root = custom.isEmpty ? await resolveDownloadDirectory() : Directory(custom);
        final partial = _PartialFile(root, relative, transferKey);
        if (await _safeDirectory(root, partial.target.parent)) {
          await _MuxCache(partial).clear();
          await partial.reset();
        }
      }
    } on Exception {
      // Unmounted or invalid storage must never prevent remote cancellation.
    }
    await _deleteJob(id);
    item.jobId = item.requestId = null;
    await running?.$3?.call();
  }

  String? extractToken(String url) {
    final uri = Uri.tryParse(resolveUrl(url));
    return uri?.queryParameters['token'];
  }

  /// Streams a download to disk supporting HTTP Range resume (`.part` file), Pause, Cancel, and custom transcode jobs.
  Future<String> downloadToDevice({
    required String relativeOrFullUrl,
    required String relativeTargetPath,
    required DownloadCancelToken cancelToken,
    required void Function(double progress, String label) onProgress,
    bool forceH264 = false,
    bool parallelRanges = false,
    bool isVideo = true,
    String? dashAudioUrl,
    bool isHls = false,
    Map<String, String>? extraHeaders,
    Map<String, dynamic>? customJobPayload,
    String? transferKey,
    ExtractedMedia? item,
    Future<void> Function()? onCheckpoint,
  }) async {
    final key =
        transferKey ??
        jsonEncode([
          item?.taskId,
          relativeOrFullUrl,
          relativeTargetPath,
          customJobPayload,
          forceH264,
          isVideo,
        ]);
    if (_active.containsKey(key)) throw const DownloadFailure('任务正在下载');
    final finished = Completer<void>();
    _active[key] = (cancelToken, finished.future, onCheckpoint);
    _PartialFile? partial;
    String? job = item?.jobId;
    String? request = item?.requestId;
    Future<void> clearJob() async {
      job = request = null;
      item?.jobId = null;
      item?.requestId = null;
      await onCheckpoint?.call();
    }

    try {
      final root = await resolveDownloadDirectory();
      partial = _PartialFile(root, relativeTargetPath, key);
      cancelToken.check();
      await partial.target.parent.create(recursive: true);
      var url = relativeOrFullUrl;
      Map<String, dynamic>? payload;
      if (customJobPayload != null) {
        payload = Map.of(customJobPayload)..remove('cookies');
      } else if (isServiceUrl(url)) {
        final token = extractToken(url);
        final uri = Uri.parse(resolveUrl(url));
        final path = uri.path;
        if (!forceH264 &&
            path == _endpoint('stream').path &&
            uri.queryParameters.containsKey('h264')) {
          final query = uri.query
              .split('&')
              .where(
                (part) =>
                    Uri.decodeQueryComponent(part.split('=').first) != 'h264',
              );
          url = uri.replace(query: query.join('&')).toString();
        }
        final mode = path == _endpoint('audio').path
            ? 'mp3'
            : path == _endpoint('gif').path
            ? 'gif'
            : forceH264 && isVideo && path == _endpoint('stream').path
            ? 'h264_mp4'
            : null;
        if (token != null && mode != null) {
          payload = {'token': token, 'mode': mode, 'use_aria2': true};
        }
      }
      if (payload != null || job != null) {
        Map<String, dynamic>? state;
        if (job == null) {
          request ??= _requestId();
          item?.requestId = request;
          await onCheckpoint?.call();
          final body = payload!;
          body['filename'] ??= paths.basename(relativeTargetPath);
          body['request_id'] = request;
          state = await _retry<Map<String, dynamic>>(
            cancelToken,
            () => _api('jobs', method: 'POST', body: body, token: cancelToken),
          );
          job = state['job_id'] as String?;
          if (job != null && _validJob(job!)) {
            item?.jobId = job;
            await onCheckpoint?.call();
          }
        }
        final id = job;
        if (id == null || !_validJob(id)) {
          await clearJob();
          throw const DownloadFailure('无效的转码任务编号');
        }
        while (true) {
          cancelToken.check();
          state ??= await _retry<Map<String, dynamic>>(
            cancelToken,
            () => _api('jobs/$id', token: cancelToken),
          );
          final status = state['status'];
          if (status == 'completed') {
            final output = state['download_url'];
            if (output is! String ||
                !isServiceUrl(output) ||
                Uri.parse(resolveUrl(output)).path !=
                    _endpoint('jobs/$id/download').path) {
              await clearJob();
              throw const DownloadFailure('转码结果已失效', status: 410);
            }
            url = output;
            break;
          }
          if (status != 'queued' && status != 'running') {
            await clearJob();
            if (status == 'expired' || state['error_code'] == 'expired') {
              throw const DownloadFailure('转码链接已过期', status: 410);
            }
            throw DownloadFailure(switch (status) {
              'cancelled' || 'canceled' => '服务端任务已取消',
              'interrupted' => '服务端任务已中断，请重试',
              'failed' => switch (state['error_code']) {
                'network' => '服务端网络中断，请稍后重试',
                'storage' => '服务端空间不足，请清理后重试',
                'component' => '服务端组件不可用，请检查 FFmpeg',
                'invalid_media' => '成片校验失败，请更换画质或格式',
                _ => '转码失败，请重试或更换格式',
              },
              _ => '转码任务状态无效',
            });
          }
          final pct = ((state['progress_pct'] as num? ?? 0) / 100).clamp(
            0.0,
            0.99,
          );
          onProgress(
            pct,
            status == 'queued' ? '等待转码' : '转码中 ${(pct * 100).round()}%',
          );
          await cancelToken._delay(const Duration(milliseconds: 1500));
          state = null;
        }
      }
      final String saved;
      if (payload == null && (isHls || (dashAudioUrl?.isNotEmpty ?? false)) &&
          !await _safeDirectory(root, partial.target.parent)) {
        throw const DownloadFailure('暂存目录无效');
      }
      if (dashAudioUrl != null && dashAudioUrl.isNotEmpty && payload == null) {
        saved = await _downloadAndMuxDash(
          this,
          partial,
          url,
          dashAudioUrl,
          extraHeaders,
          cancelToken,
          onProgress,
        );
      } else if (isHls && payload == null) {
        saved = await _downloadAndRemuxHls(
          this,
          partial,
          url,
          extraHeaders,
          cancelToken,
          onProgress,
        );
      } else {
        saved = await _NativeTransfer(
          this,
          partial,
          cancelToken,
          onProgress,
        ).receive(
          url,
          extraHeaders,
          parallelRanges: parallelRanges && payload == null && job == null,
        );
      }
      // The caller checkpoints the published path before advancing to the next gallery entry.
      if (item?.savingGallery == true) {
        item?.jobId = null;
        item?.requestId = null;
      }
      if (Platform.isAndroid && (customSaveDir?.trim().isEmpty ?? true) &&
          transferKey != null && item != null) {
        return await stageExport(File(saved), transferKey, item: item);
      }
      return saved;
    } on DownloadPausedException {
      rethrow;
    } on DownloadCanceledException {
      // The owner calls cancelTransfer after interruption. Keep both handles
      // until that DELETE succeeds, even when cancellation races job creation.
      await partial?.reset();
      if (item == null) await _deleteJob(job ?? request);
      rethrow;
    } catch (error) {
      final failure = _safeFailure(error);
      if ((failure.expired || failure.status == 409 || failure.status == 422) &&
          (job != null || request != null)) {
        await clearJob();
      }
      throw failure;
    } finally {
      _active.remove(key);
      finished.complete();
    }
  }

  Future<Directory> resolveDownloadDirectory() async {
    if (customSaveDir != null && customSaveDir!.trim().isNotEmpty) {
      final d = Directory(customSaveDir!.trim());
      return d.create(recursive: true);
    }
    if (!kIsWeb && Platform.isAndroid) {
      // Only verified MediaStore publications become visible in public storage.
      final ext = await getExternalStorageDirectory();
      if (ext != null) return Directory('${ext.path}/Downloads/.exports');
      final docs = await getApplicationDocumentsDirectory();
      return Directory('${docs.path}/OmniDown/.exports');
    }
    try {
      final dl = await getDownloadsDirectory();
      if (dl != null) {
        return Directory('${dl.path}${Platform.pathSeparator}OmniDown');
      }
    } catch (_) {}
    final docs = await getApplicationDocumentsDirectory();
    return Directory('${docs.path}${Platform.pathSeparator}OmniDown');
  }

  static Future<void> openSavedFile(String path) async {
    if (kIsWeb) return;
    final file = File(path);
    if (!await file.exists()) return;
    if (Platform.isMacOS) {
      await Process.run('open', [path]);
    } else if (Platform.isWindows) {
      await Process.run('cmd', ['/c', 'start', '', path]);
    } else if (Platform.isLinux) {
      await Process.run('xdg-open', [path]);
    } else {
      await launchUrl(Uri.file(path));
    }
  }

  static Future<void> revealInFolder(String path) async {
    if (kIsWeb) return;
    final file = File(path);
    final dirPath = file.parent.path;
    if (Platform.isMacOS) {
      await Process.run('open', ['-R', path]);
    } else if (Platform.isWindows) {
      await Process.run('explorer.exe', ['/select,', path]);
    } else if (Platform.isLinux) {
      await Process.run('xdg-open', [dirPath]);
    } else {
      await launchUrl(Uri.directory(dirPath));
    }
  }

  static String _sanitizeSegment(String name, int maxLen) {
    final cleaned = name.replaceAll(RegExp(r'[\\/:*?"<>|\r\n\t]+'), '_').trim();
    if (cleaned.isEmpty) return 'omnidown';
    return cleaned.length > maxLen ? cleaned.substring(0, maxLen) : cleaned;
  }

  static String _fmtBytes(num bytes) {
    const units = ['B', 'KB', 'MB', 'GB'];
    var v = bytes.toDouble();
    var idx = 0;
    while (v >= 1024 && idx < units.length - 1) {
      v /= 1024;
      idx++;
    }
    return '${v.toStringAsFixed(idx == 0 ? 0 : 1)} ${units[idx]}';
  }
}
