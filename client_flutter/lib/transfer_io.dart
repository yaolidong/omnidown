part of 'api_service.dart';

class DownloadFailure implements Exception {
  const DownloadFailure(
    this.message, {
    this.status = 0,
    this.retryAfter,
    this.network = false,
  });
  final String message;
  final int status;
  final bool network;
  final Duration? retryAfter;

  @override
  String toString() => message;

  bool get expired => const {403, 404, 410}.contains(status);
  bool get transient =>
      network ||
      status == 408 ||
      status == 429 ||
      (status >= 500 && status < 600);

  factory DownloadFailure.response(int code, Map<String, String> headers) {
    if (code == 502 && headers['x-omnidown-error'] == 'expired') {
      code = 410;
    }
    final raw = headers['retry-after']?.trim() ?? '';
    final seconds = int.tryParse(raw);
    Duration? delay;
    if (seconds != null && seconds >= 0) {
      delay = Duration(seconds: math.min(seconds, 86400));
    } else if (raw.isNotEmpty) {
      try {
        delay = HttpDate.parse(raw).difference(DateTime.now());
        if (delay.isNegative) delay = Duration.zero;
      } on HttpException {
        // Invalid hints use the normal backoff.
      }
    }
    final message = switch (code) {
      401 => '服务密钥无效，请检查设置',
      403 || 404 || 410 => '链接失效或访问受限，请重新解析',
      416 => '服务器返回的续传位置与文件不匹配',
      429 => '请求过于频繁，请稍后重试',
      503 => '服务暂时不可用，请检查组件状态',
      _ => '下载失败（HTTP $code）',
    };
    return DownloadFailure(message, status: code, retryAfter: delay);
  }
}

DownloadFailure _safeFailure(Object error) {
  if (error is DownloadFailure) return error;
  if (error is TimeoutException) {
    return const DownloadFailure('请求超时，请重试', status: 408);
  }
  if (error is FileSystemException) {
    return const DownloadFailure('文件读写失败，请检查权限和可用空间');
  }
  if (error is HandshakeException) {
    return const DownloadFailure('安全连接失败，请检查服务证书');
  }
  if (error is SocketException ||
      error is http.ClientException ||
      error is HttpException) {
    return const DownloadFailure('网络连接中断，请检查网络后重试', network: true);
  }
  return const DownloadFailure('请求或响应格式无效');
}

Future<T> _retry<T>(
  DownloadCancelToken token,
  Future<T> Function() action,
) async {
  for (var attempt = 0; ; attempt++) {
    token.check();
    try {
      return await action();
    } on DownloadFailure catch (error) {
      final delay = error.retryAfter ?? Duration(milliseconds: 500 << attempt);
      if (!error.transient ||
          attempt >= 2 ||
          delay > const Duration(minutes: 2)) {
        rethrow;
      }
      await token._delay(delay);
    }
  }
}

String _requestId() {
  final random = math.Random.secure();
  return List.generate(
    16,
    (_) => random.nextInt(256).toRadixString(16).padLeft(2, '0'),
  ).join();
}

typedef _Progress = void Function(double progress, String label);

// RFC 9110 entity-tag without the weak prefix.
final _strongTag = RegExp(r'^"[\x21\x23-\x7e\x80-\xff]*"$');

bool _strongDate(String? modified, String? date) {
  if (modified == null || date == null) return false;
  try {
    final last = HttpDate.parse(modified);
    final sent = HttpDate.parse(date);
    // Require canonical IMF-fixdate and the conservative 60-second margin.
    return HttpDate.format(last) == modified &&
        HttpDate.format(sent) == date &&
        sent.difference(last) >= const Duration(seconds: 60);
  } on HttpException {
    return false;
  }
}

String? _resumeValidator(Map<String, String> headers) {
  // If-Range cannot use a date when an entity-tag is available, even a weak one.
  final etag = headers['etag'];
  if (etag != null) return _strongTag.hasMatch(etag) ? etag : null;
  final modified = headers['last-modified'];
  return _strongDate(modified, headers['date']) ? modified : null;
}

// Chain fixed-size blocks so a checkpoint hashes at most one unfinished block.
// The first 32 bytes hold the preceding digest (initially zero).
class _PrefixDigest {
  final _buffer = Uint8List(32 + 1024 * 1024);
  int _end = 32;

  Digest get _digest => sha256.convert(Uint8List.sublistView(_buffer, 0, _end));
  String get value => _digest.toString();

  void add(List<int> bytes) {
    var offset = 0;
    while (offset < bytes.length) {
      final count = math.min(bytes.length - offset, _buffer.length - _end);
      _buffer.setRange(_end, _end + count, bytes, offset);
      _end += count;
      offset += count;
      if (_end == _buffer.length) {
        _buffer.setRange(0, 32, _digest.bytes);
        _end = 32;
      }
    }
  }
}

Future<bool> _safeDirectory(Directory root, Directory child) async {
  var current = child.absolute;
  while (true) {
    if (await FileSystemEntity.type(current.path, followLinks: false) !=
        FileSystemEntityType.directory) {
      return false;
    }
    if (paths.equals(current.path, root.absolute.path)) return true;
    if (!paths.isWithin(root.absolute.path, current.path)) return false;
    current = current.parent;
  }
}

// Only called for a newly published private download. The random directory is
// part of pending_export, so old history and new requests cannot share a receipt.
Future<String> stageExport(File source, String key, {ExtractedMedia? item}) async {
  if (!RegExp(r'^[a-f0-9]{32}(/album/[0-9]+)?$').hasMatch(key)) {
    throw const DownloadFailure('无效的导出任务');
  }
  final random = math.Random.secure();
  final nonce = List.generate(16, (_) => random.nextInt(256).toRadixString(16).padLeft(2, '0')).join();
  final owner = Directory(paths.join(source.parent.path, key.replaceAll('/', '-')));
  await owner.create();
  if (!await _safeDirectory(source.parent, owner)) {
    throw const DownloadFailure('暂存目录无效');
  }
  final attempt = Directory(paths.join(owner.path, nonce));
  await attempt.create();
  if (!await _safeDirectory(owner, attempt)) throw const DownloadFailure('暂存目录无效');
  final dest = File(paths.join(attempt.path, paths.basename(source.path)));
  await dest.create(exclusive: true);
  await source.rename(dest.path);
  // Cancellation can run as soon as pendingExport is checkpointed, before export.
  const channel = MethodChannel('com.omnidown.app/media');
  try {
    final registered = await channel.invokeMethod<bool>('registerExport', {
      'path': dest.path, 'transferKey': key,
    });
    if (registered != true) throw const DownloadFailure('无法登记暂存文件');
  } on Exception {
    // Keep the verified download reachable even if the journal cannot be written.
    item?.pendingExport = dest.path;
    rethrow;
  }
  return dest.path;
}

Future<String?> recoverExport(ExtractedMedia item,
    Future<String?> Function(String key, String path) lookup) async {
  final path = item.pendingExport;
  if (path == null) return null;
  final saved = await lookup(item.transferKey, path);
  if (saved == null && !await File(path).exists()) item.pendingExport = null;
  return saved;
}

class _PartialFile {
  final File target;
  final File data;
  final File metadata;

  _PartialFile._(this.target, this.data, this.metadata);

  factory _PartialFile(Directory root, String relative, String identity) {
    final abs = paths.normalize(paths.join(root.absolute.path, relative));
    if (paths.isAbsolute(relative) ||
        !paths.isWithin(root.absolute.path, abs)) {
      throw const DownloadFailure('请检查下载目录和文件名');
    }
    final target = File(abs);
    final suffix = sha256
        .convert(utf8.encode(jsonEncode([identity, relative])))
        .toString()
        .substring(0, 24);
    final tmp = paths.join(target.parent.path, '.omnidown-$suffix.part');
    return _PartialFile._(target, File(tmp), File('$tmp.json'));
  }

  Future<void> reset() async {
    for (final f in [data, metadata]) {
      if (await f.exists()) await f.delete();
    }
  }

  Future<
    ({
      int size,
      int total,
      String? validator,
      String? destination,
      _PrefixDigest? digest,
    })
  >
  inspect(String source, DownloadCancelToken token) async {
    if (await data.exists() && await metadata.exists()) {
      try {
        final state =
            jsonDecode(await metadata.readAsString()) as Map<String, dynamic>;
        final total = state['total'] as int;
        final validator = state['validator'] as String;
        final size = state['size'] as int;
        final length = await data.length();
        final destination = state['destination'] as String;
        if (state['source'] == source &&
            (_strongTag.hasMatch(validator) ||
                _strongDate(validator, state['date'] as String?)) &&
            size > 0 &&
            size < total &&
            length >= size &&
            await FileSystemEntity.type(data.path, followLinks: false) ==
                FileSystemEntityType.file) {
          final digest = _PrefixDigest();
          var checked = 0;
          await for (final chunk in data.openRead(0, size)) {
            token.check(size);
            digest.add(chunk);
            checked += chunk.length;
          }
          if (checked == size &&
              digest.value == state['digest'] &&
              await data.length() == length) {
            token.check(size);
            // Bytes written after the last durable checkpoint are unverified.
            if (length > size) {
              final file = await data.open(mode: FileMode.append);
              try {
                await file.truncate(size);
              } finally {
                await file.close();
              }
            }
            return (
              size: size,
              total: total,
              validator: validator,
              destination: destination,
              digest: digest,
            );
          }
        }
      } on DownloadPausedException {
        rethrow;
      } on DownloadCanceledException {
        rethrow;
      } catch (_) {
        // A partial write to the sidecar cannot establish a safe offset.
      }
    }
    await reset();
    return (
      size: 0,
      total: 0,
      validator: null,
      destination: null,
      digest: null,
    );
  }

  Future<String> publish() async {
    // Reserve an unused name atomically, including when two jobs finish together.
    for (var n = 0; n < 10000; n++) {
      final file = n == 0
          ? target
          : File(
              '${paths.withoutExtension(target.path)} ($n)${paths.extension(target.path)}',
            );
      try {
        await file.create(exclusive: true);
      } on FileSystemException {
        if (await file.exists()) continue;
        rethrow;
      }
      try {
        await data.rename(file.path);
      } catch (_) {
        if (await file.exists() && await file.length() == 0) {
          await file.delete();
        }
        rethrow;
      }
      try {
        if (await metadata.exists()) await metadata.delete();
      } on FileSystemException {
        // The verified download was already committed.
      }
      return file.path;
    }
    throw const DownloadFailure('文件重名太多，请更换文件名');
  }
}

class _NativeTransfer {
  final OmniDownApiService service;
  final _PartialFile partial;
  final DownloadCancelToken token;
  final _Progress progress;

  _NativeTransfer(this.service, this.partial, this.token, this.progress);

  Future<(http.StreamedResponse, String)> _open(
    http.Client client,
    String url,
    Map<String, String>? extra,
    int size,
    String? validator,
    String? previous, {
    bool head = false,
    bool hls = false,
  }) async {
    var uri = Uri.parse(service.resolveUrl(url));
    if (!['http', 'https'].contains(uri.scheme) || uri.host.isEmpty) {
      throw const DownloadFailure('下载地址不可用');
    }
    final origin = uri.origin;
    for (var hop = 0; hop < 6; hop++) {
      token.check(size);
      if (!['http', 'https'].contains(uri.scheme) || uri.userInfo.isNotEmpty) {
        throw const DownloadFailure('下载地址不可用');
      }
      final request = http.Request(head ? 'HEAD' : 'GET', uri)..followRedirects = false;
      if (origin == uri.origin && (hls || !service.isServiceUrl(uri.toString()))) {
        for (final h in (extra ?? const <String, String>{}).entries) {
          if (const {
            'referer',
            'origin',
            'user-agent',
            'accept',
          }.contains(h.key.toLowerCase())) {
            request.headers[h.key] = h.value;
          }
        }
      }
      if (!hls && uri.origin == origin) {
        request.headers.addAll(service.headersFor(uri.toString()));
      }
      request.headers['Accept-Encoding'] = 'identity';
      final destination = sha256
          .convert(utf8.encode(uri.toString()))
          .toString();
      if (size > 0 && destination == previous) {
        request.headers['Range'] = 'bytes=$size-';
        request.headers['If-Range'] = validator!;
      }
      final response = await client
          .send(request)
          .timeout(const Duration(seconds: 35));
      if (!service.isServiceUrl(uri.toString()) &&
          const {301, 302, 303, 307, 308}.contains(response.statusCode) &&
          response.headers['location'] != null) {
        await response.stream.listen(null).cancel();
        final next = uri.resolve(response.headers['location']!);
        if (uri.scheme == 'https' && next.scheme != 'https') {
          throw const DownloadFailure('拒绝不安全的下载重定向');
        }
        uri = next;
        continue;
      }
      return (response, destination);
    }
    throw const DownloadFailure('下载重定向次数过多');
  }

  Future<String> receive(
    String url,
    Map<String, String>? headers, {
    bool parallelRanges = false,
  }) {
    var reset = false;
    return _retry(token, () async {
      try {
        final probe = parallelRanges;
        parallelRanges = false;
        return await _receive(url, headers, parallelRanges: probe);
      } on _RangeFallback {
        token.check();
        await partial.reset();
        return _receive(url, headers);
      } on DownloadFailure catch (error) {
        if (error.status != 416 || reset) rethrow;
        reset = true;
        await partial.reset();
        token.check();
        return _receive(url, headers);
      }
    });
  }

  static bool _isTextTarget(String path) {
    final ext = paths.extension(path).toLowerCase();
    return const {'.srt', '.vtt', '.ass', '.ssa', '.lrc', '.txt'}.contains(ext);
  }

  static String? _rejectPrefixBytes(List<int> raw) {
    var start = 0;
    if (raw.length >= 3 &&
        raw[0] == 0xEF &&
        raw[1] == 0xBB &&
        raw[2] == 0xBF) {
      start = 3;
    }
    while (start < raw.length && raw[start] <= 0x20) {
      start++;
    }
    if (start >= raw.length) return null;
    final sample = String.fromCharCodes(
      raw.sublist(start, math.min(raw.length, start + 96)),
    ).toLowerCase();
    if (sample.startsWith('#extm3u')) {
      return '检测到 HLS 流媒体索引（.m3u8），手机直连无法保存为 MP4，请连接服务端下载';
    }
    if (sample.startsWith('<mpd') ||
        (sample.startsWith('<?xml') && sample.contains('<mpd'))) {
      return '检测到 DASH 流媒体索引，手机直连无法保存为 MP4，请连接服务端下载';
    }
    if (sample.startsWith('<!doctype html') || sample.startsWith('<html')) {
      return '响应不是可下载的媒体，请检查登录状态';
    }
    return null;
  }

  Future<String> _receive(
    String url,
    Map<String, String>? headers, {
    bool parallelRanges = false,
  }) async {
    final source = sha256
        .convert(utf8.encode(service.resolveUrl(url)))
        .toString();
    final old = await partial.inspect(source, token);
    var received = old.size;
    var resumable = false;
    final client = http.Client();

    try {
      final ranged = parallelRanges && received == 0
          ? await token._wait(_ParallelRanges.probe(this, client, url, headers))
          : null;
      final (response, destination) = ranged != null
          ? (ranged, source)
          : await token._wait(
              _open(client, url, headers, received, old.validator, old.destination),
            );
      token.check(received);
      final status = response.statusCode;
      if (status != 200 && status != 206) {
        throw DownloadFailure.response(status, response.headers);
      }
      final type = response.headers['content-type']?.toLowerCase() ?? '';
      if (type.contains('mpegurl') || type.contains('dash+xml')) {
        throw const DownloadFailure(
          '检测到 HLS/DASH 流媒体索引（.m3u8），手机直连无法保存为 MP4，请连接服务端下载',
        );
      }
      if (type.startsWith('text/html') ||
          type.startsWith('application/json') ||
          type.startsWith('application/xhtml') ||
          (response.headers['content-encoding'] ?? 'identity') != 'identity') {
        throw const DownloadFailure('响应不是可下载的媒体，请检查登录状态');
      }
      final validator = _resumeValidator(response.headers);
      final contentLength = response.contentLength;
      var total = contentLength ?? 0;
      if (status == 206) {
        final match = RegExp(r'^bytes (\d+)-(\d+)/(\d+)$')
            .firstMatch(response.headers['content-range'] ?? '');
        final start = int.tryParse(match?[1] ?? '');
        final end = int.tryParse(match?[2] ?? '');
        final size = int.tryParse(match?[3] ?? '');
        if (start != received ||
            size == null ||
            size <= received ||
            end != size - 1 ||
            (contentLength != null && received + contentLength != size) ||
            (received > 0 &&
                (destination != old.destination ||
                    size != old.total ||
                    validator == null ||
                    validator != old.validator))) {
          throw DownloadFailure.response(416, response.headers);
        }
        total = size;
      } else {
        await partial.reset();
        received = 0;
      }
      final digest = total > 0 && validator != null
          ? (received == 0 ? _PrefixDigest() : old.digest)
          : null;
      var checkpointSize = received;
      Future<void> checkpoint() async {
        if (digest == null || received == checkpointSize) return;
        await partial.metadata.writeAsString(
          jsonEncode({
            'size': received,
            'digest': digest.value,
            'total': total,
            'validator': validator,
            if (response.headers['etag'] == null) 'date': response.headers['date'],
            'source': source,
            'destination': destination,
          }),
          flush: true,
        );
        checkpointSize = received;
      }

      final sniffBinary = received == 0 && !_isTextTarget(partial.target.path);
      final sniffBuffer = <int>[];
      var discardPartial = false;
      final chunks = StreamIterator(response.stream);
      resumable = digest != null;
      final file = await partial.data.open(
        mode: received > 0 ? FileMode.append : FileMode.write,
      );
      final timer = Stopwatch()..start();
      var session = 0;
      var lastProgress = -300;
      try {
        while (await token._wait(
          chunks.moveNext().timeout(const Duration(seconds: 45)),
        )) {
          final chunk = chunks.current;
          if (total > 0 && received + chunk.length > total) {
            throw const DownloadFailure('响应超出文件长度', status: 416);
          }
          token.check(received, resumable);
          if (sniffBinary && sniffBuffer.length < 128) {
            final need = 128 - sniffBuffer.length;
            sniffBuffer.addAll(
              chunk.length <= need ? chunk : chunk.sublist(0, need),
            );
            final rejected = _rejectPrefixBytes(sniffBuffer);
            if (rejected != null) {
              discardPartial = true;
              throw DownloadFailure(rejected);
            }
          }
          await file.writeFrom(chunk);
          digest?.add(chunk);
          received += chunk.length;
          if (digest != null && received - checkpointSize >= 8 * 1024 * 1024) {
            await checkpoint();
          }
          session += chunk.length;
          if (timer.elapsedMilliseconds - lastProgress >= 250 ||
              received == total) {
            lastProgress = timer.elapsedMilliseconds;
            final speed =
                session * 1000 / math.max(1, timer.elapsedMilliseconds);
            final pct = total > 0 ? (received / total).clamp(0.0, 0.99) : 0.0;
            final done = OmniDownApiService._fmtBytes(received);
            final bound = total > 0
                ? ' / ${OmniDownApiService._fmtBytes(total)}'
                : '';
            progress(
              pct,
              '$done$bound · ${OmniDownApiService._fmtBytes(speed)}/s',
            );
          }
          token.check(received, resumable);
        }
        await file.flush();
      } finally {
        unawaited(chunks.cancel());
        await file.close();
        if (discardPartial) {
          await partial.reset();
        } else if (!token.isCanceled && (received < total || token.isPaused)) {
          await checkpoint();
        }
      }
      token.check(received, resumable);
      if (received == 0 ||
          await partial.data.length() != received ||
          (total > 0 && received != total)) {
        throw const DownloadFailure('文件长度不符，请继续下载', status: 502);
      }
      return await partial.publish();
    } catch (error) {
      token.check(received, resumable);
      if (error is _RangeFallback) rethrow;
      throw _safeFailure(error);
    } finally {
      client.close();
    }
  }
}

class HlsPlaylist {
  const HlsPlaylist({
    this.masterVariantUrl,
    this.initUrl,
    this.segmentUrls = const [],
  });

  final String? masterVariantUrl;
  final String? initUrl;
  final List<String> segmentUrls;
}

HlsPlaylist parseHlsMediaPlaylist(String manifest, Uri baseUri) {
  final trimmed = manifest.trimLeft();
  if (!trimmed.startsWith('#EXTM3U')) {
    throw const DownloadFailure('无效的 HLS 索引文件（缺少 #EXTM3U）');
  }
  final lines = trimmed.split(RegExp(r'\r?\n'));
  String? bestMasterUrl;
  var bestBandwidth = -1;
  int? pendingBandwidth;
  String? initUrl;
  var sawEndList = false;
  final segments = <String>[];

  String resolveSafe(String raw) {
    final resolved = baseUri.resolve(raw.trim());
    if (!const {'http', 'https'}.contains(resolved.scheme.toLowerCase()) ||
        resolved.host.isEmpty ||
        (baseUri.scheme == 'https' && resolved.scheme != 'https')) {
      throw const DownloadFailure('HLS 分片地址不安全或无效');
    }
    return resolved.toString();
  }

  for (final rawLine in lines) {
    final line = rawLine.trim();
    if (line.isEmpty) continue;
    if (line.startsWith('#EXT-X-KEY:') || line.startsWith('#EXT-X-SESSION-KEY:')) {
      if (line.toUpperCase() != '#EXT-X-KEY:METHOD=NONE') {
        throw const DownloadFailure('该 HLS 视频已加密，手机直连无法解密，请连接服务端下载');
      }
      continue;
    }
    if (line.startsWith('#EXT-X-MEDIA:')) {
      final upper = line.toUpperCase();
      if (upper.contains('TYPE=AUDIO') && upper.contains('URI=')) {
        throw const DownloadFailure('该 HLS 视频包含独立音轨，手机直连暂不支持，请连接服务端下载');
      }
      continue;
    }
    if (line.startsWith('#EXT-X-DISCONTINUITY') ||
        line.startsWith('#EXT-X-BYTERANGE') ||
        line.startsWith('#EXT-X-GAP') ||
        line.startsWith('#EXT-X-PART') ||
        line.contains('BYTERANGE=')) {
      throw const DownloadFailure('该 HLS 分片结构较复杂，请连接服务端下载');
    }
    if (line.startsWith('#EXT-X-MAP:')) {
      final m = RegExp(r'URI="([^"]+)"').firstMatch(line);
      if (m != null && m.group(1) != null) {
        final mapped = resolveSafe(m.group(1)!);
        if (initUrl != null && initUrl != mapped) {
          throw const DownloadFailure('该 HLS 包含多段初始化头，请连接服务端下载');
        }
        initUrl = mapped;
      }
      continue;
    }
    if (line.startsWith('#EXT-X-ENDLIST')) {
      sawEndList = true;
      continue;
    }
    if (line.startsWith('#EXT-X-STREAM-INF:')) {
      final bwMatch = RegExp(r'BANDWIDTH=(\d+)').firstMatch(line);
      pendingBandwidth = int.tryParse(bwMatch?.group(1) ?? '') ?? 0;
      continue;
    }
    if (line.startsWith('#')) continue;

    if (pendingBandwidth != null) {
      final candidate = resolveSafe(line);
      if (pendingBandwidth > bestBandwidth) {
        bestBandwidth = pendingBandwidth;
        bestMasterUrl = candidate;
      }
      pendingBandwidth = null;
    } else {
      segments.add(resolveSafe(line));
      if (segments.length > 2000) {
        throw const DownloadFailure('该 HLS 分片数量过多，请连接服务端下载');
      }
    }
  }

  if (bestMasterUrl != null && segments.isEmpty) {
    return HlsPlaylist(masterVariantUrl: bestMasterUrl);
  }
  if (segments.isEmpty) {
    throw const DownloadFailure('未在 HLS 索引中找到可下载分片');
  }
  if (!sawEndList) {
    throw const DownloadFailure('暂不支持手机直连下载实时直播 HLS 流，请连接服务端下载');
  }
  return HlsPlaylist(initUrl: initUrl, segmentUrls: segments);
}

bool _looksLikeValidHlsSegment(List<int> bytes, {required bool isFmp4}) {
  if (bytes.length < 4) return false;
  if (isFmp4) {
    // ISO BMFF box header: bytes 4..7 typically 'ftyp', 'styp', 'moof', 'sidx', 'moov'
    if (bytes.length < 8) return false;
    final box = String.fromCharCodes(bytes.sublist(4, 8));
    return const {'ftyp', 'styp', 'moof', 'sidx', 'moov', 'mdat'}.contains(box);
  }
  // MPEG-TS sync byte 0x47 at byte 0 (or ID3-tagged AAC/TS)
  if (bytes[0] == 0x47) return true;
  if (bytes[0] == 0x49 && bytes[1] == 0x44 && bytes[2] == 0x33) return true;
  // Also tolerate fMP4 segments without explicit EXT-X-MAP
  if (bytes.length >= 8) {
    final box = String.fromCharCodes(bytes.sublist(4, 8));
    if (const {'ftyp', 'styp', 'moof'}.contains(box)) return true;
  }
  return false;
}

Future<void> cleanupOrphanMuxTemps(Directory dir) async {
  try {
    if (!await dir.exists()) return;
    final cutoff = DateTime.now().subtract(const Duration(minutes: 10));
    final muxTempRe = RegExp(
      r'^(?:\.mux_[va]_[0-9a-f]{32}\.(?:mp4|m4a)|.*\.mux_[0-9a-f]{32}\.mp4|.*\.hls_[0-9a-f]{32}\.(?:ts|mp4)|.*\.remux_[0-9a-f]{32}\.mp4)$',
    );
    await for (final entity in dir.list(recursive: true, followLinks: false)) {
      if (entity is! File) continue;
      final name = paths.basename(entity.path);
      if (name.startsWith('.omnidown-')) continue; // Keep resumable .part checkpoints!
      if (!muxTempRe.hasMatch(name)) continue;
      try {
        final stat = await entity.stat();
        if (stat.modified.isBefore(cutoff)) {
          await entity.delete();
        }
      } catch (_) {}
    }
  } catch (_) {}
}

Future<String> _downloadAndMuxDash(
  OmniDownApiService service,
  _PartialFile partial,
  String videoUrl,
  String audioUrl,
  Map<String, String>? extraHeaders,
  DownloadCancelToken token,
  _Progress onProgress,
) async {
  final cache = _MuxCache(partial);
  final source = _muxHash([service.resolveUrl(videoUrl), service.resolveUrl(audioUrl), extraHeaders]);
  final nonce = _requestId();
  final outTmp = File('${partial.target.path}.mux_$nonce.mp4');
  var published = false;
  const mediaCh = MethodChannel('com.omnidown.app/media');
  var muxDispatched = false;
  try {
    await cache.prepare();
    final savedVideo = await _dashTrack(
      _NativeTransfer(service, partial, token,
          (p, label) => onProgress(p * 0.78, '视频轨 · $label')),
      cache.slot('video.mp4', source), videoUrl, extraHeaders,
    );
    token.check(0, false);
    final savedAudio = await _dashTrack(
      _NativeTransfer(service, partial, token,
          (p, label) => onProgress(0.78 + p * 0.16, '音频轨 · $label')),
      cache.slot('audio.m4a', source), audioUrl, extraHeaders,
    );
    token.check(0, false);
    onProgress(0.96, '合并音视频中…');
    await savedAudio.verify(token);
    await savedVideo.verify(token);
    muxDispatched = true;
    final muxed = await token._wait(
      mediaCh.invokeMethod<bool>('muxAudioVideo', {
        'videoPath': savedVideo.file.path,
        'audioPath': savedAudio.file.path,
        'outputPath': outTmp.path,
        'opId': nonce,
      }),
    );
    token.check(0, false);
    if (muxed != true || !await outTmp.exists() || await outTmp.length() == 0) {
      throw const DownloadFailure('本机合并音视频失败，请连接服务端下载');
    }
    await savedVideo.verify(token);
    await savedAudio.verify(token);
    await partial.reset();
    await outTmp.rename(partial.data.path);
    final result = await partial.publish();
    published = true;
    return result;
  } on DownloadPausedException {
    if (muxDispatched) {
      unawaited(mediaCh.invokeMethod('cancelMux', {'opId': nonce}).catchError((_) {}));
    }
    throw DownloadPausedException(cache.bytes, resumable: cache.bytes > 0);
  } on DownloadCanceledException {
    if (muxDispatched) {
      unawaited(mediaCh.invokeMethod('cancelMux', {'opId': nonce}).catchError((_) {}));
    }
    rethrow;
  } on MissingPluginException {
    throw const DownloadFailure('当前平台暂不支持本机 DASH 合流，请连接服务端下载');
  } on PlatformException catch (e) {
    throw DownloadFailure('本机合流失败：${e.message ?? e.code}');
  } finally {
    await cache.clear(keepCheckpoints: !published && !token.isCanceled);
    if (await outTmp.exists()) {
      try {
        await outTmp.delete();
      } catch (_) {}
    }
  }
}

Future<String> _downloadAndRemuxHls(
  OmniDownApiService service,
  _PartialFile partial,
  String m3u8Url,
  Map<String, String>? extraHeaders,
  DownloadCancelToken token,
  _Progress onProgress,
) async {
  final client = http.Client();
  void closeClientOnStop() {
    try {
      client.close();
    } catch (_) {}
  }
  token.addInterrupt(closeClientOnStop);
  final nonce = _requestId();
  final cache = _MuxCache(partial);
  final transfer = _NativeTransfer(service, partial, token, onProgress);
  var published = false;
  File? rawJoined;
  final outTmp = File('${partial.target.path}.remux_$nonce.mp4');
  const mediaCh = MethodChannel('com.omnidown.app/media');
  var muxDispatched = false;

  Future<(Uri, List<int>, String?)> fetchBytesOnce(
    String targetUrl, {
    required bool expectPlaylist,
  }) async {
    try {
      var uri = Uri.parse(service.resolveUrl(targetUrl));
      final origin = uri.origin;
      for (var hop = 0; hop < 6; hop++) {
        token.check(0, false);
        if (!const {'http', 'https'}.contains(uri.scheme) || uri.userInfo.isNotEmpty) {
          throw const DownloadFailure('HLS 地址无效');
        }
        final req = http.Request('GET', uri)..followRedirects = false;
        req.headers['Accept-Encoding'] = 'identity';
        if (uri.origin == origin) {
          for (final h in (extraHeaders ?? const <String, String>{}).entries) {
            if (const {'referer', 'origin', 'user-agent', 'accept'}
                .contains(h.key.toLowerCase())) {
              req.headers[h.key] = h.value;
            }
          }
        }
        final resp = await token._wait(
          client.send(req).timeout(const Duration(seconds: 25)),
        );
        if (const {301, 302, 303, 307, 308}.contains(resp.statusCode) &&
            resp.headers['location'] != null) {
          await resp.stream.listen(null).cancel();
          final next = uri.resolve(resp.headers['location']!);
          if (uri.scheme == 'https' && next.scheme != 'https') {
            throw const DownloadFailure('拒绝不安全的 HLS 重定向');
          }
          uri = next;
          continue;
        }
        if (resp.statusCode != 200) {
          unawaited(resp.stream.listen(null, onError: (Object _) {}).cancel());
          throw DownloadFailure.response(resp.statusCode, resp.headers);
        }
        final ctype = (resp.headers['content-type'] ?? '').toLowerCase();
        if (ctype.startsWith('text/html') ||
            ctype.startsWith('application/json') ||
            ctype.startsWith('application/xhtml')) {
          unawaited(resp.stream.listen(null, onError: (Object _) {}).cancel());
          throw const DownloadFailure('HLS 分片返回了风控或登录页面，请检查登录状态或连接服务端');
        }
        final body = await token._wait(
          resp.stream.toBytes().timeout(const Duration(seconds: 35)),
        );
        if (!expectPlaylist && body.isEmpty) {
          throw const DownloadFailure('HLS 分片数据为空，请重试', status: 502);
        }
        final destination = sha256.convert(utf8.encode(uri.toString())).toString();
        if (resp.contentLength != null && resp.contentLength != body.length &&
            (resp.headers['content-encoding'] ?? 'identity') == 'identity') {
          throw const DownloadFailure('HLS 分片长度不符', status: 502);
        }
        return (uri, body, _muxEntity(resp, destination, body.length));
      }
      throw const DownloadFailure('HLS 重定向次数过多');
    } on DownloadPausedException {
      rethrow;
    } on DownloadCanceledException {
      rethrow;
    } on DownloadFailure {
      rethrow;
    } catch (error) {
      // If pause/cancel closed the HTTP client mid-flight, prioritize the user stop state
      // instead of misreporting ClientException as a network error.
      token.check(0, false);
      throw _safeFailure(error);
    }
  }

  Future<(Uri, List<int>, String?)> fetchBytes(
    String targetUrl, {
    bool expectPlaylist = false,
  }) =>
      _retry(
        token,
        () => fetchBytesOnce(targetUrl, expectPlaylist: expectPlaylist),
      );

  try {
    onProgress(0.02, '读取 HLS 索引…');
    var (playlistUri, manifestBytes, _) =
        await fetchBytes(m3u8Url, expectPlaylist: true);
    final identity = <Object?>[service.resolveUrl(m3u8Url), extraHeaders,
      playlistUri.toString(), sha256.convert(manifestBytes).toString()];
    var playlist = parseHlsMediaPlaylist(
      utf8.decode(manifestBytes, allowMalformed: true),
      playlistUri,
    );
    if (playlist.masterVariantUrl != null) {
      final child =
          await fetchBytes(playlist.masterVariantUrl!, expectPlaylist: true);
      playlistUri = child.$1;
      identity.addAll([playlistUri.toString(), sha256.convert(child.$2).toString()]);
      playlist = parseHlsMediaPlaylist(
        utf8.decode(child.$2, allowMalformed: true),
        playlistUri,
      );
    }
    final isFmp4 = playlist.initUrl != null;
    rawJoined = File(
      '${partial.target.path}.hls_$nonce.${isFmp4 ? 'mp4' : 'ts'}',
    );
    final allParts = <String>[
      if (playlist.initUrl != null) playlist.initUrl!,
      ...playlist.segmentUrls,
    ];
    if (playlist.segmentUrls.isEmpty) throw const DownloadFailure('无效的 HLS 子索引');
    await cache.prepare();
    final source = _muxHash(identity);
    var completedCount = 0;
    Future<List<int>> segment(int i) async {
      final url = allParts[i];
      final slot = cache.slot('seg-$i', _muxHash([source, url]));
      final probe = await _probeMux(slot, transfer, client, url, extraHeaders, hls: true);
      final segmentBytes = BytesBuilder(copy: false);
      final old = probe == null ? null : await slot.inspect(
        probe.entity, probe.total, token, segment: segmentBytes,
      );
      final List<int> bytes;
      if (old != null) {
        bytes = segmentBytes.takeBytes();
      } else {
        await slot.reset();
        final response = await fetchBytes(url);
        bytes = response.$2;
        final rejected = _NativeTransfer._rejectPrefixBytes(bytes);
        if (rejected != null) throw DownloadFailure(rejected);
        if (bytes.length >= 16 && !_looksLikeValidHlsSegment(bytes, isFmp4: isFmp4)) {
          throw const DownloadFailure('HLS 分片格式无法识别，请连接服务端下载');
        }
        final entity = response.$3;
        if (entity != null) {
          await slot.data.create(exclusive: true);
          await slot.data.writeAsBytes(bytes, flush: true);
          final digest = _PrefixDigest()..add(bytes);
          await slot.save(entity, bytes.length, digest.value);
        }
      }
      token.check();
      completedCount++;
      final pct = (completedCount / allParts.length * 0.90).clamp(0.02, 0.90);
      onProgress(pct, '拉取分片 $completedCount/${allParts.length}');
      return bytes;
    }

    final joinedDigest = _PrefixDigest();
    var joinedSize = 0;
    final sink = rawJoined.openWrite();
    const concurrency = 4;
    try {
      for (var batchStart = 0;
          batchStart < allParts.length;
          batchStart += concurrency) {
        token.check(0, false);
        final batchEnd = math.min(allParts.length, batchStart + concurrency);
        final batch = await Future.wait([
          for (var i = batchStart; i < batchEnd; i++) segment(i),
        ]);
        // Wait for every writer, including on failure, before cleanup or retry.
        token.check();
        for (final bytes in batch) {
          token.check();
          joinedDigest.add(bytes);
          joinedSize += bytes.length;
          sink.add(bytes);
        }
      }
      await sink.flush();
    } finally {
      await sink.close();
    }
    token.check(0, false);
    onProgress(0.94, '封装 MP4 中…');
    final input = _MuxInput(rawJoined, joinedSize, joinedDigest.value);
    await input.verify(token);
    muxDispatched = true;
    final muxed = await token._wait(
      mediaCh.invokeMethod<bool>('remuxStreamToMp4', {
        'inputPath': rawJoined.path,
        'outputPath': outTmp.path,
        'opId': nonce,
      }),
    );
    token.check(0, false);
    if (muxed != true || !await outTmp.exists() || await outTmp.length() == 0) {
      throw const DownloadFailure('本机封装 MP4 失败，请连接服务端下载');
    }
    await input.verify(token);
    await partial.reset();
    await outTmp.rename(partial.data.path);
    final result = await partial.publish();
    published = true;
    return result;
  } on DownloadPausedException {
    if (muxDispatched) {
      unawaited(mediaCh.invokeMethod('cancelMux', {'opId': nonce}).catchError((_) {}));
    }
    throw DownloadPausedException(cache.bytes, resumable: cache.bytes > 0);
  } on DownloadCanceledException {
    if (muxDispatched) {
      unawaited(mediaCh.invokeMethod('cancelMux', {'opId': nonce}).catchError((_) {}));
    }
    rethrow;
  } on MissingPluginException {
    throw const DownloadFailure('当前平台暂不支持本机 HLS 封装，请连接服务端下载');
  } on PlatformException catch (e) {
    token.check(0, false);
    throw DownloadFailure('本机 HLS 封装失败：${e.message ?? e.code}');
  } on DownloadFailure {
    rethrow;
  } catch (error) {
    if (token.isPaused || token.isCanceled) {
      if (muxDispatched) {
        unawaited(mediaCh.invokeMethod('cancelMux', {'opId': nonce}).catchError((_) {}));
      }
      token.check(0, false);
    }
    throw _safeFailure(error);
  } finally {
    await cache.clear(keepCheckpoints: !published && !token.isCanceled);
    token.removeInterrupt(closeClientOnStop);
    client.close();
    if (rawJoined != null && await rawJoined.exists()) {
      try {
        await rawJoined.delete();
      } catch (_) {}
    }
    if (await outTmp.exists()) {
      try {
        await outTmp.delete();
      } catch (_) {}
    }
  }
}
