import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:omnidown_client/main.dart';
import 'package:shared_preferences/shared_preferences.dart';

const _server = 'http://127.0.0.1:8080';

String _qid(String id) => id.codeUnits
    .map((c) => c.toRadixString(16).padLeft(2, '0'))
    .join()
    .padRight(32, '0')
    .substring(0, 32);

Map<String, dynamic> _mediaJson(
  String id,
  String title, {
  bool failed = false,
  bool paused = false,
}) => {
  'task_id': id,
  'queue_id': _qid(id),
  'platform': 'bilibili',
  'platform_label': '哔哩哔哩',
  'source_url': 'https://www.bilibili.com/video/$id',
  'resolved_url': 'https://www.bilibili.com/video/$id',
  'title': title,
  'author': 'Author',
  'media_kind': 'video',
  'variants': [
    {
      'id': 'v1',
      'label': '1080p MP4',
      'format': 'mp4',
      'quality': '1080p',
      'is_audio_only': false,
      'download_url': '/api/v1/stream?token=$id',
    },
  ],
  'extractor_engine': 'yt_dlp',
  'parsed_service': _server,
  if (failed || paused)
    'transfer': {
      'url': '/api/v1/stream?token=$id',
      'service': _server,
      'suffix': '.mp4',
      'quality': '1080p',
      if (failed) 'failed': true,
      'progress': 0.2,
    },
};

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();
  const vault = MethodChannel('com.omnidown.app/vault');
  final messenger = TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger;
  setUp(() {
    // A fresh install returns no stored records when the vault is read.
    messenger.setMockMethodCallHandler(vault, (call) async {
      expect(call.method, 'read');
      return null;
    });
  });
  tearDown(() => messenger.setMockMethodCallHandler(vault, null));

  testWidgets('queue shows batch retry-failed and start-all actions and actually triggers downloads', (tester) async {
    tester.view.physicalSize = const Size(1200, 2200);
    tester.view.devicePixelRatio = 1;
    addTearDown(tester.view.resetPhysicalSize);
    addTearDown(tester.view.resetDevicePixelRatio);

    final dir = await tester.runAsync(
      () => Directory.systemTemp.createTemp('omnidown-batch'),
    );
    addTearDown(() async {
      await tester.runAsync(() => dir!.delete(recursive: true));
    });

    final requestedTokens = <String>[];
    final holdStream = Completer<void>();
    addTearDown(() {
      if (!holdStream.isCompleted) holdStream.complete();
    });

    SharedPreferences.setMockInitialValues({
      'omnidown_server_url': _server,
      'omnidown_save_dir': dir!.path,
      'omnidown_history_v2': jsonEncode([
        _mediaJson('BVfail1', '失败的视频', failed: true),
        _mediaJson('BVpause1', '暂停的视频', paused: true),
      ]),
    });

    await http.runWithClient(
      () async {
        await tester.pumpWidget(const OmniDownApp());
        await tester.pump();
        await tester.pump();

        expect(find.text('重试失败'), findsOneWidget);
        expect(find.text('全部开始'), findsOneWidget);

        await tester.ensureVisible(find.text('重试失败'));
        await tester.tap(find.text('重试失败'));
        for (var i = 0; i < 20 && requestedTokens.isEmpty; i++) {
          await tester.pump(const Duration(milliseconds: 50));
          await tester.runAsync(
            () => Future<void>.delayed(const Duration(milliseconds: 10)),
          );
        }
        await tester.pump();

        expect(requestedTokens, contains('BVfail1'));
        expect(find.text('全部暂停'), findsOneWidget);

        await tester.tap(find.text('全部暂停'));
        for (var i = 0; i < 10; i++) {
          await tester.pump(const Duration(milliseconds: 30));
          await tester.runAsync(
            () => Future<void>.delayed(const Duration(milliseconds: 10)),
          );
        }
        await tester.pump();
        expect(find.text('全部暂停'), findsNothing);
      },
      () => MockClient.streaming((req, _) async {
        if (req.url.path == '/api/v1/stream') {
          final tok = req.url.queryParameters['token'] ?? '';
          requestedTokens.add(tok);
          final ctrl = StreamController<List<int>>();
          ctrl.add(utf8.encode('media'));
          unawaited(holdStream.future.whenComplete(() {
            if (!ctrl.isClosed) ctrl.close();
          }));
          return http.StreamedResponse(
            ctrl.stream,
            200,
            contentLength: 100,
            headers: {'content-type': 'video/mp4', 'etag': '"v1"'},
          );
        }
        return http.StreamedResponse(
          Stream.value(utf8.encode(jsonEncode({'version': '3.6.0'}))),
          200,
          headers: {'content-type': 'application/json'},
        );
      }),
    );
  });

  testWidgets(
    'desktop settings sheet offers native folder picker and fills save path',
    (tester) async {
      const desktopChannel = MethodChannel('com.omnidown.app/desktop');
      var pickedCalled = false;
      TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger
          .setMockMethodCallHandler(desktopChannel, (call) async {
        if (call.method == 'pickDirectory') {
          pickedCalled = true;
          return '/Users/demo/OmniVideos';
        }
        return true;
      });
      addTearDown(() {
        TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger
            .setMockMethodCallHandler(desktopChannel, null);
      });

      SharedPreferences.setMockInitialValues({'omnidown_server_url': ''});
      await tester.pumpWidget(const OmniDownApp());
      await tester.pump();
      await tester.pump();

      await tester.tap(find.byTooltip('偏好与引擎设置'));
      await tester.pumpAndSettle();

      expect(find.text('选择文件夹'), findsOneWidget);
      await tester.tap(find.text('选择文件夹'));
      await tester.pumpAndSettle();

      expect(pickedCalled, isTrue);
      expect(find.text('/Users/demo/OmniVideos'), findsOneWidget);
    },
    variant: TargetPlatformVariant(
      {TargetPlatform.macOS, TargetPlatform.windows},
    ),
  );

  testWidgets(
    'settings sheet hides native folder picker on platforms without desktop picker',
    (tester) async {
      SharedPreferences.setMockInitialValues({'omnidown_server_url': ''});
      await tester.pumpWidget(const OmniDownApp());
      await tester.pump();
      await tester.pump();

      await tester.tap(find.byTooltip('偏好与引擎设置'));
      await tester.pumpAndSettle();

      expect(find.text('保存偏好设置'), findsOneWidget);
      expect(find.text('选择文件夹'), findsNothing);
    },
    variant: TargetPlatformVariant(
      {TargetPlatform.android, TargetPlatform.linux},
    ),
  );

  testWidgets('retry-all-failed cancels cancelPending items instead of re-downloading them', (tester) async {
    tester.view.physicalSize = const Size(1200, 2200);
    tester.view.devicePixelRatio = 1;
    addTearDown(tester.view.resetPhysicalSize);
    addTearDown(tester.view.resetDevicePixelRatio);

    final cancelPendingCard = _mediaJson('BVcancel1', '待确认取消视频', failed: true);
    (cancelPendingCard['transfer'] as Map<String, dynamic>)['cancel_pending'] = true;
    (cancelPendingCard['transfer'] as Map<String, dynamic>)['job_id'] = 'job_cancel_1';

    final methods = <String>[];
    SharedPreferences.setMockInitialValues({
      'omnidown_server_url': _server,
      'omnidown_history_v2': jsonEncode([cancelPendingCard]),
    });

    await http.runWithClient(
      () async {
        await tester.pumpWidget(const OmniDownApp());
        await tester.pump();
        await tester.pump();

        expect(find.text('重试失败'), findsOneWidget);
        await tester.tap(find.text('重试失败'));
        for (var i = 0; i < 10; i++) {
          await tester.pump(const Duration(milliseconds: 30));
          await tester.runAsync(
            () => Future<void>.delayed(const Duration(milliseconds: 10)),
          );
        }
        await tester.pump();

        expect(methods, contains('DELETE /api/v1/jobs/job_cancel_1'));
        expect(methods.any((m) => m.contains('/api/v1/stream')), isFalse);
      },
      () => MockClient.streaming((req, _) async {
        methods.add('${req.method} ${req.url.path}');
        return http.StreamedResponse(
          Stream.value(utf8.encode(jsonEncode({'ok': true, 'version': '3.6.0'}))),
          200,
          headers: {'content-type': 'application/json'},
        );
      }),
    );
  });
}
