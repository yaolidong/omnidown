import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'package:flutter/foundation.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:material_ui/material_ui.dart';
import 'package:omnidown_client/client_update.dart';

const page = 'https://github.com/yaolidong/omnidown/releases/tag/';
const check = '检查客户端更新';
const open = '打开官方发布页';
const version = String.fromEnvironment('FLUTTER_BUILD_NAME');

http.Response release(String tag, [Map<String, Object?> changes = const {}]) =>
    http.Response(
      jsonEncode({
        'tag_name': tag,
        'draft': false,
        'prerelease': false,
        'html_url': '$page$tag',
        'assets': [
          {'browser_download_url': 'https://nas.invalid/file'},
        ],
        ...changes,
      }),
      200,
    );

Future<void> tap(WidgetTester tester, String label) async {
  await tester.tap(find.text(label));
  await tester.pumpAndSettle();
}

void main() {
  test('Flutter build name follows the app manifest', () {
    final manifest = File('pubspec.yaml').readAsStringSync();
    expect(
      version,
      RegExp(
        r'^version: (\d+\.\d+\.\d+)',
        multiLine: true,
      ).firstMatch(manifest)![1],
    );
  });

  test('compares all three numeric components in order', () {
    expect(isNewerClientVersion('3.10.0', '3.9.99'), isTrue);
    expect(isNewerClientVersion('10.0.0', '9.99.99'), isTrue);
    expect(isNewerClientVersion('3.10.12', '3.10.9'), isTrue);
    expect(isNewerClientVersion('3.9.99', '3.10.0'), isFalse);
    expect(isNewerClientVersion('3.10.0', '3.10.0'), isFalse);
  });

  late List<http.Request> requests;
  late List<Uri> opened;
  setUp(() {
    requests = [];
    opened = [];
  });

  Future<void> exercise(
    WidgetTester tester,
    Future<http.Response> Function() reply,
    Future<void> Function() actions, {
    bool canOpen = true,
  }) async {
    await tester.binding.setSurfaceSize(const Size(320, 640));
    addTearDown(() => tester.binding.setSurfaceSize(null));
    await http.runWithClient(
      () async {
        await tester.pumpWidget(
          MaterialApp(
            home: Scaffold(
              body: ListView(
                padding: const EdgeInsets.all(24),
                children: [
                  ClientUpdateButton(
                    openPage: (uri) async {
                      opened.add(uri);
                      return canOpen;
                    },
                  ),
                ],
              ),
            ),
          ),
        );
        await tester.pump(const Duration(minutes: 1));
        expect(requests, isEmpty);
        expect(opened, isEmpty);
        await actions();
      },
      () => MockClient((request) {
        requests.add(request);
        return reply();
      }),
    );
  }

  for (final (platform, hint) in [
    (TargetPlatform.android, 'OmniDown-xiaomi-arm64.apk'),
    (TargetPlatform.macOS, 'OmniDown-macOS.dmg'),
    (TargetPlatform.windows, 'OmniDown-Windows-x64.zip'),
  ]) {
    testWidgets(
      '$platform checks anonymously and opens only after confirmation',
      (tester) async {
        debugDefaultTargetPlatformOverride = platform;
        addTearDown(() => debugDefaultTargetPlatformOverride = null);
        await exercise(tester, () async => release('v100.10.12'), () async {
          await tap(tester, check);
          final request = requests.single;
          expect(request.method, 'GET');
          expect(
            request.url.toString(),
            'https://api.github.com/repos/yaolidong/omnidown/releases/latest',
          );
          expect(request.followRedirects, isFalse);
          expect(request.headers, {'accept': 'application/vnd.github+json'});
          expect(request.bodyBytes, isEmpty);
          expect(find.textContaining(version), findsOneWidget);
          expect(find.textContaining(hint), findsOneWidget);
          if (platform == TargetPlatform.android) {
            expect(find.textContaining('OmniDown-Android.apk'), findsOneWidget);
          }
          expect(opened, isEmpty);
          await tap(tester, open);
          expect(opened, [Uri.parse('${page}v100.10.12')]);
          expect(requests, hasLength(1));
        });
      },
    );
  }

  testWidgets('equal or older releases never offer a downgrade', (
    tester,
  ) async {
    final tags = ['v$version', 'v0.0.1'].iterator;
    await exercise(tester, () async => release(tags.current), () async {
      while (tags.moveNext()) {
        await tap(tester, check);
        expect(find.textContaining('暂无更新'), findsOneWidget);
        expect(find.text(open), findsNothing);
      }
      expect(opened, isEmpty);
    });
  });

  testWidgets(
    'invalid releases and network errors clear prior target and allow retry',
    (tester) async {
      const tag = 'v100.10.12';
      final replies = [
        release(tag, {'draft': true}),
        release(tag, {'prerelease': true}),
        release(tag, {'draft': null}),
        release(tag, {'prerelease': 'false'}),
        release('$tag-rc.1'),
        release('$tag+1'),
        release('$tag/../other'),
        release('v100.01.2'),
        release('v100.1'),
        release('$tag\n'),
        for (final url in [
          '${page}v100.10.13',
          '$page$tag?next=evil',
          '${page}x#$tag',
          'https://github.com.evil/yaolidong/omnidown/releases/tag/$tag',
          'https://github.com/other/omnidown/releases/tag/$tag',
        ])
          release(tag, {'html_url': url}),
        http.Response('[]', 200),
        http.Response('{', 200),
        http.Response('', 302, headers: {'location': 'https://nas.invalid'}),
        http.Response('secret', 403),
        http.Response('', 404),
        http.Response('', 500),
      ];
      var index = -1;
      await exercise(
        tester,
        () async {
          if (index < 0) return release(tag);
          if (index == replies.length) throw http.ClientException('secret');
          return replies[index];
        },
        () async {
          await tap(tester, check);
          expect(find.text(open), findsOneWidget);
          for (index = 0; index <= replies.length; index++) {
            await tap(tester, check);
            expect(find.text(open), findsNothing, reason: 'case $index');
            expect(find.textContaining('重试'), findsOneWidget);
            expect(find.textContaining('secret'), findsNothing);
          }
          expect(opened, isEmpty);
        },
      );
    },
  );

  testWidgets(
    'timeout unlocks check and failed launch gives browser guidance',
    (tester) async {
      final pending = Completer<http.Response>();
      await exercise(
        tester,
        () => requests.length == 1
            ? pending.future
            : Future.value(release('v100.10.12')),
        () async {
          await tester.tap(find.text(check));
          await tester.pump();
          await tester.tap(find.text('检查中…'));
          expect(requests, hasLength(1));
          await tester.pump(const Duration(seconds: 15));
          await tester.pumpAndSettle();
          expect(find.textContaining('超时'), findsOneWidget);
          await tap(tester, check);
          await tap(tester, open);
          expect(find.textContaining('默认浏览器'), findsOneWidget);
          expect(opened, hasLength(1));
        },
        canOpen: false,
      );
    },
  );
}
