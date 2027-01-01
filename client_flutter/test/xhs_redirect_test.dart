import 'dart:io';

import 'package:flutter_test/flutter_test.dart';
import 'package:omnidown_client/offline_extractor.dart';

// Run the normal redirect and page parser against a loopback HTTP proxy.
Future<({String error, String? hint})> failure(String path, String html,
    {int status = 200, bool kuaishou = false}) async {
  final server = await HttpServer.bind(InternetAddress.loopbackIPv4, 0);
  final clients = List.generate(kuaishou ? 2 : 1, (_) => HttpClient()
    ..findProxy = (_) => 'PROXY 127.0.0.1:${server.port}');
  var index = 0;
  final domain = kuaishou ? 'www.kuaishou.com' : 'www.xiaohongshu.com';
  server.listen((request) async {
    if (request.uri.path == '/o/demo') {
      request.response.statusCode = 302;
      request.response.headers.set('location', 'http://$domain$path');
    } else {
      request.response.statusCode = status;
      request.response.headers.contentType = ContentType.html;
      request.response.write(html);
    }
    await request.response.close();
  });
  try {
    final result = await HttpOverrides.runZoned(
      () => OfflineExtractor.extractBatchOffline(
        kuaishou ? 'http://www.kuaishou.com/o/demo' : 'http://xhslink.com/o/demo',
      ),
      createHttpClient: (_) => clients[index++],
    );
    expect(result.items, isEmpty);
    final item = result.errors.single;
    return (error: item.error, hint: item.hint);
  } finally {
    for (final client in clients) {
      client.close(force: true);
    }
    await server.close(force: true);
  }
}

void main() {
  const empty = '<script>window.__INITIAL_STATE__={"note":{"noteDetailMap":{}}}</script>';
  const note = '/explore/123?xsec_token=example';
  test('a profile must not select a random recommended post', () async {
    final result = await failure('/user/profile/abc?xsec_token=example',
        '<script>window.__INITIAL_STATE__={"feed":[{"noteId":"other","imageList":[{"url":"https://example.org/photo.jpg"}]}]}</script>');
    expect(result.error, contains('主页'));
    expect(result.hint, contains('笔记'));
  });
  test('login redirect with initialized application state still offers login', () async {
    final result = await failure('/login?redirect=example', empty);
    expect(result.error, contains('登录'));
    expect(result.hint, contains('网页登录'));
  });
  test('an empty application shell does not prove deletion', () async {
    final result = await failure(note, empty);
    expect(result.error, isNot(contains('失效')));
    expect(result.error, isNot(contains('不存在')));
    expect(result.hint, contains('登录'));
  });
  test('a redirect to an error page with 200 does not assert deletion', () async {
    final result = await failure('/404/content', empty);
    expect(result.error, contains('错误页'));
    expect(result.hint, contains('笔记'));
  });
  test('Kuaishou explicit missing page has a useful error', () async {
    final result = await failure('/fw/photo/abc', '<div>找不到该作品，为你推荐了热门作品</div>', kuaishou: true);
    expect(result.error, contains('作品不存在'));
    expect(result.hint, isNot(contains('登录')));
  });
  test('a verification page and a 404 remain distinguishable', () async {
    final gate = await failure(note, '请完成安全验证$empty');
    expect(gate.error, contains('验证'));
    final gone = await failure('/explore/123', empty, status: 404);
    expect(gone.error, contains('失效'));
  });
}
