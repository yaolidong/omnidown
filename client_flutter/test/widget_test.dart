import 'package:flutter_test/flutter_test.dart';
import 'package:omnidown_client/main.dart';
import 'package:omnidown_client/models.dart';

void main() {
  testWidgets('OmniDown app renders header, omnibox, and preset bar',
      (WidgetTester tester) async {
    await tester.pumpWidget(const OmniDownApp());
    expect(find.text('OmniDown'), findsOneWidget);
    expect(find.text('立即解析'), findsOneWidget);
    expect(find.text('最佳 MP4'), findsOneWidget);
    expect(find.text('仅 MP3'), findsOneWidget);
  });

  test('ExtractedMedia parses JSON payload cleanly', () {
    final media = ExtractedMedia.fromJson({
      'task_id': 'abc123',
      'platform': 'xiaohongshu',
      'platform_label': '小红书',
      'source_url': 'https://xhslink.com/test',
      'resolved_url': 'https://www.xiaohongshu.com/explore/123?xsec_token=tok',
      'title': '测试笔记',
      'author': 'Author',
      'media_kind': 'gallery',
      'variants': [],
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
    });

    expect(media.platform, 'xiaohongshu');
    expect(media.gallery.length, 1);
    expect(media.gallery.first.liveVideoUrl, '/api/v1/stream?token=t2');
  });
}
