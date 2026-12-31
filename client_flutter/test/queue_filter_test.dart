import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'package:flutter/widgets.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:omnidown_client/main.dart';
import 'package:shared_preferences/shared_preferences.dart';

const _server = 'http://127.0.0.1:8080';

String _queueId(String id) {
  final hex = id.codeUnits
      .map((c) => c.toRadixString(16).padLeft(2, '0'))
      .join();
  return hex.padRight(32, '0').substring(0, 32);
}

Map<String, dynamic> _card({
  required String id,
  required String title,
  Map<String, dynamic>? transfer,
}) {
  return {
    'task_id': id,
    'queue_id': _queueId(id),
    'platform': 'bilibili',
    'platform_label': '哔哩哔哩',
    'source_url': 'https://www.bilibili.com/video/$id',
    'resolved_url': 'https://www.bilibili.com/video/$id',
    'title': title,
    'author': '作者',
    'media_kind': 'video',
    'extractor_engine': 'test',
    'parsed_service': _server,
    'variants': [
      {
        'id': 'v1',
        'label': '1080p',
        'format': 'mp4',
        'quality': '1080p',
        'download_url': '/api/v1/stream?token=$id',
      },
    ],
    'transfer': ?transfer,
  };
}

Future<void> _pumpUntil(WidgetTester tester, Finder finder) async {
  for (var i = 0; i < 40; i++) {
    await tester.pump(const Duration(milliseconds: 50));
    if (finder.evaluate().isNotEmpty) return;
  }
  fail('missing ${finder.describeMatch(Plurality.one)}');
}

Future<void> _reveal(WidgetTester tester, Finder finder) async {
  await _pumpUntil(tester, finder);
  await tester.ensureVisible(finder);
  await tester.pump();
}

void main() {
  testWidgets('queue filters show failed, downloading, and paused cards',
      (tester) async {
    tester.view.physicalSize = const Size(1200, 2200);
    tester.view.devicePixelRatio = 1;
    addTearDown(tester.view.resetPhysicalSize);
    addTearDown(tester.view.resetDevicePixelRatio);

    final dir = await tester.runAsync(
      () => Directory.systemTemp.createTemp('omnidown-filter'),
    );
    expect(dir, isNotNull);
    addTearDown(() async {
      await tester.runAsync(() => dir!.delete(recursive: true));
    });
    final gate = Completer<void>();
    addTearDown(() {
      if (!gate.isCompleted) gate.complete();
    });

    SharedPreferences.setMockInitialValues({
      'omnidown_server_url': _server,
      'omnidown_save_dir': dir!.path,
      'omnidown_history_v2': jsonEncode([
        _card(
          id: 'failed1',
          title: '下载失败卡片',
          transfer: {
            'url': '/api/v1/stream?token=failed1',
            'service': _server,
            'suffix': '.mp4',
            'quality': '1080p',
            'failed': true,
            'progress': 0.2,
          },
        ),
        _card(
          id: 'paused1',
          title: '已暂停卡片',
          transfer: {
            'url': '/api/v1/stream?token=paused1',
            'service': _server,
            'suffix': '.mp4',
            'quality': '1080p',
            'progress': 0.4,
          },
        ),
        _card(id: 'ready1', title: '待下载卡片'),
      ]),
    });

    await http.runWithClient(() async {
      try {
        await tester.pumpWidget(const OmniDownApp());
        await _reveal(tester, find.text('待下载卡片'));
        await _reveal(tester, find.text('下载失败卡片'));
        await _reveal(tester, find.text('已暂停卡片'));

        await tester.enterText(
          find.byType(EditableText).first,
          'https://www.bilibili.com/video/BVparsefail',
        );
        await tester.tap(find.text('立即解析'));
        await _reveal(tester, find.text('解析失败卡片'));

        // Missing chips must fail before a download is held open.
        expect(find.text('失败'), findsOneWidget);
        expect(find.text('下载中'), findsOneWidget);
        expect(find.text('已暂停'), findsOneWidget);

        final download = find.descendant(
          of: find.ancestor(
            of: find.text('待下载卡片'),
            matching: find.byType(Container),
          ),
          matching: find.text('下载 1080p'),
        );
        expect(download, findsOneWidget);
        await tester.ensureVisible(download);
        await tester.tap(download);
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 120));

        await tester.tap(find.text('失败'));
        await tester.pump();
        expect(find.text('解析失败卡片'), findsOneWidget);
        expect(find.text('下载失败卡片'), findsOneWidget);
        expect(find.text('已暂停卡片'), findsNothing);
        expect(find.text('待下载卡片'), findsNothing);

        await tester.tap(find.text('下载中'));
        await tester.pump();
        expect(find.text('待下载卡片'), findsOneWidget);
        expect(find.text('解析失败卡片'), findsNothing);
        expect(find.text('下载失败卡片'), findsNothing);
        expect(find.text('已暂停卡片'), findsNothing);

        await tester.tap(find.text('已暂停'));
        await tester.pump();
        expect(find.text('已暂停卡片'), findsOneWidget);
        expect(find.text('解析失败卡片'), findsNothing);
        expect(find.text('下载失败卡片'), findsNothing);
        expect(find.text('待下载卡片'), findsNothing);
      } finally {
        if (!gate.isCompleted) gate.complete();
        await tester.pump(const Duration(milliseconds: 250));
      }
    }, () {
      return MockClient((request) async {
        if (request.url.path.endsWith('/health')) {
          return http.Response(
            jsonEncode({'version': '3.5.1'}),
            200,
            headers: {'content-type': 'application/json'},
          );
        }
        if (request.url.path.endsWith('/extract')) {
          return http.Response(
            jsonEncode({
              'detected_urls': ['https://www.bilibili.com/video/BVparsefail'],
              'items': <Object>[],
              'errors': [
                {
                  'url': 'https://www.bilibili.com/video/BVparsefail',
                  'platform': 'bilibili',
                  'error': '解析失败卡片',
                  'hint': '请确认链接仍可打开后重试。',
                },
              ],
            }),
            200,
            headers: {'content-type': 'application/json'},
          );
        }
        if (request.url.path.contains('/stream')) {
          await gate.future;
          return http.Response.bytes(
            <int>[0, 0, 0, 24, ...'ftypisom'.codeUnits],
            200,
            headers: {'content-type': 'video/mp4'},
          );
        }
        return http.Response('{}', 404);
      });
    });
  });
}
