import 'dart:convert';

import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:omnidown_client/api_service.dart';
import 'package:omnidown_client/offline_extractor.dart';
import 'package:omnidown_client/models.dart';

ExtractedMedia post({
  bool firstOnly = false,
  bool mixed = false,
  bool renamed = false,
}) => ExtractedMedia.fromJson({
  'source_url': 'https://x.com/example/status/1',
  'platform': 'twitter_x',
  'variants': [
    {
      'id': 'clip1',
      'member_id': renamed ? 'other' : 'one',
      'quality': 'HD',
      'download_url': 'a',
    },
    if (!firstOnly)
      {'id': 'clip2', 'member_id': 'two', 'quality': 'HD', 'download_url': 'b'},
  ],
  if (mixed)
    'gallery': [
      {
        'index': 1,
        'member_id': 'photo',
        'download_url': 'photo',
        'live_video_url': 'motion',
      },
    ],
  if (mixed) 'zip_download_url': 'zip',
});

void main() {
  test('an expired gallery is refreshed instead of retrying the failed address', () {
    expect(DownloadFailure.response(502, {'x-omnidown-error': 'expired'}).expired, isTrue);
    expect(DownloadFailure.response(502, {}).expired, isFalse);
  });
  test(
    'direct extraction treats /video/N as the Nth media item',
    () async {
      final items = [
        {'type': 'image', 'url': 'https://cdn.example/one.jpg'},
        {'type': 'image', 'url': 'https://cdn.example/two.jpg'},
        {
          'type': 'video',
          'url': 'https://cdn.example/clip.mp4',
          'duration_millis': 40000,
        },
      ];
      await http.runWithClient(
        () async {
          const link =
              'https://x.com/user/status/123/video/3?s=19';
          final result = await OfflineExtractor.extractBatchOffline(link);
          expect(result.errors, isEmpty);
          expect(result.items.single.variants.map((v) => v.downloadUrl), [
            'https://cdn.example/clip.mp4',
          ]);
          expect(result.items.single.durationSeconds, 40);
          expect(result.items.single.gallery, isEmpty);

          final photo = await OfflineExtractor.extractBatchOffline(
            'https://x.com/user/status/123/video/2',
          );
          expect(photo.items, isEmpty);
          expect(photo.errors, isNotEmpty);
        },
        () => MockClient(
          (_) async =>
              http.Response(jsonEncode({'media_extended': items}), 200),
        ),
      );
    },
  );
  test(
    'direct extraction still selects the second video when it is media 2',
    () async {
      final items = [
        {
          'type': 'video',
          'url': 'https://cdn.example/one.mp4',
          'duration_millis': 10000,
        },
        {
          'type': 'video',
          'url': 'https://cdn.example/two.mp4',
          'duration_millis': 40000,
        },
      ];
      await http.runWithClient(
        () async {
          final result = await OfflineExtractor.extractBatchOffline(
            'https://x.com/user/status/123/video/2',
          );
          expect(result.items.single.variants.map((v) => v.downloadUrl), [
            'https://cdn.example/two.mp4',
          ]);
          expect(result.items.single.durationSeconds, 40);
        },
        () => MockClient(
          (_) async =>
              http.Response(jsonEncode({'media_extended': items}), 200),
        ),
      );
    },
  );
  test(
    'the second clip cannot be refreshed with the first or a replacement',
    () {
      final media = post()..activeDownloadUrl = 'b';
      expect(media.refreshOutput(post(firstOnly: true)), isFalse);
      media.activeDownloadUrl = 'a';
      expect(media.refreshOutput(post(renamed: true)), isFalse);
    },
  );
  test('video or photo alone cannot complete a mixed post', () {
    final media = post(mixed: true);
    expect(media.isWholeOutput('a'), isFalse);
    expect(media.isWholeOutput('zip'), isFalse);
    expect(media.isWholeOutput('photo'), isFalse);
    expect(post(firstOnly: true).isWholeOutput('a'), isTrue);
  });
  test('the album and each independent clip count once across restarts', () {
    var media = post(mixed: true)..activeDownloadUrl = 'a';
    expect(media.confirmDelivery(), isNull);
    expect(media.confirmDelivery(), isNull);
    media = ExtractedMedia.fromJson(media.toJson())..activeDownloadUrl = 'zip';
    expect(media.confirmDelivery(), isNull);
    media.activeDownloadUrl = 'b';
    final output = media.confirmDelivery();
    expect(output, contains('media:two'));
    expect(output, contains('media:one'));
    expect(output, contains('gallery'));
    media.activeDownloadUrl = 'subtitle';
    expect(media.confirmDelivery(), isNull);
  });
  test(
    'a pending cancellation preserves the job handle and never resumes work',
    () {
      final media = post()
        ..jobId = 'old'
        ..isFailed = true
        ..cancelPending = true;
      final restored = ExtractedMedia.fromJson(media.toJson());
      expect(restored.jobId, 'old');
      expect(restored.cancelPending, isTrue);
      expect(restored.isPaused, isFalse);
      expect(restored.canClearHistory, isFalse);
    },
  );
  test('members do not change identity when restored', () {
    final media = ExtractedMedia.fromJson(post(mixed: true).toJson());
    expect(media.variants[1].toJson()['member_id'], 'two');
    expect(media.gallery[0].toJson()['member_id'], 'photo');
  });
}
