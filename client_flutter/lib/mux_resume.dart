part of 'api_service.dart';

String _muxHash(Object value) => sha256.convert(utf8.encode(jsonEncode(value))).toString();

// The parent .part name already binds transferKey and relative target path.
// No file path or HTTP header is ever taken from a checkpoint.
class _MuxCache {
  _MuxCache(_PartialFile partial) : dir = Directory('${partial.data.path}.mux');
  final Directory dir;
  final saved = <String, int>{};
  int get bytes => saved.values.fold(0, (n, size) => n + size);

  Future<void> prepare() async {
    await dir.create();
    if (!await _safeDirectory(dir.parent, dir)) {
      throw const DownloadFailure('合流暂存目录无效');
    }
  }

  Future<void> clear({bool keepCheckpoints = false}) async {
    try {
      if (!await _safeDirectory(dir.parent, dir)) return;
      final owned = RegExp(r'^(video\.mp4|audio\.m4a|seg-\d{1,4})(\.json(?:\.new)?)?$');
      var retained = false;
      await for (final entry in dir.list(followLinks: false)) {
        final match = owned.firstMatch(paths.basename(entry.path));
        if (match == null || entry is Directory || (keepCheckpoints &&
            entry is File && match[2] != '.json.new' &&
            await FileSystemEntity.type(paths.join(dir.path, '${match[1]}.json'),
                followLinks: false) == FileSystemEntityType.file)) {
          retained = true;
          continue;
        }
        await entry.delete();
      }
      if (!retained) await dir.delete();
    } on FileSystemException {
      // A published result remains valid even if storage is unmounted.
    }
  }

  _MuxSlot slot(String name, String source) => _MuxSlot(this, name, source);
}

class _MuxSlot {
  _MuxSlot(this.cache, this.name, this.source);
  final _MuxCache cache;
  final String name;
  final String source;
  late final data = File(paths.join(cache.dir.path, name));
  late final meta = File('${data.path}.json');

  Future<void> reset() async {
    cache.saved.remove(name);
    for (final f in [meta, data]) {
      final type = await FileSystemEntity.type(f.path, followLinks: false);
      if (type == FileSystemEntityType.link) {
        await Link(f.path).delete();
      } else if (type != FileSystemEntityType.notFound) {
        await f.delete();
      }
    }
  }

  // The ETag itself can contain sensitive data. Recover it from a fresh HEAD.
  String _seal(String entity, int size, String digest) =>
      _muxHash([cache.dir.path, name, source, entity, size, digest]);

  Future<void> save(String entity, int size, String digest) async {
    final tmp = File('${meta.path}.new');
    if (await FileSystemEntity.type(tmp.path, followLinks: false) != FileSystemEntityType.notFound) {
      await tmp.delete();
    }
    await tmp.create(exclusive: true);
    await tmp.writeAsString(jsonEncode({
      'size': size, 'seal': _seal(entity, size, digest),
    }), flush: true);
    await tmp.rename(meta.path);
    cache.saved[name] = size;
  }

  Future<({int size, _PrefixDigest digest})?> inspect(
    String entity, int total, DownloadCancelToken token, {BytesBuilder? segment}
  ) async {
    try {
      for (final f in [data, meta]) {
        if (await FileSystemEntity.type(f.path, followLinks: false) != FileSystemEntityType.file) return null;
      }
      if (await meta.length() > 512) return null;
      final state = jsonDecode(await meta.readAsString());
      final size = state['size'] as int;
      if (size <= 0 || size > total || (segment != null && size != total) ||
          await data.length() < size) {
        return null;
      }
      final digest = _PrefixDigest();
      var count = 0;
      await for (final chunk in data.openRead(0, size)) {
        token.check();
        count += chunk.length;
        digest.add(chunk);
        segment?.add(chunk);
      }
      if (count != size || state['seal'] != _seal(entity, size, digest.value)) return null;
      if (await data.length() != size) {
        final file = await data.open(mode: FileMode.append);
        try {
          await file.truncate(size);
        } finally {
          await file.close();
        }
      }
      cache.saved[name] = size;
      return (size: size, digest: digest);
    } on DownloadPausedException {
      rethrow;
    } on DownloadCanceledException {
      rethrow;
    } catch (_) {
      return null;
    }
  }
}

String? _muxEntity(http.StreamedResponse response, String destination, int total) {
  final tag = response.headers['etag'];
  if (tag == null || !_strongTag.hasMatch(tag) || total <= 0 ||
      (response.headers['content-encoding'] ?? 'identity') != 'identity') {
    return null;
  }
  return _muxHash([destination, tag, total]);
}

// HEAD is optional. Unsupported, weak or inconsistent responses force a fresh GET.
Future<({String entity, int total, String tag, String destination})?> _probeMux(
  _MuxSlot slot, _NativeTransfer transfer, http.Client client, String url,
  Map<String, String>? headers, {bool hls = false}
) async {
  if (!await slot.meta.exists()) return null;
  try {
    final (response, destination) = await transfer.token._wait(
      transfer._open(client, url, headers, 0, null, null, head: true, hls: hls),
    );
    await response.stream.listen(null, onError: (Object _) {}).cancel();
    final total = response.contentLength ?? 0;
    final entity = _muxEntity(response, destination, total);
    if (response.statusCode != 200 || entity == null) return null;
    return (entity: entity, total: total, tag: response.headers['etag']!, destination: destination);
  } catch (_) {
    transfer.token.check();
    return null;
  }
}

// Pin the expected bytes in memory, independently of writable sidecars.
class _MuxInput {
  _MuxInput(this.file, this.size, this.digest);
  final File file;
  final int size;
  final String digest;

  Future<void> verify(DownloadCancelToken token) async {
    const changed = DownloadFailure('合流输入已变化，请重试');
    token.check();
    try {
      if (await FileSystemEntity.type(file.path, followLinks: false) != FileSystemEntityType.file ||
          await file.length() != size) {
        throw changed;
      }
      final actual = _PrefixDigest();
      var count = 0;
      await for (final chunk in file.openRead(0, size)) {
        token.check();
        actual.add(chunk);
        count += chunk.length;
      }
      if (count != size || actual.value != digest || await file.length() != size) {
        throw changed;
      }
    } on FileSystemException {
      token.check();
      throw changed;
    }
    token.check();
  }
}

Future<_MuxInput> _dashTrack(_NativeTransfer transfer, _MuxSlot slot,
    String url, Map<String, String>? headers) async {
  final token = transfer.token;
  return _retry(token, () async {
    final client = http.Client();
    try {
      final probe = await _probeMux(slot, transfer, client, url, headers);
      final old = probe == null ? null : await slot.inspect(probe.entity, probe.total, token);
      var offset = old?.size ?? 0;
      if (old != null && offset == probe!.total) {
        transfer.progress(1, '已校验');
        return _MuxInput(slot.data, offset, old.digest.value);
      }
      var (response, destination) = await token._wait(transfer._open(
        client, url, headers, offset, probe?.tag, probe?.destination,
      ));
      if (offset > 0 && (response.statusCode == 416 || response.statusCode == 206 &&
          (response.headers['content-range'] != 'bytes $offset-${probe!.total - 1}/${probe.total}' ||
           response.contentLength != probe.total - offset ||
           _muxEntity(response, destination, probe.total) != probe.entity))) {
        await response.stream.listen(null, onError: (Object _) {}).cancel();
        (response, destination) = await token._wait(transfer._open(
          client, url, headers, 0, null, null,
        ));
        offset = 0;
      }
      if (response.statusCode == 200) {
        offset = 0;
      } else if (response.statusCode != 206 || offset == 0) {
        throw DownloadFailure.response(response.statusCode, response.headers);
      }
      final type = response.headers['content-type']?.toLowerCase() ?? '';
      if (type.contains('mpegurl') || type.contains('dash+xml') || type.startsWith('text/html') ||
          type.startsWith('application/json') || type.startsWith('application/xhtml') ||
          (response.headers['content-encoding'] ?? 'identity') != 'identity') {
        throw const DownloadFailure('响应不是可下载的媒体，请检查登录状态');
      }
      if (offset == 0) await slot.reset();
      final total = offset + (response.contentLength ?? 0);
      final entity = _muxEntity(response, destination, total);
      final digest = offset == 0 ? _PrefixDigest() : old!.digest;
      final prefix = offset == 0 ? <int>[] : await slot.data.openRead(0, math.min(offset, 128)).expand((c) => c).toList();
      final chunks = StreamIterator(response.stream);
      final file = await slot.data.open(mode: offset == 0 ? FileMode.write : FileMode.append);
      var size = offset;
      var saved = offset;
      var valid = true;
      Future<void> checkpoint() async {
        if (!valid || entity == null || size == saved || token.isCanceled) return;
        await file.flush();
        await slot.save(entity, size, digest.value);
        saved = size;
      }
      final clock = Stopwatch()..start();
      var last = -250;
      try {
        while (await token._wait(chunks.moveNext().timeout(const Duration(seconds: 45)))) {
          final chunk = chunks.current;
          if (total > 0 && size + chunk.length > total) {
            valid = false;
            throw const DownloadFailure('响应超出文件长度');
          }
          if (prefix.length < 128) {
            prefix.addAll(chunk.take(128 - prefix.length));
            final rejected = _NativeTransfer._rejectPrefixBytes(prefix);
            if (rejected != null) {
              valid = false;
              throw DownloadFailure(rejected);
            }
          }
          await file.writeFrom(chunk);
          digest.add(chunk);
          size += chunk.length;
          if (size - saved >= 8 * 1024 * 1024) await checkpoint();
          if (clock.elapsedMilliseconds - last >= 250 || size == total) {
            last = clock.elapsedMilliseconds;
            transfer.progress(total > 0 ? size / total : 0, OmniDownApiService._fmtBytes(size));
          }
          token.check();
        }
      } finally {
        unawaited(chunks.cancel());
        try {
          await checkpoint();
        } finally {
          await file.close();
        }
        if (!valid) await slot.reset();
      }
      if (size == 0 || (total > 0 && size != total) || await slot.data.length() != size) {
        throw const DownloadFailure('文件长度不符，请继续下载', status: 502);
      }
      return _MuxInput(slot.data, size, digest.value);
    } catch (error) {
      token.check();
      throw _safeFailure(error);
    } finally {
      client.close();
    }
  });
}
