part of 'api_service.dart';

// Only the ordinary file writer consumes this stream. No worker owns a file
// handle, so checkpoints always describe a contiguous, verified prefix.
class _RangeFallback implements Exception {
  const _RangeFallback();
}

class _ParallelRanges {
  static const _block = 1024 * 1024;
  final http.Client client;
  final Uri uri;
  final Map<String, String> headers;
  final DownloadCancelToken token;

  _ParallelRanges(this.client, this.uri, this.headers, this.token);

  static Future<http.StreamedResponse?> probe(
    _NativeTransfer transfer,
    http.Client client,
    String url,
    Map<String, String>? extra,
  ) async {
    final uri = Uri.tryParse(url);
    if (uri == null ||
        !const {'http', 'https'}.contains(uri.scheme) ||
        uri.host.isEmpty ||
        uri.userInfo.isNotEmpty ||
        transfer.service.isServiceUrl(url) ||
        uri.pathSegments.contains('api') ||
        RegExp(r'\.(m3u8?|mpd)$', caseSensitive: false).hasMatch(uri.path) ||
        _NativeTransfer._isTextTarget(transfer.partial.target.path)) {
      return null;
    }
    final ranges = _ParallelRanges(client, uri, {
      'Accept-Encoding': 'identity',
      for (final h in (extra ?? const <String, String>{}).entries)
        if (const {
          'referer',
          'origin',
          'user-agent',
          'accept',
        }.contains(h.key.toLowerCase()))
          h.key: h.value,
    }, transfer.token);
    try {
      final head = await ranges._send('HEAD');
      await head.stream.drain<void>().timeout(const Duration(seconds: 10));
      final total = head.contentLength;
      final tag = head.headers['etag'];
      if (head.statusCode != 200 ||
          total == null ||
          total < 16 * _block ||
          tag == null ||
          !_strongTag.hasMatch(tag) ||
          head.headers['accept-ranges']?.toLowerCase() != 'bytes' ||
          head.headers.containsKey('content-range') ||
          !_binary(head)) {
        return null;
      }
      return http.StreamedResponse(
        ranges._ordered(total, tag),
        200,
        headers: head.headers,
        contentLength: total,
      );
    } on Exception {
      transfer.token.check();
      return null;
    }
  }

  static bool _binary(http.StreamedResponse response) {
    final type =
        response.headers['content-type']
            ?.split(';')
            .first
            .trim()
            .toLowerCase() ??
        '';
    return (response.headers['content-encoding'] ?? 'identity') == 'identity' &&
        !response.headers.containsKey('transfer-encoding') &&
        !type.contains('mpegurl') &&
        !type.contains('dash+xml') &&
        (type.isEmpty ||
            type == 'application/octet-stream' ||
            type.startsWith('video/') ||
            type.startsWith('audio/') ||
            type.startsWith('image/'));
  }

  Future<http.StreamedResponse> _send(
    String method, [
    Map<String, String>? range,
  ]) {
    token.check();
    final request = http.Request(method, uri)
      ..followRedirects = false
      ..headers.addAll(headers);
    if (range != null) request.headers.addAll(range);
    return client.send(request).timeout(const Duration(seconds: 35));
  }

  Future<Uint8List> _read(int start, int total, String tag) async {
    final length = math.min(_block, total - start);
    final end = start + length - 1;
    final response = await _send('GET', {
      'Range': 'bytes=$start-$end',
      'If-Range': tag,
    });
    if (response.statusCode != 206 ||
        response.headers['etag'] != tag ||
        response.contentLength != length ||
        !_binary(response) ||
        response.headers['content-range'] != 'bytes $start-$end/$total') {
      await response.stream.listen(null).cancel();
      throw const _RangeFallback();
    }
    final bytes = Uint8List(length);
    var offset = 0;
    await for (final chunk in response.stream.timeout(
      const Duration(seconds: 45),
    )) {
      token.check();
      if (chunk.length > length - offset) throw const _RangeFallback();
      bytes.setRange(offset, offset + chunk.length, chunk);
      offset += chunk.length;
    }
    if (offset != length) throw const _RangeFallback();
    return bytes;
  }

  Stream<List<int>> _ordered(int total, String tag) async* {
    // A slow first response cannot cause an unbounded reorder queue.
    for (var start = 0; start < total;) {
      final batch = <Future<Uint8List>>[];
      while (start < total && batch.length < 3) {
        batch.add(_read(start, total, tag));
        start += math.min(_block, total - start);
      }
      final blocks = await Future.wait(batch, eagerError: true);
      for (final bytes in blocks) {
        token.check();
        yield bytes;
      }
    }
  }
}
