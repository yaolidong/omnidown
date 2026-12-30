import 'dart:io';

import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:omnidown_client/api_service.dart';
import 'package:omnidown_client/models.dart';

void main() {
  late Directory tmp;
  setUp(() async => tmp = await Directory.systemTemp.createTemp('storage351'));
  tearDown(() => tmp.delete(recursive: true));

  test('351 blocked directory does not block local or remote cancellation', () async {
    final blocker = File('${tmp.path}/file')..writeAsStringSync('keep');
    final api = OmniDownApiService('https://service.example', customSaveDir: '${blocker.path}/child');
    final item = ExtractedMedia.fromJson({})..activeRelativePath = 'sub/a.mp4';
    await api.cancelTransfer(item, item.transferKey);
    item.requestId = 'remote';
    var calls = 0;
    await http.runWithClient(() async {
      await expectLater(api.cancelTransfer(item, item.transferKey), throwsA(isA<DownloadFailure>()));
      expect(item.requestId, 'remote');
      await api.cancelTransfer(item, item.transferKey);
      expect(item.requestId, isNull);
      expect(calls, 2);
    }, () => MockClient((request) async {
      expect(request.method, 'DELETE');
      expect(request.url.path, '/api/v1/jobs/remote');
      return http.Response('', ++calls == 1 ? 503 : 204);
    }));
    expect(blocker.readAsStringSync(), 'keep');
  });

  test('351 recovery checks exact attempt before missing source or retry', () async {
    final item = ExtractedMedia.fromJson({})
      ..isDownloading = true
      ..savingGallery = true
      ..galleryCursor = 2;
    final file = File('${tmp.path}/a.mp4')..writeAsStringSync('first');
    TestWidgetsFlutterBinding.ensureInitialized();
    const channel = MethodChannel('com.omnidown.app/media');
    final messenger = TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger;
    messenger.setMockMethodCallHandler(channel, (_) async => true);
    addTearDown(() => messenger.setMockMethodCallHandler(channel, null));
    final first = await stageExport(file, item.transferKey);
    file.writeAsStringSync('second');
    final second = await stageExport(file, item.transferKey);
    expect(second, isNot(first));
    expect(File(second).readAsStringSync(), 'second');
    item.pendingExport = first;
    final restored = ExtractedMedia.fromJson(item.toJson());
    const uri = 'content://media/external/video/media/7';
    Future<String?> lookup(String key, String path) async =>
        key == '${item.queueId}/album/2' && path == first ? uri : null;
    expect(await recoverExport(restored, lookup), uri);
    File(first).deleteSync();
    expect(await recoverExport(restored, lookup), uri);
    restored.pendingExport = second;
    expect(await recoverExport(restored, lookup), isNull);
    expect(restored.pendingExport, second);
    restored.pendingExport = first;
    restored.galleryCursor++;
    expect(await recoverExport(restored, lookup), isNull);
    expect(restored.pendingExport, isNull);
    expect(File(second).existsSync(), isTrue);
  });

  test('351 uncertain publication preserves pending history and retry source', () async {
    final file = File('${tmp.path}/movie.mp4')..writeAsStringSync('keep');
    final item = ExtractedMedia.fromJson({})
      ..pendingExport = file.path
      ..savedPath = 'content://media/external/video/media/1';
    await expectLater(recoverExport(item, (_, _) async => throw const FileSystemException()),
        throwsA(isA<FileSystemException>()));
    expect(item.pendingExport, file.path);
    expect(file.readAsStringSync(), 'keep');
    expect(await recoverExport(item, (_, _) async => null), isNull);
    item.pendingExport = null;
    expect(await recoverExport(item, (_, _) async => fail('no pending export')), isNull);
    expect(item.toJson()['transfer'], isNull);
    expect(item.savedPath, endsWith('/1'));
  });

  test('351 cancel leaves existing custom output and absent directory alone', () async {
    final saved = File('${tmp.path}/a.mp4')..writeAsStringSync('keep');
    final absent = Directory('${tmp.path}/absent');
    final api = OmniDownApiService('', customSaveDir: absent.path);
    final item = ExtractedMedia.fromJson({})
      ..activeRelativePath = 'a.mp4'
      ..pendingExport = saved.path;
    await api.cancelTransfer(item, item.transferKey);
    expect(absent.existsSync(), isFalse);
    expect(saved.readAsStringSync(), 'keep');
  });
}
