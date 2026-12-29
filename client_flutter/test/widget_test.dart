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

  testWidgets('OmniDown v3.4 renders clean omnibox, desktop actions, H.264 bar, and subtracted empty state',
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
    // v3.4 subtraction: empty state must not show redundant fake-clickable platform pills
    expect(find.text('1000+ 站点'), findsNothing);
    expect(find.text('等待分享或粘贴链接'), findsOneWidget);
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

  test('OfflineExtractor enforces strict domain boundaries and parses Kuaishou Apollo HTML', () {
    final urls = OfflineExtractor.extractUrls(
      '快来看看 https://v.kuaishou.com/abc123，还有 https://m.weibo.cn/detail/123456！',
    );
    expect(urls.length, 2);
    expect(OfflineExtractor.detectPlatform(urls[0]), 'kuaishou');
    expect(OfflineExtractor.detectPlatform(urls[1]), 'weibo');
    // Guard against suffix collisions like netflix.com matching x.com or reddit.co matching t.co
    expect(OfflineExtractor.detectPlatform('https://www.netflix.com/watch/123'), 'universal');
    expect(OfflineExtractor.detectPlatform('https://reddit.co/post/1'), 'universal');
    expect(OfflineExtractor.detectPlatform('https://x.com/user/status/99'), 'twitter_x');

    const sampleKsHtml = '''
      <script>
      window.__APOLLO_STATE__ = {
        "defaultClient": {
          "Author:1": {"name": "离线快手达人"},
          "Photo:ks99": {
            "id": "ks99",
            "caption": "快手离线无水印实测",
            "coverUrl": "https://tx2.a.kwimgs.com/cover.jpg",
            "photoUrl": "https://txmov2.a.kwimgs.com/upic/hd.mp4"
          }
        }
      };
      </script>
    ''';
    final parsed = OfflineExtractor.parseKuaishouHtml(
      sampleKsHtml,
      'https://v.kuaishou.com/abc',
      'https://www.kuaishou.com/short-video/ks99',
    );
    expect(parsed, isNotNull);
    expect(parsed!.platform, 'kuaishou');
    expect(parsed.author, '离线快手达人');
    expect(parsed.variants.first.downloadUrl, 'https://txmov2.a.kwimgs.com/upic/hd.mp4');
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
