import 'dart:io';
import 'dart:typed_data';

import 'package:crypto/crypto.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:omnidown_client/api_service.dart';

void main() {
  const modified = 'Wed, 21 Oct 2015 07:28:00 GMT';
  const dates = {
    'last-modified': modified,
    'date': 'Wed, 21 Oct 2015 07:29:00 GMT',
  };
  const tag = {'etag': '"v1"'};
  const block = 8 * 1024 * 1024;

  Future<void> exercise({
    int tail = 0,
    bool corrupt = false,
    bool shorten = false,
    bool cancel = false,
    Map<String, String> initial = tag,
    Map<String, String>? reply,
    String? expected = '"v1"',
    String? range,
    bool restart = false,
    bool ignored = false,
  }) async {
    final dir = await Directory.systemTemp.createTemp('resume-');
    addTearDown(() => dir.delete(recursive: true));
    final prefix = Uint8List(tail == 0 ? 3 : block);
    prefix.fillRange(0, prefix.length, 42);
    final n = prefix.length;
    final suffix = Uint8List(tail == 0 ? 3 : 65536);
    suffix.fillRange(0, suffix.length, 43);
    final total = n + suffix.length;
    final requests = <(String?, String?)>[];
    Future<String> download(DownloadCancelToken token, void Function() stop) {
      return OmniDownApiService(
        'https://service.example',
        customSaveDir: dir.path,
      ).downloadToDevice(
        relativeOrFullUrl: 'https://cdn.example/file',
        relativeTargetPath: 'video.mp4',
        transferKey: 'resume',
        cancelToken: token,
        onProgress: (p, _) {
          if (p > 0) stop();
        },
      );
    }

    await http.runWithClient(
      () async {
        final first = DownloadCancelToken();
        await expectLater(
          download(first, first.pause),
          throwsA(isA<DownloadPausedException>()),
        );
        final part = dir.listSync().whereType<File>().singleWhere(
          (f) => f.path.endsWith('.part'),
        );
        if (tail > 0) {
          await part.writeAsBytes(Uint8List(tail), mode: FileMode.append);
        }
        if (shorten || corrupt) {
          final file = await part.open(mode: FileMode.append);
          try {
            if (shorten) await file.truncate(n - 1);
            if (corrupt) {
              await file.setPosition(n - 1);
              await file.writeByte(99);
            }
          } finally {
            await file.close();
          }
        }
        final second = DownloadCancelToken();
        final result = download(second, cancel ? second.cancel : () {});
        if (cancel) {
          await expectLater(result, throwsA(isA<DownloadCanceledException>()));
          expect(dir.listSync(), isEmpty);
        } else {
          final saved = File(await result);
          expect(dir.listSync().single.path, saved.path);
          if (restart || ignored || expected == null) {
            expect(await saved.readAsBytes(), [7, 8, 9, 10, 11, 12]);
          } else {
            expect(await saved.length(), total);
            expect(
              await sha256.bind(saved.openRead()).single,
              await sha256
                  .bind(Stream<List<int>>.fromIterable([prefix, suffix]))
                  .single,
            );
          }
        }
        expect(requests, [
          (null, null),
          (expected == null ? null : 'bytes=$n-', expected),
          if (restart) (null, null),
        ]);
      },
      () => MockClient.streaming((request, _) async {
        requests.add((request.headers['range'], request.headers['if-range']));
        if (requests.length == 1) {
          return http.StreamedResponse(
            Stream.value(prefix),
            200,
            contentLength: total,
            headers: initial,
          );
        }
        if (request.headers.containsKey('range') && !ignored) {
          return http.StreamedResponse(
            Stream.value(suffix),
            206,
            contentLength: suffix.length,
            headers: {
              ...(reply ?? initial),
              'content-range': range ?? 'bytes $n-${total - 1}/$total',
            },
          );
        }
        return http.StreamedResponse(
          Stream.value([7, 8, 9, 10, 11, 12]),
          200,
          contentLength: 6,
        );
      }),
    );
  }

  for (final tail in [120, 65000]) {
    test(
      'resume 8 MiB with $tail unrecorded bytes',
      () => exercise(tail: tail),
    );
  }
  test(
    'corrupt prefix with tail restarts',
    () => exercise(tail: 120, corrupt: true, expected: null),
  );
  test('short file restarts', () => exercise(shorten: true, expected: null));
  test(
    'cancel after recovery cleans up',
    () => exercise(tail: 120, cancel: true),
  );
  test('200 replaces prefix', () => exercise(ignored: true));
  test(
    'wrong range restarts',
    () => exercise(range: 'bytes 4-6/7', restart: true),
  );
  test(
    'strong tag takes priority',
    () => exercise(initial: {...tag, ...dates}),
  );
  test(
    'changed tag despite matching dates',
    () => exercise(
      initial: {...tag, ...dates},
      reply: {...dates, 'etag': '"v2"'},
      restart: true,
    ),
  );
  test(
    'different total on date resume',
    () => exercise(
      initial: dates,
      expected: modified,
      range: 'bytes 3-6/7',
      restart: true,
    ),
  );
  test(
    'strong date at 60 seconds',
    () => exercise(initial: dates, expected: modified),
  );
  for (final entry in <String, Map<String, String>>{
    'malformed date': {...dates, 'last-modified': 'garbage'},
    'missing Date': {'last-modified': modified},
    '59 seconds': {...dates, 'date': 'Wed, 21 Oct 2015 07:28:59 GMT'},
    'invalid weekday': {...dates, 'date': 'Thu, 21 Oct 2015 07:29:00 GMT'},
    'weak tag': {...dates, 'etag': 'W/"v1"'},
    'bad tag': {...dates, 'etag': 'unquoted'},
  }.entries) {
    test(
      '${entry.key} prevents date resume',
      () => exercise(initial: entry.value, expected: null),
    );
  }
  for (final entry in <String, Map<String, String>>{
    'changed': {...dates, 'last-modified': 'Wed, 21 Oct 2015 07:27:00 GMT'},
    'missing': {},
    'unreliable Date': {'last-modified': modified},
    'new tag': {...dates, ...tag},
  }.entries) {
    test(
      '${entry.key} on 206 discards prefix',
      () => exercise(
        initial: dates,
        expected: modified,
        reply: entry.value,
        restart: true,
      ),
    );
  }
}
