import 'dart:io';

import 'package:flutter_test/flutter_test.dart';
import 'package:omnidown_client/api_service.dart';
import 'package:omnidown_client/main.dart';
import 'package:omnidown_client/models.dart';
import 'package:shared_preferences/shared_preferences.dart';

void main() {
  setUp(() {
    SharedPreferences.setMockInitialValues({});
  });

  testWidgets('OmniDown v2.0 renders omnibox, playlist/UGE actions, and H.264 bar',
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

  test('ExtractedMedia round-trips subtitles, gallery LivePhoto, and persistence state', () {
    final media = ExtractedMedia.fromJson({
      'task_id': 'abc123',
      'platform': 'xiaohongshu',
      'platform_label': '小红书',
      'source_url': 'https://xhslink.com/test',
      'resolved_url': 'https://www.xiaohongshu.com/explore/123?xsec_token=tok',
      'title': '测试笔记',
      'author': 'Author',
      'media_kind': 'gallery',
      'variants': [
        {
          'id': 'v1',
          'label': '1080p MP4',
          'format': 'mp4',
          'quality': '1080p',
          'vcodec': 'h264',
          'is_audio_only': false,
          'download_url': '/api/v1/stream?token=t0',
        }
      ],
      'subtitles': [
        {
          'lang': 'zh-CN',
          'label': '中文 (.SRT)',
          'ext': 'srt',
          'is_auto': false,
          'download_url': '/api/v1/subtitle?token=sub1&format=srt',
        }
      ],
      'gallery': [
        {
          'index': 1,
          'preview_url': '/api/v1/thumb?token=t1',
          'download_url': '/api/v1/stream?token=t1',
          'live_video_url': '/api/v1/stream?token=t2',
        }
      ],
      'zip_download_url': '/api/v1/zip?task_id=abc123',
      'extractor_engine': 'xiaohongshu_initial_state',
      'is_completed': true,
      'saved_path': '/tmp/Author_测试笔记.mp4',
      'status_text': '已保存',
    });

    final encoded = media.toJson();
    final restored = ExtractedMedia.fromJson(encoded);

    expect(restored.platform, 'xiaohongshu');
    expect(restored.subtitles.length, 1);
    expect(restored.subtitles.first.lang, 'zh-CN');
    expect(restored.gallery.length, 1);
    expect(restored.gallery.first.liveVideoUrl, '/api/v1/stream?token=t2');
    expect(restored.isCompleted, isTrue);
    expect(restored.savedPath, '/tmp/Author_测试笔记.mp4');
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
