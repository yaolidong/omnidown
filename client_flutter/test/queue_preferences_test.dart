import 'dart:convert';

import 'package:flutter/services.dart';
import 'package:flutter/widgets.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:omnidown_client/api_service.dart';
import 'package:omnidown_client/main.dart';
import 'package:omnidown_client/models.dart';
import 'package:shared_preferences/shared_preferences.dart';

Map<String, dynamic> card(String site, String author, String title) => {
  'task_id': site, 'title': title, 'author': author,
  'platform': site, 'platform_label': site, 'media_kind': 'video',
  'extractor_engine': 'offline_dart_$site',
  'source_url': 'https://example.org/$site?token=never-match',
  'variants': [
    {'id': 'best', 'member_id': 'main', 'label': '$site HD', 'quality':'1080p', 'format':'mp4', 'download_url':'https://cdn.example/$site.mp4'},
    {'id': 'sound', 'member_id': 'main', 'label': '$site AAC', 'quality':'AAC', 'format':'m4a', 'is_audio_only':true, 'download_url':'https://cdn.example/$site.m4a'},
  ],
};

Future<void> tap(WidgetTester t, Finder f) async {
  await t.ensureVisible(f);
  await t.pumpAndSettle();
  await t.tap(f);
  await t.pumpAndSettle();
}

Future<void> start(WidgetTester t) async {
  await t.pumpWidget(const SizedBox.shrink());
  await t.pumpAndSettle();
  await t.pumpWidget(const OmniDownApp());
  await t.pumpAndSettle();
}

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();
  const vault = MethodChannel('com.omnidown.app/vault');
  final messenger = TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger;
  setUp(() {
    SharedPreferences.setMockInitialValues({
      'omnidown_server_url': '',
      'omnidown_history_v2': jsonEncode([
        card('bilibili','山风','海上日出'),
        card('twitter_x','Alice','Park Walk'),
        {'failed_extract_url':'https://www.douyin.com/video/7290000000000000000'},
      ]),
    });
    messenger.setMockMethodCallHandler(vault, (call) async => null);
  });
  tearDown(() => messenger.setMockMethodCallHandler(vault, null));

  testWidgets('queue search combines author, title, platform, failed rows and status without persisting a query', (t) async {
    await start(t);
    await tap(t,find.byTooltip('搜索队列'));
    final search = find.byKey(const ValueKey('queue-search'));
    await t.enterText(search,'alice WALK');
    await t.pumpAndSettle();
    expect(find.text('Park Walk'), findsOneWidget);
    expect(find.text('海上日出'), findsNothing);
    await t.enterText(search,'never-match');
    await t.pumpAndSettle();
    expect(find.text('未找到匹配的任务'), findsOneWidget);
    await t.enterText(search,'抖音');
    await t.pumpAndSettle();
    expect(find.text('上次解析失败'), findsOneWidget);
    await tap(t,find.text('视频'));
    expect(find.text('上次解析失败'), findsNothing);
    await t.enterText(search,'山风');
    await t.pumpAndSettle();
    expect(find.text('海上日出'), findsOneWidget);
    await tap(t,find.byTooltip('关闭搜索'));
    expect(find.text('Park Walk'), findsOneWidget);
    expect(find.text('上次解析失败'), findsNothing);
    await start(t);
    expect(search, findsNothing);
    expect(find.text('Park Walk'), findsOneWidget);
    await tap(t, find.text('失败'));
    expect(find.text('上次解析失败'), findsOneWidget);
    expect(find.text('Park Walk'), findsNothing);
  });

  testWidgets('settings retain explicit per-site choices and optional file concurrency on restart', (t) async {
    await start(t);
    expect(find.text('下载 bilibili HD'), findsOneWidget);
    await tap(t,find.byTooltip('偏好与引擎设置'));
    expect(find.text('检查客户端更新'),findsOneWidget);
    await tap(t,find.text('大文件分段下载'));
    await tap(t,find.text('按站点设置下载偏好'));
    final choose = find.descendant(of: find.byKey(const ValueKey('preset-bilibili')), matching: find.text('音频'));
    await tap(t,choose);
    await tap(t,find.text('保存偏好设置'));
    await start(t);
    expect(find.text('下载 bilibili AAC'), findsOneWidget);
    expect(find.text('下载 twitter_x HD'), findsOneWidget);
    final prefs = await SharedPreferences.getInstance();
    expect(prefs.getBool('omnidown_parallel_ranges'), isTrue);
    await tap(t,find.byTooltip('偏好与引擎设置'));
    await tap(t,find.text('按站点设置下载偏好'));
    await tap(t,find.descendant(of: find.byKey(const ValueKey('preset-bilibili')),matching: find.text('跟随')));
    await tap(t,find.text('保存偏好设置'));
    await start(t);
    expect(find.text('下载 bilibili HD'), findsOneWidget);
  });

  testWidgets('save and export share the full queue including retryable authentication failures', (t) async {
    final prefs = await SharedPreferences.getInstance();
    const url = 'https://x.com/alice/status/123456789/video/3';
    await prefs.setString('omnidown_history_v2', jsonEncode([
      {'failed_extract_url': url, 'needs_auth':true},
      {...card('bilibili','作者','已保存的作品'), 'is_completed':true},
    ]));
    await start(t);
    final dynamic state = t.state(find.byType(HomePage));
    await state.saveQueueCheckpoint();
    final persisted = jsonDecode(prefs.getString('omnidown_history_v2')!) as List;
    expect(persisted.first, {'failed_extract_url':url, 'needs_auth':true});
    expect(persisted.last['title'], '已保存的作品');
    await start(t);
    expect(find.text('上次解析需要登录或验证'), findsOneWidget);
  });

  testWidgets('saved note links keep their identity and replay URL without temporary share signatures', (t) async {
    const noteId = '6411cf99000000001300b6d9';
    const signed = 'https://www.xiaohongshu.com/user/profile/author?note_id=$noteId&xsec_token=temporary-fixture';
    const short = 'https://xhslink.cn/o/42';
    final note = {...card('xiaohongshu', '作者', '笔记'), 'source_url': signed,
      'resolved_url': '$short?xsec_token=temporary-fixture'};
    final original = ExtractedMedia.fromJson(note);
    final prefs = await SharedPreferences.getInstance();
    await prefs.setString('omnidown_history_v2', jsonEncode([note, card('bilibili', '作者', '其他')]));
    await start(t);
    final dynamic state = t.state(find.byType(HomePage));
    await state.saveQueueCheckpoint();
    final raw = prefs.getString('omnidown_history_v2')!;
    expect(raw.contains('temporary-fixture'), isFalse);
    final saved = jsonDecode(raw) as List;
    expect(saved.first['source_url'], 'https://www.xiaohongshu.com/explore/$noteId');
    expect(saved.first['resolved_url'], short);
    expect(saved.last['source_url'], card('bilibili', '', '')['source_url']);
    expect(original.toJson()['source_url'], saved.first['source_url']);
    expect(original.sourceUrl, signed);
    await start(t);
    expect(find.text('笔记'), findsOneWidget);
  });

  test('cancel overrides a pause while the download is cleaning up', () async {
    final token = DownloadCancelToken()..pause();
    final item = ExtractedMedia.fromJson(card('bilibili', '作者', '测试'));
    const pause = DownloadPausedException(100, resumable: false);
    var discarded = false;
    Future<void> discard() async { discarded = true; }
    await handleDownloadPause(item, token, pause, discard);
    expect(item.isPaused, isTrue);
    expect(item.lastPauseResumable, isFalse);
    expect(discarded, isFalse);
    item.isPaused = false;
    token.cancel();
    await handleDownloadPause(item, token, pause, discard);
    expect(discarded, isTrue);
    expect(item.isPaused, isFalse);
  });

  test('same URL with two audio renditions keeps the second on restart, delivery and refresh', () {
    ExtractedMedia make(String suffix, List<String> audio) => ExtractedMedia.fromJson({
      ...card('bilibili','作者','同地址多音轨'),
      'variants': [for (final id in audio) {
        'id': id, 'audio_id':id, 'member_id':'main', 'quality':'1080p', 'format':'mp4',
        'download_url':'https://cdn.example/video?$suffix',
        'dash_audio_url':'https://cdn.example/$id?$suffix',
      }],
    });
    final item = make('old',['zh','en'])
      ..selectedIndex = 1 ..activeIsVideo = true ..activeSuffix = '.mp4'
      ..activeDownloadUrl = 'https://cdn.example/video?old'
      ..activeRelativePath = 'same.mp4' ..isPaused = true;
    final restored = ExtractedMedia.fromJson(jsonDecode(jsonEncode(item.toJson())));
    expect(restored.transferKey,item.transferKey);
    expect(restored.activeRelativePath,'same.mp4');
    expect(restored.confirmDelivery(), contains('"en"'));
    expect(restored.refreshOutput(make('changed',['zh'])), isFalse);
    expect(restored.refreshOutput(make('new',['en','zh'])), isTrue);
    expect(restored.selectedIndex,0);
    expect(restored.activeDownloadUrl,'https://cdn.example/video?new');
    expect(restored.confirmDelivery(),contains('"en"'));
  });
}
