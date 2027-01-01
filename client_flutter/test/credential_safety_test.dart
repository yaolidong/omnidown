import 'dart:async';
import 'dart:convert';

import 'package:material_ui/material_ui.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:omnidown_client/credential_vault.dart';
import 'package:omnidown_client/main.dart';
import 'package:shared_preferences/shared_preferences.dart';

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();
  const vault = CredentialVault();
  const cookies = 'omnidown_local_cookies_v2';
  const keys = 'omnidown_api_keys_v2';
  const a = 'https://a.invalid';
  const b = 'https://b.invalid/base';
  final store = <String, String>{};
  final requests = <http.Request>[];
  final messenger =
      TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger;
  var locked = false;
  var writable = true;
  var pending = false;
  Completer<void>? delayDelete;
  final startupReads = <String, Completer<void>>{};
  setUp(() {
    locked = pending = false;
    writable = true;
    delayDelete = null;
    requests.clear();
    store
      ..clear()
      ..[cookies] = '{"twitter_x":"auth_token=fixture"}'
      ..[keys] = jsonEncode({a: 'test-a', 'https://b.invalid': 'test-b'});
    SharedPreferences.setMockInitialValues({'omnidown_server_url': a});
    messenger.setMockMethodCallHandler(
      const MethodChannel('com.omnidown.app/vault'),
      (call) async {
        final key = call.arguments['key'] as String;
        if (call.method == 'read') {
          final gate = startupReads.remove(key);
          if (gate != null) await gate.future;
          if (locked) throw PlatformException(code: 'locked');
          return store[key];
        }
        if (!writable) return false;
        if (call.method == 'delete') {
          await delayDelete?.future;
          store.remove(key);
        } else {
          store[key] = call.arguments['value'];
        }
        return true;
      },
    );
    messenger.setMockMethodCallHandler(
      const MethodChannel('com.omnidown.app/auth'),
      (call) async {
        if (call.method == 'openWebLogin' ||
            (pending && call.method == 'consumePendingWebLogin')) {
          return {'platform': 'douyin', 'cookie': 'sessionid=fixture'};
        }
        return null;
      },
    );
  });
  for (final bad in ['{', '[]', '{"known":false}', '']) {
    test('damaged map $bad blocks overwrite and deletion', () async {
      store[keys] = store[cookies] = bad;
      expect(await vault.saveApiKeyForServer(b, 'new'), isFalse);
      expect(await vault.saveLocalCookies({'douyin': 'x=y'}), isFalse);
      expect(await vault.saveLocalCookies({}), isFalse);
      expect(store, {keys: bad, cookies: bad});
    });
  }
  test('missing vault bridge cannot report successful persistence', () async {
    messenger.setMockMethodCallHandler(
      const MethodChannel('com.omnidown.app/vault'),
      null,
    );
    expect(await vault.saveLocalCookies({'douyin': 'x=y'}), isFalse);
    expect(await vault.saveApiKeyForServer(a, 'replacement'), isFalse);
  });
  test('locked cookie vault rejects writes', () async {
    locked = true;
    expect(await vault.saveLocalCookies({'douyin': 'x=y'}), isFalse);
    expect(await vault.saveLocalCookies({}), isFalse);
    locked = false;
    expect(await vault.loadLocalCookies(), {'twitter_x': 'auth_token=fixture'});
  });
  Future<void> tap(WidgetTester t, Finder f) async {
    await t.pumpAndSettle();
    await t.ensureVisible(f);
    await t.pumpAndSettle();
    await t.tap(f);
    await t.pumpAndSettle();
  }

  Future<void> open(WidgetTester t) async {
    await tap(t, find.byTooltip('偏好与引擎设置'));
    await tap(t, find.textContaining('账号登录与站点凭证'));
  }

  Finder field(String label) => find
      .descendant(
        of: find
            .ancestor(
              of: find.textContaining(label),
              matching: find.byType(Column),
            )
            .first,
        matching: find.byType(EditableText),
      )
      .first;
  void ui(
    String name,
    Future<void> Function(WidgetTester) check, {
    bool recover = false,
    bool unreadable = false,
  }) {
    testWidgets(name, (t) async {
      pending = recover;
      locked = unreadable;
      await http.runWithClient(
        () async {
          await t.pumpWidget(const OmniDownApp());
          await t.pumpAndSettle();
          await open(t);
          expect(
            requests.any((r) => r.url.path.endsWith('/settings/cookies')),
            !unreadable,
          );
          await check(t);
        },
        () => MockClient((r) async {
          requests.add(r);
          return http.Response(
            '{"cookies":{"twitter_x":{"configured":true}}}',
            200,
          );
        }),
      );
    });
  }

  Iterable<http.Request> writes() => requests.where((r) => r.method != 'GET');
  for (final key in [keys, cookies]) {
    testWidgets('settings waits for startup read of $key', (t) async {
      final gate = startupReads[key] = Completer<void>();
      await http.runWithClient(() async {
        await t.pumpWidget(const OmniDownApp());
        await tap(t, find.byTooltip('偏好与引擎设置'));
        expect(startupReads, isEmpty);
        expect(find.text('保存偏好设置'), findsNothing);
        gate.complete();
        await t.pumpAndSettle();
        await tap(t, find.text('保存偏好设置'));
        await open(t);
        await tap(t, find.text('同步服务端').first);
        final request = writes().single;
        expect(request.url.host, 'a.invalid');
        expect(request.headers['X-OmniDown-Key'], 'test-a');
        expect(jsonDecode(request.body)['cookie'], 'auth_token=fixture');
      }, () => MockClient((r) async {
        requests.add(r);
        return http.Response('{"cookies":{}}', 200);
      }));
    });
  }
  for (final label in ['远端服务端地址', '访问密钥']) {
    ui('editing $label prevents old target mutations', (t) async {
      await t.enterText(field(label), label == '访问密钥' ? 'changed' : b);
      await t.pumpAndSettle();
      final sync = find.text('同步服务端');
      if (sync.evaluate().isNotEmpty) await tap(t, sync.first);
      final delete = find.byIcon(Icons.delete_outline_rounded);
      if (delete.evaluate().isNotEmpty) await tap(t, delete.first);
      expect(writes(), isEmpty);
    });
  }
  ui('explicit sync after save uses B and its own key', (t) async {
    await t.enterText(field('远端服务端地址'), b);
    await tap(t, find.text('保存偏好设置'));
    await open(t);
    expect(find.textContaining(b), findsWidgets);
    await tap(t, find.text('同步服务端').first);
    final r = writes().single;
    expect(r.url.toString(), '$b/api/v1/settings/cookies');
    expect(r.headers['X-OmniDown-Key'], 'test-b');
    expect(jsonDecode(r.body), {
      'platform': 'twitter_x',
      'cookie': 'auth_token=fixture',
    });
    expect(await vault.loadApiKeyForServer(a), 'test-a');
  });
  Future<void> paste(WidgetTester t) async {
    await tap(t, find.textContaining('高级：手动粘贴 Cookie'));
    await t.enterText(field('抖音 Cookie'), 'sessionid=fixture');
    await tap(t, find.text('保存偏好设置'));
  }

  ui('manual paste stays local', (t) async {
    await paste(t);
    expect(writes(), isEmpty);
    expect(await vault.loadLocalCookies(), hasLength(2));
  });
  ui('recovered vault merges manual paste with hidden site', (t) async {
    locked = false;
    await paste(t);
    expect(await vault.loadLocalCookies(), hasLength(2));
    expect(await vault.loadApiKeyForServer(a), 'test-a');
  }, unreadable: true);
  ui('web login stays local', (t) async {
    await tap(t, find.text('网页登录').first);
    expect(await vault.loadLocalCookies(), hasLength(2));
    expect(writes(), isEmpty);
  });
  ui('pending login stays local', (t) async {
    expect(await vault.loadLocalCookies(), hasLength(2));
    expect(writes(), isEmpty);
  }, recover: true);
  ui('failed local save cannot upload', (t) async {
    writable = false;
    await paste(t);
    expect(writes(), isEmpty);
    expect(await vault.loadLocalCookies(), hasLength(1));
  });
  ui('failed key save leaves A active and B untouched', (t) async {
    await t.enterText(field('远端服务端地址'), b);
    await t.pumpAndSettle();
    await t.enterText(field('访问密钥'), 'replacement');
    writable = false;
    await tap(t, find.text('保存偏好设置'));
    expect(
      (await SharedPreferences.getInstance()).getString('omnidown_server_url'),
      a,
    );
    expect(await vault.loadApiKeyForServer(b), 'test-b');
    expect(find.text('同步服务端'), findsNothing);
    expect(requests.every((r) => r.url.host == 'a.invalid'), isTrue);
  });
  ui('explicit delete applies only to the saved server and selected site', (
    t,
  ) async {
    await tap(t, find.byIcon(Icons.delete_outline_rounded).first);
    expect(writes().single.method, 'DELETE');
    expect(
      writes().single.url.toString(),
      '$a/api/v1/settings/cookies/twitter_x',
    );
    expect(await vault.loadLocalCookies(), isEmpty);
    expect(await vault.loadApiKeyForServer(b), 'test-b');
  });
  ui('failed deletion preserves both copies', (t) async {
    writable = false;
    await tap(t, find.byIcon(Icons.delete_outline_rounded).first);
    expect(writes(), isEmpty);
    expect(await vault.loadLocalCookies(), contains('twitter_x'));
  });
  test('concurrent site changes preserve existing and new sites', () async {
    await Future.wait([
      vault.updateLocalCookies({'douyin': 'sessionid=fixture'}),
      vault.updateLocalCookies({'weibo': 'SUB=fixture'}),
    ]);
    expect(await vault.loadLocalCookies(), hasLength(3));
  });
  ui('server change during local deletion cancels remote delete', (t) async {
    delayDelete = Completer<void>();
    await tap(t, find.byIcon(Icons.delete_outline_rounded).first);
    await t.enterText(field('远端服务端地址'), b);
    delayDelete!.complete();
    await t.pumpAndSettle();
    expect(writes(), isEmpty);
  });
}
