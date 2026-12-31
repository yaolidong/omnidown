import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:omnidown_client/api_service.dart';
import 'package:omnidown_client/credential_vault.dart';
import 'package:omnidown_client/offline_extractor.dart';

void main() {
  test('server 408 extraction timeout is surfaced instead of silently falling back to offline mode', () async {
    final server = await HttpServer.bind(InternetAddress.loopbackIPv4, 0);
    addTearDown(() => server.close(force: true));
    // Server accepts TCP connections cleanly; MockClient handles the HTTP timeout response.
    final api = OmniDownApiService('http://127.0.0.1:${server.port}');

    await http.runWithClient(
      () async {
        await expectLater(
          api.extract('https://www.youtube.com/watch?v=dQw4w9WgXcQ'),
          throwsA(
            isA<DownloadFailure>()
                .having((e) => e.status, 'status', 408)
                .having((e) => e.message, 'message', contains('超时')),
          ),
        );
      },
      () => MockClient((_) async => throw TimeoutException('slow extract')),
    );
  });

  test('offline error classification distinguishes 404, timeout, slider, and missing xsec_token', () {
    final dy404 = OfflineExtractor.classifyOfflineFailure(
      'douyin',
      Exception('HTTP 404'),
      statusCode: 404,
    );
    expect(dy404.error, anyOf(contains('不存在'), contains('失效')));
    expect(dy404.hint, isNot(contains('Cookie')));

    final ksTimeout = OfflineExtractor.classifyOfflineFailure(
      'kuaishou',
      TimeoutException('timed out'),
    );
    expect(ksTimeout.error, contains('超时'));
    expect(ksTimeout.error, isNot(contains('滑块')));
    expect(ksTimeout.hint, isNot(contains('Cookie')));

    final xhsMissingToken = OfflineExtractor.classifyOfflineFailure(
      'xiaohongshu',
      Exception('未在页面找到小红书数据'),
      resolvedUrl: 'https://www.xiaohongshu.com/explore/abc123',
    );
    expect(xhsMissingToken.error, contains('分享参数'));

    final xhs404 = OfflineExtractor.classifyOfflineFailure(
      'xiaohongshu',
      Exception('HTTP 404'),
      statusCode: 404,
      resolvedUrl: 'https://www.xiaohongshu.com/explore/abc123',
    );
    expect(xhs404.error, anyOf(contains('不存在'), contains('失效')));
    expect(xhs404.error, isNot(contains('分享参数')));

    // Regression C7: X age-restricted/login error text containing "已删除" MUST still
    // classify as login-required so the WebView login CTA stays visible.
    final xNsfw = OfflineExtractor.classifyOfflineFailure(
      'twitter_x',
      Exception('该 X 推文可能受年龄限制、仅登录可见或已删除，请登录 X 后重试'),
    );
    expect(CredentialVault.looksLikeLoginError(xNsfw.error, xNsfw.hint), isTrue);
    expect(xNsfw.hint, contains('网页登录'));
  });

  test('DownloadPausedException reports whether the CDN supports verified resume', () async {
    final dir = await Directory.systemTemp.createTemp('omnidown-pause-resumable');
    addTearDown(() => dir.delete(recursive: true));
    final api = OmniDownApiService('', customSaveDir: dir.path);

    for (final withStrongEtag in [false, true]) {
      final token = DownloadCancelToken();
      await http.runWithClient(
        () async {
          await expectLater(
            api.downloadToDevice(
              relativeOrFullUrl: 'https://cdn.example/clip_$withStrongEtag.mp4',
              relativeTargetPath: 'clip_$withStrongEtag.mp4',
              transferKey: 'k_$withStrongEtag',
              cancelToken: token,
              onProgress: (_, _) => token.pause(),
            ),
            throwsA(
              isA<DownloadPausedException>()
                  .having((e) => e.resumable, 'resumable', withStrongEtag),
            ),
          );
        },
        () => MockClient.streaming((req, _) async {
          return http.StreamedResponse(
            Stream.value(utf8.encode('abcdef')),
            200,
            contentLength: 12,
            headers: {
              'content-type': 'video/mp4',
              if (withStrongEtag) 'etag': '"strong-1"',
            },
          );
        }),
      );
    }
  });
}
