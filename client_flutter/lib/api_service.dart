import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'package:flutter/foundation.dart';
import 'package:http/http.dart' as http;
import 'package:path_provider/path_provider.dart';
import 'package:url_launcher/url_launcher.dart';

import 'models.dart';
import 'offline_extractor.dart';

class DownloadPausedException implements Exception {
  final int bytesSaved;
  const DownloadPausedException(this.bytesSaved);
}

class DownloadCanceledException implements Exception {
  const DownloadCanceledException();
}

class DownloadCancelToken {
  bool _paused = false;
  bool _canceled = false;

  bool get isPaused => _paused;
  bool get isCanceled => _canceled;

  void pause() => _paused = true;
  void cancel() => _canceled = true;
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

  Map<String, String> _authHeaders({bool json = false}) {
    final hdrs = <String, String>{};
    if (json) hdrs['Content-Type'] = 'application/json';
    if (apiKey != null && apiKey!.trim().isNotEmpty) {
      hdrs['X-OmniDown-Key'] = apiKey!.trim();
    }
    return hdrs;
  }

  String resolveUrl(String pathOrUrl) {
    String resolved;
    if (pathOrUrl.startsWith('http://') || pathOrUrl.startsWith('https://')) {
      resolved = pathOrUrl;
      final base = _cleanBase();
      if (base.isEmpty || !resolved.startsWith(base)) {
        return resolved;
      }
    } else {
      final base = _cleanBase();
      if (base.isEmpty) return pathOrUrl;
      final prefix = pathOrUrl.startsWith('/') ? '' : '/';
      resolved = '$base$prefix$pathOrUrl';
    }
    if (apiKey != null && apiKey!.trim().isNotEmpty) {
      final u = Uri.tryParse(resolved);
      if (u != null && !u.queryParameters.containsKey('api_key')) {
        final qp = Map<String, String>.from(u.queryParameters);
        qp['api_key'] = apiKey!.trim();
        return u.replace(queryParameters: qp).toString();
      }
    }
    return resolved;
  }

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
    final uri = Uri.parse('${_cleanBase()}/api/v1/health');
    final probeTimeout = uri.host == '10.0.2.2'
        ? const Duration(milliseconds: 900)
        : const Duration(milliseconds: 2200);
    if (!await _quickTcpProbe(uri, probeTimeout)) {
      throw SocketException('Backend ${uri.host}:${uri.port} unreachable');
    }
    final resp = await http
        .get(uri, headers: _authHeaders())
        .timeout(const Duration(seconds: 4));
    if (resp.statusCode != 200) {
      throw Exception('HTTP ${resp.statusCode}');
    }
    return jsonDecode(utf8.decode(resp.bodyBytes)) as Map<String, dynamic>;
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
  }) async {
    if (isStandaloneMode) {
      return _runOfflineFallback(text);
    }

    final uri = Uri.parse('${_cleanBase()}/api/v1/extract');
    // Fast TCP probe prevents 45-second blackhole hangs on unreachable LAN/10.0.2.2 IPs
    final probeTimeout = uri.host == '10.0.2.2'
        ? const Duration(milliseconds: 900)
        : const Duration(milliseconds: 2200);
    if (!await _quickTcpProbe(uri, probeTimeout)) {
      return _runOfflineFallback(text);
    }

    http.Response resp;
    try {
      resp = await http
          .post(
            uri,
            headers: _authHeaders(json: true),
            body: jsonEncode({
              'text': text,
              'quality_preset': preset,
              'force_h264': forceH264,
              'cookies': localCookies.isNotEmpty ? localCookies : null,
            }),
          )
          .timeout(const Duration(seconds: 45));
    } on SocketException {
      return _runOfflineFallback(text);
    } on TimeoutException {
      return _runOfflineFallback(text);
    }

    final decoded =
        jsonDecode(utf8.decode(resp.bodyBytes)) as Map<String, dynamic>;
    if (resp.statusCode >= 400) {
      throw Exception(decoded['detail']?.toString() ?? 'HTTP ${resp.statusCode}');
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

  Future<PlaylistInspectResult> inspectPlaylist(String url,
      {int limit = 50}) async {
    final uri = Uri.parse('${_cleanBase()}/api/v1/playlist/inspect');
    final resp = await http
        .post(
          uri,
          headers: _authHeaders(json: true),
          body: jsonEncode({'url': url, 'limit': limit}),
        )
        .timeout(const Duration(seconds: 25));
    final decoded =
        jsonDecode(utf8.decode(resp.bodyBytes)) as Map<String, dynamic>;
    if (resp.statusCode >= 400) {
      throw Exception(decoded['detail']?.toString() ?? 'HTTP ${resp.statusCode}');
    }
    return PlaylistInspectResult.fromJson(decoded);
  }

  Future<ExtractedMedia> ugeSniff(String url) async {
    final uri = Uri.parse('${_cleanBase()}/api/v1/uge/sniff');
    final resp = await http
        .post(
          uri,
          headers: _authHeaders(json: true),
          body: jsonEncode({'url': url, 'wait_ms': 3500}),
        )
        .timeout(const Duration(seconds: 30));
    final decoded =
        jsonDecode(utf8.decode(resp.bodyBytes)) as Map<String, dynamic>;
    if (resp.statusCode >= 400) {
      throw Exception(decoded['detail']?.toString() ?? 'HTTP ${resp.statusCode}');
    }
    return ExtractedMedia.fromJson(decoded);
  }

  Future<Map<String, dynamic>> hotUpdateYtDlp() async {
    final uri = Uri.parse('${_cleanBase()}/api/v1/system/update-ytdlp');
    final resp = await http
        .post(uri, headers: _authHeaders())
        .timeout(const Duration(seconds: 50));
    final decoded =
        jsonDecode(utf8.decode(resp.bodyBytes)) as Map<String, dynamic>;
    if (resp.statusCode >= 400) {
      throw Exception(decoded['detail']?.toString() ?? '热更新失败');
    }
    return decoded;
  }

  Future<Map<String, dynamic>> importLocalBrowserCookies(String browser) async {
    final uri =
        Uri.parse('${_cleanBase()}/api/v1/settings/browser-cookies/import');
    final resp = await http
        .post(
          uri,
          headers: _authHeaders(json: true),
          body: jsonEncode({'browser': browser}),
        )
        .timeout(const Duration(seconds: 20));
    final decoded =
        jsonDecode(utf8.decode(resp.bodyBytes)) as Map<String, dynamic>;
    if (resp.statusCode >= 400) {
      throw Exception(decoded['detail']?.toString() ?? '读取本机浏览器失败');
    }
    return decoded;
  }

  Future<Map<String, dynamic>> fetchCookieStatus() async {
    final uri = Uri.parse('${_cleanBase()}/api/v1/settings/cookies');
    final resp = await http
        .get(uri, headers: _authHeaders())
        .timeout(const Duration(seconds: 6));
    if (resp.statusCode != 200) {
      throw Exception('HTTP ${resp.statusCode}');
    }
    return jsonDecode(utf8.decode(resp.bodyBytes)) as Map<String, dynamic>;
  }

  Future<void> saveCookie(String platform, String cookie) async {
    final uri = Uri.parse('${_cleanBase()}/api/v1/settings/cookies');
    final resp = await http
        .post(
          uri,
          headers: _authHeaders(json: true),
          body: jsonEncode({'platform': platform, 'cookie': cookie}),
        )
        .timeout(const Duration(seconds: 8));
    if (resp.statusCode >= 400) {
      throw Exception('HTTP ${resp.statusCode}');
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

  Future<void> markArchived(ExtractedMedia item) async {
    if (isStandaloneMode) return;
    final response = await http.post(
      Uri.parse('${_cleanBase()}/api/v1/archive/mark'),
      headers: _authHeaders(json: true),
      body: jsonEncode({
        'source_url': item.sourceUrl,
        'platform': item.platform,
        'title': item.title,
        'author': item.author,
      }),
    ).timeout(const Duration(seconds: 6));
    if (response.statusCode != 200) {
      throw Exception('HTTP ${response.statusCode}');
    }
  }

  Future<String> _pollAsyncTranscodeJob({
    required Map<String, dynamic> payload,
    required DownloadCancelToken cancelToken,
    required void Function(double progress, String label) onProgress,
  }) async {
    final createResp = await http.post(
      Uri.parse('${_cleanBase()}/api/v1/jobs'),
      headers: _authHeaders(json: true),
      body: jsonEncode(payload),
    );
    final job =
        jsonDecode(utf8.decode(createResp.bodyBytes)) as Map<String, dynamic>;
    if (createResp.statusCode >= 400) {
      throw Exception(job['detail']?.toString() ?? '转码任务提交失败');
    }
    final jobId = job['job_id'].toString();
    var delay = const Duration(milliseconds: 1500);

    while (true) {
      if (cancelToken.isCanceled) throw const DownloadCanceledException();
      if (cancelToken.isPaused) throw const DownloadPausedException(0);
      await Future<void>.delayed(delay);
      final stResp = await http.get(
        Uri.parse('${_cleanBase()}/api/v1/jobs/$jobId'),
        headers: _authHeaders(),
      );
      if (stResp.statusCode == 429) {
        final retry = int.tryParse(stResp.headers['retry-after'] ?? '') ?? 5;
        delay = Duration(seconds: retry.clamp(1, 120).toInt());
        continue;
      }
      delay = const Duration(milliseconds: 1500);
      final st =
          jsonDecode(utf8.decode(stResp.bodyBytes)) as Map<String, dynamic>;
      if (stResp.statusCode >= 400) {
        throw Exception(st['detail']?.toString() ?? '查询转码状态失败');
      }
      final status = st['status']?.toString() ?? '';
      final pct = ((st['progress_pct'] as num?)?.toDouble() ?? 0.0) / 100.0;
      final stage = st['stage']?.toString() ?? '转码中…';
      onProgress(pct.clamp(0.02, 0.99), '$stage (${(pct * 100).round()}%)');
      if (status == 'failed') {
        throw Exception(st['error']?.toString() ?? 'FFmpeg 处理失败');
      }
      if (status == 'completed' && st['download_url'] != null) {
        return st['download_url'].toString();
      }
    }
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
    bool isVideo = true,
    Map<String, String>? extraHeaders,
    Map<String, dynamic>? customJobPayload,
  }) async {
    var effectiveUrl = relativeOrFullUrl;
    final baseDir = await resolveDownloadDirectory();
    final targetFile =
        File('${baseDir.path}${Platform.pathSeparator}$relativeTargetPath');
    await targetFile.parent.create(recursive: true);
    final partFile = File('${targetFile.path}.part');
    final filenameOnly = targetFile.uri.pathSegments.last;

    if (customJobPayload != null) {
      final jobBody = Map<String, dynamic>.from(customJobPayload);
      jobBody['filename'] ??= filenameOnly;
      effectiveUrl = await _pollAsyncTranscodeJob(
        payload: jobBody,
        cancelToken: cancelToken,
        onProgress: onProgress,
      );
    } else {
      final tok = extractToken(relativeOrFullUrl);
      if (tok != null &&
          (relativeOrFullUrl.contains('/api/v1/audio') ||
              relativeOrFullUrl.contains('/api/v1/gif') ||
              (forceH264 &&
                  isVideo &&
                  relativeOrFullUrl.contains('/api/v1/stream')))) {
        final mode = relativeOrFullUrl.contains('/api/v1/gif')
            ? 'gif'
            : (relativeOrFullUrl.contains('/api/v1/audio')
                ? 'mp3'
                : 'h264_mp4');
        effectiveUrl = await _pollAsyncTranscodeJob(
          payload: {
            'token': tok,
            'mode': mode,
            'filename': filenameOnly,
            'use_aria2': true,
          },
          cancelToken: cancelToken,
          onProgress: onProgress,
        );
      }
    }

    final fullUrl = resolveUrl(effectiveUrl);
    final client = http.Client();
    IOSink? sink;
    var existingBytes = 0;
    if (await partFile.exists()) {
      existingBytes = await partFile.length();
    }

    try {
      final request = http.Request('GET', Uri.parse(fullUrl));
      if (extraHeaders != null) {
        request.headers.addAll(extraHeaders);
      }
      if (fullUrl.startsWith(_cleanBase())) {
        request.headers.addAll(_authHeaders());
      }
      if (existingBytes > 0) {
        request.headers['Range'] = 'bytes=$existingBytes-';
      }
      final response = await client.send(request);
      if (response.statusCode >= 400) {
        throw Exception('下载失败 (HTTP ${response.statusCode})');
      }

      final appendMode = existingBytes > 0 && response.statusCode == 206;
      if (!appendMode) {
        existingBytes = 0;
      }

      final contentLen = response.contentLength ?? 0;
      final total = contentLen > 0 ? existingBytes + contentLen : 0;
      var received = existingBytes;
      var sessionBytes = 0;
      final sw = Stopwatch()..start();

      final activeSink = partFile.openWrite(
          mode: appendMode ? FileMode.append : FileMode.write);
      sink = activeSink;

      await for (final chunk in response.stream) {
        if (cancelToken.isCanceled) {
          await activeSink.close();
          sink = null;
          if (await partFile.exists()) await partFile.delete();
          throw const DownloadCanceledException();
        }
        if (cancelToken.isPaused) {
          await activeSink.flush();
          await activeSink.close();
          sink = null;
          throw DownloadPausedException(received);
        }

        activeSink.add(chunk);
        received += chunk.length;
        sessionBytes += chunk.length;

        final secs = sw.elapsedMilliseconds / 1000.0;
        final speed = secs > 0.1 ? sessionBytes / secs : 0.0;
        final pct = total > 0 ? (received / total).clamp(0.0, 1.0) : 0.0;
        final text = total > 0
            ? '${(pct * 100).round()}% · ${_fmtBytes(received)} / ${_fmtBytes(total)} · ${_fmtBytes(speed)}/s'
            : '${_fmtBytes(received)} · ${_fmtBytes(speed)}/s';
        onProgress(pct, text);
      }

      await activeSink.flush();
      await activeSink.close();
      sink = null;

      var finalFile = targetFile;
      if (await finalFile.exists()) {
        final ts = DateTime.now().millisecondsSinceEpoch;
        final path = finalFile.path;
        final dot = path.lastIndexOf('.');
        finalFile = dot > 0
            ? File('${path.substring(0, dot)}_$ts${path.substring(dot)}')
            : File('${path}_$ts');
      }
      await partFile.rename(finalFile.path);
      return finalFile.path;
    } finally {
      await sink?.close();
      client.close();
    }
  }

  Future<Directory> resolveDownloadDirectory() async {
    if (customSaveDir != null && customSaveDir!.trim().isNotEmpty) {
      final d = Directory(customSaveDir!.trim());
      try {
        await d.create(recursive: true);
        return d;
      } catch (_) {}
    }
    if (!kIsWeb && Platform.isAndroid) {
      final publicDownloads =
          Directory('/storage/emulated/0/Download/OmniDown');
      try {
        await publicDownloads.create(recursive: true);
        final probe = File('${publicDownloads.path}/.probe');
        await probe.writeAsString('ok');
        await probe.delete();
        return publicDownloads;
      } catch (_) {
        final ext = await getExternalStorageDirectory();
        if (ext != null) return Directory('${ext.path}/Downloads');
      }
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
    final cleaned =
        name.replaceAll(RegExp(r'[\\/:*?"<>|\r\n\t]+'), '_').trim();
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
