import 'dart:convert';

import 'package:flutter/services.dart';
import 'package:flutter/widgets.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:omnidown_client/main.dart';
import 'package:shared_preferences/shared_preferences.dart';

const historyKey = 'omnidown_history_v2';
const url = 'https://example.org/not-a-platform';

Future<void> restart(WidgetTester tester) async {
  await tester.pumpWidget(const SizedBox());
  await tester.pumpAndSettle();
  await tester.pumpWidget(const OmniDownApp());
  await tester.pumpAndSettle();
}

Future<void> extract(WidgetTester tester, String text) async {
  await tester.enterText(find.byType(EditableText).first, text);
  await tester.tap(find.text('立即解析'));
  await tester.pumpAndSettle();
}

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();
  const vault = MethodChannel('com.omnidown.app/vault');
  final messenger = TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger;
  setUp(() {
    SharedPreferences.setMockInitialValues({'omnidown_server_url': ''});
    messenger.setMockMethodCallHandler(vault, (call) async {
      expect(call.method, 'read');
      return null;
    });
  });
  tearDown(() => messenger.setMockMethodCallHandler(vault, null));

  testWidgets('failed standalone extraction only suggests available actions', (tester) async {
    await restart(tester);
    await extract(tester, url);
    expect(find.text('重试失败'), findsOneWidget);
    expect(find.textContaining('UGE'), findsNothing);
    expect(find.textContaining('嗅探'), findsNothing);
  });

  testWidgets('failed extraction survives restart once, retry replaces it and dismissal persists', (tester) async {
    await restart(tester);
    await extract(tester, url);
    await restart(tester);
    expect(find.text('重试失败'), findsOneWidget);
    expect(find.text(url), findsOneWidget);
    await tester.tap(find.text('重试失败'));
    await tester.pumpAndSettle();
    await restart(tester);
    expect(find.text(url), findsOneWidget);
    await tester.tap(find.byTooltip('移除失败任务'));
    await tester.pumpAndSettle();
    await restart(tester);
    expect(find.text('重试失败'), findsNothing);
    expect(find.text(url), findsNothing);
  });

  testWidgets('only retryable public errors persist without sensitive parameters or response text', (tester) async {
    SharedPreferences.setMockInitialValues({'omnidown_server_url': 'https://nas.example'});
    const bili = 'https://www.bilibili.com/video/BV123456?p=2';
    const x = 'https://x.com/example/status/123456789/video/3';
    final links = [url, bili, '$x?s=19', 'https://example.org/other?signature=private',
      'https://example.org/other#private', 'https://private@example.org/video',
      'https://www.xiaohongshu.com/explore/123?xsec_token=private',
      'https://example.org/api/v1/stream?token=private'];
    await http.runWithClient(() async {
      await restart(tester);
      await extract(tester, links.join('\n'));
      final prefs = await SharedPreferences.getInstance();
      final data = prefs.getString(historyKey)!;
      expect(data, isNot(contains('private')));
      expect(data, contains(url));
      expect(data, contains(bili));
      expect(data, contains(x));
      expect(jsonDecode(data), hasLength(3));
      await restart(tester);
      expect(find.text('重试失败'), findsOneWidget);
      expect(find.textContaining('private'), findsNothing);
    }, () => MockClient((req) async {
      if (!req.url.path.endsWith('/extract')) return http.Response('{}', 200);
      return http.Response(jsonEncode({
        'items': [], 'errors': [for (final link in links) {
          'url':link, 'platform':'universal', 'error':'private response', 'hint':'private hint',
        }],
      }), 200);
    }));
  });

  for (final (status, text) in [('fake_ip','Fake-IP'), ('reserved','保留地址'), ('ok','正常'), ('unavailable','无法解析')]) {
    testWidgets('diagnostics displays DNS $status accurately', (tester) async {
      SharedPreferences.setMockInitialValues({'omnidown_server_url':'https://server.example'});
      await http.runWithClient(() async {
        await restart(tester);
        await tester.tap(find.byTooltip('偏好与引擎设置'));
        await tester.pumpAndSettle();
        final button = find.text('检查网络和服务端组件');
        await tester.ensureVisible(button);
        await tester.pumpAndSettle();
        await tester.tap(button);
        await tester.pumpAndSettle();
        expect(find.textContaining('DNS · $text'), findsOneWidget);
        if (status != 'unavailable') expect(find.textContaining('DNS · 无法解析'), findsNothing);
      }, () => MockClient((req) async => http.Response(jsonEncode({
        'dns':status, 'fake_ip_allowed':status=='fake_ip', 'cookies':{},
      }), 200)));
    });
  }
}
