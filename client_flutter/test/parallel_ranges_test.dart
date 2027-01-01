import 'dart:io';
import 'dart:typed_data';

import 'package:crypto/crypto.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:omnidown_client/api_service.dart';

const mib = 1024 * 1024;
const size = 16 * mib + 37;

void main() {
  final data = Uint8List(size);
  final changed = Uint8List(size);
  for (var i = 0; i < size; i++) {
    data[i] = (i * 13 + (i >> 16)) % 251;
    changed[i] = data[i] ^ 255;
  }
  final digest = sha256.convert(data);

  for (final mode in [
    'default',
    'parallel',
    'short',
    'weak',
    'missing',
    'no ranges',
    'disconnect',
    'unknown length',
    'service',
    'ignored',
    'error',
    'wrong range',
    'changed',
    'pause',
    'cancel',
  ]) {
    test('loopback ordinary file $mode', () async {
      final dir = await Directory.systemTemp.createTemp('ranges-');
      addTearDown(() => dir.delete(recursive: true));
      final server = await HttpServer.bind(InternetAddress.loopbackIPv4, 0);
      addTearDown(() => server.close(force: true));
      final origin = 'http://127.0.0.1:${server.port}';
      final service = mode == 'service';
      final total = mode == 'short' ? mib : size;
      final ranges = <String>[];
      final guards = <String?>[];
      final leaks = <String>[];
      final active = <int>{};
      var heads = 0, full = 0, peak = 0;
      var replaced = false;
      server.listen((request) async {
        final response = request.response;
        final range = request.headers.value('range');
        for (final name in [
          'cookie',
          'authorization',
          if (!service) 'x-omnidown-key',
        ]) {
          if (request.headers.value(name) != null) leaks.add(name);
        }
        final port = request.connectionInfo!.remotePort;
        active.add(port);
        if (active.length > peak) peak = active.length;
        try {
          if (mode != 'no ranges') {
            response.headers.set('accept-ranges', 'bytes');
          }
          response.headers.contentType = ContentType.binary;
          var start = 0, end = total - 1;
          if (request.method == 'HEAD') {
            heads++;
          } else if (range == null) {
            full++;
          } else {
            ranges.add(range);
            guards.add(request.headers.value('if-range'));
            final bounds = range.substring(6).split('-');
            start = int.parse(bounds.first);
            end = int.tryParse(bounds.last) ?? end;
            final fault = start == 4 * mib;
            if (fault && mode == 'changed') replaced = true;
            if (fault && mode == 'ignored') {
              start = 0;
              end = total - 1;
            } else if (fault && mode == 'error') {
              response.statusCode = 503;
              end = start;
            } else {
              response.statusCode = 206;
              final offset = fault && mode == 'wrong range' ? start + 1 : start;
              response.headers.set(
                'content-range',
                'bytes $offset-$end/$total',
              );
            }
            await Future<void>.delayed(
              Duration(milliseconds: start == 0 ? 40 : 10),
            );
          }
          if (mode != 'missing') {
            response.headers.set(
              'etag',
              mode == 'weak'
                  ? 'W/"v1"'
                  : replaced
                  ? '"v2"'
                  : '"v1"',
            );
          }
          if (mode != 'unknown length') {
            response.contentLength = end - start + 1;
          }
          if (mode == 'disconnect' && start == 4 * mib) {
            final socket = await response.detachSocket();
            socket.add(Uint8List.sublistView(data, start, start + 1024));
            await socket.flush();
            socket.destroy();
            return;
          }
          if (request.method != 'HEAD') {
            response.add(
              Uint8List.sublistView(replaced ? changed : data, start, end + 1),
            );
          }
          await response.close();
        } on IOException {
          // Closing the client aborts outstanding responses on fallback.
        } finally {
          active.remove(port);
        }
      });
      final api = OmniDownApiService(
        service ? origin : '',
        customSaveDir: dir.path,
        apiKey: 'private',
      );
      Future<String> download(
        DownloadCancelToken token, [
        void Function()? stop,
      ]) {
        final url = '$origin/${service ? 'api/v1/stream' : 'movie.mp4'}';
        if (mode == 'default') {
          return api.downloadToDevice(
            relativeOrFullUrl: url,
            relativeTargetPath: 'movie.mp4',
            cancelToken: token,
            onProgress: (_, _) {},
          );
        }
        return api.downloadToDevice(
          relativeOrFullUrl: url,
          relativeTargetPath: 'movie.mp4',
          parallelRanges: true,
          extraHeaders: const {'Cookie': 'private', 'Authorization': 'private'},
          cancelToken: token,
          onProgress: (p, _) {
            if (p > 0) stop?.call();
          },
        );
      }

      if (mode == 'cancel' || mode == 'pause') {
        final token = DownloadCancelToken();
        if (mode == 'cancel') {
          await expectLater(
            download(token, token.cancel),
            throwsA(isA<DownloadCanceledException>()),
          );
          expect(peak, 3);
          expect(dir.listSync(), isEmpty);
          return;
        }
        await expectLater(
          download(token, token.pause),
          throwsA(
            isA<DownloadPausedException>()
                .having((e) => e.bytesSaved, 'prefix', mib)
                .having((e) => e.resumable, 'resumable', true),
          ),
        );
        expect(
          dir
              .listSync()
              .whereType<File>()
              .singleWhere((f) => f.path.endsWith('.part'))
              .lengthSync(),
          mib,
        );
      }
      final saved = File(await download(DownloadCancelToken()));
      expect(dir.listSync().single.path, saved.path);
      expect(leaks, isEmpty);
      expect(await saved.length(), total);
      expect(
        await sha256.bind(saved.openRead()).single,
        mode == 'changed'
            ? sha256.convert(changed)
            : total == size
            ? digest
            : sha256.convert(Uint8List.sublistView(data, 0, total)),
      );
      expect(heads, service || mode == 'default' ? 0 : 1);
      if ([
        'default',
        'service',
        'short',
        'weak',
        'missing',
        'no ranges',
        'unknown length',
      ].contains(mode)) {
        expect(ranges, isEmpty);
        expect(peak, 1);
        expect(full, 1);
      } else {
        expect(peak, 3);
        expect(guards, everyElement('"v1"'));
        if (mode == 'parallel') {
          expect(
            ranges,
            unorderedEquals([
              for (var i = 0; i < size; i += mib)
                'bytes=$i-${(i + mib).clamp(0, size) - 1}',
            ]),
          );
          expect(full, 0);
        } else if (mode == 'disconnect') {
          expect(ranges.last, 'bytes=${3 * mib}-');
          expect(full, 0);
        } else if (mode == 'pause') {
          expect(ranges.last, 'bytes=$mib-');
          expect(full, 0);
        } else {
          expect(ranges, contains('bytes=${4 * mib}-${5 * mib - 1}'));
          expect(full, 1);
        }
      }
    });
  }
}
