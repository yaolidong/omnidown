import 'dart:convert';
import 'dart:io';

import 'package:flutter/widgets.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:omnidown_client/api_service.dart';
import 'package:omnidown_client/main.dart';
import 'package:omnidown_client/offline_extractor.dart';
import 'package:shared_preferences/shared_preferences.dart';

void main() {
  group('Kuaishou mobile direct HLS filtering', () {
    test('skips .m3u8 in adaptationSet (even with .mp4 in parent path) and picks direct mainMvUrls MP4', () {
      final state = {
        'page': {
          'photo': {
            'photoId': '3xzgftrr5zvdp7q',
            'caption': '混蛋作的电影，谢谢他鸣谢我技术指导',
            'userName': '真实快手作者',
            'height': 720,
            'width': 1536,
            'coverUrls': [
              {'url': 'https://p2.a.kwimgs.com/upic/cover.jpg'},
            ],
            'soundTrack': {'name': '卡西莫多的作品原声'},
            'manifest': {
              'adaptationSet': [
                {
                  'representation': [
                    {
                      'url':
                          'https://v23-vod-3.kwaicdn.com/vod-rt-remux/hls-ts/v0/REALTIME_REMUX_TS_4999/video-def/enc_519_b.mp4/519_1446_hlsob.m3u8?pkey=1',
                      'height': 720,
                      'width': 1536,
                      'qualityLabel': '高清',
                    },
                    {
                      'url':
                          'https://v23-vod-3.kwaicdn.com/bs3/video-hls/519_2480_hlsfsl200hd15.m3u8?pkey=2',
                      'height': 720,
                      'width': 1536,
                      'qualityLabel': '高清',
                    },
                  ],
                },
              ],
            },
            'mainMvUrls': [
              {
                'cdn': 'tymov2.a.kwimgs.com',
                'url':
                    'https://tymov2.a.kwimgs.com/upic/2026/10/21/09/direct_video.mp4?clientCacheKey=3xzgftrr5zvdp7q_b.mp4',
              },
            ],
          },
        },
      };
      final html = '<script>window.INIT_STATE = ${jsonEncode(state)};</script>';
      final parsed = OfflineExtractor.parseKuaishouHtml(
        html,
        'https://www.kuaishou.com/short-video/3xzgftrr5zvdp7q',
        'https://m.gifshow.com/fw/photo/3xzgftrr5zvdp7q',
      );
      expect(parsed, isNotNull);
      expect(parsed!.variants, isNotEmpty);
      expect(
        parsed.variants.every((v) => !v.downloadUrl.contains('.m3u8')),
        isTrue,
      );
      expect(
        parsed.variants.first.downloadUrl,
        startsWith('https://tymov2.a.kwimgs.com/upic/'),
      );
      expect(parsed.coverUrl, 'https://p2.a.kwimgs.com/upic/cover.jpg');
      expect(parsed.author, '真实快手作者');
    });

    test('rejects HLS-only Kuaishou page with actionable server hint instead of returning .m3u8 as MP4', () {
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
      expect(
        () => OfflineExtractor.parseKuaishouHtml(
          html,
          'https://www.kuaishou.com/short-video/hls1',
          'https://www.kuaishou.com/short-video/hls1',
        ),
        throwsA(
          isA<Exception>().having(
            (e) => e.toString(),
            'message',
            allOf(contains('.m3u8'), contains('服务端')),
          ),
        ),
      );
    });
  });

  group('Transfer layer HLS/playlist and disguised HTML defense-in-depth', () {
    late Directory dir;
    late OmniDownApiService api;

    setUp(() async {
      dir = await Directory.systemTemp.createTemp('omnidown-hls-test');
      api = OmniDownApiService('', customSaveDir: dir.path);
    });

    tearDown(() async => dir.delete(recursive: true));

    Future<String> download(String targetName, {String url = 'https://cdn.example/video.mp4'}) {
      return api.downloadToDevice(
        relativeOrFullUrl: url,
        relativeTargetPath: targetName,
        transferKey: 'k_$targetName',
        cancelToken: DownloadCancelToken(),
        onProgress: (_, _) {},
      );
    }

    test('rejects application/vnd.apple.mpegurl and leaves no output or partial files', () async {
      await http.runWithClient(
        () async {
          await expectLater(
            download('hls_mime.mp4'),
            throwsA(isA<DownloadFailure>().having((e) => e.message, 'msg', contains('.m3u8'))),
          );
          expect(dir.listSync(), isEmpty);
        },
        () => MockClient(
          (_) async => http.Response(
            '#EXTM3U\n#EXT-X-VERSION:3\nseg0.ts\n',
            200,
            headers: {'content-type': 'application/vnd.apple.mpegurl'},
          ),
        ),
      );
    });

    test('rejects #EXTM3U payload even when CDN lies with Content-Type: video/mp4', () async {
      await http.runWithClient(
        () async {
          await expectLater(
            download('hls_disguised.mp4'),
            throwsA(isA<DownloadFailure>().having((e) => e.message, 'msg', contains('.m3u8'))),
          );
          expect(dir.listSync(), isEmpty);
        },
        () => MockClient(
          (_) async => http.Response(
            '#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:8\nseg0.ts\n',
            200,
            headers: {'content-type': 'video/mp4'},
          ),
        ),
      );
    });

    test('rejects BOM-prefixed #EXTM3U split across tiny chunks', () async {
      final bytes = <int>[0xEF, 0xBB, 0xBF, ...utf8.encode('#EXTM3U\n#EXT-X-VERSION:3\nseg.ts\n')];
      await http.runWithClient(
        () async {
          await expectLater(
            download('hls_chunked.mp4'),
            throwsA(isA<DownloadFailure>().having((e) => e.message, 'msg', contains('.m3u8'))),
          );
          expect(dir.listSync(), isEmpty);
        },
        () => MockClient.streaming((request, _) async {
          final stream = Stream<List<int>>.fromIterable([
            for (var i = 0; i < bytes.length; i += 2)
              bytes.sublist(i, i + 2 > bytes.length ? bytes.length : i + 2),
          ]);
          return http.StreamedResponse(
            stream,
            200,
            contentLength: bytes.length,
            headers: {'content-type': 'application/octet-stream'},
          );
        }),
      );
    });

    test('rejects HTML error page disguised as video/mp4', () async {
      await http.runWithClient(
        () async {
          await expectLater(
            download('html_disguised.mp4'),
            throwsA(isA<DownloadFailure>()),
          );
          expect(dir.listSync(), isEmpty);
        },
        () => MockClient(
          (_) async => http.Response(
            '  <!DOCTYPE html><html><body>Access Denied</body></html>',
            200,
            headers: {'content-type': 'video/mp4'},
          ),
        ),
      );
    });

    test('still allows valid binary MP4 and text subtitle .srt files', () async {
      final mp4Header = <int>[0x00, 0x00, 0x00, 0x18, ...utf8.encode('ftypisom00000000isom')];
      await http.runWithClient(
        () async {
          final mp4Path = await download('valid.mp4');
          expect(await File(mp4Path).readAsBytes(), mp4Header);

          final srtPath = await download('caption.srt', url: 'https://cdn.example/caption.srt');
          expect(await File(srtPath).readAsString(), contains('00:00:01,000'));
        },
        () => MockClient((req) async {
          if (req.url.path.endsWith('.srt')) {
            return http.Response(
              '1\n00:00:01,000 --> 00:00:03,000\nHello\n',
              200,
              headers: {'content-type': 'text/plain'},
            );
          }
          return http.Response.bytes(
            mp4Header,
            200,
            headers: {'content-type': 'video/mp4'},
          );
        }),
      );
    });
  });

  group('Bottom preset dock responsive layout (no clipping on mobile)', () {
    for (final spec in <(String, Size, double)>[
      ('Xiaomi 15 Ultra 1080x2400 @ 450dpi', const Size(1080, 2400), 450 / 160),
      ('Narrow phone 360x800 @ 3x', const Size(1080, 2400), 3.0),
    ]) {
      testWidgets('direct mode shows full H.264 hint and auto-download toggle inside viewport (${spec.$1})', (tester) async {
        tester.view.physicalSize = spec.$2;
        tester.view.devicePixelRatio = spec.$3;
        addTearDown(() {
          tester.view.resetPhysicalSize();
          tester.view.resetDevicePixelRatio();
        });

        SharedPreferences.setMockInitialValues({'omnidown_server_url': ''});
        await tester.pumpWidget(const OmniDownApp());
        await tester.pumpAndSettle();

        expect(tester.takeException(), isNull);
        final logicalWidth = spec.$2.width / spec.$3;

        for (final label in ['最佳 MP4', '仅 MP3', '手动', '自动下载']) {
          final finder = find.text(label);
          expect(finder, findsOneWidget, reason: '$label should be rendered');
          final rect = tester.getRect(finder);
          expect(rect.left, greaterThanOrEqualTo(0), reason: '$label left inside viewport');
          expect(rect.right, lessThanOrEqualTo(logicalWidth), reason: '$label must not clip right edge ($rect vs $logicalWidth)');
        }

        final hintFinder = find.textContaining('直连不支持转码');
        expect(hintFinder, findsOneWidget);
        final hintRect = tester.getRect(hintFinder);
        expect(hintRect.left, greaterThanOrEqualTo(0));
        expect(
          hintRect.right,
          lessThanOrEqualTo(logicalWidth),
          reason: 'Direct-mode H.264 hint must fit completely within $logicalWidth dp, got $hintRect',
        );

        // Auto-download toggle must be directly tappable without horizontal scroll
        await tester.tap(find.text('自动下载'));
        await tester.pumpAndSettle();
        final prefs = await SharedPreferences.getInstance();
        expect(prefs.getBool('omnidown_auto_download'), isTrue);
      });

      testWidgets('server mode keeps all dock controls inside viewport (${spec.$1})', (tester) async {
        tester.view.physicalSize = spec.$2;
        tester.view.devicePixelRatio = spec.$3;
        addTearDown(() {
          tester.view.resetPhysicalSize();
          tester.view.resetDevicePixelRatio();
        });

        SharedPreferences.setMockInitialValues({
          'omnidown_server_url': 'http://127.0.0.1:8080',
        });
        await tester.pumpWidget(const OmniDownApp());
        await tester.pumpAndSettle();

        expect(tester.takeException(), isNull);
        final logicalWidth = spec.$2.width / spec.$3;
        for (final label in ['最佳 MP4', '仅 MP3', '手动', 'H.264', '自动下载']) {
          final finder = find.text(label);
          expect(finder, findsOneWidget);
          final rect = tester.getRect(finder);
          expect(rect.left, greaterThanOrEqualTo(0));
          expect(rect.right, lessThanOrEqualTo(logicalWidth), reason: '$label must fit inside $logicalWidth dp, got $rect');
        }
      });
    }
  });
}
