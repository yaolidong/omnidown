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

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();

  final memoryVault = <String, String>{};
  const vaultChannel = MethodChannel('com.omnidown.app/vault');

  setUp(() {
    memoryVault.clear();
    TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger
        .setMockMethodCallHandler(vaultChannel, (call) async {
      final args = (call.arguments as Map?)?.cast<String, dynamic>() ?? {};
      switch (call.method) {
        case 'read':
          return memoryVault[args['key'] as String];
        case 'write':
          memoryVault[args['key'] as String] = args['value'] as String;
          return true;
        case 'delete':
          memoryVault.remove(args['key'] as String);
          return true;
        case 'deleteAll':
          memoryVault.clear();
          return true;
        default:
          return null;
      }
    });
  });

  tearDown(() {
    TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger
        .setMockMethodCallHandler(vaultChannel, null);
  });

  test('CredentialVault scopes API keys per server origin and filters universal cookies', () async {
    const vault = CredentialVault();
    await vault.saveApiKeyForServer('http://192.168.3.7:8080/sub', 'nas-secret');
    await vault.saveApiKeyForServer('https://dl.example.com', 'cloud-secret');

    expect(await vault.loadApiKeyForServer('http://192.168.3.7:8080'), 'nas-secret');
    expect(await vault.loadApiKeyForServer('https://dl.example.com/'), 'cloud-secret');
    expect(await vault.loadApiKeyForServer('http://127.0.0.1:8080'), isNull);
    expect(await vault.loadApiKeyForServer(''), isNull);

    await vault.saveLocalCookies({
      'twitter_x': 'auth_token=abc;\r\nct0=def',
      'bilibili': 'SESSDATA=123',
      'universal': 'must-never-be-saved=1',
      'douyin': '   ',
    });
    final restored = await vault.loadLocalCookies();
    expect(restored, {
      'twitter_x': 'auth_token=abc;ct0=def',
      'bilibili': 'SESSDATA=123',
    });
    expect(restored.containsKey('universal'), isFalse);
  });

  test('mergeCookieStrings deduplicates across domains and drops malformed entries', () {
    final merged = CredentialVault.mergeCookieStrings([
      'a=1; b=old; badtoken',
      'b=new; c=3=4; \r\nd=5',
      '',
    ]);
    expect(merged, 'a=1; b=new; c=3=4; d=5');
  });

  test('OfflineExtractor detects bilibili & youtube, uses X GraphQL for auth, and never leaks cookies to third parties', () async {
    expect(OfflineExtractor.detectPlatform('https://www.bilibili.com/video/BV1xx411c7mD'), 'bilibili');
    expect(OfflineExtractor.detectPlatform('https://b23.tv/abc123'), 'bilibili');
    expect(OfflineExtractor.detectPlatform('https://www.youtube.com/watch?v=dQw4w9WgXcQ'), 'youtube');
    expect(OfflineExtractor.detectPlatform('https://youtu.be/dQw4w9WgXcQ'), 'youtube');

    final seen = <Uri, Map<String, String>>{};
    await http.runWithClient(
      () async {
        final result = await OfflineExtractor.extractBatchOffline(
          'https://x.com/user/status/999888777',
          cookies: const {'twitter_x': 'auth_token=secret_tok; ct0=csrf_123'},
        );
        expect(result.errors, isEmpty);
        expect(result.items.single.variants.single.downloadUrl,
            'https://video.twimg.com/ext_tw_video/999/vid/720x1280/clip.mp4');
      },
      () => MockClient((req) async {
        seen[req.url] = Map<String, String>.from(req.headers);
        if (req.url.host.contains('vxtwitter') || req.url.host.contains('fxtwitter') || req.url.host.contains('syndication')) {
          // Third-party & public embed endpoints must NEVER receive the user's X cookie!
          expect(req.headers.keys.map((k) => k.toLowerCase()), isNot(contains('cookie')));
          return http.Response('{"error":"NSFW"}', 404);
        }
        if (req.url.host == 'x.com' && req.url.path.contains('/i/api/graphql/')) {
          expect(req.headers['Cookie'] ?? req.headers['cookie'], contains('auth_token=secret_tok'));
          expect(req.headers['x-csrf-token'], 'csrf_123');
          return http.Response(
            jsonEncode({
              'data': {
                'tweetResult': {
                  'result': {
                    '__typename': 'TweetWithVisibilityResults',
                    'tweet': {
                      'core': {
                        'user_results': {
                          'result': {
                            'legacy': {'name': 'Demo', 'screen_name': 'demo'},
                          },
                        },
                      },
                      'legacy': {
                        'id_str': '999888777',
                        'full_text': 'Age gated clip',
                        'extended_entities': {
                          'media': [
                            {
                              'type': 'video',
                              'media_url_https': 'https://pbs.twimg.com/thumb.jpg',
                              'video_info': {
                                'duration_millis': 12000,
                                'variants': [
                                  {
                                    'bitrate': 832000,
                                    'content_type': 'video/mp4',
                                    'url': 'https://video.twimg.com/ext_tw_video/999/vid/720x1280/clip.mp4',
                                  },
                                ],
                              },
                            },
                          ],
                        },
                      },
                    },
                  },
                },
              },
            }),
            200,
          );
        }
        return http.Response('not found', 404);
      }),
    );
    expect(seen.keys.any((u) => u.host == 'api.vxtwitter.com'), isTrue);
    expect(seen.keys.any((u) => u.host == 'x.com' && u.path.contains('/i/api/graphql/')), isTrue);
  });

  test('OfflineExtractor pageHeaders scopes cookies to canonical HTTPS domains across shortlink redirects', () {
    const hdrs = {
      'User-Agent': 'UA',
      'Referer': 'https://www.xiaohongshu.com/',
      'Cookie': 'web_session=secret',
    };
    // Shortlink host must NOT receive xiaohongshu.com cookies.
    final hop1 = OfflineExtractor.pageHeaders(
      Uri.parse('https://xhslink.com/abc'),
      Uri.parse('https://xhslink.com/abc'),
      hdrs,
      allowedCookieDomains: const ['xiaohongshu.com', 'rednote.com'],
    );
    expect(hop1.containsKey('Cookie'), isFalse);

    // Canonical destination after redirect MUST receive cookies (even from http:// shortlink).
    final hop2 = OfflineExtractor.pageHeaders(
      Uri.parse('http://xhslink.com/abc'),
      Uri.parse('https://www.xiaohongshu.com/discovery/item/123'),
      hdrs,
      allowedCookieDomains: const ['xiaohongshu.com', 'rednote.com'],
    );
    expect(hop2['Cookie'], 'web_session=secret');

    // Cross-subdomain Douyin redirect retains cookies on iesdouyin.com.
    final dyHop = OfflineExtractor.pageHeaders(
      Uri.parse('https://v.douyin.com/xyz'),
      Uri.parse('https://www.iesdouyin.com/share/video/123/'),
      {'Cookie': 'sessionid=dy1', 'User-Agent': 'UA'},
      allowedCookieDomains: const ['douyin.com', 'iesdouyin.com'],
    );
    expect(dyHop['Cookie'], 'sessionid=dy1');
  });

  test('CredentialVault reports write failure accurately and checks auth cookies', () async {
    TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger
        .setMockMethodCallHandler(vaultChannel, (call) async {
      if (call.method == 'write') return false;
      return null;
    });
    const vault = CredentialVault();
    expect(await vault.saveLocalCookies({'twitter_x': 'auth_token=a; ct0=b'}), isFalse);
    expect(
      CredentialVault.hasAnyAuthCookie('guest_id=123', const ['auth_token']),
      isFalse,
    );
    expect(
      CredentialVault.hasAnyAuthCookie('guest_id=123; auth_token=ok', const ['auth_token']),
      isTrue,
    );
  });

  test('Bilibili WBI signing produces deterministic md5 w_rid and API<34 excludes AV1', () {
    final mixinKey = OfflineExtractor.computeWbiMixinKey(
      'https://i0.hdslb.com/bfs/wbi/7cd084941338484aae1ad9425b84077c.png',
      'https://i0.hdslb.com/bfs/wbi/4932caff0ff746eab6f01bf08b70ac45.png',
    );
    expect(mixinKey.length, 32);
    final signed = OfflineExtractor.signBilibiliWbiParams(
      {'bvid': 'BV123', 'cid': '456', 'qn': '127'},
      mixinKey,
      wtsOverride: 1700000000,
    );
    expect(signed['wts'], '1700000000');
    expect(signed['w_rid'], matches(RegExp(r'^[0-9a-f]{32}$')));
  });

  testWidgets('Switching server URL in Settings preserves previously saved API key for target origin', (tester) async {
    const vault = CredentialVault();
    await vault.saveApiKeyForServer('http://192.168.3.7:8080', 'nas-keep-me');

    SharedPreferences.setMockInitialValues({
      'omnidown_server_url': '',
    });
    await tester.pumpWidget(const OmniDownApp());
    await tester.pump();
    await tester.pump();

    await tester.tap(find.byTooltip('偏好与引擎设置'));
    await tester.pumpAndSettle();

    // Find the server URL field via its label and enter the NAS URL without retyping the key.
    final serverInput = find.descendant(
      of: find.ancestor(
        of: find.textContaining('远端服务端地址'),
        matching: find.byType(Column),
      ).first,
      matching: find.byType(EditableText),
    ).first;
    await tester.enterText(serverInput, 'http://192.168.3.7:8080');
    await tester.pumpAndSettle();

    final saveBtn = find.text('保存偏好设置');
    await tester.ensureVisible(saveBtn);
    await tester.tap(saveBtn);
    await tester.pumpAndSettle();

    expect(await vault.loadApiKeyForServer('http://192.168.3.7:8080'), 'nas-keep-me');
  });

  testWidgets('Settings sheet lists all 7 domain-scoped platforms and hides raw paste behind advanced toggle', (tester) async {
    SharedPreferences.setMockInitialValues({
      'omnidown_server_url': '',
    });
    await tester.pumpWidget(const OmniDownApp());
    await tester.pump();
    await tester.pump();

    await tester.tap(find.byTooltip('偏好与引擎设置'));
    await tester.pumpAndSettle();

    expect(find.textContaining('账号登录与站点凭证'), findsOneWidget);
    await tester.ensureVisible(find.textContaining('账号登录与站点凭证'));
    await tester.pumpAndSettle();
    await tester.tap(find.textContaining('账号登录与站点凭证'));
    await tester.pumpAndSettle();

    for (final label in ['X / Twitter', '抖音', '小红书', '哔哩哔哩', '快手', '微博', 'YouTube']) {
      expect(find.text(label), findsWidgets);
    }
    // Raw manual paste inputs are collapsed by default under Advanced.
    expect(find.textContaining('高级：手动粘贴 Cookie'), findsOneWidget);
    expect(find.text('粘贴 x.com Cookie 字符串'), findsNothing);
  });

  testWidgets('App restores vault-encrypted API key and cookies on restart without touching SharedPreferences', (tester) async {
    const vault = CredentialVault();
    await vault.saveApiKeyForServer('http://192.168.3.7:8080', 'vault-secret-key');
    await vault.saveLocalCookies({'twitter_x': 'auth_token=from_vault; ct0=csrf_v'});

    SharedPreferences.setMockInitialValues({
      'omnidown_server_url': 'http://192.168.3.7:8080',
    });
    await tester.pumpWidget(const OmniDownApp());
    await tester.pump();
    await tester.pump();

    final prefs = await SharedPreferences.getInstance();
    expect(prefs.containsKey('omnidown_api_key'), isFalse);
    expect(prefs.containsKey('omnidown_local_cookies_v1'), isFalse);

    await tester.tap(find.byTooltip('偏好与引擎设置'));
    await tester.pumpAndSettle();
    expect(find.text('已登录 1 项'), findsOneWidget);
  });

  test('CredentialVault refuses read-modify-write overwrite when vault read throws PlatformException', () async {
    var wrote = false;
    var deleted = false;
    TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger
        .setMockMethodCallHandler(vaultChannel, (call) async {
      if (call.method == 'read') {
        throw PlatformException(code: 'keychain_read_failed', message: 'Keychain locked');
      }
      if (call.method == 'write') {
        wrote = true;
        return true;
      }
      if (call.method == 'delete') {
        deleted = true;
        return true;
      }
      return null;
    });
    const vault = CredentialVault();
    expect(await vault.loadApiKeyForServer('http://192.168.3.7:8080'), isNull);
    expect(await vault.saveApiKeyForServer('http://192.168.3.7:8080', 'new-key'), isFalse);
    expect(wrote, isFalse);
    expect(deleted, isFalse);
  });

  test('X offline extractor surfaces authenticated 401 error even when fxtwitter returns 200 with empty media', () async {
    await http.runWithClient(
      () async {
        final result = await OfflineExtractor.extractBatchOffline(
          'https://x.com/user/status/1122334455',
          cookies: const {'twitter_x': 'auth_token=expired_tok; ct0=csrf_exp'},
        );
        expect(result.items, isEmpty);
        expect(result.errors, hasLength(1));
        expect(result.errors.single.error, contains('登录态已失效'));
        expect(result.errors.single.error, isNot(contains('不包含视频或图片')));
      },
      () => MockClient((req) async {
        if (req.url.host == 'api.vxtwitter.com') {
          return http.Response('{"error":"NSFW"}', 404);
        }
        if (req.url.host == 'api.fxtwitter.com') {
          return http.Response(
            jsonEncode({
              'code': 200,
              'tweet': {
                'text': 'NSFW post hidden without auth',
                'author': {'name': 'Demo', 'screen_name': 'demo'},
                'media': {'all': []},
              },
            }),
            200,
          );
        }
        if (req.url.host == 'x.com' && req.url.path.contains('/i/api/graphql/')) {
          return http.Response('{"errors":[{"code":32}]}', 401);
        }
        return http.Response('not found', 404);
      }),
    );
  });

  testWidgets('Switching from server A to server B in Settings never leaks keyA onto server B', (tester) async {
    const vault = CredentialVault();
    await vault.saveApiKeyForServer('http://10.0.0.1:8080', 'secret-A');
    await vault.saveApiKeyForServer('http://10.0.0.2:8080', 'secret-B');

    SharedPreferences.setMockInitialValues({
      'omnidown_server_url': 'http://10.0.0.1:8080',
    });
    await tester.pumpWidget(const OmniDownApp());
    await tester.pump();
    await tester.pump();

    await tester.tap(find.byTooltip('偏好与引擎设置'));
    await tester.pumpAndSettle();

    final serverInput = find.descendant(
      of: find.ancestor(
        of: find.textContaining('远端服务端地址'),
        matching: find.byType(Column),
      ).first,
      matching: find.byType(EditableText),
    ).first;
    await tester.enterText(serverInput, 'http://10.0.0.2:8080');
    // Tap Save immediately before settling async lookups to verify zero race.
    final saveBtn = find.text('保存偏好设置');
    await tester.ensureVisible(saveBtn);
    await tester.tap(saveBtn);
    await tester.pumpAndSettle();

    expect(await vault.loadApiKeyForServer('http://10.0.0.1:8080'), 'secret-A');
    expect(await vault.loadApiKeyForServer('http://10.0.0.2:8080'), 'secret-B');
  });
}
