import 'dart:convert';

import 'package:flutter/widgets.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:omnidown_client/main.dart';
import 'package:omnidown_client/models.dart';
import 'package:omnidown_client/offline_extractor.dart';
import 'package:omnidown_client/ui_theme.dart';
import 'package:shared_preferences/shared_preferences.dart';

const video = 'https://www.bilibili.com/video/BV1234567890';
const source = '/api/v1/stream?token=';
ExtractedMedia media([List<Object> keys = const []]) =>
    ExtractedMedia.fromJson({
      'source_url': video,
      'already_downloaded': true,
      'archived_outputs': keys,
      'variants': [
        {'id': 'first', 'quality': 'HD', 'download_url': '${source}one'},
        {'id': 'second', 'quality': 'SD', 'download_url': '${source}two'},
      ],
      'audio_extract_url': '/api/v1/audio?token=one',
      'subtitles': [
        {'token': 'zh', 'label': '中文'},
      ],
    });

void main() {
  test('05 09 exact archive only, explicit retry and manual selection win', () {
    final previous = media()..activeDownloadUrl = '${source}one';
    final key = previous.confirmDelivery()!;
    expect(key, '[["media:main",["mp4","HD","source"]]]');
    final item = media([key, 1, 'broken']);
    expect(item.shouldSkipOutput('audio'), isFalse);
    expect(item.shouldSkipOutput('best'), isTrue);
    expect(item.shouldSkipOutput('best', explicit: true), isFalse);
    expect(item.shouldSkipOutput('best', forceH264: true), isFalse);
    item.selectedIndex = 1;
    expect(item.shouldSkipOutput('audio'), isFalse);
    expect(media().shouldSkipOutput('best'), isFalse);
    expect(
      media().shouldSkipOutput(
        'best',
        history: [ExtractedMedia.fromJson(previous.toJson())],
      ),
      isTrue,
    );
    expect(media().shouldSkipOutput('audio', history: [previous]), isFalse);
    expect(
      media().shouldSkipOutput(
        'best',
        history: [
          media([key]),
        ],
      ),
      isFalse,
    );
  });
  test('05 ambiguous legacy variants cannot prove the selected clip', () {
    final ambiguous = ExtractedMedia.fromJson({
      'archived_outputs': ['[["media:main",["mp4","HD","source"]]]'],
      'variants': [
        {'id': 'a', 'quality': 'HD', 'download_url': '${source}a'},
        {'id': 'b', 'quality': 'HD', 'download_url': '${source}b'},
      ],
    });
    expect(ambiguous.shouldSkipOutput('best'), isFalse);
  });
  test('09 archived entries require opt-in and allow reselection', () {
    final entry = PlaylistEntryItem.fromJson({'already_downloaded': true});
    expect(entry.selected, isFalse);
    entry.selected = true;
    expect(entry.selected, isTrue);
  });
  test('14 refresh must not replace a conversion with direct video', () {
    final pending = media()
      ..activeForceH264 = true
      ..activeDownloadUrl = '${source}one';
    final direct = ExtractedMedia.fromJson({
      ...media().toJson(),
      'extractor_engine': 'offline_dart_test',
      'variants': [
        {
          'id': 'first',
          'quality': 'HD',
          'download_url': 'https://cdn.example/a.mp4',
        },
      ],
    });
    expect(pending.refreshOutput(direct), isFalse);
    expect(pending.activeDownloadUrl, '${source}one');
    expect(pending.refreshOutput(media()), isTrue);
  });
  final requests = <Uri>[];
  Future<ExtractBatchResult> extract(
    String page, {
    bool complete = true,
    Map<String, dynamic>? alternative,
    int first = 30000,
    bool noEvidence = false,
  }) {
    requests.clear();
    return http.runWithClient(
      () => OfflineExtractor.extractBatchOffline('$video?p=$page'),
      () => MockClient((request) async {
        final view = request.url.path.endsWith('/view');
        if (!view) requests.add(request.url);
        final retry = requests.length > 1 && complete;
        final data = view
            ? {
                'cid': 11,
                'duration': 100,
                'pages': [
                  {'page': 2, 'cid': 22, if (!noEvidence) 'duration': 60, 'part': 'second'},
                  {'page': 1, 'cid': 11, 'duration': 40},
                ],
              }
            : {
                if (!noEvidence) 'timelength': 60000,
                'format': 'mp4',
                'quality': 64,
                'durl': retry
                    ? [
                        {'url': 'https://cdn.example/all.mp4', 'length': 60000},
                      ]
                    : [
                        {
                          'url': 'https://cdn.example/start.mp4',
                          if (!noEvidence) 'length': first,
                        },
                        {'url': 'https://cdn.example/end.mp4', if (!noEvidence) 'length': 60000 - first},
                      ],
              };
        return http.Response(
          jsonEncode({
            'data': retry && alternative != null ? alternative : data,
          }),
          200,
        );
      }),
    );
  }

  test('07 exact page and same cid for complete MP4 retry', () async {
    final item = (await extract('2')).items.single;
    expect(requests.map((u) => u.queryParameters['cid']), ['22', '22']);
    expect(requests.last, isNot(requests.first));
    expect(item.variants.single.downloadUrl, endsWith('/all.mp4'));
    expect(item.durationSeconds, 60);
    expect(item.title, contains('second'));
  });
  test('07 invalid page never plays another page', () async {
    for (final p in ['3', '0', 'bad', '2&p=1']) {
      expect((await extract(p)).items, isEmpty);
      expect(requests, isEmpty);
    }
  });
  test('07 reject wrong cid, short clip, repeated first segment or unverified retry', () async {
    for (final alternative in <Map<String, dynamic>>[
      {
        'cid': 11,
        'durl': [
          {'url': 'https://cdn.example/all.mp4', 'length': 60000},
        ],
      },
      {
        'durl': [
          {'url': 'https://cdn.example/clip.mp4', 'length': 30000},
        ],
      },
      {
        'durl': [
          {'url': 'https://cdn.example/start.mp4'},
        ],
        'timelength': 60000,
      },
      {
        'durl': [
          {'url': 'https://cdn.example/unknown.mp4'},
        ],
      },
    ]) {
      expect((await extract('2', alternative: alternative)).items, isEmpty);
    }
  });
  for (final length in [null, 59000, 60000]) {
    test('07 reject alternate CDN without independent proof ($length)', () async {
      final result = await extract('2', first: 59000, noEvidence: length == 60000,
          alternative: {
            'timelength': 60000,
            'durl': [
              {'url': 'https://other.example/start.mp4', 'length': ?length},
            ],
          });
      expect(result.items, isEmpty);
      expect(result.errors.single.error, contains('连接服务端'));
    });
  }
  for (final origin in ['https://a.example', null]) {
    testWidgets('block stale video, gallery and previews from $origin', (tester) async {
      SharedPreferences.setMockInitialValues({
        'omnidown_server_url': 'https://b.example',
        'omnidown_history_v2': jsonEncode([{
          ...media().toJson(),
          'parsed_service': ?origin,
          'cover_url': '/api/v1/thumb?token=secret',
          'gallery': [
            {'preview_url': '/api/v1/thumb?token=p', 'download_url': '${source}image'},
          ],
        }]),
      });
      await tester.pumpWidget(const OmniDownApp());
      await tester.pumpAndSettle();
      expect(find.text('更多'), findsNothing);
      expect(find.textContaining('保存全部'), findsNothing);
      expect(find.text('保存'), findsNothing);
      expect(find.byType(Image), findsNothing);
      expect(find.textContaining('重新解析'), findsOneWidget);
    });
  }
  test('service binding survives history and direct cards stay independent', () {
    final item = media()..parsedService = 'https://a.example/path/';
    final restored = ExtractedMedia.fromJson(item.toJson());
    expect(restored.matchesService('https://b.example/path'), isFalse);
    expect(restored.matchesService('https://a.example/other'), isFalse);
    expect(restored.matchesService(''), isFalse);
    expect(restored.matchesService('https://a.example/path'), isTrue);
    final direct = ExtractedMedia.fromJson({
      'extractor_engine': 'offline_dart_bilibili',
      'variants': [{'download_url': 'https://cdn.example/all.mp4'}],
    });
    expect(direct.matchesService('https://b.example'), isTrue);
    expect(direct.matchesService(''), isTrue);
    direct.coverUrl = '/api/v1/thumb?token=secret';
    expect(direct.matchesService('https://b.example'), isFalse);
  });
  testWidgets('legacy unbound transfer cannot resume against B', (tester) async {
    SharedPreferences.setMockInitialValues({
      'omnidown_server_url': 'https://b.example',
      'omnidown_history_v2': jsonEncode([{
        ...media().toJson(),
        'transfer': {'url': '${source}one', 'suffix': '.mp4', 'progress': 0.5},
      }]),
    });
    await tester.pumpWidget(const OmniDownApp());
    await tester.pumpAndSettle();
    expect(tester.widget<OmniMicroPillButton>(find.ancestor(
      of: find.text('继续'), matching: find.byType(OmniMicroPillButton),
    )).onTap, isNull);
    expect(find.text('取消'), findsOneWidget);
    expect(find.textContaining('下载 MP4'), findsNothing);
  });
  test('07 never deliver segment one', () async {
    final result = await extract('2', complete: false);
    expect(result.items, isEmpty);
    expect(result.errors.single.error, contains('连接服务端'));
  });
  testWidgets('14 restored direct mode explains unavailable conversion', (
    tester,
  ) async {
    SharedPreferences.setMockInitialValues({
      'omnidown_server_url': '',
      'omnidown_force_h264': true,
    });
    await tester.pumpWidget(const OmniDownApp());
    await tester.pumpAndSettle();
    expect(find.textContaining('直连不支持转码'), findsOneWidget);
    final prefs = await SharedPreferences.getInstance();
    expect(prefs.getBool('omnidown_force_h264'), isFalse);
  });
  testWidgets(
    '03 12 studio follows selected video and clears subtitle on MP3',
    (tester) async {
      SharedPreferences.setMockInitialValues({
        'omnidown_history_v2': jsonEncode([
          {...(media()..selectedIndex = 1).toJson(), 'parsed_service': 'http://127.0.0.1:8080/'},
        ]),
      });
      await tester.pumpWidget(const OmniDownApp());
      await tester.pumpAndSettle();
      await tester.tap(find.text('更多'));
      await tester.pumpAndSettle();
      await tester.tap(find.text('片段裁剪与多格式转码工坊'));
      await tester.pumpAndSettle();
      bool selected(String label) => tester
          .widget<OmniMicroPillButton>(
            find.ancestor(
              of: find.text(label),
              matching: find.byType(OmniMicroPillButton),
            ),
          )
          .primary;
      expect(selected('2 · MP4 · SD'), isTrue);
      await tester.tap(find.text('1 · MP4 · HD'));
      await tester.pumpAndSettle();
      expect(selected('1 · MP4 · HD'), isTrue);
      expect(selected('2 · MP4 · SD'), isFalse);
      await tester.tap(find.text('中文'));
      await tester.pumpAndSettle();
      await tester.tap(find.text('MP3 320k 含封面'));
      await tester.pumpAndSettle();
      expect(find.text('内封软字幕'), findsNothing);
      await tester.tap(find.text('兼容 H.264 (.mp4)'));
      await tester.pumpAndSettle();
      expect(find.text('不内封'), findsOneWidget);
      expect(selected('不内封'), isTrue);
      await tester.tap(find.text('中文'));
      await tester.pumpAndSettle();
      expect(selected('中文'), isTrue);
      await tester.tap(find.text('高清真动图 (.gif)'));
      await tester.pumpAndSettle();
      expect(find.text('内封软字幕'), findsNothing);
    },
  );
}
