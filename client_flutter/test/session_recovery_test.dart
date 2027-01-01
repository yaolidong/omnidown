import 'dart:convert';

import 'package:flutter/services.dart';
import 'package:flutter/widgets.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:omnidown_client/credential_vault.dart';
import 'package:omnidown_client/main.dart';
import 'package:omnidown_client/offline_extractor.dart';
import 'package:shared_preferences/shared_preferences.dart';

const xUrl = 'https://x.com/demo/status/123456789/video/3';
const biliUrl = 'https://www.bilibili.com/video/BV1xx411c7mD';
const oldLogin = 'auth_token=fixture-old; ct0=sample-old';
const newLogin = 'auth_token=fixture-new; ct0=sample-new';

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();

  test('a generic fallback hint, file verification or a numeric ID cannot diagnose login', () {
    final generic = OfflineExtractor.classifyOfflineFailure('douyin', Exception('没有作品信息'));
    expect(CredentialVault.looksLikeLoginError(generic.error, generic.hint), isFalse);
    for (final unrelated in ['成片验证失败', '第 4032 个作品', '作品 14123456 的图片失效', '文件名 login.mp4']) {
      expect(CredentialVault.looksLikeLoginError(unrelated, null), isFalse, reason: unrelated);
    }
    for (final actionable in ['请登录后重试', '快手触发了验证', 'HTTP 401', '上次解析需要登录或验证']) {
      expect(CredentialVault.looksLikeLoginError(actionable, null), isTrue);
    }
  });

  for (final (code, cookie, rejected) in [(-101, true, true), (-101, false, false), (-412, true, false), (-10403, true, false)]) {
    test('Bilibili code $code, existing login $cookie distinguishes rejected sessions', () async {
      final batch = await http.runWithClient(() => OfflineExtractor.extractBatchOffline(
        biliUrl, cookies: cookie ? {'bilibili':'SESSDATA=fixture'} : null,
      ), () => MockClient((_) async => http.Response(jsonEncode({'code': code}), 200)));
      final err = batch.errors.single;
      expect(err.hint, rejected ? contains('重新登录') : isNot(contains('重新登录')));
      if (code == -412) expect(err.error, contains('验证'));
      if (code == -10403) expect(err.error, contains('权限'));
    });
  }

  for (final (status, body, rejected) in [
    (401, '{}', true), (403, '{}', false),
    (200, '{"errors":[{"code":89}]}', true),
    (200, '{"errors":[{"code":32,"message":"Could not authenticate you"}]}', true),
    (200, '{"errors":[{"message":"not authorized to view this status"}]}', false),
    (200, '{"data":{"tweetResult":{"result":{"__typename":"TweetUnavailable","reason":"Protected"}}}}', false),
  ]) {
    test('X authenticated response $status $body classifies only rejected sessions', () async {
      final batch = await http.runWithClient(() => OfflineExtractor.extractBatchOffline(
        xUrl, cookies: {'twitter_x':oldLogin},
      ), () => MockClient((req) async => req.url.host == 'x.com'
          ? http.Response(body, status) : http.Response('{}', 403)));
      final err = batch.errors.single;
      expect(err.hint, rejected ? contains('重新登录') : isNot(contains('重新登录')));
      if (!rejected) expect(err.error, isNot(contains('登录态已失效')));
    });
  }

  for (final outcome in ['success', 'cancel', 'again', 'incomplete']) {
    testWidgets('Android re-login $outcome only retries the original work once', (tester) async {
      SharedPreferences.setMockInitialValues({'omnidown_server_url': ''});
      final messenger = TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger;
      const vault = MethodChannel('com.omnidown.app/vault');
      const auth = MethodChannel('com.omnidown.app/auth');
      final store = {'omnidown_local_cookies_v2':jsonEncode({'twitter_x':oldLogin,'bilibili':'SESSDATA=other'})};
      final firstParty = <String?>[];
      var windows = 0;
      messenger.setMockMethodCallHandler(vault, (call) async {
        final key = call.arguments['key'] as String;
        if (call.method == 'read') return store[key];
        if (call.method == 'write') store[key] = call.arguments['value'];
        return true;
      });
      messenger.setMockMethodCallHandler(auth, (call) async {
        if (call.method != 'openWebLogin') return null;
        expect(call.arguments['platform'], 'twitter_x');
        windows++;
        if (outcome == 'cancel') return null;
        return {'cookie': outcome == 'incomplete' ? 'auth_token=partial' : newLogin};
      });
      addTearDown(() {
        messenger.setMockMethodCallHandler(vault, null);
        messenger.setMockMethodCallHandler(auth, null);
      });
      await http.runWithClient(() async {
        await tester.pumpWidget(const OmniDownApp());
        await tester.pumpAndSettle();
        final input = find.byType(EditableText).first;
        await tester.enterText(input, xUrl);
        await tester.tap(find.text('立即解析'));
        await tester.pumpAndSettle();
        expect(firstParty, [oldLogin]);
        expect(windows, 0);
        final button = find.text('重新登录 X / Twitter 并重试');
        expect(button, findsOneWidget);
        await tester.enterText(input, '保留正在编辑的下一条链接');
        await tester.ensureVisible(button);
        await tester.pumpAndSettle();
        await tester.tap(button);
        await tester.pumpAndSettle();
        final changed = outcome == 'success' || outcome == 'again';
        expect(windows, 1);
        expect(firstParty, [oldLogin, if (changed) newLogin]);
        expect(await const CredentialVault().loadLocalCookies(), {
          'twitter_x':changed ? newLogin : oldLogin, 'bilibili':'SESSDATA=other',
        });
        expect(find.text('保留正在编辑的下一条链接'), findsOneWidget);
        expect(button, outcome == 'success' ? findsNothing : findsOneWidget);
        final history = (await SharedPreferences.getInstance()).getString('omnidown_history_v2')!;
        expect(history, isNot(contains('fixture-')));
        expect(jsonDecode(history), hasLength(1));
        if (outcome == 'success') expect(history, contains('third.mp4'));
      }, () => MockClient((request) async {
        if (request.url.host != 'x.com') {
          expect(request.headers['cookie'], isNull);
          expect(request.url.host, isIn(['api.vxtwitter.com','api.fxtwitter.com']));
          return http.Response('{}', 404);
        }
        firstParty.add(request.headers['cookie']);
        expect(request.url.queryParameters['variables'], contains('123456789'));
        if (firstParty.length == 1 || outcome == 'again') return http.Response('{}',401);
        return http.Response(jsonEncode({'data':{'tweetResult':{'result':{
          '__typename':'Tweet','legacy':{'full_text':'third media','extended_entities':{'media':[
            for (var i=1; i<=2; i++) {'type':'photo','media_url_https':'https://img.example/$i.jpg'},
            {'type':'video','video_info':{'duration_millis':1000,'variants':[
              {'url':'https://video.example/third.mp4','content_type':'video/mp4','bitrate':600000}
            ]}}
          ]}}
        }}}}),200);
      }));
    });
  }
}
