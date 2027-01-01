import 'dart:convert';
import 'dart:io';

import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:omnidown_client/api_service.dart';
import 'package:omnidown_client/offline_extractor.dart';

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();

  tearDown(() {
    OfflineExtractor.nativeMuxOverrideForTest = null;
  });

  test('Bilibili standalone DASH extraction emits H.264 & HEVC variants with dashAudioUrl when nativeMux enabled', () async {
    OfflineExtractor.nativeMuxOverrideForTest = true;
    await http.runWithClient(
      () async {
        final res = await OfflineExtractor.extractBatchOffline(
          'https://www.bilibili.com/video/BV1234567890?p=1',
        );
        expect(res.errors, isEmpty);
        final media = res.items.single;
        expect(media.platform, 'bilibili');
        final dashVariants =
            media.variants.where((v) => v.dashAudioUrl != null).toList();
        expect(dashVariants.length, greaterThanOrEqualTo(2));
        media.activeDownloadUrl = dashVariants.first.downloadUrl;
        final key = media.confirmDelivery();
        expect(key, isNotNull);
        expect(key, isNot(contains('audio_high')));
        media.archivedOutputs.add(key!);
        expect(media.shouldSkipOutput('best'), isTrue);
        media.activeDownloadUrl = dashVariants[1].downloadUrl;
        expect(media.confirmDelivery(), isNot(key));
        expect(dashVariants.any((v) => v.label.contains('1080p') && v.label.contains('H.264')), isTrue);
        expect(dashVariants.any((v) => v.label.contains('1080p') && v.label.contains('HEVC')), isTrue);
        expect(
          dashVariants.every((v) => v.dashAudioUrl == 'https://cdn.example/audio_high.m4s'),
          isTrue,
        );
      },
      () => MockClient((req) async {
        const jsonHdr = {'content-type': 'application/json; charset=utf-8'};
        if (req.url.path.endsWith('/view')) {
          return http.Response(
            jsonEncode({
              'code': 0,
              'data': {
                'bvid': 'BV1234567890',
                'title': 'B站 1080P 测试',
                'duration': 60,
                'owner': {'name': 'UP主'},
                'pages': [
                  {'page': 1, 'cid': 101, 'duration': 60, 'part': 'P1'},
                ],
              },
            }),
            200,
            headers: jsonHdr,
          );
        }
        if (req.url.queryParameters['fnval'] == '16') {
          return http.Response(
            jsonEncode({
              'code': 0,
              'data': {
                'bvid': 'BV1234567890',
                'cid': 101,
                'dash': {
                  'video': [
                    {
                      'id': 80,
                      'width': 1920,
                      'height': 1080,
                      'bandwidth': 2500000,
                      'codecs': 'avc1.640032',
                      'baseUrl': 'https://cdn.example/1080_h264.m4s',
                    },
                    {
                      'id': 80,
                      'width': 1920,
                      'height': 1080,
                      'bandwidth': 1800000,
                      'codecs': 'hev1.1.6.L120.90',
                      'baseUrl': 'https://cdn.example/1080_hevc.m4s',
                    },
                  ],
                  'audio': [
                    {
                      'id': 30216,
                      'bandwidth': 64000,
                      'codecs': 'mp4a.40.2',
                      'baseUrl': 'https://cdn.example/audio_low.m4s',
                    },
                    {
                      'id': 30280,
                      'bandwidth': 192000,
                      'codecs': 'mp4a.40.2',
                      'baseUrl': 'https://cdn.example/audio_high.m4s',
                    },
                  ],
                },
              },
            }),
            200,
            headers: jsonHdr,
          );
        }
        return http.Response(jsonEncode({'code': -404}), 200, headers: jsonHdr);
      }),
    );
  });

  test('Kuaishou HLS-only page emits isHls variant when nativeMux enabled', () {
    final state = {
      'defaultClient': {
        'Photo:hls1': {
          'id': 'hls1',
          'caption': '仅 HLS 作品',
          'userName': '测试作者',
          'manifest': {
            'adaptationSet': [
              {
                'representation': [
                  {
                    'url': 'https://v23-vod-3.kwaicdn.com/bs3/video-hls/only_stream.m3u8?pkey=1',
                    'height': 720,
                    'qualityLabel': '高清',
                  },
                ],
              },
            ],
          },
        },
      },
    };
    final html = '<script>window.__APOLLO_STATE__ = ${jsonEncode(state)};</script>';

    OfflineExtractor.nativeMuxOverrideForTest = true;
    final parsed = OfflineExtractor.parseKuaishouHtml(
      html,
      'https://www.kuaishou.com/short-video/hls1',
      'https://www.kuaishou.com/short-video/hls1',
    );
    expect(parsed, isNotNull);
    expect(parsed!.variants.single.isHls, isTrue);
    expect(parsed.variants.single.downloadUrl, contains('.m3u8'));
  });

  test('parseHlsMediaPlaylist resolves segments, master best variant, and rejects encrypted HLS', () {
    final base = Uri.parse('https://cdn.example/hls/index.m3u8');
    final vod = parseHlsMediaPlaylist(
      '#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-MAP:URI="init.mp4"\n#EXTINF:2.0,\nseg0.ts\n#EXTINF:2.0,\nseg1.ts\n#EXT-X-ENDLIST\n',
      base,
    );
    expect(vod.masterVariantUrl, isNull);
    expect(vod.initUrl, 'https://cdn.example/hls/init.mp4');
    expect(vod.segmentUrls, [
      'https://cdn.example/hls/seg0.ts',
      'https://cdn.example/hls/seg1.ts',
    ]);

    final master = parseHlsMediaPlaylist(
      '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=800000\nlow.m3u8\n#EXT-X-STREAM-INF:BANDWIDTH=2400000\nhigh.m3u8\n',
      base,
    );
    expect(master.masterVariantUrl, 'https://cdn.example/hls/high.m3u8');

    expect(
      () => parseHlsMediaPlaylist(
        '#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="key.bin"\n#EXTINF:2.0,\nseg0.ts\n#EXT-X-ENDLIST\n',
        base,
      ),
      throwsA(isA<DownloadFailure>().having((e) => e.message, 'msg', contains('加密'))),
    );

    // Live HLS (no #EXT-X-ENDLIST) and separate audio renditions must be rejected cleanly.
    expect(
      () => parseHlsMediaPlaylist('#EXTM3U\n#EXTINF:2.0,\nseg0.ts\n', base),
      throwsA(isA<DownloadFailure>().having((e) => e.message, 'msg', contains('直播'))),
    );
    expect(
      () => parseHlsMediaPlaylist(
        '#EXTM3U\n#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",URI="audio.m3u8"\n#EXT-X-STREAM-INF:BANDWIDTH=1000\nvideo.m3u8\n',
        base,
      ),
      throwsA(isA<DownloadFailure>().having((e) => e.message, 'msg', contains('独立音轨'))),
    );
  });

  test('Bilibili DASH excludes AV1 on Android < 34 and sorts H.264 before HEVC at same height', () async {
    OfflineExtractor.nativeMuxOverrideForTest = true;
    OfflineExtractor.androidSdkIntOverrideForTest = 33;
    addTearDown(() => OfflineExtractor.androidSdkIntOverrideForTest = null);
    await http.runWithClient(
      () async {
        final res = await OfflineExtractor.extractBatchOffline(
          'https://www.bilibili.com/video/BV1234567890?p=1',
        );
        expect(res.errors, isEmpty);
        final labels = res.items.single.variants.map((v) => v.label).toList();
        expect(labels.any((l) => l.contains('AV1')), isFalse);
        expect(labels.first, contains('H.264'));
      },
      () => MockClient((req) async {
        const jsonHdr = {'content-type': 'application/json; charset=utf-8'};
        if (req.url.path.endsWith('/view')) {
          return http.Response(
            jsonEncode({
              'code': 0,
              'data': {
                'bvid': 'BV1234567890',
                'title': 'B站编码排序',
                'duration': 60,
                'owner': {'name': 'UP主'},
                'pages': [
                  {'page': 1, 'cid': 101, 'duration': 60, 'part': 'P1'},
                ],
              },
            }),
            200,
            headers: jsonHdr,
          );
        }
        if (req.url.path.contains('playurl')) {
          return http.Response(
            jsonEncode({
              'code': 0,
              'data': {
                'bvid': 'BV1234567890',
                'cid': 101,
                'dash': {
                  'video': [
                    {
                      'id': 80,
                      'width': 1920,
                      'height': 1080,
                      'bandwidth': 4000000,
                      'codecs': 'av01.0.08M.08',
                      'baseUrl': 'https://cdn.example/1080_av1.m4s',
                    },
                    {
                      'id': 80,
                      'width': 1920,
                      'height': 1080,
                      'bandwidth': 3000000,
                      'codecs': 'hev1.1.6.L120.90',
                      'baseUrl': 'https://cdn.example/1080_hevc.m4s',
                    },
                    {
                      'id': 80,
                      'width': 1920,
                      'height': 1080,
                      'bandwidth': 2000000,
                      'codecs': 'avc1.640032',
                      'baseUrl': 'https://cdn.example/1080_h264.m4s',
                    },
                  ],
                  'audio': [
                    {
                      'id': 30280,
                      'bandwidth': 192000,
                      'codecs': 'mp4a.40.2',
                      'baseUrl': 'https://cdn.example/audio.m4s',
                    },
                  ],
                },
              },
            }),
            200,
            headers: jsonHdr,
          );
        }
        return http.Response(jsonEncode({'code': -404}), 200, headers: jsonHdr);
      }),
    );
  });

  test('downloadToDevice handles native DASH muxAudioVideo and HLS remuxStreamToMp4', () async {
    final dir = await Directory.systemTemp.createTemp('omnidown-mux-test');
    addTearDown(() => dir.delete(recursive: true));
    final api = OmniDownApiService('', customSaveDir: dir.path);

    const mediaCh = MethodChannel('com.omnidown.app/media');
    final calls = <String>[];
    TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger
        .setMockMethodCallHandler(mediaCh, (call) async {
      calls.add(call.method);
      final args = (call.arguments as Map).cast<String, dynamic>();
      if (call.method == 'muxAudioVideo') {
        final v = await File(args['videoPath'] as String).readAsBytes();
        final a = await File(args['audioPath'] as String).readAsBytes();
        await File(args['outputPath'] as String).writeAsBytes([...v, ...a]);
        return true;
      }
      if (call.method == 'remuxStreamToMp4') {
        final raw = await File(args['inputPath'] as String).readAsBytes();
        await File(args['outputPath'] as String).writeAsBytes(raw);
        return true;
      }
      return true;
    });
    addTearDown(() {
      TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger
          .setMockMethodCallHandler(mediaCh, null);
    });

    await http.runWithClient(
      () async {
        final dashOut = await api.downloadToDevice(
          relativeOrFullUrl: 'https://cdn.example/video.m4s',
          dashAudioUrl: 'https://cdn.example/audio.m4s',
          relativeTargetPath: 'dash_out.mp4',
          transferKey: 'dash1',
          cancelToken: DownloadCancelToken(),
          onProgress: (_, _) {},
        );
        expect(await File(dashOut).readAsString(), 'VIDAUD');

        final hlsOut = await api.downloadToDevice(
          relativeOrFullUrl: 'https://cdn.example/hls/play.m3u8',
          isHls: true,
          relativeTargetPath: 'hls_out.mp4',
          transferKey: 'hls1',
          cancelToken: DownloadCancelToken(),
          onProgress: (_, _) {},
        );
        expect(await File(hlsOut).readAsString(), 'SEG0SEG1');

        // Re-downloading to the same target filename must atomically deduplicate instead of overwriting.
        final dashOut2 = await api.downloadToDevice(
          relativeOrFullUrl: 'https://cdn.example/video.m4s',
          dashAudioUrl: 'https://cdn.example/audio.m4s',
          relativeTargetPath: 'dash_out.mp4',
          transferKey: 'dash2',
          cancelToken: DownloadCancelToken(),
          onProgress: (_, _) {},
        );
        expect(dashOut2, isNot(dashOut));
        expect(dashOut2, endsWith('dash_out (1).mp4'));
        expect(await File(dashOut).readAsString(), 'VIDAUD');
        expect(await File(dashOut2).readAsString(), 'VIDAUD');

        final hlsOut2 = await api.downloadToDevice(
          relativeOrFullUrl: 'https://cdn.example/hls/play.m3u8',
          isHls: true,
          relativeTargetPath: 'hls_out.mp4',
          transferKey: 'hls2',
          cancelToken: DownloadCancelToken(),
          onProgress: (_, _) {},
        );
        expect(hlsOut2, isNot(hlsOut));
        expect(hlsOut2, endsWith('hls_out (1).mp4'));
        expect(await File(hlsOut2).readAsString(), 'SEG0SEG1');

        // Pausing an HLS transfer reports non-resumable accurately.
        final pauseToken = DownloadCancelToken();
        await expectLater(
          api.downloadToDevice(
            relativeOrFullUrl: 'https://cdn.example/hls/play.m3u8',
            isHls: true,
            relativeTargetPath: 'hls_paused.mp4',
            transferKey: 'hls3',
            cancelToken: pauseToken,
            onProgress: (_, _) => pauseToken.pause(),
          ),
          throwsA(
            isA<DownloadPausedException>()
                .having((e) => e.resumable, 'resumable', isFalse),
          ),
        );
      },
      () => MockClient((req) async {
        switch (req.url.path) {
          case '/video.m4s':
            return http.Response('VID', 200, headers: {'content-type': 'video/mp4'});
          case '/audio.m4s':
            return http.Response('AUD', 200, headers: {'content-type': 'audio/mp4'});
          case '/hls/play.m3u8':
            return http.Response(
              '#EXTM3U\n#EXTINF:2.0,\nseg0.ts\n#EXTINF:2.0,\nseg1.ts\n#EXT-X-ENDLIST\n',
              200,
              headers: {'content-type': 'application/vnd.apple.mpegurl'},
            );
          case '/hls/seg0.ts':
            return http.Response('SEG0', 200, headers: {'content-type': 'video/mp2t'});
          case '/hls/seg1.ts':
            return http.Response('SEG1', 200, headers: {'content-type': 'video/mp2t'});
          default:
            return http.Response('not found', 404);
        }
      }),
    );

    expect(calls, containsAll(['muxAudioVideo', 'remuxStreamToMp4']));
  });

  test('DownloadCancelToken notifies all concurrent interrupt listeners and honors removeInterrupt', () {
    final token = DownloadCancelToken();
    final fired = <int>[];
    void cb1() => fired.add(1);
    void cb2() => fired.add(2);
    void cb3() => fired.add(3);
    token.addInterrupt(cb1);
    token.addInterrupt(cb2);
    token.addInterrupt(cb3);
    token.removeInterrupt(cb2);

    token.pause();
    expect(fired, [1, 3]);
    expect(token.isPaused, isTrue);

    // Late listener registered after pause fires immediately.
    var lateFired = false;
    token.addInterrupt(() => lateFired = true);
    expect(lateFired, isTrue);
  });

  test('In-flight HLS pause/cancel throwing ClientException maps to paused/canceled instead of network error', () async {
    final dir = await Directory.systemTemp.createTemp('omnidown-hls-inflight');
    addTearDown(() => dir.delete(recursive: true));
    final api = OmniDownApiService('', customSaveDir: dir.path);

    final pauseToken = DownloadCancelToken();
    await http.runWithClient(
      () async {
        await expectLater(
          api.downloadToDevice(
            relativeOrFullUrl: 'https://cdn.example/hls/play.m3u8',
            isHls: true,
            relativeTargetPath: 'inflight_pause.mp4',
            transferKey: 'hls_inflight_1',
            cancelToken: pauseToken,
            onProgress: (_, _) {},
          ),
          throwsA(
            isA<DownloadPausedException>()
                .having((e) => e.resumable, 'resumable', isFalse),
          ),
        );
      },
      () => MockClient((req) async {
        if (req.url.path == '/hls/play.m3u8') {
          return http.Response(
            '#EXTM3U\n#EXTINF:2.0,\nseg0.ts\n#EXT-X-ENDLIST\n',
            200,
            headers: {'content-type': 'application/vnd.apple.mpegurl'},
          );
        }
        // Simulate pause racing with client.close() throwing ClientException mid-segment fetch.
        pauseToken.pause();
        throw http.ClientException('Connection closed while receiving data');
      }),
    );
  });
}
