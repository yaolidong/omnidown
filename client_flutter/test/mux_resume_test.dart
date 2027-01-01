import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:omnidown_client/api_service.dart';
import 'package:omnidown_client/models.dart';

class _LoopbackBinding extends AutomatedTestWidgetsFlutterBinding {
  @override
  bool get overrideHttpClient => false;
}

void main() {
  _LoopbackBinding();
  const channel = MethodChannel('com.omnidown.app/media');
  final messenger = TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger;
  late Directory dir;
  late HttpServer server;
  late Map<String, List<int>> media;
  late List<String> gets, heads;
  late int sent;
  late bool weak, failMux, splitAudio;
  late bool badRange, refuseProbe, falseResult;
  late String manifest;
  late Completer<void> release;
  final errors = <String, int>{};
  void Function()? onAudioGet;
  void Function(File)? onNativeRead;

  void replaceInput(File file) {
    final replacement = File('${file.path}.replacement');
    replacement.writeAsBytesSync(List.filled(file.lengthSync(), 88));
    replacement.renameSync(file.path);
  }

  void resetCounts() {
    gets = [];
    heads = [];
    sent = 0;
  }

  setUp(() async {
    dir = await Directory.systemTemp.createTemp('mux-resume-');
    server = await HttpServer.bind(InternetAddress.loopbackIPv4, 0);
    release = Completer<void>();
    weak = failMux = splitAudio = false;
    badRange = refuseProbe = falseResult = false;
    onAudioGet = null;
    onNativeRead = null;
    errors.clear();
    resetCounts();
    media = {
      for (var i = 0; i < 6; i++) '/$i': List.filled(188, 71 + i)..first = 71,
      '/video': List.filled(4096, 86),
      '/audio': List.filled(8192, 65),
    };
    manifest = '#EXTM3U\n${List.generate(6, (i) => '#EXTINF:1,\n$i?token=secret\n').join()}#EXT-X-ENDLIST\n';
    server.listen((req) async {
      final path = req.uri.path;
      final res = req.response;
      try {
        if (path == '/list') {
          res.write(manifest);
          return;
        }
        final data = media[path]!;
        final tag = '"secret-${data.last}"';
        res.headers.set('etag', weak ? 'W/$tag' : tag);
        res.contentLength = data.length;
        if (req.method == 'HEAD') {
          heads.add(path);
          if (refuseProbe) res.statusCode = 405;
          return;
        }
        final range = req.headers.value('range');
        gets.add('$path ${range ?? "full"}');
        if (errors.containsKey(path)) {
          res.statusCode = errors.remove(path)!;
          res.headers.set('retry-after', '0');
          res.contentLength = 0;
          return;
        }
        var start = 0;
        if (range != null && req.headers.value('if-range') == tag) {
          start = int.parse(range.substring(6, range.length - 1));
          res.statusCode = 206;
          if (badRange) res.headers.set('etag', '"changed"');
          res.headers.set('content-range', 'bytes $start-${data.length - 1}/${data.length}');
          res.contentLength = data.length - start;
        }
        if (path == '/audio') onAudioGet?.call();
        if (path == '/audio' && splitAudio) {
          res.bufferOutput = false;
          res.add(data.sublist(0, 2048));
          sent += 2048;
          await res.flush();
          await release.future;
          return;
        }
        sent += data.length - start;
        res.add(data.sublist(start));
      } finally {
        try { await res.close(); } on IOException { /* interrupted stream */ }
      }
    });
    messenger.setMockMethodCallHandler(channel, (call) async {
      if (call.method == 'cancelMux') return true;
      if (failMux) throw PlatformException(code: 'mux');
      final args = call.arguments as Map;
      final inputs = call.method == 'muxAudioVideo' ? ['videoPath', 'audioPath'] : ['inputPath'];
      onNativeRead?.call(File(args[inputs.first]));
      await File(args['outputPath']).writeAsBytes([
        for (final key in inputs) ...await File(args[key]).readAsBytes(),
      ]);
      return !falseResult;
    });
  });
  tearDown(() async {
    if (!release.isCompleted) release.complete();
    await server.close(force: true);
    messenger.setMockMethodCallHandler(channel, null);
    await dir.delete(recursive: true);
  });

  OmniDownApiService api() => OmniDownApiService('', customSaveDir: dir.path);
  Future<String> run({bool dash = false, String key = 'one', bool pause = false,
      bool cancel = false, void Function(DownloadCancelToken)? onVerify}) {
    final base = 'http://127.0.0.1:${server.port}';
    final token = DownloadCancelToken();
    splitAudio = dash && pause;
    return api().downloadToDevice(
      relativeOrFullUrl: '$base/${dash ? 'video' : 'list'}?token=secret',
      dashAudioUrl: dash ? '$base/audio?token=secret' : null,
      extraHeaders: {'Referer': '$base/secret'},
      isHls: !dash,
      relativeTargetPath: 'same.mp4',
      transferKey: key,
      cancelToken: token,
      onProgress: (p, label) {
        if (p == (dash ? 0.96 : 0.94)) onVerify?.call(token);
        if (dash ? label.startsWith('音频轨') : p >= 0.59) {
          if (pause) token.pause();
          if (cancel) token.cancel();
        }
      },
    );
  }

  List<File> files() => dir.listSync(recursive: true).whereType<File>().toList();
  Future<void> stop({bool dash = false, String key = 'one'}) async {
    await expectLater(run(dash: dash, pause: true, key: key), throwsA(
      isA<DownloadPausedException>().having((e) => e.resumable, 'resumable', true)
        .having((e) => e.bytesSaved, 'bytes', dash ? 6144 : 752),
    ));
    for (final file in files()) {
      expect(latin1.decode(file.readAsBytesSync()), isNot(contains('secret')));
    }
    if (dash) release.complete();
    resetCounts();
  }

  Future<void> finish({bool dash = false}) async {
    final result = File(await run(dash: dash));
    expect(await result.readAsBytes(), dash
        ? [...media['/video']!, ...media['/audio']!]
        : [for (var i = 0; i < 6; i++) ...media['/$i']!]);
    expect(dir.listSync().map((e) => e.path), [result.path]);
  }

  test('DASH rejects same-size replacement while waiting for audio', () async {
    await stop(dash: true);
    var dispatched = false;
    onNativeRead = (_) => dispatched = true;
    onAudioGet = () => replaceInput(files().singleWhere((f) => f.path.endsWith('/video.mp4')));
    await expectLater(run(dash: true), throwsA(isA<DownloadFailure>()));
    expect(gets, ['/audio bytes=2048-']);
    expect(dispatched, isFalse);
    expect(dir.listSync().whereType<File>(), isEmpty);
    onAudioGet = null;
    resetCounts();
    await finish(dash: true);
    expect(gets, ['/video full']);
  });
  test('HLS restart downloads only missing segments in order', () async {
    await stop();
    await finish();
    expect(heads, hasLength(4));
    expect(gets, unorderedEquals(['/4 full', '/5 full']));
    expect(sent, 376);
  });
  test('DASH restart revalidates video and ranges only remaining audio', () async {
    await stop(dash: true);
    await finish(dash: true);
    expect(heads, contains('/video'));
    expect(gets, ['/audio bytes=2048-']);
    expect(sent, 6144);
  });
  for (final dash in [false, true]) {
    test('cancel during input verification skips native read dash=$dash', () async {
      var dispatched = false;
      onNativeRead = (_) => dispatched = true;
      await expectLater(run(dash: dash, onVerify: (token) {
        scheduleMicrotask(token.cancel);
      }), throwsA(isA<DownloadCanceledException>()));
      expect(dispatched, isFalse);
      expect(dir.listSync(), isEmpty);
    });
    test('rejects same-size replacement during native read dash=$dash', () async {
      await stop(dash: dash);
      var consumed = false;
      onNativeRead = (file) {
        replaceInput(file);
        consumed = true;
      };
      await expectLater(run(dash: dash), throwsA(isA<DownloadFailure>()));
      expect(consumed, isTrue);
      expect(dir.listSync().whereType<File>(), isEmpty);
      onNativeRead = null;
      resetCounts();
      await finish(dash: dash);
      expect(sent, dash ? 4096 : 0);
    });
    test('changed entities replace saved bytes dash=$dash', () async {
      await stop(dash: dash);
      for (final name in dash ? ['/video', '/audio'] : ['/2']) {
        media[name]!.fillRange(1, media[name]!.length, 99);
      }
      await finish(dash: dash);
      expect(sent, dash ? 12288 : 564);
    });
    test('same-size corruption cannot enter mux dash=$dash', () async {
      await stop(dash: dash);
      final file = files().firstWhere((f) => f.lengthSync() == (dash ? 4096 : 188));
      file.writeAsBytesSync(List.filled(file.lengthSync(), 0));
      await finish(dash: dash);
      expect(sent, dash ? 10240 : 564);
    });
    test('failed mux retains checked inputs dash=$dash', () async {
      failMux = true;
      await expectLater(run(dash: dash), throwsA(isA<DownloadFailure>()));
      failMux = false;
      resetCounts();
      await finish(dash: dash);
      expect(gets, isEmpty);
    });
    test('cancel isolates same-name tasks dash=$dash', () async {
      await stop(dash: dash);
      final saved = files().map((f) => f.path).toList();
      await expectLater(run(dash: dash, key: 'two', cancel: true), throwsA(isA<DownloadCanceledException>()));
      expect(files().map((f) => f.path), unorderedEquals(saved));
      expect(gets.length, dash ? 2 : 4);
      await api().cancelTransfer(ExtractedMedia.fromJson({})..activeRelativePath = 'same.mp4', 'one');
      expect(dir.listSync(), isEmpty);
    });
  }
  test('changed manifest invalidates all slots and transient failures retry', () async {
    await stop();
    manifest = manifest.replaceFirst('#EXTINF:1', '#EXTINF:2');
    errors['/4'] = 503;
    await finish();
    expect(gets, hasLength(7));
    expect(sent, 1128);
  });
  for (final dash in [false, true]) {
    test('FFmpeg decodes resumed MP4 dash=$dash', () async {
      final fixture = await Directory.systemTemp.createTemp('mux-fixture-');
      addTearDown(() => fixture.delete(recursive: true));
      Future<void> ffmpeg(List<String> args) async {
        final result = await Process.run('ffmpeg', [
          '-nostdin', '-v', 'error', '-xerror', ...args,
        ], workingDirectory: fixture.path);
        expect(result.exitCode, 0, reason: result.stderr.toString());
      }
      await ffmpeg([
        '-f', 'lavfi', '-i', 'testsrc2=size=96x64:rate=8:duration=6',
        '-f', 'lavfi', '-i', 'anullsrc=r=48000:cl=stereo:d=6',
        '-c:v', 'libx264', '-g', '8', '-c:a', 'aac', 'sample.mp4',
      ]);
      if (dash) {
        for (final name in ['video', 'audio']) {
          await ffmpeg(['-i', 'sample.mp4', '-map', '0:${name[0]}', '-c', 'copy', '$name.mp4']);
          media['/$name'] = await File('${fixture.path}/$name.mp4').readAsBytes();
        }
      } else {
        await ffmpeg(['-i', 'sample.mp4', '-c', 'copy', '-f', 'hls', '-hls_time', '1',
          '-hls_list_size', '0', '-hls_segment_filename', '%d.ts', 'list.m3u8']);
        manifest = await File('${fixture.path}/list.m3u8').readAsString();
        for (var i = 0; i < 6; i++) {
          media['/$i.ts'] = await File('${fixture.path}/$i.ts').readAsBytes();
        }
      }
      messenger.setMockMethodCallHandler(channel, (call) async {
        final args = call.arguments as Map;
        await ffmpeg([
          if (dash) ...['-i', args['videoPath'], '-i', args['audioPath']]
          else ...['-i', args['inputPath']],
          '-c', 'copy', args['outputPath'],
        ]);
        return true;
      });
      await expectLater(run(dash: dash, pause: true), throwsA(isA<DownloadPausedException>()
          .having((e) => e.resumable, 'resumable', true)));
      if (dash) release.complete();
      resetCounts();
      final output = await run(dash: dash);
      expect(gets.length, dash ? 1 : 2);
      expect(sent, dash ? media['/audio']!.length - 2048 : media['/4.ts']!.length + media['/5.ts']!.length);
      await ffmpeg(['-i', output, '-map', '0:v', '-map', '0:a', '-f', 'null', '-']);
      for (final input in ['sample.mp4', output]) {
        await ffmpeg(['-i', input, '-map', '0:v', '-f', 'hash',
          input == output ? 'actual' : 'expected']);
      }
      expect(await File('${fixture.path}/actual').readAsString(),
          await File('${fixture.path}/expected').readAsString());
    }, skip: Platform.environment['MUX_FFMPEG'] != '1');
  }

  test('master and fMP4 init are bound to ordered media slots', () async {
    final child = '#EXTM3U\n#EXT-X-MAP:URI="init"\n'
        '${List.generate(5, (i) => '#EXTINF:1,\n$i\n').join()}#EXT-X-ENDLIST\n';
    manifest = '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=100\nchild\n';
    media['/child'] = utf8.encode(child);
    for (final name in ['init', '0', '1', '2', '3', '4']) {
      media['/$name'] = [0, 0, 0, 188, ...ascii.encode(name == 'init' ? 'ftyp' : 'moof'),
        ...List.filled(180, name.codeUnitAt(0))];
    }
    await stop();
    final output = await run();
    expect(gets, unorderedEquals(['/child full', '/3 full', '/4 full']));
    expect(await File(output).readAsBytes(), [
      ...media['/init']!, for (var i = 0; i < 5; i++) ...media['/$i']!,
    ]);
  });
  for (final tag in ['#EXT-X-SESSION-KEY:METHOD=AES-128,URI="key"',
      '#EXT-X-KEY:METHOD=AES-128,URI="key?METHOD=NONE"']) {
    test('cannot reuse checkpoint for encrypted playlist $tag', () async {
      await stop();
      manifest = manifest.replaceFirst('#EXTM3U', '#EXTM3U\n$tag');
      await expectLater(run(), throwsA(isA<DownloadFailure>()));
      expect(gets, isEmpty);
    });
  }
  test('changed 206 validator forces full audio', () async {
    await stop(dash: true);
    badRange = true;
    await finish(dash: true);
    expect(gets, ['/audio bytes=2048-', '/audio full']);
  });
  test('unsupported probes cannot authorize stale tracks', () async {
    await stop(dash: true);
    refuseProbe = true;
    await finish(dash: true);
    expect(gets, ['/video full', '/audio full']);
  });
  test('HLS permanent error keeps successful siblings for retry', () async {
    errors['/2'] = 403;
    await expectLater(run(), throwsA(isA<DownloadFailure>()));
    resetCounts();
    await finish();
    expect(gets, unorderedEquals(['/2 full', '/4 full', '/5 full']));
  });
  for (final dash in [false, true]) {
    test('false native result never publishes bytes dash=$dash', () async {
      falseResult = true;
      await expectLater(run(dash: dash), throwsA(isA<DownloadFailure>()));
      expect(File('${dir.path}/same.mp4').existsSync(), false);
    });
    test('unreadable checkpoints cannot authorize resume dash=$dash', () async {
      await stop(dash: dash);
      for (final f in files().where((file) => file.path.endsWith('.json'))) {
        f.writeAsStringSync('{');
      }
      await finish(dash: dash);
      expect(sent, dash ? 12288 : 1128);
    });
  }
  test('cancel does not traverse cache symlinks or remove unknown entries', () async {
    await stop();
    final cache = dir.listSync().whereType<Directory>().single;
    final unrelated = File('${cache.path}/other.part')..writeAsStringSync('keep');
    final outside = File('${dir.path}/outside')..writeAsStringSync('safe');
    final segment = files().firstWhere((f) => f.lengthSync() == 188);
    segment.deleteSync();
    Link(segment.path).createSync(outside.path);
    await api().cancelTransfer(ExtractedMedia.fromJson({})..activeRelativePath = 'same.mp4', 'one');
    expect(outside.readAsStringSync(), 'safe');
    expect(unrelated.existsSync(), true);
    expect(cache.listSync().map((e) => e.path), [unrelated.path]);
  });
  test('weak DASH tracks are not retained on pause', () async {
    weak = true;
    await expectLater(run(dash: true, pause: true), throwsA(isA<DownloadPausedException>()
        .having((e) => e.resumable, 'resumable', false)));
    release.complete();
    expect(files(), isEmpty);
    resetCounts();
    await finish(dash: true);
    expect(sent, 12288);
  });
  test('weak validators cannot establish resumable HLS progress', () async {
    weak = true;
    await expectLater(run(pause: true), throwsA(isA<DownloadPausedException>()
        .having((e) => e.resumable, 'resumable', false)));
    resetCounts();
    await finish();
    expect(sent, 1128);
  });
}
