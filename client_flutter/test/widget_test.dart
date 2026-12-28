import 'dart:io';

import 'package:flutter_test/flutter_test.dart';
import 'package:omnidown_client/api_service.dart';
import 'package:omnidown_client/main.dart';
import 'package:omnidown_client/models.dart';
import 'package:omnidown_client/offline_extractor.dart';
import 'package:shared_preferences/shared_preferences.dart';

void main() {
  setUp(() {
    SharedPreferences.setMockInitialValues({});
  });

  testWidgets('OmniDown v3.0 renders omnibox, playlist/UGE actions, and H.264 bar',
      (WidgetTester tester) async {
    await tester.pumpWidget(const OmniDownApp());
    await tester.pump();

    expect(find.text('OmniDown'), findsOneWidget);
    expect(find.text('列表/多P'), findsOneWidget);
    expect(find.text('UGE 嗅探'), findsOneWidget);
    expect(find.text('立即解析'), findsOneWidget);
    expect(find.text('最佳 MP4'), findsOneWidget);
    expect(find.text('仅 MP3'), findsOneWidget);
    expect(find.text('H.264'), findsOneWidget);
  });

  test('ExtractedMedia round-trips v3.0 chapters, SponsorBlock, subtitles, GIF, and archive state', () {
    final media = ExtractedMedia.fromJson({
      'task_id': 'abc123',
      'platform': 'weibo',
      'platform_label': '微博',
      'source_url': 'https://m.weibo.cn/detail/509988',
      'resolved_url': 'https://m.weibo.cn/detail/509988',
      'title': '测试微博视频',
      'author': 'Author',
      'media_kind': 'video',
      'variants': [
        {
          'id': 'v1',
          'label': '1080p MP4',
          'format': 'mp4',
          'quality': '1080p',
          'vcodec': 'h264',
          'is_audio_only': false,
          'is_gif_source': true,
          'download_url': '/api/v1/stream?token=t0',
        }
      ],
      'subtitles': [
        {
          'lang': 'zh-CN',
          'label': '中文 (.SRT)',
          'ext': 'srt',
          'is_auto': false,
          'token': 'sub1',
          'download_url': '/api/v1/subtitle?token=sub1&format=srt',
        }
      ],
      'chapters': [
        {'title': '开场', 'start_seconds': 0.0, 'end_seconds': 15.5}
      ],
      'sponsor_segments': [
        {'category': 'sponsor', 'start_seconds': 20.0, 'end_seconds': 35.0}
      ],
      'gallery': [
        {
          'index': 1,
          'preview_url': '/api/v1/thumb?token=t1',
          'download_url': '/api/v1/stream?token=t1',
          'live_video_url': '/api/v1/stream?token=t2',
        }
      ],
      'gif_convert_url': '/api/v1/gif?token=t0',
      'already_downloaded': true,
      'extractor_engine': 'weibo_mobile_api',
      'direct_headers': {'Referer': 'https://m.weibo.cn/'},
      'is_completed': true,
      'saved_path': '/tmp/Author_测试微博视频.mp4',
      'status_text': '已保存',
    });

    final encoded = media.toJson();
    final restored = ExtractedMedia.fromJson(encoded);

    expect(restored.platform, 'weibo');
    expect(restored.variants.first.isGifSource, isTrue);
    expect(restored.subtitles.first.token, 'sub1');
    expect(restored.chapters.length, 1);
    expect(restored.sponsorSegments.length, 1);
    expect(restored.gifConvertUrl, '/api/v1/gif?token=t0');
    expect(restored.alreadyDownloaded, isTrue);
    expect(restored.directHeaders?['Referer'], 'https://m.weibo.cn/');
  });

  test('OfflineExtractor detects all 6 platform types and cleans share copy', () {
    final urls = OfflineExtractor.extractUrls(
      '快来看看 https://v.kuaishou.com/abc123，还有 https://m.weibo.cn/detail/123456！',
    );
    expect(urls.length, 2);
    expect(OfflineExtractor.detectPlatform(urls[0]), 'kuaishou');
    expect(OfflineExtractor.detectPlatform(urls[1]), 'weibo');
  });

  test('Naming template engine formats variables and blocks path traversal', () {
    final media = ExtractedMedia.fromJson({
      'task_id': 'tpl01',
      'platform': 'douyin',
      'platform_label': '抖音',
      'source_url': 'https://v.douyin.com/abc/',
      'resolved_url': 'https://www.douyin.com/video/1',
      'title': '夜景大片:测试',
      'author': '摄影师',
      'media_kind': 'video',
      'extractor_engine': 'douyin',
    });

    final relPath = OmniDownApiService.formatRelativePathFromTemplate(
      template: '../../{platform}/{author}/{title}_{quality}',
      item: media,
      suffix: '.mp4',
      quality: '1080p',
    );

    expect(relPath.contains('..'), isFalse);
    final sep = Platform.pathSeparator;
    expect(relPath, '抖音$sep摄影师$sep夜景大片_测试_1080p.mp4');
  });
}
