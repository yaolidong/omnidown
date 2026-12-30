import 'dart:io';

import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:omnidown_client/api_service.dart';
import 'package:omnidown_client/models.dart';

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();
  const channel = MethodChannel('com.omnidown.app/media');
  final messenger = TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger;
  test('351 failed registration preserves the complete file for retry', () async {
    final root = await Directory.systemTemp.createTemp('preexport351');
    addTearDown(() => root.delete(recursive: true));
    final item = ExtractedMedia.fromJson({});
    final source = File('${root.path}/clip.mp4')..writeAsStringSync('data');
    messenger.setMockMethodCallHandler(channel, (_) async => false);
    addTearDown(() => messenger.setMockMethodCallHandler(channel, null));
    await expectLater(stageExport(source, item.transferKey, item: item),
        throwsA(isA<DownloadFailure>()));
    expect(File(item.pendingExport!).readAsStringSync(), 'data');
  });

  for (final gallery in [false, true]) {
    test('351 cancellation at pending checkpoint has a receipt (album=$gallery)', () async {
      final root = await Directory.systemTemp.createTemp('preexport351');
      addTearDown(() => root.delete(recursive: true));
      final item = ExtractedMedia.fromJson({})
        ..savingGallery = gallery
        ..galleryCursor = 2;
      final source = File('${root.path}/clip.mp4')..writeAsStringSync('data');
      final registered = <String, String>{};
      messenger.setMockMethodCallHandler(channel, (call) async {
        expect(call.method, 'registerExport');
        final path = call.arguments['path'] as String;
        expect(File(path).readAsStringSync(), 'data');
        expect(item.pendingExport, isNull);
        registered[call.arguments['transferKey'] as String] = path;
        return true;
      });
      addTearDown(() => messenger.setMockMethodCallHandler(channel, null));
      item.pendingExport = await stageExport(source, item.transferKey);
      final token = DownloadCancelToken()..cancel();
      expect(token.check, throwsA(isA<DownloadCanceledException>()));
      expect(registered[item.transferKey], item.pendingExport);
    });
  }
}
