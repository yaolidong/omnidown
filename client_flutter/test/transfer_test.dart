import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:omnidown_client/api_service.dart';
import 'package:omnidown_client/models.dart';

void main() {
  const server = 'https://service.example';
  const path = '/api/v1/stream?token=local';
  late Directory dir;
  late OmniDownApiService api;
  setUp(() async {
    dir = await Directory.systemTemp.createTemp('omnidown-test');
    api = OmniDownApiService(
      server,
      apiKey: 'test-only',
      customSaveDir: dir.path,
    );
  });
  tearDown(() async => dir.delete(recursive: true));

  test(
    'restarts retain choices, original job and pause state without cookies',
    () {
      final media = ExtractedMedia.fromJson({'task_id': 'stable'})
        ..activeDownloadUrl = path
        ..activeSuffix = '.mp3'
        ..activeQuality = 'MP3'
        ..activeIsVideo = false
        ..activeJobPayload = {'mode': 'mp3'}
        ..jobId = 'old'
        ..isDownloading = true
        ..progress = 0.32;
      final restored = ExtractedMedia.fromJson(
        jsonDecode(jsonEncode(media.toJson())),
      );
      expect(restored.isPaused, isTrue);
      expect(restored.isDownloading, isFalse);
      expect(restored.activeJobPayload?['mode'], 'mp3');
      expect(restored.activeIsVideo, isFalse);
      expect(restored.progress, 0.32);
      expect(restored.jobId, 'old');
      expect(restored.canClearHistory, isFalse);
    },
  );

  test('credentials stay off URLs and lookalike domains', () {
    expect(api.resolveUrl(path), '$server$path');
    expect(api.headersFor('$server$path'), contains('X-OmniDown-Key'));
    expect(api.headersFor('$server.other.example$path'), isEmpty);
    expect(api.headersFor('https://service.example:9443$path'), isEmpty);
    expect(
      OmniDownApiService('', apiKey: 'test').headersFor('$server$path'),
      isEmpty,
    );
    final item = ExtractedMedia.fromJson({
      'direct_headers': {'Cookie': 'example', 'Referer': 'https://x.com/'},
    });
    expect(jsonEncode(item.toJson()), isNot(contains('Cookie')));
  });

  Future<String> transfer(
    String key, {
    DownloadCancelToken? token,
    void Function()? onBytes,
  }) {
    return api.downloadToDevice(
      relativeOrFullUrl: path,
      relativeTargetPath: 'same.mp4',
      transferKey: key,
      cancelToken: token ?? DownloadCancelToken(),
      onProgress: (p, _) {
        if (p > 0) onBytes?.call();
      },
    );
  }

  test('the wrong media type cannot become a completed file', () async {
    await http.runWithClient(
      () async {
        await expectLater(transfer('bad'), throwsA(isA<DownloadFailure>()));
        expect(await File('${dir.path}/same.mp4').exists(), isFalse);
      },
      () => MockClient(
        (_) async =>
            http.Response('login', 200, headers: {'content-type': 'text/html'}),
      ),
    );
  });

  test('concurrent same-title downloads get different files', () async {
    await http.runWithClient(
      () async {
        final paths = await Future.wait([transfer('one'), transfer('two')]);
        expect(paths.toSet(), hasLength(2));
        for (final target in paths) {
          expect(await File(target).readAsString(), 'complete');
        }
      },
      () => MockClient(
        (_) async => http.Response(
          'complete',
          200,
          headers: {'content-type': 'video/mp4'},
        ),
      ),
    );
  });

  test(
    'API rejects redirects and keeps offline cookies out of extraction',
    () async {
      api.localCookies = {'site': 'private-value'};
      await http.runWithClient(
        () async {
          await api.extract('sample');
          await expectLater(api.diagnostics(), throwsA(isA<DownloadFailure>()));
        },
        () => MockClient((request) async {
          expect(request.followRedirects, isFalse);
          expect(request.headers['X-OmniDown-Key'], 'test-only');
          expect(request.body, isNot(contains('cookies')));
          expect(request.body, isNot(contains('private-value')));
          if (request.method == 'POST') return http.Response('{}', 200);
          expect(request.url.path, '/api/v1/system/diagnostics');
          return http.Response(
            '',
            302,
            headers: {'location': 'https://other.example'},
          );
        }),
      );
    },
  );

  test(
    'thumbnail only requests service thumbnails and rejects redirects',
    () async {
      var calls = 0;
      await http.runWithClient(
        () async {
          for (final url in [
            'https://other.example/api/v1/thumb',
            path,
            '/api/v1/thumb?token=a',
          ]) {
            await expectLater(
              api.thumbnail(url),
              throwsA(isA<DownloadFailure>()),
            );
          }
          expect(await api.thumbnail('/api/v1/thumb?token=b'), [1, 2]);
          expect(calls, 2);
        },
        () => MockClient((request) async {
          expect(request.followRedirects, isFalse);
          expect(request.headers['X-OmniDown-Key'], 'test-only');
          if (++calls == 1) {
            return http.Response(
              '',
              302,
              headers: {'location': 'https://other.example'},
            );
          }
          return http.Response.bytes(
            [1, 2],
            200,
            headers: {'content-type': 'image/png'},
          );
        }),
      );
    },
  );

  test('pause interrupts a pending send without waiting for headers', () async {
    final token = DownloadCancelToken();
    final pending = Completer<http.Response>();
    await http.runWithClient(
      () async {
        await expectLater(
          transfer('waiting', token: token).timeout(const Duration(seconds: 2)),
          throwsA(isA<DownloadPausedException>()),
        );
        pending.complete(http.Response('', 200));
      },
      () => MockClient((_) {
        scheduleMicrotask(token.pause);
        return pending.future;
      }),
    );
  });

  test(
    'cancelling a paused task removes nested partial and remote job',
    () async {
      final item = ExtractedMedia.fromJson({})
        ..activeRelativePath = 'sub/a.mp4';
      final token = DownloadCancelToken();
      var deleted = false;
      await http.runWithClient(
        () async {
          await expectLater(
            api.downloadToDevice(
              relativeOrFullUrl: path,
              relativeTargetPath: item.activeRelativePath!,
              transferKey: 'paused',
              cancelToken: token,
              onProgress: (_, _) => token.pause(),
            ),
            throwsA(isA<DownloadPausedException>()),
          );
          final folder = Directory('${dir.path}/sub');
          expect(folder.listSync(), hasLength(2));
          item.jobId = 'old';
          await api.cancelTransfer(item, 'paused');
          expect(folder.listSync(), isEmpty);
          expect(deleted, isTrue);
          expect(item.jobId, isNull);
        },
        () => MockClient((request) async {
          if (request.method == 'DELETE') {
            expect(request.url.path, '/api/v1/jobs/old');
            deleted = true;
            return http.Response('{}', 200);
          }
          return http.Response('abc', 200, headers: {'etag': '"a"'});
        }),
      );
    },
  );

  Future<String> job(ExtractedMedia item, Future<void> Function() save) =>
      api.downloadToDevice(
        relativeOrFullUrl: path,
        relativeTargetPath: 'out.mp3',
        transferKey: 'job',
        item: item,
        onCheckpoint: save,
        customJobPayload: {'mode': 'mp3', 'token': 'local'},
        cancelToken: DownloadCancelToken(),
        onProgress: (_, _) {},
      );

  test('creation retries use the checkpointed request and persist job before output', () async {
    final item = ExtractedMedia.fromJson({});
    final saved = <String?>[];
    var posts = 0;
    await http.runWithClient(
      () async {
        final output = await job(item, () async {
          saved.add(item.jobId ?? item.requestId);
        });
        expect(await File(output).readAsString(), 'audio');
        expect(posts, 2);
      },
      () => MockClient((request) async {
        if (request.method == 'POST') {
          expect(jsonDecode(request.body)['request_id'], saved.single);
          expect(saved.single, matches(RegExp(r'^[a-f0-9]{32}$')));
          if (++posts == 1) {
            return http.Response('', 429, headers: {'retry-after': '0'});
          }
          return http.Response(
            '{"job_id":"new","status":"completed","download_url":"/api/v1/jobs/new/download"}',
            200,
          );
        }
        expect(saved.last, 'new');
        return http.Response('audio', 200);
      }),
    );
  });

  for (final state in [
    '404',
    'expired',
    'interrupted',
    'failed',
    'cancelled',
  ]) {
    test('old $state job is cleared without resubmission', () async {
      final item = ExtractedMedia.fromJson({})
        ..jobId = 'old'
        ..requestId = 'previous';
      var calls = 0;
      var saved = false;
      await http.runWithClient(
        () async {
          await expectLater(
            job(item, () async {
              saved = true;
            }),
            throwsA(
              isA<DownloadFailure>().having(
                (e) => e.expired,
                'expired',
                state == '404' || state == 'expired',
              ),
            ),
          );
          expect(calls, 1);
          expect(saved, isTrue);
          expect(item.jobId, isNull);
          expect(item.requestId, isNull);
        },
        () => MockClient((request) async {
          calls++;
          expect(request.method, 'GET');
          expect(request.url.path, '/api/v1/jobs/old');
          return http.Response(
            jsonEncode({'status': state}),
            state == '404' ? 404 : 200,
          );
        }),
      );
    });
  }

  test('transient errors stop after three attempts, permanent errors stop immediately', () async {
    for (final status in [401, 403, 429, 501, 599]) {
      var count = 0;
      await http.runWithClient(
        () async {
          await expectLater(
            transfer('bounded'),
            throwsA(
              isA<DownloadFailure>()
                  .having((e) => e.status, 'status', status)
                  .having(
                    (e) => e.message,
                    'message',
                    isNot(contains('private')),
                  ),
            ),
          );
          expect(count, status >= 429 ? 3 : 1);
        },
        () => MockClient((request) async {
          count++;
          return http.Response(
            'https://private.example',
            status,
            headers: {'retry-after': '0'},
          );
        }),
      );
    }
  });

  test(
    'server retry dates are respected and cancellation interrupts backoff',
    () async {
      final future = HttpDate.format(
        DateTime.now().toUtc().add(const Duration(minutes: 1)),
      );
      expect(
        DownloadFailure.response(503, {'retry-after': future}).retryAfter,
        greaterThan(const Duration(seconds: 55)),
      );
      var count = 0;
      final token = DownloadCancelToken();
      await http.runWithClient(
        () async {
          await expectLater(
            transfer(
              'backoff',
              token: token,
            ).timeout(const Duration(seconds: 2)),
            throwsA(isA<DownloadCanceledException>()),
          );
          expect(count, 1);
        },
        () => MockClient((_) async {
          count++;
          Timer(const Duration(milliseconds: 50), token.cancel);
          return http.Response('', 429, headers: {'retry-after': '60'});
        }),
      );
    },
  );

  test(
    'direct redirects cannot carry credentials or resume a different target',
    () async {
      var count = 0;
      Future<String> direct(DownloadCancelToken token) => api.downloadToDevice(
        relativeOrFullUrl: 'https://media.example/file',
        relativeTargetPath: 'same.mp4',
        extraHeaders: {
          'Cookie': 'private',
          'Authorization': 'private',
          'Referer': 'https://media.example/',
        },
        transferKey: 'direct',
        cancelToken: token,
        onProgress: (_, _) {
          if (count == 2) token.pause();
        },
      );
      await http.runWithClient(
        () async {
          await expectLater(
            direct(DownloadCancelToken()),
            throwsA(isA<DownloadPausedException>()),
          );
          expect(
            await File(await direct(DownloadCancelToken())).readAsString(),
            'UVWXYZ',
          );
        },
        () => MockClient.streaming((request, _) async {
          count++;
          expect(request.headers['cookie'], isNull);
          expect(request.headers['authorization'], isNull);
          expect(request.headers['X-OmniDown-Key'], isNull);
          if (request.url.host == 'media.example') {
            return http.StreamedResponse(
              const Stream.empty(),
              302,
              headers: {
                'location': 'https://cdn.example/${count == 1 ? 'old' : 'new'}',
              },
            );
          }
          expect(request.headers['referer'], isNull);
          final range = request.headers.containsKey('range');
          return http.StreamedResponse(
            Stream.value(
              utf8.encode(
                count == 2
                    ? 'abc'
                    : range
                    ? 'XYZ'
                    : 'UVWXYZ',
              ),
            ),
            range ? 206 : 200,
            contentLength: range ? 3 : 6,
            headers: {
              'etag': '"same"',
              if (range) 'content-range': 'bytes 3-5/6',
            },
          );
        }),
      );
    },
  );

  test(
    'a stalled body can pause and a misaligned resume restarts cleanly',
    () async {
      final token = DownloadCancelToken();
      final body = StreamController<List<int>>();
      var calls = 0;
      await http.runWithClient(
        () async {
          await expectLater(
            transfer(
              'stalled',
              token: token,
              onBytes: () {
                Timer(const Duration(milliseconds: 20), token.pause);
              },
            ).timeout(const Duration(seconds: 2)),
            throwsA(
              isA<DownloadPausedException>().having(
                (e) => e.bytesSaved,
                'bytes',
                3,
              ),
            ),
          );
          await body.close();
          expect(
            await File(await transfer('stalled')).readAsString(),
            'UVWXYZ',
          );
          expect(calls, 3);
        },
        () => MockClient.streaming((request, _) async {
          calls++;
          if (calls == 1) body.add(utf8.encode('abc'));
          expect(request.headers['range'], calls == 2 ? 'bytes=3-' : isNull);
          return http.StreamedResponse(
            calls == 1 ? body.stream : Stream.value(utf8.encode('UVWXYZ')),
            calls == 2 ? 206 : 200,
            contentLength: 6,
            headers: {
              'etag': '"v1"',
              if (calls == 2) 'content-range': 'bytes 0-5/6',
            },
          );
        }),
      );
    },
  );

  test(
    'cancelling running poll deletes job and checkpoints cleared ids',
    () async {
      final item = ExtractedMedia.fromJson({})
        ..jobId = 'running'
        ..requestId = 'previous';
      final started = Completer<void>();
      final methods = <String>[];
      var saved = false;
      await http.runWithClient(
        () async {
          final work = api.downloadToDevice(
            relativeOrFullUrl: path,
            relativeTargetPath: 'job.mp4',
            transferKey: 'active',
            item: item,
            cancelToken: DownloadCancelToken(),
            onCheckpoint: () async {
              saved = item.jobId == null && item.requestId == null;
            },
            onProgress: (_, _) => started.complete(),
          );
          final stopped = expectLater(
            work,
            throwsA(isA<DownloadCanceledException>()),
          );
          await started.future.timeout(const Duration(seconds: 2));
          await api.cancelTransfer(item, 'active');
          await stopped;
          expect(saved, isTrue);
          expect(methods, ['GET', 'DELETE']);
        },
        () => MockClient((request) async {
          methods.add(request.method);
          expect(request.url.path, '/api/v1/jobs/running');
          return http.Response('{"status":"running"}', 200);
        }),
      );
    },
  );

  test('missing completed output expires and clears both handles', () async {
    final item = ExtractedMedia.fromJson({})
      ..jobId = 'old'
      ..requestId = 'previous';
    var count = 0;
    await http.runWithClient(
      () async {
        await expectLater(
          job(item, () async {}),
          throwsA(
            isA<DownloadFailure>().having((e) => e.expired, 'expired', true),
          ),
        );
        expect(count, 2);
        expect(item.jobId, isNull);
        expect(item.requestId, isNull);
      },
      () => MockClient((request) async {
        if (++count == 1) {
          return http.Response(
            '{"status":"completed","download_url":"/api/v1/jobs/old/download"}',
            200,
          );
        }
        return http.Response('', 404);
      }),
    );
  });

  test(
    'loopback API cannot follow a redirect or disclose the service key',
    () async {
      final server = await HttpServer.bind(InternetAddress.loopbackIPv4, 0);
      final calls = <String>[];
      final root = 'http://127.0.0.1:${server.port}';
      server.listen((request) async {
        calls.add(request.uri.toString());
        expect(request.headers.value('X-OmniDown-Key'), 'fixture');
        request.response.statusCode = 307;
        request.response.headers.set('location', '$root/redirect-target');
        await request.response.close();
      });
      try {
        final local = OmniDownApiService(root, apiKey: 'fixture');
        await expectLater(
          local.diagnostics(),
          throwsA(
            isA<DownloadFailure>().having((e) => e.status, 'status', 307),
          ),
        );
        expect(calls, ['/api/v1/system/diagnostics']);
      } finally {
        await server.close(force: true);
      }
    },
  );

  for (final code in [
    'network',
    'storage',
    'component',
    'invalid_media',
    'expired',
  ]) {
    test('failed job reports safe $code detail and clears ids', () async {
      final item = ExtractedMedia.fromJson({})
        ..jobId = 'old'
        ..requestId = 'previous';
      const labels = {
        'network': '网络',
        'storage': '空间',
        'component': '组件',
        'invalid_media': '校验',
        'expired': '过期',
      };
      await http.runWithClient(
        () async {
          await expectLater(
            job(item, () async {}),
            throwsA(
              isA<DownloadFailure>()
                  .having((e) => e.expired, 'expired', code == 'expired')
                  .having((e) => e.message, 'message', contains(labels[code]!))
                  .having(
                    (e) => e.message,
                    'message',
                    isNot(contains('private')),
                  ),
            ),
          );
          expect(item.jobId, isNull);
          expect(item.requestId, isNull);
        },
        () => MockClient(
          (_) async => http.Response(
            jsonEncode({
              'status': 'failed',
              'error_code': code,
              'error': 'https://private.example',
            }),
            200,
          ),
        ),
      );
    });
  }

  for (final issue in [
    'missing',
    'weak',
    'malformed',
    'replaced',
    'truncated',
  ]) {
    test('unsafe prefix restarts without Range: $issue', () async {
      final token = DownloadCancelToken();
      final ranges = <String?>[];
      await http.runWithClient(
        () async {
          await expectLater(
            transfer('unsafe', token: token, onBytes: token.pause),
            throwsA(isA<DownloadPausedException>()),
          );
          final part = File(
            dir.listSync().singleWhere((f) => f.path.endsWith('.part')).path,
          );
          if (issue == 'replaced') await part.writeAsString('xyz');
          if (issue == 'truncated') await part.writeAsString('ab');
          final saved = await transfer('unsafe');
          expect(ranges, [null, null]);
          expect(await File(saved).readAsString(), 'UVWXYZ');
        },
        () => MockClient.streaming((request, _) async {
          ranges.add(request.headers['range']);
          return http.StreamedResponse(
            Stream.value(utf8.encode(ranges.length == 1 ? 'abc' : 'UVWXYZ')),
            200,
            contentLength: 6,
            headers: {
              'last-modified': 'Wed, 21 Oct 2015 07:28:00 GMT',
              if (issue != 'missing')
                'etag': switch (issue) {
                  'weak' => 'W/"v1"',
                  'malformed' => '"a", "b"',
                  _ => '"v1"',
                },
            },
          );
        }),
      );
    });
  }

  for (final active in [false, true]) {
    test('DELETE failure preserves handles for retry active=$active', () async {
      final item = ExtractedMedia.fromJson({})
        ..jobId = 'running'
        ..requestId = 'previous';
      final started = Completer<void>();
      var deletes = 0;
      await http.runWithClient(
        () async {
          Future<void>? stopped;
          if (active) {
            stopped = expectLater(
              api.downloadToDevice(
                relativeOrFullUrl: path,
                relativeTargetPath: 'job.mp4',
                transferKey: 'retry',
                item: item,
                cancelToken: DownloadCancelToken(),
                onProgress: (_, _) => started.complete(),
              ),
              throwsA(isA<DownloadCanceledException>()),
            );
            await started.future.timeout(const Duration(seconds: 2));
          }
          await expectLater(
            api.cancelTransfer(item, 'retry'),
            throwsA(isA<DownloadFailure>()),
          );
          await stopped;
          expect(item.jobId, 'running');
          expect(item.requestId, 'previous');
          await api.cancelTransfer(item, 'retry');
          expect(deletes, 2);
          expect(item.jobId, isNull);
          expect(item.requestId, isNull);
        },
        () => MockClient((request) async {
          if (request.method == 'GET') {
            return http.Response('{"status":"running"}', 200);
          }
          expect(request.method, 'DELETE');
          expect(request.url.path, '/api/v1/jobs/running');
          return http.Response('', ++deletes == 1 ? (active ? 503 : 404) : 204);
        }),
      );
    });
  }

  test('archive includes selected output key only when provided', () async {
    final bodies = <Map<String, dynamic>>[];
    final item = ExtractedMedia.fromJson({});
    await http.runWithClient(
      () async {
        await api.markArchived(item, outputKey: 'mp3');
        await api.markArchived(item);
        expect(bodies.first['output_key'], 'mp3');
        expect(bodies.last.containsKey('output_key'), isFalse);
      },
      () => MockClient((request) async {
        expect(request.method, 'POST');
        expect(request.url.path, '/api/v1/archive/mark');
        bodies.add(jsonDecode(utf8.decode(request.bodyBytes)));
        return http.Response('{}', 200);
      }),
    );
  });

  test('disabled H264 only strips service stream flag', () async {
    const external = 'https://cdn.example/api/v1/stream?h264=true&sig=a%2Bb';
    final urls = <String>[];
    await http.runWithClient(
      () async {
        for (final url in ['$path&h264=true&x=a%2Bb&x=c', external]) {
          await api.downloadToDevice(
            relativeOrFullUrl: url,
            relativeTargetPath: 'stream.mp4',
            cancelToken: DownloadCancelToken(),
            onProgress: (_, _) {},
          );
        }
        expect(urls, ['$server$path&x=a%2Bb&x=c', external]);
      },
      () => MockClient((request) async {
        urls.add(request.url.toString());
        return http.Response('abc', 200);
      }),
    );
  });

  test(
    'token interruption keeps request for explicit remote cancellation',
    () async {
      final token = DownloadCancelToken();
      final item = ExtractedMedia.fromJson({})..requestId = 'pending';
      final methods = <String>[];
      await http.runWithClient(
        () async {
          await expectLater(
            api.downloadToDevice(
              relativeOrFullUrl: path,
              relativeTargetPath: 'pending.mp4',
              transferKey: 'pending',
              item: item,
              customJobPayload: {'mode': 'mp3'},
              cancelToken: token,
              onProgress: (_, _) {},
            ),
            throwsA(isA<DownloadCanceledException>()),
          );
          expect(methods, ['POST']);
          expect(item.requestId, 'pending');
          await api.cancelTransfer(item, 'pending');
          expect(methods, ['POST', 'DELETE']);
          expect(item.requestId, isNull);
        },
        () => MockClient((request) async {
          methods.add(request.method);
          if (request.method == 'POST') {
            token.cancel();
          } else {
            expect(request.url.path, '/api/v1/jobs/pending');
          }
          return http.Response('{}', 200);
        }),
      );
    },
  );

  test('large prefix resumes across block and stream boundaries', () async {
    const size = 1024 * 1024 + 17;
    final token = DownloadCancelToken();
    var calls = 0;
    await http.runWithClient(
      () async {
        await expectLater(
          transfer('large', token: token, onBytes: token.pause),
          throwsA(isA<DownloadPausedException>()),
        );
        final saved = File(await transfer('large'));
        expect(await saved.length(), size + 1);
        expect(
          await saved.openRead(size - 1).expand((bytes) => bytes).toList(),
          [42, 43],
        );
      },
      () => MockClient.streaming((request, _) async {
        final resume = ++calls == 2;
        expect(request.headers['range'], resume ? 'bytes=$size-' : isNull);
        return http.StreamedResponse(
          Stream.value(resume ? [43] : List<int>.filled(size, 42)),
          resume ? 206 : 200,
          contentLength: resume ? 1 : size + 1,
          headers: {
            'etag': '"big"',
            if (resume) 'content-range': 'bytes $size-$size/${size + 1}',
          },
        );
      }),
    );
  });

  for (final changed in [false, true]) {
    test(
      'resume validates local length and version, changed=$changed',
      () async {
        var count = 0;
        final token = DownloadCancelToken();
        await http.runWithClient(
          () async {
            await expectLater(
              transfer('stable', token: token, onBytes: token.pause),
              throwsA(isA<DownloadPausedException>()),
            );
            final saved = await transfer('stable');
            expect(
              await File(saved).readAsString(),
              changed ? 'UVWXYZ' : 'abcdef',
            );
            expect(count, changed ? 3 : 2);
          },
          () => MockClient.streaming((request, _) async {
            count++;
            final resumed = count == 2;
            expect(request.headers['range'], resumed ? 'bytes=3-' : isNull);
            expect(request.headers['if-range'], resumed ? '"v1"' : isNull);
            return http.StreamedResponse(
              Stream.value(
                utf8.encode(count == 1 ? 'abc' : (resumed ? 'def' : 'UVWXYZ')),
              ),
              resumed ? 206 : 200,
              contentLength: resumed ? 3 : 6,
              headers: {
                'content-type': 'video/mp4',
                'etag': changed && resumed ? '"v2"' : '"v1"',
                if (resumed) 'content-range': 'bytes 3-5/6',
              },
            );
          }),
        );
      },
    );
  }
}
