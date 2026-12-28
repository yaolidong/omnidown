import 'dart:convert';

import 'package:http/http.dart' as http;

import 'models.dart';

/// Pure-Dart standalone mobile/offline extractor (Seal-inspired fallback)
/// used when the OmniDown backend server is unreachable on cellular / offline networks.
/// Supports X/Twitter, Douyin, Xiaohongshu, and Weibo public share links directly on device.
class OfflineExtractor {
  static const _mobileUa =
      'Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X) '
      'AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 Mobile/15E148 Safari/604.1';

  static List<String> extractUrls(String text) {
    final re = RegExp(r"https?://[^\s<>""'，。！？；）》】]+", caseSensitive: false);
    final seen = <String>{};
    final out = <String>[];
    for (final m in re.allMatches(text)) {
      var u = m.group(0)!.trim();
      while (u.isNotEmpty && '.,;!?)】》\'"。'.contains(u[u.length - 1])) {
        u = u.substring(0, u.length - 1);
      }
      if (u.isNotEmpty && seen.add(u)) {
        out.add(u);
      }
    }
    return out;
  }

  static String detectPlatform(String url) {
    final host = (Uri.tryParse(url)?.host ?? '').toLowerCase();
    if (host.contains('douyin.com') || host.contains('iesdouyin.com')) {
      return 'douyin';
    }
    if (host.contains('xiaohongshu.com') ||
        host.contains('xhslink.') ||
        host.contains('rednote.com')) {
      return 'xiaohongshu';
    }
    if (host == 'x.com' ||
        host.endsWith('.x.com') ||
        host.contains('twitter.com') ||
        host == 't.co') {
      return 'twitter_x';
    }
    if (host.contains('kuaishou.com') || host.contains('chenzhongtech.com')) {
      return 'kuaishou';
    }
    if (host.contains('weibo.com') || host.contains('weibo.cn')) {
      return 'weibo';
    }
    return 'universal';
  }

  static Future<ExtractBatchResult> extractBatchOffline(String text) async {
    final urls = extractUrls(text);
    if (urls.isEmpty) {
      throw Exception('未识别到有效 http/https 链接');
    }
    final items = <ExtractedMedia>[];
    final errors = <ExtractErrorItem>[];

    for (final url in urls) {
      final platform = detectPlatform(url);
      try {
        ExtractedMedia? media;
        if (platform == 'twitter_x') {
          media = await _extractTwitterOffline(url);
        } else if (platform == 'douyin') {
          media = await _extractDouyinOffline(url);
        } else if (platform == 'xiaohongshu') {
          media = await _extractXhsOffline(url);
        } else if (platform == 'weibo') {
          media = await _extractWeiboOffline(url);
        }
        if (media != null) {
          items.add(media);
        } else {
          errors.add(ExtractErrorItem(
            url: url,
            platform: platform,
            error: '本地离线模式暂无法解析该站点链接',
            hint: '连接桌面端或云服务器 OmniDown 后端即可启用 1000+ 站点 yt-dlp 与 UGE 嗅探。',
          ));
        }
      } catch (e) {
        errors.add(ExtractErrorItem(
          url: url,
          platform: platform,
          error: '本地离线解析失败: $e',
          hint: '请检查网络连接或配置远程 OmniDown 服务端地址。',
        ));
      }
    }

    return ExtractBatchResult(detectedUrls: urls, items: items, errors: errors);
  }

  static Future<ExtractedMedia> _extractTwitterOffline(String url) async {
    var resolved = url;
    final statusRe = RegExp(r'/(?:([^/?#]+)/)?status(?:es)?/(\d+)');
    var m = statusRe.firstMatch(resolved);
    if (m == null) {
      final headResp = await http.get(Uri.parse(url), headers: {'User-Agent': _mobileUa});
      resolved = headResp.request?.url.toString() ?? url;
      m = statusRe.firstMatch(resolved);
    }
    if (m == null) {
      throw Exception('无法识别推文 ID');
    }
    final user = (m.group(1) == null || m.group(1) == 'i') ? 'Twitter' : m.group(1)!;
    final statusId = m.group(2)!;

    final resp = await http.get(
      Uri.parse('https://api.vxtwitter.com/$user/status/$statusId'),
      headers: {
        'User-Agent': 'OmniDown/3.0 (+https://github.com/yaolidong/omnidown)',
        'Accept': 'application/json',
      },
    ).timeout(const Duration(seconds: 12));

    if (resp.statusCode != 200) {
      throw Exception('vxtwitter 返回 HTTP ${resp.statusCode}');
    }
    final data = jsonDecode(utf8.decode(resp.bodyBytes)) as Map<String, dynamic>;
    final mediaExt = (data['media_extended'] as List<dynamic>? ?? [])
        .whereType<Map<String, dynamic>>()
        .toList();
    if (mediaExt.isEmpty) {
      throw Exception('该推文不包含视频或图片');
    }

    final variants = <MediaVariant>[];
    final gallery = <GalleryItem>[];
    String? cover;
    double? duration;

    var idx = 0;
    for (final item in mediaExt) {
      idx++;
      final type = (item['type'] ?? '').toString().toLowerCase();
      final murl = (item['url'] ?? '').toString();
      final thumb = (item['thumbnail_url'] ?? murl).toString();
      if (type == 'video' || type == 'gif') {
        final size = item['size'] as Map<String, dynamic>? ?? {};
        final h = size['height'] is int ? size['height'] as int : null;
        final w = size['width'] is int ? size['width'] as int : null;
        if (duration == null && item['duration_millis'] is num) {
          duration = (item['duration_millis'] as num).toDouble() / 1000.0;
        }
        final q = h != null ? '${h}p' : 'HD';
        variants.add(MediaVariant(
          id: 'off_x_$idx',
          label: '$q ${type == 'gif' ? 'GIF MP4' : '高清 MP4'}',
          format: 'mp4',
          quality: q,
          width: w,
          height: h,
          isAudioOnly: false,
          downloadUrl: murl,
        ));
        cover ??= thumb;
      } else if (type == 'image' && murl.startsWith('http')) {
        final orig = murl.contains('name=')
            ? murl
            : '$murl${murl.contains('?') ? '&' : '?'}name=orig';
        gallery.add(GalleryItem(
          index: gallery.length + 1,
          previewUrl: murl,
          downloadUrl: orig,
        ));
        cover ??= murl;
      }
    }

    final rawText = (data['text'] ?? '').toString().trim();
    final title = rawText.isNotEmpty
        ? rawText.split('\n').first
        : 'X Post $statusId';
    return ExtractedMedia(
      taskId: 'off_x_$statusId',
      platform: 'twitter_x',
      platformLabel: 'X / Twitter · 离线直连',
      sourceUrl: url,
      resolvedUrl: resolved,
      title: title.length > 80 ? title.substring(0, 80) : title,
      author: (data['user_name'] ?? user).toString(),
      authorHandle: data['user_screen_name'] != null ? '@${data['user_screen_name']}' : null,
      coverUrl: cover,
      durationSeconds: duration,
      mediaKind: variants.isNotEmpty ? 'video' : 'gallery',
      variants: variants,
      subtitles: const [],
      gallery: gallery,
      extractorEngine: 'offline_dart_vxtwitter',
      directHeaders: const {'Referer': 'https://x.com/', 'User-Agent': _mobileUa},
    );
  }

  static Future<ExtractedMedia> _extractDouyinOffline(String url) async {
    final resp = await http.get(
      Uri.parse(url),
      headers: {'User-Agent': _mobileUa, 'Accept-Language': 'zh-CN,zh;q=0.9'},
    ).timeout(const Duration(seconds: 15));
    final resolved = resp.request?.url.toString() ?? url;
    final html = utf8.decode(resp.bodyBytes, allowMalformed: true);
    final marker = 'window._ROUTER_DATA = ';
    final pos = html.indexOf(marker);
    if (pos < 0) {
      throw Exception('页面触发滑块风控，建议连接含 Cookie 的服务端');
    }
    final sub = html.substring(pos + marker.length);
    final endScript = sub.indexOf('</script>');
    var jsonText = (endScript > 0 ? sub.substring(0, endScript) : sub).trim();
    if (jsonText.endsWith(';')) {
      jsonText = jsonText.substring(0, jsonText.length - 1).trim();
    }
    final root = jsonDecode(jsonText) as Map<String, dynamic>;
    final item = _findFirstMapWithKey(root, 'aweme_id');
    if (item == null) throw Exception('未找到抖音作品数据');

    final awemeId = (item['aweme_id'] ?? 'dy').toString();
    final desc = (item['desc'] ?? '抖音无水印作品').toString();
    final authorMap = item['author'] as Map<String, dynamic>? ?? {};
    final author = (authorMap['nickname'] ?? '抖音创作者').toString();

    final variants = <MediaVariant>[];
    final gallery = <GalleryItem>[];
    String? cover;

    final images = item['images'] as List<dynamic>?;
    if (images != null && images.isNotEmpty) {
      var i = 0;
      for (final img in images.whereType<Map<String, dynamic>>()) {
        final urls = (img['url_list'] as List<dynamic>? ?? [])
            .map((e) => e.toString())
            .where((u) => u.startsWith('http'))
            .toList();
        if (urls.isNotEmpty) {
          i++;
          gallery.add(GalleryItem(
            index: i,
            previewUrl: urls.first,
            downloadUrl: urls.last,
          ));
          cover ??= urls.first;
        }
      }
    }

    final video = item['video'] as Map<String, dynamic>?;
    if (video != null && gallery.isEmpty) {
      final playAddr = video['play_addr'] as Map<String, dynamic>? ?? {};
      final urls = (playAddr['url_list'] as List<dynamic>? ?? [])
          .map((e) => e.toString())
          .toList();
      if (urls.isNotEmpty) {
        final cleanUrl = urls.first
            .replaceAll('/playwm/', '/play/')
            .replaceAll('watermark=1', 'watermark=0');
        final h = video['height'] is int ? video['height'] as int : null;
        final w = video['width'] is int ? video['width'] as int : null;
        variants.add(MediaVariant(
          id: 'off_dy_1',
          label: '${h != null ? '${h}p' : 'HD'} 无水印 MP4',
          format: 'mp4',
          quality: h != null ? '${h}p' : 'HD',
          width: w,
          height: h,
          isAudioOnly: false,
          downloadUrl: cleanUrl,
        ));
      }
      final coverMap = video['cover'] as Map<String, dynamic>? ?? {};
      final cList = coverMap['url_list'] as List<dynamic>? ?? [];
      if (cList.isNotEmpty) cover = cList.first.toString();
    }

    if (variants.isEmpty && gallery.isEmpty) {
      throw Exception('未能提取到抖音无水印直链');
    }

    return ExtractedMedia(
      taskId: 'off_dy_$awemeId',
      platform: 'douyin',
      platformLabel: '抖音 · 离线直连',
      sourceUrl: url,
      resolvedUrl: resolved,
      title: desc,
      author: author,
      coverUrl: cover,
      mediaKind: gallery.isNotEmpty ? 'gallery' : 'video',
      variants: variants,
      subtitles: const [],
      gallery: gallery,
      extractorEngine: 'offline_dart_douyin',
      directHeaders: const {
        'User-Agent': _mobileUa,
        'Referer': 'https://www.iesdouyin.com/',
      },
    );
  }

  static Future<ExtractedMedia> _extractXhsOffline(String url) async {
    final resp = await http.get(
      Uri.parse(url),
      headers: {
        'User-Agent': _mobileUa,
        'Referer': 'https://app.xhs.cn/',
        'Accept-Language': 'zh-CN,zh;q=0.9',
      },
    ).timeout(const Duration(seconds: 15));
    final resolved = resp.request?.url.toString() ?? url;
    final html = utf8.decode(resp.bodyBytes, allowMalformed: true);
    final marker = 'window.__INITIAL_STATE__=';
    final pos = html.indexOf(marker);
    if (pos < 0) throw Exception('未在页面找到小红书 __INITIAL_STATE__');
    final sub = html.substring(pos + marker.length);
    final endScript = sub.indexOf('</script>');
    var rawJson = (endScript > 0 ? sub.substring(0, endScript) : sub).trim();
    if (rawJson.endsWith(';')) rawJson = rawJson.substring(0, rawJson.length - 1);
    rawJson = rawJson.replaceAll(RegExp(r'\bundefined\b'), 'null');

    final state = jsonDecode(rawJson) as Map<String, dynamic>;
    final note = _findFirstMapWithKey(state, 'noteId') ??
        _findFirstMapWithKey(state, 'imageList');
    if (note == null) throw Exception('未解析到小红书笔记实体');

    final noteId = (note['noteId'] ?? 'xhs').toString();
    final title = (note['title'] ?? note['desc'] ?? '小红书无水印作品').toString();
    final user = note['user'] as Map<String, dynamic>? ?? {};
    final author = (user['nickname'] ?? user['nickName'] ?? '小红书作者').toString();

    final variants = <MediaVariant>[];
    final gallery = <GalleryItem>[];
    String? cover;

    final video = note['video'] as Map<String, dynamic>?;
    final h264 = (((video?['media'] as Map<String, dynamic>?)?['stream']
            as Map<String, dynamic>?)?['h264'] as List<dynamic>?) ??
        [];
    for (final s in h264.whereType<Map<String, dynamic>>()) {
      final mUrl = (s['masterUrl'] ?? '').toString();
      if (mUrl.startsWith('http')) {
        final h = s['height'] is int ? s['height'] as int : null;
        variants.add(MediaVariant(
          id: 'off_xhs_${variants.length + 1}',
          label: '${h != null ? '${h}p' : 'HD'} 无水印 MP4',
          format: 'mp4',
          quality: h != null ? '${h}p' : 'HD',
          height: h,
          isAudioOnly: false,
          downloadUrl: mUrl.replaceFirst('http://', 'https://'),
        ));
      }
    }

    if (variants.isEmpty) {
      final imgList = note['imageList'] as List<dynamic>? ?? [];
      var idx = 0;
      for (final im in imgList.whereType<Map<String, dynamic>>()) {
        var u = (im['urlDefault'] ?? im['url'] ?? '').toString();
        if (u.startsWith('//')) u = 'https:$u';
        if (u.startsWith('http')) {
          idx++;
          gallery.add(GalleryItem(index: idx, previewUrl: u, downloadUrl: u));
          cover ??= u;
        }
      }
    }

    if (variants.isEmpty && gallery.isEmpty) {
      throw Exception('未提取到小红书媒体资源');
    }

    return ExtractedMedia(
      taskId: 'off_xhs_$noteId',
      platform: 'xiaohongshu',
      platformLabel: '小红书 · 离线直连',
      sourceUrl: url,
      resolvedUrl: resolved,
      title: title,
      author: author,
      coverUrl: cover,
      mediaKind: variants.isNotEmpty ? 'video' : 'gallery',
      variants: variants,
      subtitles: const [],
      gallery: gallery,
      extractorEngine: 'offline_dart_xhs',
      directHeaders: const {
        'User-Agent': _mobileUa,
        'Referer': 'https://www.xiaohongshu.com/',
      },
    );
  }

  static Future<ExtractedMedia> _extractWeiboOffline(String url) async {
    final idMatch = RegExp(r'(?:detail|status)/(\d+)|weibo\.com/\d+/([A-Za-z0-9]+)')
        .firstMatch(url);
    final id = idMatch?.group(1) ?? idMatch?.group(2);
    if (id == null) throw Exception('无法识别微博作品 ID');

    final resp = await http.get(
      Uri.parse('https://m.weibo.cn/statuses/show?id=$id'),
      headers: {
        'User-Agent': _mobileUa,
        'Referer': 'https://m.weibo.cn/detail/$id',
        'Accept': 'application/json',
      },
    ).timeout(const Duration(seconds: 12));
    final body = jsonDecode(utf8.decode(resp.bodyBytes)) as Map<String, dynamic>;
    final data = body['data'] as Map<String, dynamic>?;
    if (data == null) throw Exception('微博接口未返回作品信息');

    final pageInfo = data['page_info'] as Map<String, dynamic>? ?? {};
    final mediaInfo = pageInfo['media_info'] as Map<String, dynamic>? ?? {};
    final streamUrl = (mediaInfo['mp4_720p_mp4'] ??
            mediaInfo['mp4_hd_mp4'] ??
            mediaInfo['stream_url_hd'] ??
            mediaInfo['stream_url'] ??
            '')
        .toString();
    if (!streamUrl.startsWith('http')) {
      throw Exception('未找到微博视频直链');
    }

    final user = data['user'] as Map<String, dynamic>? ?? {};
    final rawTitle = (data['text'] ?? '微博视频').toString().replaceAll(RegExp(r'<[^>]+>'), '');
    return ExtractedMedia(
      taskId: 'off_wb_$id',
      platform: 'weibo',
      platformLabel: '微博 · 离线直连',
      sourceUrl: url,
      resolvedUrl: url,
      title: rawTitle.length > 70 ? rawTitle.substring(0, 70) : rawTitle,
      author: (user['screen_name'] ?? '微博用户').toString(),
      coverUrl: (pageInfo['page_pic'] as Map<String, dynamic>?)?['url']?.toString(),
      mediaKind: 'video',
      variants: [
        MediaVariant(
          id: 'off_wb_1',
          label: '高清 MP4',
          format: 'mp4',
          quality: 'HD',
          isAudioOnly: false,
          downloadUrl: streamUrl,
        )
      ],
      subtitles: const [],
      gallery: const [],
      extractorEngine: 'offline_dart_weibo',
      directHeaders: const {'User-Agent': _mobileUa, 'Referer': 'https://m.weibo.cn/'},
    );
  }

  static Map<String, dynamic>? _findFirstMapWithKey(dynamic node, String key) {
    if (node is Map<String, dynamic>) {
      if (node.containsKey(key) && node[key] != null) return node;
      for (final val in node.values) {
        final found = _findFirstMapWithKey(val, key);
        if (found != null) return found;
      }
    } else if (node is List) {
      for (final el in node) {
        final found = _findFirstMapWithKey(el, key);
        if (found != null) return found;
      }
    }
    return null;
  }
}
