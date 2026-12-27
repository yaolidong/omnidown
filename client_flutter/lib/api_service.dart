import 'dart:convert';
import 'dart:io';

import 'package:flutter/foundation.dart';
import 'package:http/http.dart' as http;
import 'package:path_provider/path_provider.dart';

import 'models.dart';

class OmniDownApiService {
  String baseUrl;

  OmniDownApiService(this.baseUrl);

  static String defaultBaseUrl() {
    if (!kIsWeb && Platform.isAndroid) {
      return 'http://10.0.2.2:8080';
    }
    return 'http://127.0.0.1:8080';
  }

  String _cleanBase() {
    var s = baseUrl.trim();
    while (s.endsWith('/')) {
      s = s.substring(0, s.length - 1);
    }
    return s;
  }

  String resolveUrl(String pathOrUrl) {
    if (pathOrUrl.startsWith('http://') || pathOrUrl.startsWith('https://')) {
      return pathOrUrl;
    }
    final prefix = pathOrUrl.startsWith('/') ? '' : '/';
    return '${_cleanBase()}$prefix$pathOrUrl';
  }

  Future<Map<String, dynamic>> checkHealth() async {
    final uri = Uri.parse('${_cleanBase()}/api/v1/health');
    final resp = await http.get(uri).timeout(const Duration(seconds: 6));
    if (resp.statusCode != 200) {
      throw Exception('HTTP ${resp.statusCode}');
    }
    return jsonDecode(utf8.decode(resp.bodyBytes)) as Map<String, dynamic>;
  }

  Future<ExtractBatchResult> extract(String text, {String preset = 'best'}) async {
    final uri = Uri.parse('${_cleanBase()}/api/v1/extract');
    final resp = await http
        .post(
          uri,
          headers: {'Content-Type': 'application/json'},
          body: jsonEncode({'text': text, 'quality_preset': preset}),
        )
        .timeout(const Duration(seconds: 45));

    final decoded = jsonDecode(utf8.decode(resp.bodyBytes)) as Map<String, dynamic>;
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

  Future<Map<String, dynamic>> fetchCookieStatus() async {
    final uri = Uri.parse('${_cleanBase()}/api/v1/settings/cookies');
    final resp = await http.get(uri).timeout(const Duration(seconds: 6));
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
          headers: {'Content-Type': 'application/json'},
          body: jsonEncode({'platform': platform, 'cookie': cookie}),
        )
        .timeout(const Duration(seconds: 8));
    if (resp.statusCode >= 400) {
      throw Exception('HTTP ${resp.statusCode}');
    }
  }

  Future<String> downloadToDevice({
    required String relativeOrFullUrl,
    required String suggestedFilename,
    required void Function(double progress, String label) onProgress,
  }) async {
    final fullUrl = resolveUrl(relativeOrFullUrl);
    final client = http.Client();
    IOSink? sink;
    try {
      final request = http.Request('GET', Uri.parse(fullUrl));
      final response = await client.send(request);
      if (response.statusCode >= 400) {
        throw Exception('下载失败 (HTTP ${response.statusCode})');
      }

      final saveDir = await _resolveDownloadDirectory();
      if (!await saveDir.exists()) {
        await saveDir.create(recursive: true);
      }

      final safeName = _sanitizeFileName(suggestedFilename);
      var outFile = File('${saveDir.path}${Platform.pathSeparator}$safeName');
      if (await outFile.exists()) {
        final dot = safeName.lastIndexOf('.');
        final ts = DateTime.now().millisecondsSinceEpoch;
        if (dot > 0) {
          outFile = File(
              '${saveDir.path}${Platform.pathSeparator}${safeName.substring(0, dot)}_$ts${safeName.substring(dot)}');
        } else {
          outFile = File('${saveDir.path}${Platform.pathSeparator}${safeName}_$ts');
        }
      }

      final total = response.contentLength ?? 0;
      var received = 0;
      final sw = Stopwatch()..start();
      sink = outFile.openWrite();

      await for (final chunk in response.stream) {
        sink.add(chunk);
        received += chunk.length;
        final secs = sw.elapsedMilliseconds / 1000.0;
        final speed = secs > 0.1 ? received / secs : 0.0;
        final pct = total > 0 ? (received / total).clamp(0.0, 1.0) : 0.0;
        final text = total > 0
            ? '${(pct * 100).round()}% · ${_fmtBytes(received)} / ${_fmtBytes(total)} · ${_fmtBytes(speed)}/s'
            : '${_fmtBytes(received)} · ${_fmtBytes(speed)}/s';
        onProgress(pct, text);
      }

      await sink.flush();
      await sink.close();
      sink = null;
      return outFile.path;
    } finally {
      await sink?.close();
      client.close();
    }
  }

  Future<Directory> _resolveDownloadDirectory() async {
    if (Platform.isAndroid) {
      final publicDownloads = Directory('/storage/emulated/0/Download/OmniDown');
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
      if (dl != null) return Directory('${dl.path}${Platform.pathSeparator}OmniDown');
    } catch (_) {}
    final docs = await getApplicationDocumentsDirectory();
    return Directory('${docs.path}${Platform.pathSeparator}OmniDown');
  }

  static String _sanitizeFileName(String name) {
    final cleaned = name.replaceAll(RegExp(r'[\\/:*?"<>|\r\n\t]+'), '_').trim();
    if (cleaned.isEmpty) return 'omnidown_media.mp4';
    return cleaned.length > 90 ? cleaned.substring(0, 90) : cleaned;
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
