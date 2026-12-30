import 'dart:convert';
import 'dart:io';

import 'package:omnidown_client/api_service.dart';

import 'package:flutter_test/flutter_test.dart';
import 'package:omnidown_client/main.dart';
import 'package:omnidown_client/models.dart';
import 'package:omnidown_client/offline_extractor.dart';
import 'package:shared_preferences/shared_preferences.dart';

ExtractedMedia sample(String version, {bool omit = false}) =>
    ExtractedMedia.fromJson({
      'task_id': 'same-source',
      'source_url': 'https://example.org/watch?p=2',
      'variants': [
        if (version == 'old')
          {'id': 'hd', 'quality': '1080p', 'download_url': 'hd'},
        if (!omit)
          {
            'id': 'sd',
            'quality': '720p',
            'download_url': '/api/v1/stream?token=$version',
          },
      ],
      'subtitles': [
        {'lang': 'zh', 'token': 'sub-$version', 'download_url': 'sub-$version'},
      ],
    });

void main() {
  testWidgets(
    'obsolete plaintext credentials are removed when history is restored',
    (tester) async {
      SharedPreferences.setMockInitialValues({
        'omnidown_api_key': 'obsolete',
        'omnidown_local_cookies_v1': '{"weibo":"obsolete"}',
        'omnidown_history_v2': jsonEncode([
          {
            'task_id': 'a',
            'title': '旧任务',
            'direct_headers': {'Cookie': 'obsolete'},
          },
        ]),
      });
      await tester.pumpWidget(const OmniDownApp());
      await tester.pump();
      await tester.pump();
      final prefs = await SharedPreferences.getInstance();
      expect(prefs.containsKey('omnidown_api_key'), isFalse);
      expect(prefs.containsKey('omnidown_local_cookies_v1'), isFalse);
      expect(prefs.getString('omnidown_history_v2'), contains('旧任务'));
      expect(
        prefs.getString('omnidown_history_v2'),
        isNot(contains('obsolete')),
      );
    },
  );

  test(
    'unusable custom directory does not silently move a partial download',
    () async {
      final dir = await Directory.systemTemp.createTemp('omnidown-destination');
      addTearDown(() => dir.delete(recursive: true));
      final conflict = await File('${dir.path}/occupied')
          .writeAsString('existing');
      final api = OmniDownApiService('', customSaveDir: conflict.path);
      await expectLater(
        api.resolveDownloadDirectory(),
        throwsA(isA<FileSystemException>()),
      );
      expect(await conflict.readAsString(), 'existing');
    },
  );

  test('same source gets independent persistent queue identities', () {
    final a = sample('old');
    final b = sample('old');
    expect(a.queueId, isNot(b.queueId));
    expect(ExtractedMedia.fromJson(a.toJson()).queueId, a.queueId);
  });

  test(
    'refresh preserves the actual variant, custom clip and selected subtitle',
    () {
      final media = sample('old')
        ..selectedIndex = 1
        ..activeDownloadUrl = '/api/v1/stream?token=old'
        ..activeJobPayload = {
          'mode': 'mp3',
          'token': 'old',
          'start_time': '00:30',
          'subtitle_token': 'sub-old',
        }
        ..jobId = 'expired'
        ..requestId = 'expired';
      expect(media.refreshOutput(sample('fresh', omit: true)), isFalse);
      expect(media.activeDownloadUrl, '/api/v1/stream?token=old');
      expect(media.refreshOutput(sample('fresh')), isTrue);
      expect(media.activeDownloadUrl, '/api/v1/stream?token=fresh');
      expect(media.selectedIndex, 0);
      expect(media.activeJobPayload, {
        'mode': 'mp3',
        'token': 'fresh',
        'start_time': '00:30',
        'subtitle_token': 'sub-fresh',
      });
      expect(media.jobId, isNull);
      expect(media.requestId, isNull);
    },
  );

  test(
    'a live photo cursor survives restart and rejects changed album layouts',
    () {
      ExtractedMedia album(String suffix, bool live) =>
          ExtractedMedia.fromJson({
            'source_url': 'https://example.org/album',
            'media_kind': 'gallery',
            'gallery': [
              {
                'index': 1,
                'member_id': 'original-photo',
                'download_url': 'img$suffix',
                if (live) 'live_video_url': 'mov$suffix',
              },
            ],
          });
      final old = album('1', true)
        ..isDownloading = true
        ..savingGallery = true
        ..galleryCursor = 1
        ..activeDownloadUrl = 'mov1';
      final media = ExtractedMedia.fromJson(old.toJson());
      expect(media.refreshOutput(album('2', false)), isFalse);
      expect(media.refreshOutput(album('2', true)), isTrue);
      expect(media.galleryCursor, 1);
      expect(media.activeDownloadUrl, 'mov2');
    },
  );

  test(
    'a redirect never carries a session cookie to another origin or plain HTTP',
    () {
      final from = Uri.parse('https://www.douyin.com/video/1');
      final headers = {'Cookie': 'session', 'User-Agent': 'mobile'};
      expect(
        OfflineExtractor.pageHeaders(from, from, headers)['Cookie'],
        'session',
      );
      for (final dest in [
        'https://www.douyin.com.other.org',
        'https://www.douyin.com:8443',
        'http://www.douyin.com',
      ]) {
        expect(OfflineExtractor.pageHeaders(from, Uri.parse(dest), headers), {
          'User-Agent': 'mobile',
        });
      }
    },
  );
}
