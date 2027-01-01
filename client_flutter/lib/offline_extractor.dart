import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'package:crypto/crypto.dart';
import 'package:flutter/foundation.dart' show kIsWeb;
import 'package:flutter/services.dart' show MethodChannel;
import 'package:http/http.dart' as http;

import 'models.dart';

class _OfflineFailure implements Exception {
  const _OfflineFailure(
    this.message, {
    this.statusCode,
    this.resolvedUrl,
    this.htmlHint,
  });

  final String message;
  final int? statusCode;
  final String? resolvedUrl;
  final String? htmlHint;

  @override
  String toString() => message;
}

/// Pure-Dart standalone mobile/offline extractor (Seal-inspired direct engine)
/// enabling real Android / Xiaomi phones to extract watermark-free video, audio,
/// LivePhoto, and multi-photo galleries directly on 5G/Wi-Fi with ZERO PC backend.
/// Supports Douyin, Xiaohongshu, Kuaishou, Weibo, Bilibili (b23.tv / BV), and X/Twitter.
class OfflineExtractor {
  /// Test hook to simulate Android native MediaMuxer availability on desktop test runners.
  static bool? nativeMuxOverrideForTest;
  /// Test hook to simulate Android API level (e.g. 33 vs 34 for AV1 MediaMuxer support).
  static int? androidSdkIntOverrideForTest;
  static int? _cachedAndroidSdkInt;
  static const MethodChannel _mediaChannel =
      MethodChannel('com.omnidown.app/media');

  static bool get supportsNativeMux =>
      nativeMuxOverrideForTest ?? (!kIsWeb && Platform.isAndroid);

  static Future<int> _getAndroidSdkInt() async {
    if (androidSdkIntOverrideForTest != null) {
      return androidSdkIntOverrideForTest!;
    }
    if (nativeMuxOverrideForTest == true) return 34;
    if (kIsWeb || !Platform.isAndroid) return 0;
    if (_cachedAndroidSdkInt != null) return _cachedAndroidSdkInt!;
    try {
      final sdk = await _mediaChannel.invokeMethod<int>('getAndroidSdkInt');
      if (sdk != null && sdk > 0) {
        _cachedAndroidSdkInt = sdk;
        return sdk;
      }
    } catch (_) {}
    return 33;
  }

  static const _mobileUa =
      'Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X) '
      'AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 Mobile/15E148 Safari/604.1';
  static const _desktopUa =
      'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) '
      'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36';

  static List<String> extractUrls(String text) {
    final cleanedInput = text.replaceAll(RegExp(r'[\u200b-\u200f\u202a-\u202e\ufeff]'), '');
    final re = RegExp(r"https?://[^\s<>""'，。！？；）》】]+", caseSensitive: false);
    final seen = <String>{};
    final out = <String>[];
    for (final m in re.allMatches(cleanedInput)) {
      var u = m.group(0)!.trim();
      while (u.isNotEmpty && '.,;!?)】》\'"。'.contains(u[u.length - 1])) {
        u = u.substring(0, u.length - 1);
      }
      if (u.contains('&amp;')) {
        u = u.replaceAll('&amp;', '&');
      }
      if (u.isNotEmpty && seen.add(u)) {
        out.add(u);
      }
    }
    return out;
  }

  static bool _matchesDomain(String host, List<String> domains) {
    for (final d in domains) {
      if (host == d || host.endsWith('.$d')) return true;
    }
    return false;
  }

  static String detectPlatform(String url) {
    final host = (Uri.tryParse(url)?.host ?? '').toLowerCase();
    if (_matchesDomain(host, ['douyin.com', 'iesdouyin.com'])) {
      return 'douyin';
    }
    if (_matchesDomain(
        host, ['xiaohongshu.com', 'xhslink.com', 'xhslink.cn', 'rednote.com'])) {
      return 'xiaohongshu';
    }
    if (_matchesDomain(
        host, ['x.com', 'twitter.com', 't.co', 'vxtwitter.com', 'fxtwitter.com'])) {
      return 'twitter_x';
    }
    if (_matchesDomain(host, ['kuaishou.com', 'chenzhongtech.com', 'gifshow.com'])) {
      return 'kuaishou';
    }
    if (_matchesDomain(host, ['weibo.com', 'weibo.cn'])) {
      return 'weibo';
    }
    if (_matchesDomain(host, ['bilibili.com', 'b23.tv'])) {
      return 'bilibili';
    }
    if (_matchesDomain(host, ['youtube.com', 'youtu.be'])) {
      return 'youtube';
    }
    if (_matchesDomain(host, [
      'mp.weixin.qq.com',
      'channels.weixin.qq.com',
      'finder.video.qq.com',
      'weixin.qq.com',
    ])) {
      return 'weixin';
    }
    return 'universal';
  }

  static bool _isBilibiliUrl(String url) {
    final host = (Uri.tryParse(url)?.host ?? '').toLowerCase();
    return _matchesDomain(host, ['bilibili.com', 'b23.tv']);
  }

  static Map<String, String> pageHeaders(
    Uri origin,
    Uri target,
    Map<String, String> headers, {
    List<String>? allowedCookieDomains,
  }) {
    final host = target.host.toLowerCase();
    final bool trusted;
    if (allowedCookieDomains != null) {
      trusted =
          target.scheme == 'https' &&
          target.port == 443 &&
          target.userInfo.isEmpty &&
          allowedCookieDomains.isNotEmpty &&
          _matchesDomain(host, allowedCookieDomains);
    } else {
      trusted =
          origin.scheme == 'https' &&
          target.origin == origin.origin &&
          target.port == 443 &&
          target.userInfo.isEmpty;
    }
    return {
      for (final entry in headers.entries)
        if (entry.value.isNotEmpty &&
            (trusted ||
                const {
                  'user-agent',
                  'accept-language',
                  'accept',
                }.contains(entry.key.toLowerCase())))
          entry.key: entry.value,
    };
  }

  static Future<http.Response> _platformApi(
    Uri uri, {
    required Map<String, String> headers,
    bool allowErrorStatus = false,
  }) async {
    final client = http.Client();
    try {
      final request = http.Request('GET', uri)
        ..followRedirects = false
        ..headers.addAll(pageHeaders(uri, uri, headers));
      final response = await client
          .send(request)
          .timeout(const Duration(seconds: 12));
      if (!allowErrorStatus && response.statusCode != 200) {
        throw _OfflineFailure(
          '平台接口返回 HTTP ${response.statusCode}',
          statusCode: response.statusCode,
          htmlHint: response.statusCode == 401 && request.headers.containsKey('Cookie')
              ? 'auth_rejected' : null,
        );
      }
      return await http.Response.fromStream(response)
          .timeout(const Duration(seconds: 12));
    } finally {
      client.close();
    }
  }

  static Future<(String finalUrl, String body, int statusCode)>
  _fetchHtmlFollowRedirects(
    String rawUrl, {
    required Map<String, String> headers,
    List<String>? allowedCookieDomains,
    int maxRedirects = 6,
  }) async {
    final client = HttpClient();
    client.connectionTimeout = const Duration(seconds: 10);
    client.userAgent = headers['User-Agent'] ?? _mobileUa;
    try {
      final origin = Uri.parse(rawUrl);
      var current = origin;
      var prevScheme = origin.scheme;
      for (var hop = 0; hop <= maxRedirects; hop++) {
        if (!const {'http', 'https'}.contains(current.scheme) ||
            current.userInfo.isNotEmpty ||
            (prevScheme == 'https' && current.scheme != 'https')) {
          throw const HttpException('页面重定向地址不可用');
        }
        prevScheme = current.scheme;
        final req = await client
            .getUrl(current)
            .timeout(const Duration(seconds: 12));
        req.followRedirects = false;
        pageHeaders(
          origin,
          current,
          headers,
          allowedCookieDomains: allowedCookieDomains,
        ).forEach((k, v) {
          if (v.isNotEmpty) req.headers.set(k, v);
        });
        final resp = await req.close().timeout(const Duration(seconds: 14));
        if (resp.isRedirect ||
            const [301, 302, 303, 307, 308].contains(resp.statusCode)) {
          final loc = resp.headers.value(HttpHeaders.locationHeader);
          await resp.drain<void>();
          if (loc != null && loc.isNotEmpty) {
            current = current.resolve(loc);
            continue;
          }
        }
        final bytes = await resp.fold<List<int>>(
          <int>[],
          (acc, b) => acc..addAll(b),
        );
        return (
          current.toString(),
          utf8.decode(bytes, allowMalformed: true),
          resp.statusCode,
        );
      }
      throw Exception('重定向次数过多');
    } finally {
      client.close(force: true);
    }
  }

  static String _platformCn(String platform) => switch (platform) {
        'douyin' => '抖音',
        'xiaohongshu' => '小红书',
        'kuaishou' => '快手',
        'weibo' => '微博',
        'twitter_x' => 'X / Twitter',
        'bilibili' => '哔哩哔哩',
        'youtube' => 'YouTube',
        'weixin' => '微信 / 公众号',
        _ => '站点',
      };

  static String _stripQueryUrls(String raw) {
    final cleaned = raw.replaceFirst(RegExp(r'^Exception:\s*'), '').trim();
    return cleaned.replaceAllMapped(
      RegExp(r'https?://[^\s]+', caseSensitive: false),
      (m) {
        final uri = Uri.tryParse(m.group(0)!);
        if (uri == null || uri.host.isEmpty) return m.group(0)!;
        return '${uri.scheme}://${uri.authority}${uri.path}';
      },
    );
  }

  static bool _isXhsNoteMissingToken(String? resolvedUrl) {
    if (resolvedUrl == null ||
        resolvedUrl.isEmpty ||
        resolvedUrl.contains('xsec_token=')) {
      return false;
    }
    final uri = Uri.tryParse(resolvedUrl);
    if (uri == null) return false;
    final host = uri.host.toLowerCase();
    final isXhs = _matchesDomain(
        host, const ['xiaohongshu.com', 'xhslink.com', 'xhslink.cn', 'rednote.com']);
    if (!isXhs) return false;
    final path = uri.path;
    return path.contains('/explore/') ||
        path.contains('/discovery/item/') ||
        path.contains('/item/');
  }

  static ({String error, String hint}) classifyOfflineFailure(
    String platform,
    Object error, {
    int? statusCode,
    String? resolvedUrl,
    String? htmlHint,
  }) {
    final effCode =
        statusCode ?? (error is _OfflineFailure ? error.statusCode : null);
    final effResolved =
        resolvedUrl ?? (error is _OfflineFailure ? error.resolvedUrl : null);
    final effHtml =
        htmlHint ?? (error is _OfflineFailure ? error.htmlHint : null);
    final label = _platformCn(platform);
    final raw = _stripQueryUrls('$error');
    final low = '$raw ${effHtml ?? ''}'.toLowerCase();

    if (error is TimeoutException ||
        low.contains('timed out') ||
        low.contains('timeout') ||
        low.contains('超时')) {
      return (
        error: '$label解析超时',
        hint: '网络较慢或站点响应超时，请稍后重试。',
      );
    }

    if (low.contains('.m3u8') || low.contains('hls') || low.contains('分段')) {
      return (
        error: raw,
        hint: '可在右上角设置中连接电脑或 NAS 端 OmniDown 服务进行流合并下载。',
      );
    }

    if (effHtml == 'captcha' || effCode == 412 ||
        low.contains('滑块') ||
        low.contains('captcha') ||
        low.contains('验证码') ||
        low.contains('触发了验证')) {
      return (
        error: '$label触发了验证，暂时无法解析',
        hint: '请点击「网页登录」完成验证后自动重试，或连接服务端解析。',
      );
    }

    if (platform == 'weixin' && effHtml == 'channels_unsupported') {
      return (
        error: raw.isNotEmpty ? raw : '微信视频号受微信端到端加密流保护，无法通过公开链接匿名下载',
        hint: '微信视频号没有公开可匿名解析的网页视频流，当前支持公众号文章原生视频、音频与高清图文。',
      );
    }

    if (platform == 'xiaohongshu' && effHtml == 'error_page') {
      return (
        error: '小红书返回了错误页',
        hint: '请确认原笔记能打开，再从小红书 App 复制完整的分享链接。',
      );
    }
    if (platform == 'xiaohongshu' && effHtml == 'profile') {
      return (
        error: '这是小红书用户主页',
        hint: '请打开要下载的具体笔记，点击分享后复制链接。',
      );
    }

    // Check Xiaohongshu missing share token before broad login/deleted heuristics.
    if (platform == 'xiaohongshu' &&
        effCode != 404 &&
        effCode != 401 &&
        effCode != 403 &&
        effHtml != 'login' &&
        (low.contains('分享参数') || _isXhsNoteMissingToken(effResolved))) {
      return (
        error: '小红书链接缺少完整分享参数',
        hint: '请从小红书 App 重新复制带完整参数的分享链接后再试。',
      );
    }

    // Check explicit auth/age-restriction markers BEFORE broad "已删除" substring checks,
    // otherwise messages like "可能受年龄限制、仅登录可见或已删除，请登录 X 后重试" lose login CTA.
    if (effCode == 401 ||
        effCode == 403 ||
        effCode == 412 ||
        effHtml == 'login' ||
        low.contains('年龄限制') ||
        low.contains('仅登录可见') ||
        low.contains('请登录') ||
        low.contains('需要登录') ||
        low.contains('登录态') ||
        RegExp(r'\b(?:login required|please log in|sign in)\b').hasMatch(low) ||
        low.contains('nsfw')) {
      return (
        error: raw.isNotEmpty && (raw.contains(label) || raw.contains('登录') || raw.contains('年龄限制'))
            ? raw
            : '$label需要登录后才能解析',
        hint: '请点击「网页登录」完成登录后自动重试，或连接服务端解析。',
      );
    }

    if (effCode == 404 ||
        RegExp(r'(?:http(?:/\d(?:\.\d)?)?\s*|status(?:\s+code)?[:\s]+)\b404\b|\b404\s+not\s+found\b')
            .hasMatch(low) ||
        low.contains('not found') ||
        low.contains('不存在') ||
        low.contains('已失效') ||
        low.contains('已删除')) {
      return (
        error: '$label作品不存在或链接已失效',
        hint: '请换一条仍能正常打开的链接后重试。',
      );
    }

    if (error is SocketException ||
        error is HandshakeException ||
        error is http.ClientException ||
        (error is IOException && error is! HttpException)) {
      return (
        error: '$label连接失败，请检查网络后重试',
        hint: '请检查手机网络或代理设置后重试。',
      );
    }

    return (
      error: raw.isNotEmpty ? raw : '$label解析失败',
      hint: '请确认原链接仍可打开后重试；若该站点需要登录，可点击下方「网页登录」。',
    );
  }

  static Future<ExtractBatchResult> extractBatchOffline(
    String text, {
    Map<String, String>? cookies,
  }) async {
    final urls = extractUrls(text);
    if (urls.isEmpty) {
      throw Exception('未识别到有效 http/https 链接，请粘贴包含链接的分享文案');
    }
    final items = <ExtractedMedia>[];
    final errors = <ExtractErrorItem>[];
    final ck = cookies ?? const <String, String>{};

    for (final url in urls) {
      final platform = detectPlatform(url);
      try {
        ExtractedMedia? media;
        if (platform == 'twitter_x') {
          media = await _extractTwitterOffline(url, cookie: ck['twitter_x']);
        } else if (platform == 'douyin') {
          media = await _extractDouyinOffline(url, cookie: ck['douyin']);
        } else if (platform == 'xiaohongshu') {
          media = await _extractXhsOffline(url, cookie: ck['xiaohongshu']);
        } else if (platform == 'kuaishou') {
          media = await _extractKuaishouOffline(url, cookie: ck['kuaishou']);
        } else if (platform == 'weibo') {
          media = await _extractWeiboOffline(url, cookie: ck['weibo']);
        } else if (platform == 'bilibili' || _isBilibiliUrl(url)) {
          media = await _extractBilibiliOffline(
            url,
            cookie: ck['bilibili'] ?? ck['universal'],
          );
        } else if (platform == 'weixin') {
          media = await _extractWeixinOffline(url, cookie: ck['weixin']);
        }

        if (media != null) {
          items.add(media);
        } else {
          errors.add(ExtractErrorItem(
            url: url,
            platform: platform,
            error: '手机独立直连模式暂不支持该站点（当前直连支持 X/抖音/小红书/快手/微博/B站/微信公众号）',
            hint: '如需下载 YouTube 等 1000+ 站点或裁剪转码，可在右上角设置中填写电脑或云服务器 OmniDown 地址。',
          ));
        }
      } catch (e) {
        final classified = classifyOfflineFailure(platform, e);
        final rejected = e is _OfflineFailure && e.htmlHint == 'auth_rejected' &&
            (ck[platform]?.trim().isNotEmpty ?? false);
        errors.add(ExtractErrorItem(
          url: url,
          platform: platform,
          localLoginRejected: rejected,
          error: rejected
              ? '${_platformCn(platform)} 未接受本机凭证，登录态已失效或不完整'
              : classified.error,
          hint: rejected
              ? '请重新登录，完成后会自动重试这条链接。'
              : classified.hint,
        ));
      }
    }

    return ExtractBatchResult(detectedUrls: urls, items: items, errors: errors);
  }

  static String? _cookieParam(String cookie, String name) {
    for (final part in cookie.split(';')) {
      final item = part.trim();
      final eq = item.indexOf('=');
      if (eq <= 0) continue;
      if (item.substring(0, eq).trim() == name) {
        final v = item.substring(eq + 1).trim();
        return v.isNotEmpty ? v : null;
      }
    }
    return null;
  }

  static Map<String, dynamic>? _mapTwitterRestStatus(
    Map<String, dynamic> status,
    String fallbackUser,
  ) {
    final ext = status['extended_entities'] as Map<String, dynamic>? ??
        status['entities'] as Map<String, dynamic>?;
    final media = (ext?['media'] as List<dynamic>? ?? const [])
        .whereType<Map<String, dynamic>>()
        .toList();
    if (media.isEmpty) return null;
    final mapped = <Map<String, dynamic>>[];
    for (final item in media) {
      final rawType = (item['type'] ?? '').toString().toLowerCase();
      final thumb = (item['media_url_https'] ?? item['media_url'] ?? '').toString();
      if (rawType == 'video' || rawType == 'animated_gif') {
        final vinfo = item['video_info'] as Map<String, dynamic>? ?? const {};
        final rawVariants = (vinfo['variants'] as List<dynamic>? ?? const [])
            .whereType<Map<String, dynamic>>()
            .where((v) =>
                (v['content_type'] ?? '').toString().toLowerCase() == 'video/mp4' &&
                (v['url'] ?? '').toString().startsWith('http'))
            .toList();
        rawVariants.sort((a, b) =>
            ((b['bitrate'] as num?) ?? 0).compareTo((a['bitrate'] as num?) ?? 0));
        if (rawVariants.isEmpty) continue;
        final bestUrl = rawVariants.first['url'].toString();
        final sizes = (item['original_info'] as Map<String, dynamic>?) ??
            ((item['sizes'] as Map<String, dynamic>?)?['large'] as Map<String, dynamic>?) ??
            const {};
        mapped.add({
          'type': rawType == 'animated_gif' ? 'gif' : 'video',
          'url': bestUrl,
          'thumbnail_url': thumb.isNotEmpty ? thumb : bestUrl,
          'size': {'width': sizes['width'] ?? sizes['w'], 'height': sizes['height'] ?? sizes['h']},
          'duration_millis': vinfo['duration_millis'],
        });
      } else if (thumb.startsWith('http')) {
        mapped.add({
          'type': 'image',
          'url': thumb,
          'thumbnail_url': thumb,
        });
      }
    }
    if (mapped.isEmpty) return null;
    final author = status['user'] as Map<String, dynamic>? ?? const {};
    return {
      'user_name': author['name'] ?? fallbackUser,
      'user_screen_name': author['screen_name'],
      'text': status['full_text'] ?? status['text'] ?? '',
      'media_extended': mapped,
    };
  }

  static Map<String, dynamic>? _mapTwitterGraphqlData(
    Map<String, dynamic> root,
    String fallbackUser,
  ) {
    final errors = (root['errors'] as List<dynamic>? ?? const [])
        .whereType<Map<String, dynamic>>()
        .map((e) => (e['message'] ?? '').toString().trim())
        .where((m) =>
            m.isNotEmpty && m.toLowerCase() != 'dependency: unspecified')
        .toList();

    final data = root['data'] as Map<String, dynamic>?;
    var result = (data?['tweetResult'] as Map<String, dynamic>?)?['result']
        as Map<String, dynamic>?;
    if (result == null) {
      final codes = (root['errors'] as List<dynamic>? ?? const [])
          .whereType<Map>()
          .map((e) => e['code']?.toString());
      if (codes.any(const {'32', '89'}.contains)) {
        throw const _OfflineFailure('X 拒绝了当前登录凭证',
            statusCode: 401, htmlHint: 'auth_rejected');
      }
      if (errors.isNotEmpty) {
        final msg = errors.join('; ');
        final low = msg.toLowerCase();
        if (low.contains('not authorized') ||
            low.contains('authenticate') ||
            low.contains('login') ||
            low.contains('authorization')) {
          throw _OfflineFailure(
            'X 未授权查看该推文，请检查已登录账号的访问权限',
            statusCode: 403,
            htmlHint: 'login',
          );
        }
        throw _OfflineFailure('X GraphQL 接口返回错误：$msg');
      }
      return null;
    }

    final typename = (result['__typename'] ?? '').toString();
    if (result['tombstone'] is Map) {
      final cause = ((result['tombstone'] as Map)['text'] as Map?)?['text']
              ?.toString() ??
          '';
      throw _OfflineFailure(
        cause.isNotEmpty ? 'X 推文不可访问：$cause' : 'X 推文不存在或已被删除',
        statusCode: cause.toLowerCase().contains('age') ? 403 : 404,
        htmlHint: cause.toLowerCase().contains('age') ? 'login' : null,
      );
    }
    if (typename == 'TweetUnavailable') {
      final reason = (result['reason'] ?? '').toString();
      if (const {'NsfwLoggedOut', 'NsfwViewerHasNoStatedAge', 'Protected'}
          .contains(reason)) {
        throw _OfflineFailure(
          '该 X 推文受年龄限制或仅关注者可见，请检查已登录账号权限后重试',
          statusCode: 403,
          htmlHint: 'login',
        );
      }
      throw _OfflineFailure(
        'X 推文不可用${reason.isNotEmpty ? '（$reason）' : ''}',
        statusCode: 404,
      );
    }
    if (typename == 'TweetWithVisibilityResults' &&
        result['tweet'] is Map<String, dynamic>) {
      result = result['tweet'] as Map<String, dynamic>;
    }

    final legacy = Map<String, dynamic>.from(
      (result['legacy'] as Map<String, dynamic>?) ?? const {},
    );
    final userLegacy = (((result['core'] as Map?)?['user_results']
            as Map?)?['result'] as Map?)?['legacy'];
    if (userLegacy is Map<String, dynamic>) {
      legacy['user'] = userLegacy;
    }
    final direct = _mapTwitterRestStatus(legacy, fallbackUser);
    if (direct != null) return direct;

    // Fallback to quoted / retweeted status media when outer tweet only wraps media.
    for (final nested in [
      ((result['quoted_status_result'] as Map?)?['result'] as Map?),
      ((legacy['retweeted_status_result'] as Map?)?['result'] as Map?),
    ]) {
      if (nested == null) continue;
      final nTweet = nested['__typename'] == 'TweetWithVisibilityResults' &&
              nested['tweet'] is Map
          ? nested['tweet'] as Map
          : nested;
      final nLegacy = nTweet['legacy'];
      if (nLegacy is Map<String, dynamic>) {
        final copy = Map<String, dynamic>.from(nLegacy);
        final nUser = (((nTweet['core'] as Map?)?['user_results']
                as Map?)?['result'] as Map?)?['legacy'];
        if (nUser is Map<String, dynamic>) copy['user'] = nUser;
        final mapped = _mapTwitterRestStatus(copy, fallbackUser);
        if (mapped != null) return mapped;
      }
    }
    return null;
  }

  static Future<Map<String, dynamic>?> _fetchTwitterAuthenticated(
    String statusId,
    String fallbackUser,
    String cookie,
  ) async {
    final ct0 = _cookieParam(cookie, 'ct0');
    final authToken = _cookieParam(cookie, 'auth_token');
    if (ct0 == null || authToken == null) {
      throw const _OfflineFailure(
        'X 登录信息不完整，请重新登录',
        statusCode: 401,
        htmlHint: 'auth_rejected',
      );
    }
    const webBearer =
        'AAAAAAAAAAAAAAAAAAAAANRILgAAAAAAnNwIzUejRCOuH5E6I8xnZz4puTs%3D1Zv7ttfk8LF81IUq16cHjhLTvJu4FA33AGWWjCpTnA';
    const graphqlEndpoint = '2ICDjqPd81tulZcYrtpTuQ/TweetResultByRestId';
    final variables = jsonEncode({
      'tweetId': statusId,
      'withCommunity': false,
      'includePromotedContent': false,
      'withVoice': false,
    });
    final features = jsonEncode({
      'creator_subscriptions_tweet_preview_api_enabled': true,
      'tweetypie_unmention_optimization_enabled': true,
      'responsive_web_edit_tweet_api_enabled': true,
      'graphql_is_translatable_rweb_tweet_is_translatable_enabled': true,
      'view_counts_everywhere_api_enabled': true,
      'longform_notetweets_consumption_enabled': true,
      'responsive_web_twitter_article_tweet_consumption_enabled': false,
      'tweet_awards_web_tipping_enabled': false,
      'freedom_of_speech_not_reach_fetch_enabled': true,
      'standardized_nudges_misinfo': true,
      'tweet_with_visibility_results_prefer_gql_limited_actions_policy_enabled': true,
      'longform_notetweets_rich_text_read_enabled': true,
      'longform_notetweets_inline_media_enabled': true,
      'responsive_web_graphql_exclude_directive_enabled': true,
      'verified_phone_label_enabled': false,
      'responsive_web_media_download_video_enabled': false,
      'responsive_web_graphql_skip_user_profile_image_extensions_enabled': false,
      'responsive_web_graphql_timeline_navigation_enabled': true,
      'responsive_web_enhance_cards_enabled': false,
    });
    final fieldToggles = jsonEncode({'withArticleRichContentState': false});
    final uri = Uri.https(
      'x.com',
      '/i/api/graphql/$graphqlEndpoint',
      {
        'variables': variables,
        'features': features,
        'fieldToggles': fieldToggles,
      },
    );
    final resp = await _platformApi(
      uri,
      allowErrorStatus: true,
      headers: {
        'User-Agent': _desktopUa,
        'Accept': '*/*',
        'Authorization': 'Bearer $webBearer',
        'x-csrf-token': ct0,
        'x-twitter-auth-type': 'OAuth2Session',
        'x-twitter-client-language': 'en',
        'x-twitter-active-user': 'yes',
        'Referer': 'https://x.com/',
        'Cookie': cookie.trim(),
      },
    );
    if (resp.statusCode == 401 || resp.statusCode == 403) {
      throw _OfflineFailure(
        'X 限制访问该推文，请检查账号权限或稍后重试',
        statusCode: resp.statusCode,
        htmlHint: resp.statusCode == 401 ? 'auth_rejected' : 'login',
      );
    }
    if (resp.statusCode >= 400) {
      throw _OfflineFailure(
        'X 官方接口返回 HTTP ${resp.statusCode}，请重试或连接服务端解析',
        statusCode: resp.statusCode,
      );
    }
    final decoded = jsonDecode(utf8.decode(resp.bodyBytes));
    if (decoded is! Map<String, dynamic>) return null;
    return _mapTwitterGraphqlData(decoded, fallbackUser);
  }

  static Future<ExtractedMedia> _extractTwitterOffline(
    String url, {
    String? cookie,
  }) async {
    var resolved = url;
    final statusRe = RegExp(r'/(?:([^/?#]+)/)?status(?:es)?/(\d+)');
    var m = statusRe.firstMatch(resolved);
    if (m == null) {
      final (fin, _, _) = await _fetchHtmlFollowRedirects(
        url,
        headers: const {'User-Agent': _mobileUa},
        allowedCookieDomains: const [],
      );
      resolved = fin;
      m = statusRe.firstMatch(resolved);
    }
    if (m == null) {
      throw Exception('无法识别 X/Twitter 推文 ID');
    }
    final user = (m.group(1) == null || m.group(1) == 'i') ? 'Twitter' : m.group(1)!;
    final statusId = m.group(2)!;

    Map<String, dynamic>? data;
    var sawPublicHttpBlock = false;
    try {
      final resp = await http.get(
        Uri.parse('https://api.vxtwitter.com/$user/status/$statusId'),
        headers: const {
          'User-Agent': 'OmniDown/3.2 (+https://github.com/yaolidong/omnidown)',
          'Accept': 'application/json',
        },
      ).timeout(const Duration(seconds: 12));
      if (resp.statusCode == 200) {
        data = jsonDecode(utf8.decode(resp.bodyBytes)) as Map<String, dynamic>;
      } else if (resp.statusCode == 401 || resp.statusCode == 403 || resp.statusCode == 404) {
        sawPublicHttpBlock = true;
      }
    } catch (_) {}

    if (data == null || (data['media_extended'] as List<dynamic>? ?? []).isEmpty) {
      try {
        final fxResp = await http.get(
          Uri.parse('https://api.fxtwitter.com/$user/status/$statusId'),
          headers: const {
            'User-Agent': 'OmniDown/3.2 (+https://github.com/yaolidong/omnidown)',
            'Accept': 'application/json',
          },
        ).timeout(const Duration(seconds: 12));
        if (fxResp.statusCode == 200) {
          final fxRoot = jsonDecode(utf8.decode(fxResp.bodyBytes)) as Map<String, dynamic>;
          final tweet = fxRoot['tweet'] as Map<String, dynamic>? ?? {};
          final allMedia = ((tweet['media'] as Map<String, dynamic>?)?['all'] as List<dynamic>?) ?? [];
          data = {
            'user_name': (tweet['author'] as Map<String, dynamic>?)?['name'] ?? user,
            'user_screen_name': (tweet['author'] as Map<String, dynamic>?)?['screen_name'],
            'text': tweet['text'] ?? '',
            'media_extended': allMedia
                .whereType<Map<String, dynamic>>()
                .map((item) => {
                      'type': item['type'],
                      'url': item['url'],
                      'thumbnail_url': item['thumbnail_url'] ?? item['url'],
                      'size': {'width': item['width'], 'height': item['height']},
                      'duration_millis': item['duration'] is num
                          ? ((item['duration'] as num) * 1000).round()
                          : null,
                    })
                .toList(),
          };
        } else if (fxResp.statusCode == 401 || fxResp.statusCode == 403 || fxResp.statusCode == 404) {
          sawPublicHttpBlock = true;
        }
      } catch (_) {}
    }

    // Authenticated first-party X GraphQL fallback: NEVER send user cookies to vxtwitter/fxtwitter.
    Object? authedError;
    if ((data == null || (data['media_extended'] as List<dynamic>? ?? []).isEmpty) &&
        cookie != null &&
        cookie.trim().isNotEmpty) {
      try {
        final authed = await _fetchTwitterAuthenticated(statusId, user, cookie);
        if (authed != null) {
          data = authed;
        }
      } catch (e) {
        authedError = e;
      }
    }

    final currentMedia =
        (data?['media_extended'] as List<dynamic>? ?? const []);
    if (authedError != null && currentMedia.isEmpty) {
      throw authedError;
    }

    if (data == null) {
      if (sawPublicHttpBlock) {
        throw const _OfflineFailure(
          '该 X 推文可能受年龄限制、仅登录可见或已删除，请登录 X 后重试',
          statusCode: 403,
          htmlHint: 'login',
        );
      }
      throw Exception('X 接口连接失败，请检查手机网络能否访问 vxtwitter/fxtwitter');
    }

    var mediaExt = (data['media_extended'] as List<dynamic>? ?? [])
        .whereType<Map<String, dynamic>>()
        .toList();
    final clip = RegExp(r'/status(?:es)?/\d+/video/(\d+)(?:/|$)')
        .firstMatch(Uri.parse(resolved).path);
    if (clip != null) {
      // X uses /video/N for the Nth media item, which may follow photos.
      final index = int.tryParse(clip[1]!) ?? 0;
      if (index < 1 || index > mediaExt.length || mediaExt[index - 1]['url'] == null) {
        throw Exception('无法确认指定视频，请检查原链接或重新选择');
      }
      final chosen = mediaExt[index - 1];
      final kind = chosen['type']?.toString().toLowerCase() ?? '';
      if (kind != 'video' && kind != 'gif') {
        throw Exception('这条链接指向的不是视频');
      }
      mediaExt = [chosen];
    }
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
          memberId: sha256.convert(utf8.encode(Uri.parse(murl).path)).toString(),
          label: '$q ${type == 'gif' ? 'GIF MP4' : '高清 MP4'}',
          format: 'mp4',
          quality: q,
          width: w,
          height: h,
          isAudioOnly: false,
          downloadUrl: murl,
        ));
        cover ??= thumb;
      } else if ((type == 'image' || type == 'photo') && murl.startsWith('http')) {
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
      platformLabel: 'X / Twitter · 手机直连',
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
      extractorEngine: 'offline_dart_x_dual',
      directHeaders: const {'Referer': 'https://x.com/', 'User-Agent': _mobileUa},
    );
  }

  static String? _extractDouyinAwemeId(String url) {
    final m = RegExp(r'/(?:video|note|slides)/(\d{10,25})').firstMatch(Uri.parse(url).path);
    if (m != null) return m.group(1);
    final uri = Uri.tryParse(url);
    if (uri != null) {
      for (final k in const ['modal_id', 'aweme_id', 'vid']) {
        final v = uri.queryParameters[k];
        if (v != null && RegExp(r'^\d+$').hasMatch(v)) return v;
      }
    }
    return null;
  }

  static Iterable<(String, Map<String, dynamic>)> _detailNodes(
      dynamic node, [String key = '', int depth = 0]) sync* {
    if (depth > 14) return;
    if (node is Map<String, dynamic>) {
      yield (key, node);
      for (final entry in node.entries) {
        if (entry.value is! Map && entry.value is! List) continue;
        final name = entry.key.toLowerCase();
        if (const ['recommend', 'related', 'suggest', 'feed'].any(name.startsWith)) continue;
        yield* _detailNodes(entry.value, entry.key, depth + 1);
      }
    } else if (node is List) {
      for (final child in node) {
        yield* _detailNodes(child, key, depth + 1);
      }
    }
  }

  static Map<String, dynamic>? _parseDouyinItem(String html, String? target) {
    final router = _extractBalancedJson(html, 'window._ROUTER_DATA');
    final item = _findDouyinAwemeItem(router, target);
    if (item != null) return item;
    final render = RegExp(r'<script[^>]*id="RENDER_DATA"[^>]*>(.*?)</script>', dotAll: true)
        .firstMatch(html);
    if (render == null) return null;
    try {
      final raw = Uri.decodeComponent(render.group(1)!.trim());
      return _findDouyinAwemeItem(_decodePageState(raw), target);
    } on FormatException {
      return null;
    }
  }

  static Map<String, dynamic>? _findDouyinAwemeItem(dynamic root, String? target) {
    Map<String, dynamic>? match;
    for (final (key, item) in _detailNodes(root)) {
      final id = (item['aweme_id'] ?? item['awemeId'])?.toString();
      if (target != null && id != target) continue;
      if (target == null && !const ['', 'item_list', 'aweme_detail', 'awemeDetail', 'detail'].contains(key)) continue;
      if (id == null && !item.containsKey('desc')) continue;
      final video = item['video'] ?? <String, dynamic>{};
      if (video is! Map<String, dynamic>) continue;
      final addr = video['play_addr'] ?? video['playAddr'];
      final urls = addr is List
          ? [for (final value in addr) value is Map ? value['src'] : value]
          : addr is Map ? addr['url_list'] ?? addr['urlList'] : null;
      final uri = addr is Map ? addr['uri'] : null;
      final images = [
        for (final image in (item['images'] as List? ?? []).whereType<Map<String, dynamic>>())
          {...image, 'url_list': image['url_list'] ?? image['urlList']},
      ];
      bool playable(dynamic list) => list is List && list.any((u) =>
          u is String && (u.startsWith('https://') || u.startsWith('http://')));
      if (!playable(urls) && !images.any((im) => playable(im['url_list'])) &&
          !(uri is String && uri.trim().isNotEmpty && !uri.startsWith('http'))) {
        continue;
      }
      if (match != null) return null;
      match = {
        ...item, 'aweme_id': id, 'images': images,
        'video': {...video, 'play_addr': {'url_list': urls, 'uri': uri}},
      };
      if (target != null) return match;
    }
    return match;
  }

  static const _dyFilterReasonLabels = <String, String>{
    'music_deleted_video': '原声音乐已下架',
    'delete': '作者已删除',
    'item_deleted': '作品已删除',
    'private': '作者已设为私密',
    'self_see': '仅作者自己可见',
    'friend_see': '仅好友可见',
    'audit': '作品审核中',
    'review': '作品审核中',
    'forbidden': '作品受限无法查看',
    'status_deleted': '作品已删除',
  };

  static String? _extractDouyinFilterReason(String html, String? target) {
    final state = _extractBalancedJson(html, 'window._ROUTER_DATA');
    if (state == null) return null;
    for (final (_, node) in _detailNodes(state)) {
      final flist = node['filter_list'];
      if (flist is! List || flist.isEmpty) continue;
      final itemList = node['item_list'];
      if (itemList is List && itemList.isNotEmpty) continue;
      for (final entry in flist.whereType<Map<String, dynamic>>()) {
        final aid = (entry['aweme_id'] ?? entry['awemeId'] ?? '').toString();
        if (target != null && aid.isNotEmpty && aid != target) continue;
        final detail = (entry['detail_msg'] ?? entry['notice'] ?? '').toString().trim();
        final rawReason = (entry['filter_reason'] ?? '').toString().trim();
        if (detail.isNotEmpty) return detail;
        if (rawReason.isNotEmpty) {
          return _dyFilterReasonLabels[rawReason.toLowerCase()] ?? rawReason;
        }
      }
    }
    return null;
  }

  static Future<ExtractedMedia> _extractDouyinOffline(
    String url, {
    String? cookie,
  }) async {
    final hdrs = <String, String>{
      'User-Agent': _mobileUa,
      'Accept-Language': 'zh-CN,zh;q=0.9',
      if (cookie != null && cookie.trim().isNotEmpty) 'Cookie': cookie.trim(),
    };

    var awemeId = _extractDouyinAwemeId(url);
    var effectiveResolved = url;
    Map<String, dynamic>? item;
    var lastCode = 200;
    Object? lastError;
    var sawCaptcha = false;
    String? filterReason;

    try {
      final (resolved, html, initialCode) = await _fetchHtmlFollowRedirects(
        url,
        headers: hdrs,
        allowedCookieDomains: const ['douyin.com', 'iesdouyin.com'],
      );
      effectiveResolved = resolved;
      lastCode = initialCode;
      awemeId ??= _extractDouyinAwemeId(resolved);
      sawCaptcha = html.contains('验证码') || html.toLowerCase().contains('captcha');
      if (initialCode < 400) {
        item = _parseDouyinItem(html, awemeId);
        filterReason ??= _extractDouyinFilterReason(html, awemeId);
      }
    } catch (e) {
      if (awemeId == null) rethrow;
      lastError = e;
    }

    // Key Douyin real-device fallback: iesdouyin mobile share endpoints bypass www.douyin.com desktop WAF
    if (item == null && awemeId != null) {
      for (final kind in const ['video', 'note']) {
        final shareUrl = 'https://www.iesdouyin.com/share/$kind/$awemeId/';
        if (effectiveResolved == shareUrl) continue;
        try {
          final (_, shareHtml, code) = await _fetchHtmlFollowRedirects(
            shareUrl,
            headers: hdrs,
            allowedCookieDomains: const ['douyin.com', 'iesdouyin.com'],
          );
          lastCode = code;
          lastError = null;
          if (code < 400) {
            item = _parseDouyinItem(shareHtml, awemeId);
            if (item != null) {
              effectiveResolved = shareUrl;
              break;
            }
            final reason = _extractDouyinFilterReason(shareHtml, awemeId);
            if (reason != null) {
              filterReason = reason;
            } else if (shareHtml.contains('验证码') ||
                shareHtml.toLowerCase().contains('captcha')) {
              sawCaptcha = true;
            }
          }
        } catch (e) {
          lastError = e;
        }
      }
    }

    if (item == null) {
      if (filterReason != null) {
        throw _OfflineFailure(
          '抖音作品不存在或已下架（$filterReason）',
          resolvedUrl: effectiveResolved,
        );
      }
      if (!sawCaptcha && lastCode < 400 && lastError != null) {
        throw lastError;
      }
      throw _OfflineFailure(
        sawCaptcha
            ? '抖音页面触发了验证'
            : (lastCode >= 400 ? 'HTTP $lastCode' : '未能从抖音页面解析到作品内容'),
        statusCode: lastCode >= 400 ? lastCode : null,
        resolvedUrl: effectiveResolved,
        htmlHint: sawCaptcha ? 'captcha' : null,
      );
    }

    final finalId = (item['aweme_id'] ?? awemeId ?? 'dy').toString();
    final desc = (item['desc'] ?? '').toString().trim();
    final title = desc.isNotEmpty ? desc : '抖音无水印作品_$finalId';
    final authorMap = item['author'] as Map<String, dynamic>? ?? {};
    final author = (authorMap['nickname'] ?? '抖音创作者').toString();

    final variants = <MediaVariant>[];
    final gallery = <GalleryItem>[];
    String? cover;
    double? durationSec;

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
          String? liveVideo;
          final imgVid = img['video'] as Map<String, dynamic>?;
          final liveUrls = ((imgVid?['play_addr'] as Map<String, dynamic>?)?['url_list']
                  as List<dynamic>? ??
              [])
              .map((e) => e.toString())
              .where((u) => u.startsWith('http'))
              .toList();
          if (liveUrls.isNotEmpty) {
            liveVideo = liveUrls.first
                .replaceAll('/playwm/', '/play/')
                .replaceAll('watermark=1', 'watermark=0');
          }
          gallery.add(GalleryItem(
            index: i,
            previewUrl: urls.first,
            downloadUrl: urls.last,
            liveVideoUrl: liveVideo,
          ));
          cover ??= urls.first;
        }
      }
    }

    final video = item['video'] as Map<String, dynamic>?;
    if (video != null && gallery.isEmpty) {
      if (video['duration'] is num && (video['duration'] as num) > 0) {
        durationSec = (video['duration'] as num).toDouble() / 1000.0;
      }
      final playAddr = video['play_addr'] as Map<String, dynamic>? ?? {};
      final uriKey = playAddr['uri']?.toString();
      final urls = (playAddr['url_list'] as List<dynamic>? ?? [])
          .map((e) => e.toString())
          .where((u) => u.startsWith('http'))
          .toList();
      final h = video['height'] is int ? video['height'] as int : null;
      final w = video['width'] is int ? video['width'] as int : null;
      final q = h != null ? '${h}p' : '1080p';

      if (urls.isNotEmpty) {
        final cleanUrl = urls.first
            .replaceAll('/playwm/', '/play/')
            .replaceAll('watermark=1', 'watermark=0');
        variants.add(MediaVariant(
          id: 'off_dy_1',
          label: '$q 无水印 MP4',
          format: 'mp4',
          quality: q,
          width: w,
          height: h,
          isAudioOnly: false,
          downloadUrl: cleanUrl,
        ));
      }
      if (uriKey != null && uriKey.isNotEmpty && !uriKey.startsWith('http')) {
        variants.add(MediaVariant(
          id: 'off_dy_src',
          label: '原画直链 ($q)',
          format: 'mp4',
          quality: q,
          width: w,
          height: h,
          isAudioOnly: false,
          downloadUrl:
              'https://aweme.snssdk.com/aweme/v1/play/?video_id=$uriKey&ratio=1080p&line=0',
        ));
      }
      final coverMap = (video['cover'] ?? video['origin_cover']) as Map<String, dynamic>? ?? {};
      final cList = coverMap['url_list'] as List<dynamic>? ?? [];
      if (cList.isNotEmpty) cover = cList.first.toString();
    }

    // Original BGM MP3 if available
    final music = item['music'] as Map<String, dynamic>?;
    final musicUrls = ((music?['play_url'] as Map<String, dynamic>?)?['url_list']
            as List<dynamic>? ??
        [])
        .map((e) => e.toString())
        .where((u) => u.startsWith('http'))
        .toList();
    if (musicUrls.isNotEmpty) {
      variants.add(MediaVariant(
        id: 'off_dy_bgm',
        label: '原声 BGM (MP3)',
        format: 'mp3',
        quality: 'MP3',
        isAudioOnly: true,
        downloadUrl: musicUrls.first,
      ));
    }

    if (variants.isEmpty && gallery.isEmpty) {
      throw Exception('未能提取到抖音无水印媒体直链');
    }

    return ExtractedMedia(
      taskId: 'off_dy_$finalId',
      platform: 'douyin',
      platformLabel: '抖音 · 手机直连',
      sourceUrl: url,
      resolvedUrl: effectiveResolved,
      title: title,
      author: author,
      coverUrl: cover,
      durationSeconds: durationSec,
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

  static String? _xhsNoteId(Uri uri) {
    final path = RegExp(r'^/(?:explore|discovery/item|item|user/profile/[^/]+)/([^/]+)/?$')
        .firstMatch(uri.path);
    return path?.group(1) ?? uri.queryParameters['noteId'] ?? uri.queryParameters['note_id'];
  }

  static String? _xhsStreamUrl(Map<String, dynamic> stream) {
    final master = _normHttps(stream['masterUrl']?.toString());
    if (master != null) return master;
    for (final backup in stream['backupUrls'] as List? ?? []) {
      final url = _normHttps(backup?.toString());
      if (url != null) return url;
    }
    return null;
  }

  static String? _xhsImageUrl(Map<String, dynamic> image) {
    final infos = image['infoList'] as List? ?? [];
    for (final scene in const ['WB_DFT', 'WB_PRV']) {
      for (final info in infos.whereType<Map>()) {
        if (info['imageScene'] != scene) continue;
        final url = _normHttps(info['url']?.toString());
        if (url != null) return url;
      }
    }
    for (final key in const ['urlDefault', 'url', 'urlPre', 'original']) {
      final url = _normHttps(image[key]?.toString());
      if (url != null) return url;
    }
    return null;
  }

  static Map<String, dynamic>? _findXhsNote(dynamic state, String? target) {
    final matches = <String, Map<String, dynamic>>{};
    void consider(dynamic note, [String? mapId]) {
      if (note is! Map<String, dynamic>) return;
      final id = (note['noteId'] ?? note['note_id'] ?? mapId)?.toString();
      if (id == null || id.isEmpty || (target != null && id != target)) return;
      final video = note['video'] as Map?;
      final streams = (video?['media'] as Map?)?['stream'] as Map?;
      final origin = (video?['consumer'] as Map?)?['originVideoKey'];
      final hasVideo = (origin is String && origin.trim().isNotEmpty) ||
          const ['h264', 'h265', 'av1'].any((codec) =>
              (streams?[codec] as List? ?? []).whereType<Map<String, dynamic>>()
                  .any((s) => _xhsStreamUrl(s) != null));
      if (!hasVideo && (note['type'] == 'video' ||
          !(note['imageList'] as List? ?? []).whereType<Map<String, dynamic>>()
              .any((image) => _xhsImageUrl(image) != null))) {
        return;
      }
      matches.putIfAbsent(id, () => {...note, 'noteId': id});
    }

    for (final (key, node) in _detailNodes(state)) {
      final entries = node['noteDetailMap'];
      if (entries is Map<String, dynamic>) {
        for (final entry in entries.entries) {
          if (entry.value is Map) consider(entry.value['note'], entry.key);
        }
      }
      if (const ['', 'note', 'noteData', 'noteDetail'].contains(key)) consider(node);
    }
    return matches.length == 1 ? matches.values.single : null;
  }

  static String? _normHttps(String? raw) {
    if (raw == null) return null;
    var u = raw.trim();
    if (u.startsWith('//')) u = 'https:$u';
    if (u.startsWith('http://')) u = 'https://${u.substring(7)}';
    return u.startsWith('https://') ? u : null;
  }

  static Map<String, dynamic> _parseXhsMediaV2(Map<String, dynamic>? video) {
    final raw = video?['mediaV2'];
    if (raw is Map<String, dynamic>) return raw;
    if (raw is String && raw.trim().startsWith('{')) {
      try {
        final decoded = jsonDecode(raw);
        if (decoded is Map<String, dynamic>) return decoded;
      } catch (_) {}
    }
    return const {};
  }

  static Future<ExtractedMedia> _extractXhsOffline(
    String url, {
    String? cookie,
  }) async {
    final profiles = <Map<String, String>>[
      {
        'User-Agent': _mobileUa,
        'Referer': 'https://app.xhs.cn/',
        'Accept-Language': 'zh-CN,zh;q=0.9',
        if (cookie != null && cookie.trim().isNotEmpty) 'Cookie': cookie.trim(),
      },
      {
        'User-Agent': _desktopUa,
        'Referer': 'https://www.xiaohongshu.com/',
        'Accept-Language': 'zh-CN,zh;q=0.9',
        if (cookie != null && cookie.trim().isNotEmpty) 'Cookie': cookie.trim(),
      },
    ];

    Map<String, dynamic>? note;
    String resolved = url;
    _OfflineFailure? lastFailure;
    void recordFailure(_OfflineFailure f) {
      final prev = lastFailure;
      if (prev == null ||
          f.htmlHint != null ||
          f.statusCode != null ||
          (prev.htmlHint == null && prev.statusCode == null)) {
        lastFailure = f;
      }
    }

    for (final hdrs in profiles) {
      final (candUrl, html, statusCode) = await _fetchHtmlFollowRedirects(
        url,
        headers: hdrs,
        allowedCookieDomains: const ['xiaohongshu.com', 'rednote.com'],
      );
      resolved = candUrl;
      if (statusCode >= 400) {
        recordFailure(_OfflineFailure(
          'HTTP $statusCode',
          statusCode: statusCode,
          resolvedUrl: candUrl,
        ));
        continue;
      }
      final page = Uri.parse(candUrl);
      // Profile and login pages may include unrelated recommendations in state.
      // Only a single note may be selected from a direct download request.
      if (RegExp(r'^/user/profile/[^/]+/?$').hasMatch(page.path) &&
          !const ['note_id', 'noteId'].any((k) =>
              page.queryParameters[k]?.isNotEmpty == true)) {
        throw _OfflineFailure('小红书用户主页', resolvedUrl: candUrl, htmlHint: 'profile');
      }
      if (page.path == '/404' || page.path.startsWith('/404/')) {
        recordFailure(_OfflineFailure('小红书返回了错误页', resolvedUrl: candUrl, htmlHint: 'error_page'));
        continue;
      }
      if (RegExp(r'^/(?:website-login/)?login/?$').hasMatch(page.path)) {
        final sentLogin = page.scheme == 'https' && page.port == 443 &&
            _matchesDomain(page.host, const ['xiaohongshu.com', 'rednote.com']) &&
            (cookie?.trim().isNotEmpty ?? false);
        recordFailure(_OfflineFailure('小红书需要登录', resolvedUrl: candUrl,
            htmlHint: sentLogin ? 'auth_rejected' : 'login'));
        continue;
      }
      if (page.path == '/website-login/captcha' || page.path == '/website-login/error') {
        recordFailure(_OfflineFailure('小红书触发了验证', resolvedUrl: candUrl, htmlHint: 'captcha'));
        continue;
      }
      final state = _extractBalancedJson(html, 'window.__INITIAL_STATE__');
      final found = _findXhsNote(state, _xhsNoteId(Uri.parse(url)) ?? _xhsNoteId(page));
      if (found != null) {
        note = found;
        break;
      }
      final captcha = html.contains('安全验证') || html.contains('完成验证') ||
          html.toLowerCase().contains('captcha');
      final login = html.contains('登录探索更多') || html.contains('登录后查看') ||
          html.contains('请先登录');
      recordFailure(_OfflineFailure(
        '小红书页面中未找到笔记内容',
        resolvedUrl: candUrl,
        htmlHint: captcha ? 'captcha' : login ? 'login' : null,
      ));
    }

    if (note == null) {
      throw lastFailure ?? _OfflineFailure('小红书页面中未找到笔记内容', resolvedUrl: resolved);
    }

    final noteId = (note['noteId'] ?? note['note_id'] ?? 'xhs').toString();
    final rawTitle = (note['title'] ?? '').toString().trim();
    final rawDesc = (note['desc'] ?? '').toString().trim();
    final title = rawTitle.isNotEmpty
        ? rawTitle
        : (rawDesc.isNotEmpty ? rawDesc : '小红书无水印作品_$noteId');
    final user = note['user'] as Map<String, dynamic>? ?? {};
    final author = (user['nickname'] ?? user['nickName'] ?? '小红书作者').toString();

    final variants = <MediaVariant>[];
    final subtitles = <SubtitleTrack>[];
    final gallery = <GalleryItem>[];
    String? cover;
    double? durationSec;

    final video = note['video'] as Map<String, dynamic>?;
    final mediaV2 = _parseXhsMediaV2(video);
    final v2Video = mediaV2['video'] as Map<String, dynamic>? ?? const {};
    final v2Opaque = v2Video['opaque1'] as Map<String, dynamic>? ?? const {};

    // Extract native SRT subtitles from mediaV2
    final subsMap = v2Video['subtitles'];
    if (subsMap is Map<String, dynamic>) {
      final seenSubLang = <String>{};
      final keys = [
        ...subsMap.keys.where((k) => k != 'source'),
        if (subsMap.containsKey('source')) 'source',
      ];
      for (final k in keys) {
        final list = subsMap[k];
        if (list is! List) continue;
        for (final item in list.whereType<Map<String, dynamic>>()) {
          final sUrl = _normHttps(item['url']?.toString());
          if (sUrl == null) continue;
          final lang = (item['language'] ?? k).toString().trim();
          final normLang = lang.toLowerCase();
          if (!seenSubLang.add(normLang)) continue;
          final ext = sUrl.toLowerCase().contains('.vtt') ? 'vtt' : 'srt';
          final label = switch (normLang) {
            'zh-cn' || 'zh-hans' => '简体中文 ($lang)',
            'zh-tw' || 'zh-hk' => '繁體中文 ($lang)',
            'en-us' || 'en' => 'English ($lang)',
            _ => lang,
          };
          subtitles.add(SubtitleTrack(
            lang: lang,
            label: label,
            ext: ext,
            isAuto: k == 'source' || item['type'] == 1,
            downloadUrl: sUrl,
          ));
          break;
        }
      }
    }

    final rawStreams = <Map<String, dynamic>>[];
    final streamMap =
        ((video?['media'] as Map<String, dynamic>?)?['stream'] as Map<String, dynamic>?) ??
            {};
    for (final codec in const ['h264', 'h265', 'av1']) {
      final list = streamMap[codec] as List<dynamic>? ?? [];
      for (final s in list.whereType<Map<String, dynamic>>()) {
        final mUrl = _xhsStreamUrl(s);
        if (mUrl != null) {
          rawStreams.add({
            'codec': codec,
            'url': mUrl,
            'width': s['width'] is int ? s['width'] as int : null,
            'height': s['height'] is int ? s['height'] as int : null,
            'bitrate': s['avgBitrate'] is num ? (s['avgBitrate'] as num).toInt() : 0,
            'size': s['size'] is int ? s['size'] as int : null,
            'duration': s['duration'],
          });
        }
      }
    }
    rawStreams.sort((a, b) {
      final hCmp = ((b['height'] as int?) ?? 0).compareTo((a['height'] as int?) ?? 0);
      if (hCmp != 0) return hCmp;
      return ((b['bitrate'] as int?) ?? 0).compareTo((a['bitrate'] as int?) ?? 0);
    });

    final seenUrls = <String>{};
    for (final s in rawStreams) {
      final mUrl = s['url'] as String;
      if (!seenUrls.add(mUrl)) continue;
      final h = s['height'] as int?;
      final w = s['width'] as int?;
      final codec = s['codec'] as String;
      final q = h != null ? '${h}p' : 'HD';
      if (durationSec == null && s['duration'] is num && (s['duration'] as num) > 0) {
        final rawD = (s['duration'] as num).toDouble();
        durationSec = rawD > 600 ? rawD / 1000.0 : rawD;
      }
      variants.add(MediaVariant(
        id: 'off_xhs_${variants.length + 1}',
        label: '$q 无水印 MP4${codec == 'h265' ? ' (HEVC)' : ''}',
        format: 'mp4',
        quality: q,
        width: w,
        height: h,
        filesize: s['size'] as int?,
        vcodec: codec,
        isAudioOnly: false,
        downloadUrl: mUrl,
      ));
    }

    // Prioritize original lossless-reencode originVideoKey stream when available
    final origin = (video?['consumer'] as Map?)?['originVideoKey'];
    if (origin is String && origin.trim().isNotEmpty) {
      final key = origin.trim().replaceFirst(RegExp(r'^/+'), '');
      final origUrl = 'https://sns-video-bd.xhscdn.com/$key';
      if (seenUrls.add(origUrl)) {
        final ow = v2Video['width'] is int ? v2Video['width'] as int : null;
        final oh = v2Video['height'] is int ? v2Video['height'] as int : null;
        final rawSz = int.tryParse((v2Opaque['raw_size_byte'] ?? '').toString());
        final shortEdge = (ow != null && oh != null) ? (ow < oh ? ow : oh) : (oh ?? ow);
        final origLabel = shortEdge != null && shortEdge >= 2160
            ? '4K 原画无水印 MP4 (Origin)'
            : (shortEdge != null ? '${shortEdge}p 原画无水印 MP4 (Origin)' : '原画无水印 MP4 (Origin)');
        variants.insert(0, MediaVariant(
          id: 'off_xhs_origin',
          label: origLabel,
          format: 'mp4',
          quality: 'Original',
          width: ow,
          height: oh,
          filesize: rawSz != null && rawSz > 0 ? rawSz : null,
          isAudioOnly: false,
          downloadUrl: origUrl,
        ));
      }
    }

    final imgList = note['imageList'] as List<dynamic>? ?? [];
    var idx = 0;
    for (final im in imgList.whereType<Map<String, dynamic>>()) {
      final picked = _xhsImageUrl(im);
      String? liveUrl;
      final imStream = im['stream'] as Map<String, dynamic>? ?? {};
      for (final codec in const ['h264', 'h265']) {
        final sList = imStream[codec] as List<dynamic>? ?? [];
        for (final s in sList.whereType<Map<String, dynamic>>()) {
          liveUrl = _normHttps(s['masterUrl']?.toString());
          if (liveUrl != null) break;
        }
        if (liveUrl != null) break;
      }

      if (picked != null) {
        idx++;
        if (variants.isEmpty) {
          gallery.add(GalleryItem(
            index: idx,
            previewUrl: picked,
            downloadUrl: picked,
            liveVideoUrl: liveUrl,
          ));
        }
        cover ??= picked;
      }
    }

    if (variants.isEmpty && gallery.isEmpty) {
      throw Exception('未提取到小红书无水印资源');
    }

    return ExtractedMedia(
      taskId: 'off_xhs_$noteId',
      platform: 'xiaohongshu',
      platformLabel: '小红书 · 手机直连',
      sourceUrl: url,
      resolvedUrl: resolved,
      title: title.length > 80 ? title.substring(0, 80) : title,
      author: author,
      coverUrl: cover,
      durationSeconds: durationSec,
      mediaKind: variants.isNotEmpty ? 'video' : 'gallery',
      variants: variants,
      subtitles: subtitles,
      gallery: gallery,
      extractorEngine: 'offline_dart_xhs',
      directHeaders: const {
        'User-Agent': _desktopUa,
        'Referer': 'https://www.xiaohongshu.com/',
      },
    );
  }

  static String _unescapeWeixin(String raw) {
    var text = raw.trim().replaceAllMapped(
      RegExp(r'\\x([0-9a-fA-F]{2})'),
      (m) => String.fromCharCode(int.parse(m.group(1)!, radix: 16)),
    );
    text = text
        .replaceAll(r'\/', '/')
        .replaceAll('&amp;', '&')
        .replaceAll('&amp;', '&')
        .replaceAll('&quot;', '"')
        .replaceAll('&#39;', "'")
        .replaceAll('&lt;', '<')
        .replaceAll('&gt;', '>');
    return text.trim();
  }

  static Future<ExtractedMedia> _extractWeixinOffline(
    String url, {
    String? cookie,
  }) async {
    final uri = Uri.parse(url);
    final host = uri.host.toLowerCase();
    final isChannels = _matchesDomain(host, const ['channels.weixin.qq.com', 'finder.video.qq.com']) ||
        (host.endsWith('weixin.qq.com') &&
            (uri.path.contains('/finder/') || uri.path.contains('/channels/') || uri.path.contains('/web/pages/feed')));
    if (isChannels) {
      throw _OfflineFailure(
        '微信视频号受微信端到端加密流保护，无法通过公开链接匿名下载',
        resolvedUrl: url,
        htmlHint: 'channels_unsupported',
      );
    }

    final hdrs = <String, String>{
      'User-Agent': _desktopUa,
      'Referer': 'https://mp.weixin.qq.com/',
      'Accept-Language': 'zh-CN,zh;q=0.9',
      if (cookie != null && cookie.trim().isNotEmpty) 'Cookie': cookie.trim(),
    };
    final (resolved, html, statusCode) = await _fetchHtmlFollowRedirects(
      url,
      headers: hdrs,
      allowedCookieDomains: const ['mp.weixin.qq.com', 'weixin.qq.com'],
    );
    if (statusCode >= 400) {
      throw _OfflineFailure('HTTP $statusCode', statusCode: statusCode, resolvedUrl: resolved);
    }
    if (html.contains('wappoc_appmsgcaptcha') ||
        html.contains('环境异常') ||
        html.contains('完成验证后即可继续访问')) {
      throw _OfflineFailure('微信公众号触发了环境验证，暂时无法解析', resolvedUrl: resolved, htmlHint: 'captcha');
    }
    if (html.contains('该内容已被发布者删除') ||
        html.contains('此内容因违规无法查看') ||
        html.contains('内容已被作者删除')) {
      throw _OfflineFailure('微信公众号文章已被删除或无法查看', resolvedUrl: resolved, statusCode: 404);
    }

    String extractVar(String name) {
      final m = RegExp('\\bvar\\s+$name\\s*=\\s*(?:JsDecode\\(\\s*)?["\']([^"\']+)["\']').firstMatch(html);
      return m != null ? _unescapeWeixin(m.group(1)!) : '';
    }

    String extractMeta(String prop) {
      final m = RegExp('<meta[^>]+property=["\']$prop["\'][^>]+content=["\']([^"\']*)["\']', caseSensitive: false)
          .firstMatch(html);
      return m != null ? _unescapeWeixin(m.group(1)!) : '';
    }

    final resUri = Uri.parse(resolved);
    final biz = resUri.queryParameters['__biz'] ?? extractVar('biz');
    final mid = resUri.queryParameters['mid'] ?? resUri.queryParameters['appmsgid'] ?? extractVar('mid');
    final idx = resUri.queryParameters['idx'] ?? (extractVar('idx').isNotEmpty ? extractVar('idx') : '1');
    var title = extractVar('msg_title');
    if (title.isEmpty) title = extractMeta('og:title');
    if (title.isEmpty) title = '微信公众号视频';
    var author = extractVar('nickname');
    if (author.isEmpty) author = extractVar('profile_nickname');
    if (author.isEmpty) author = '微信公众号';
    var cover = _normHttps(_unescapeWeixin(extractVar('msg_cdn_url')));
    cover ??= _normHttps(_unescapeWeixin(extractMeta('og:image')));

    final vids = <String>{};
    final qVid = resUri.queryParameters['vid'];
    if (qVid != null && qVid.startsWith('wxv_')) vids.add(qVid);
    for (final m in RegExp(r'\bwxv_\d{12,24}\b').allMatches(html)) {
      vids.add(m.group(0)!);
    }

    final variants = <MediaVariant>[];
    final seenUrls = <String>{};
    double? durationSec;
    var vidOrder = 0;

    // 1. Query official mp/videoplayer play URL for each wxv_ video ID
    for (final vid in vids.take(10)) {
      vidOrder++;
      final apiUri = Uri.https('mp.weixin.qq.com', '/mp/videoplayer', {
        'action': 'get_mp_video_play_url',
        'preview': '0',
        'vid': vid,
        if (biz.isNotEmpty) '__biz': biz,
        if (mid.isNotEmpty) 'mid': mid,
        if (idx.isNotEmpty) 'idx': idx,
      });
      try {
        final resp = await _platformApi(
          apiUri,
          headers: hdrs,
        );
        if (resp.statusCode >= 400) continue;
        final data = jsonDecode(resp.body);
        if (data is! Map<String, dynamic>) continue;
        final urlInfos = (data['url_info'] as List? ?? []).whereType<Map<String, dynamic>>().toList();
        urlInfos.sort((a, b) {
          final ah = (a['height'] is num) ? (a['height'] as num).toInt() : 0;
          final bh = (b['height'] is num) ? (b['height'] as num).toInt() : 0;
          return bh.compareTo(ah);
        });
        for (final info in urlInfos) {
          final vUrl = _normHttps(_unescapeWeixin((info['url'] ?? '').toString()));
          if (vUrl == null || !seenUrls.add(vUrl)) continue;
          final w = info['width'] is num ? (info['width'] as num).toInt() : null;
          final h = info['height'] is num ? (info['height'] as num).toInt() : null;
          final sz = info['filesize'] is num ? (info['filesize'] as num).toInt() : null;
          final durMs = info['duration_ms'] is num ? (info['duration_ms'] as num).toDouble() : null;
          if (durationSec == null && durMs != null && durMs > 0) {
            durationSec = durMs / 1000.0;
          }
          final shortEdge = (w != null && h != null) ? (w < h ? w : h) : (h ?? w);
          final q = shortEdge != null ? '${shortEdge}p' : 'HD';
          final wording = (info['video_quality_wording'] ?? '').toString().trim();
          final prefix = vids.length > 1 ? '视频 $vidOrder · ' : '';
          variants.add(MediaVariant(
            id: 'off_wx_${variants.length + 1}',
            label: '$prefix$q MP4${wording.isNotEmpty ? ' ($wording)' : ''}',
            format: 'mp4',
            quality: q,
            width: w,
            height: h,
            filesize: sz,
            isAudioOnly: false,
            downloadUrl: vUrl,
          ));
        }
      } catch (_) {}
    }

    // 2. Direct SSR mpvideo.qpic.cn fallback if API returned nothing
    if (variants.isEmpty) {
      for (final m in RegExp(r'https?:(?:/|\\/)*(?:/|\\/)mpvideo\.qpic\.cn[^"\x27<>\s)]+', caseSensitive: false)
          .allMatches(html)) {
        final vUrl = _normHttps(_unescapeWeixin(m.group(0)!));
        if (vUrl == null || !seenUrls.add(vUrl)) continue;
        variants.add(MediaVariant(
          id: 'off_wx_ssr_${variants.length + 1}',
          label: '公众号视频 MP4 #${variants.length + 1}',
          format: 'mp4',
          quality: 'HD',
          isAudioOnly: false,
          downloadUrl: vUrl,
        ));
      }
    }

    // 3. Embedded WeChat article audio (<mpvoice>)
    for (final m in RegExp(r'<mpvoice\b([^>]*)>', caseSensitive: false).allMatches(html)) {
      final attrs = m.group(1) ?? '';
      final idM = RegExp(r'voice_encode_fileid\s*=\s*["\x27]([A-Za-z0-9_\-=+/]+)["\x27]').firstMatch(attrs);
      if (idM == null) continue;
      final voiceUrl = 'https://res.wx.qq.com/voice/getvoice?mediaid=${idM.group(1)!}';
      if (!seenUrls.add(voiceUrl)) continue;
      final nameM = RegExp(r'name\s*=\s*["\x27]([^"\x27]+)["\x27]').firstMatch(attrs);
      final name = nameM != null ? _unescapeWeixin(nameM.group(1)!) : '公众号语音';
      variants.add(MediaVariant(
        id: 'off_wx_voice_${variants.length + 1}',
        label: '公众号音频 · $name (MP3)',
        format: 'mp3',
        quality: 'Audio',
        isAudioOnly: true,
        downloadUrl: voiceUrl,
      ));
    }

    // 4. High-res article gallery images when no videos found
    final gallery = <GalleryItem>[];
    final hasVideo = variants.any((v) => !v.isAudioOnly);
    final hasFinderCard = const [
      'mp-common-videosnap',
      'data-finder-feed-id',
      'finder_feed_id',
    ].any((marker) => html.contains(marker));

    if (!hasVideo && variants.isEmpty && hasFinderCard) {
      throw _OfflineFailure(
        '该公众号文章仅内嵌了微信视频号卡片，受加密流保护，无法通过文章链接直接下载',
        resolvedUrl: resolved,
        htmlHint: 'channels_unsupported',
      );
    }

    if (!hasVideo) {
      final seenImgs = <String>{};
      var imgIdx = 0;
      for (final m in RegExp(r'<img\b([^>]*)>', caseSensitive: false).allMatches(html)) {
        final attrs = m.group(1) ?? '';
        final uM = RegExp(r'\bdata-src\s*=\s*["\x27]([^"\x27]+)["\x27]', caseSensitive: false).firstMatch(attrs);
        if (uM == null) continue;
        final imgUrl = _normHttps(_unescapeWeixin(uM.group(1)!));
        if (imgUrl == null || !imgUrl.contains('mmbiz.qpic.cn') || !seenImgs.add(imgUrl)) continue;
        final wM = RegExp(r'\bdata-w\s*=\s*["\x27]?(\d+)', caseSensitive: false).firstMatch(attrs);
        if (wM != null && (int.tryParse(wM.group(1)!) ?? 999) < 120) continue;
        imgIdx++;
        gallery.add(GalleryItem(index: imgIdx, previewUrl: imgUrl, downloadUrl: imgUrl));
        cover ??= imgUrl;
      }
    }

    if (variants.isEmpty && gallery.isEmpty) {
      throw _OfflineFailure('该微信公众号文章中未找到可下载的视频、音频或高清配图', resolvedUrl: resolved);
    }

    final mediaKind = hasVideo
        ? 'video'
        : (variants.isNotEmpty && gallery.isEmpty ? 'audio' : 'gallery');
    return ExtractedMedia(
      taskId: 'off_wx_${resolved.hashCode.abs()}',
      platform: 'weixin',
      platformLabel: '微信 / 公众号 · 手机直连',
      sourceUrl: url,
      resolvedUrl: resolved,
      title: title.length > 80 ? title.substring(0, 80) : title,
      author: author,
      coverUrl: cover,
      durationSeconds: durationSec,
      mediaKind: mediaKind,
      variants: variants,
      subtitles: const [],
      gallery: gallery,
      extractorEngine: 'offline_dart_weixin',
      directHeaders: const {
        'User-Agent': _desktopUa,
        'Referer': 'https://mp.weixin.qq.com/',
      },
    );
  }

  static Map<String, dynamic>? _decodePageState(String raw) {
    // Rewrite serialized JS object literals (including `new Set([...])`,
    // `new Map([...])`, `new Date(n)`, `undefined`, `NaN`, `Infinity`) into
    // strict JSON while rejecting arbitrary code calls.
    final tokens = RegExp(
      r'"(?:[^"\\]|\\.)*"'
      r'|new\s+(Set|Map|Date)\s*\((\s*\))?'
      r'|-?\b([A-Za-z_$][\w$]*)\b'
      r'|[()]',
    );
    final out = StringBuffer();
    var ctorDepth = 0;
    var pos = 0;
    for (final match in tokens.allMatches(raw)) {
      out.write(raw.substring(pos, match.start));
      pos = match.end;
      final token = match.group(0)!;
      final ctor = match.group(1);
      final emptyCtor = match.group(2);
      final ident = match.group(3);
      if (token.startsWith('"')) {
        out.write(token);
      } else if (ctor != null) {
        if (emptyCtor != null) {
          out.write(ctor == 'Date' ? 'null' : '[]');
        } else {
          ctorDepth++;
        }
      } else if (token == '(') {
        return null;
      } else if (token == ')') {
        if (ctorDepth <= 0) return null;
        ctorDepth--;
      } else if (ident == 'undefined' || ident == 'NaN' || ident == 'Infinity') {
        out.write('null');
      } else if (token == 'true' || token == 'false' || token == 'null') {
        out.write(token);
      } else {
        return null;
      }
    }
    out.write(raw.substring(pos));
    if (ctorDepth != 0) return null;

    final trailingComma = RegExp(r'"(?:[^"\\]|\\.)*"|,(?=\s*[}\]])');
    final cleaned = out.toString().replaceAllMapped(trailingComma, (m) {
      final t = m.group(0)!;
      return t.startsWith('"') ? t : '';
    });
    try {
      final value = jsonDecode(cleaned);
      return value is Map<String, dynamic> ? value : null;
    } on FormatException {
      return null;
    }
  }

  static Map<String, dynamic>? _extractBalancedJson(String html, String marker) {
    final assignment = RegExp(RegExp.escape(marker) + r'\s*=\s*(?=\{)').firstMatch(html);
    if (assignment == null) return null;
    final start = assignment.end;

    var depth = 0;
    var inStr = false;
    var esc = false;
    for (var pos = start; pos < html.length; pos++) {
      final ch = html[pos];
      if (inStr) {
        if (esc) {
          esc = false;
        } else if (ch == r'\') {
          esc = true;
        } else if (ch == '"') {
          inStr = false;
        }
        continue;
      }
      if (ch == '"') {
        inStr = true;
      } else if (ch == '{') {
        depth++;
      } else if (ch == '}') {
        depth--;
        if (depth == 0) {
          return _decodePageState(html.substring(start, pos + 1));
        }
      }
    }
    return null;
  }

  static bool _isManifestStreamUrl(String url) {
    final uri = Uri.tryParse(url.trim());
    if (uri == null || !const {'http', 'https'}.contains(uri.scheme)) {
      return false;
    }
    final path = uri.path.toLowerCase();
    return path.endsWith('.m3u8') ||
        path.endsWith('.m3u') ||
        path.endsWith('.mpd');
  }

  static String? _ksPhotoId(String url) {
    final uri = Uri.parse(url);
    return RegExp(r'/(?:short-video|photo|fw/photo)/([A-Za-z0-9_-]+)/?$')
        .firstMatch(uri.path)?.group(1) ?? uri.queryParameters['photoId'];
  }

  static (Map<String, dynamic>, String)? _selectKsPhoto(
      Map<String, dynamic> state, String? target) {
    final matches = <Map<String, dynamic>>[];
    final primary = <Map<String, dynamic>>[];
    final authors = <String>[];
    final slots = [
      state, state['photo'], state['photoInfo'],
      for (final parent in const ['page', 'visionVideoDetail', 'photoInfo'])
        if (state[parent] is Map) state[parent]['photo'],
    ];
    for (final (key, node) in _detailNodes(state)) {
      if (key.startsWith('Author:') || key.startsWith('VisionVideoDetailAuthor:') || key == 'author') {
        if (node['name'] is String) authors.add(node['name']);
      }
      final cacheId = key.startsWith('Photo:') || key.startsWith('VisionVideoDetailPhoto:')
          ? key.substring(key.indexOf(':') + 1) : null;
      var publicId = node['photoId']?.toString();
      // Mobile INIT_STATE often stores the internal numeric ID in photoId.
      // Only trust an unambiguous public ID on the same photo.
      final share = node['share_info'];
      if (share is String && share.isNotEmpty) {
        final ids = Uri.tryParse('?$share')?.queryParametersAll['photoId'];
        if (ids != null) {
          if (ids.length != 1 || !RegExp(r'^[A-Za-z0-9_-]+$').hasMatch(ids.single)) continue;
          if (publicId != null && publicId.isNotEmpty &&
              !RegExp(r'^\d+$').hasMatch(publicId) && publicId != ids.single) {
            continue;
          }
          publicId = ids.single;
        }
      }
      final internalId = node['id']?.toString();
      final detail = slots.any((slot) => identical(slot, node)) ||
          key.startsWith('VisionVideoDetailPhoto:');
      if (!detail && cacheId == null && publicId == null &&
          (target == null || internalId != target)) {
        continue;
      }
      if (!const ['photoUrl', 'photoH265Url', 'mainMvUrls', 'manifest', 'videoResource', 'atlas']
          .any(node.containsKey)) {
        continue;
      }
      if (target != null && publicId != null && publicId != target) continue;
      if (target != null && [publicId, cacheId, internalId].contains(target)) {
        matches.add(node);
      } else if (target == null || (detail &&
          !(internalId?.startsWith('3x') ?? false) && !(cacheId?.startsWith('3x') ?? false))) {
        primary.add(node);
      }
    }
    final choices = matches.isEmpty ? primary : matches;
    if (choices.length != 1) return null;
    final photo = choices.single;
    final author = (photo['author'] as Map?)?['name']?.toString() ??
        (authors.length == 1 ? authors.single : '快手创作者');
    return (photo, author);
  }

  static ExtractedMedia? parseKuaishouHtml(
      String html, String sourceUrl, String resolvedUrl) {
    final target = _ksPhotoId(sourceUrl) ?? _ksPhotoId(resolvedUrl);
    (Map<String, dynamic>, String)? selected;
    for (final marker in const ['window.__APOLLO_STATE__', 'window.INIT_STATE', 'window.__INITIAL_STATE__']) {
      final state = _extractBalancedJson(html, marker);
      if (state == null) continue;
      selected = _selectKsPhoto(state, target);
      if (selected != null) break;
    }
    if (selected == null) return null;
    final (photoNode, fallbackAuthor) = selected;
    final photoId = (target ?? photoNode['photoId'] ?? photoNode['id'] ?? 'ks').toString();
    final title = (photoNode['caption'] ?? photoNode['title'] ?? '快手无水印作品').toString();
    final directUser = photoNode['userName']?.toString().trim() ?? '';
    final author = directUser.isNotEmpty ? directUser : fallbackAuthor;

    final variants = <MediaVariant>[];
    final hlsCandidates = <MediaVariant>[];
    final gallery = <GalleryItem>[];
    final seenUrls = <String>{};
    final seenHlsUrls = <String>{};
    var sawManifest = false;

    String? cover = _normHttps(photoNode['coverUrl']?.toString());
    if (cover == null) {
      final coverUrls = photoNode['coverUrls'] as List<dynamic>? ?? const [];
      for (final entry in coverUrls) {
        final raw = entry is Map ? entry['url']?.toString() : entry?.toString();
        final norm = _normHttps(raw);
        if (norm != null) {
          cover = norm;
          break;
        }
      }
    }

    bool acceptDirectVideoUrl(String u) {
      final trimmed = u.trim();
      if (!trimmed.startsWith('http')) return false;
      if (_isManifestStreamUrl(trimmed)) {
        sawManifest = true;
        return false;
      }
      return seenUrls.add(trimmed);
    }

    final manifest = (photoNode['manifest'] ?? photoNode['videoResource']) as Map?;
    final adaptList = (manifest?['adaptationSet'] ??
        (manifest?['h264'] as Map?)?['adaptationSet']) as List? ?? [];
    for (final a in adaptList.whereType<Map<String, dynamic>>()) {
      final reps = a['representation'] as List<dynamic>? ?? [];
      for (final r in reps.whereType<Map<String, dynamic>>()) {
        final candidates = <String>[
          (r['url'] ?? '').toString(),
          for (final b in (r['backupUrl'] as List<dynamic>? ?? const []))
            b.toString(),
        ];
        String? chosen;
        String? chosenHls;
        for (final c in candidates) {
          if (acceptDirectVideoUrl(c)) {
            chosen = c.trim();
            break;
          }
          final t = c.trim();
          final pathLow = (Uri.tryParse(t)?.path ?? '').toLowerCase();
          if (chosenHls == null &&
              t.startsWith('http') &&
              (pathLow.endsWith('.m3u8') || pathLow.endsWith('.m3u'))) {
            chosenHls = t;
          }
        }
        final h = r['height'] is int ? r['height'] as int : null;
        final w = r['width'] is int ? r['width'] as int : null;
        final q = (r['qualityLabel'] ?? (h != null ? '${h}p' : 'HD')).toString();
        if (chosen != null) {
          variants.add(MediaVariant(
            id: 'off_ks_${variants.length + 1}',
            label: '$q 无水印 MP4',
            format: 'mp4',
            quality: q,
            width: w,
            height: h,
            isAudioOnly: false,
            downloadUrl: chosen,
          ));
        } else if (chosenHls != null && seenHlsUrls.add(chosenHls)) {
          hlsCandidates.add(MediaVariant(
            id: 'off_ks_hls_${hlsCandidates.length + 1}',
            label: '$q 无水印 MP4 · 本机 HLS 合流',
            format: 'mp4',
            quality: q,
            width: w,
            height: h,
            isAudioOnly: false,
            downloadUrl: chosenHls,
            isHls: true,
          ));
        }
      }
    }

    final photoHeight = photoNode['height'] is int ? photoNode['height'] as int : null;
    final photoWidth = photoNode['width'] is int ? photoNode['width'] as int : null;
    final defaultQuality = photoHeight != null ? '${photoHeight}p' : 'HD';

    if (variants.isEmpty) {
      for (final key in const ['photoUrl', 'photoH265Url']) {
        final pUrl = (photoNode[key] ?? '').toString();
        if (acceptDirectVideoUrl(pUrl)) {
          variants.add(MediaVariant(
            id: 'off_ks_${variants.length + 1}',
            label: '$defaultQuality 无水印 MP4',
            format: 'mp4',
            quality: defaultQuality,
            width: photoWidth,
            height: photoHeight,
            isAudioOnly: false,
            downloadUrl: pUrl.trim(),
          ));
        }
      }
    }

    if (variants.isEmpty) {
      final mvList = photoNode['mainMvUrls'] as List<dynamic>? ?? [];
      for (final m in mvList.whereType<Map<String, dynamic>>()) {
        final u = (m['url'] ?? '').toString();
        if (acceptDirectVideoUrl(u)) {
          variants.add(MediaVariant(
            id: 'off_ks_${variants.length + 1}',
            label: '$defaultQuality 无水印 MP4',
            format: 'mp4',
            quality: defaultQuality,
            width: photoWidth,
            height: photoHeight,
            isAudioOnly: false,
            downloadUrl: u.trim(),
          ));
          break;
        }
      }
    }

    final atlas = photoNode['atlas'] as Map<String, dynamic>?;
    if (atlas != null) {
      final cdns = (atlas['cdn'] as List<dynamic>? ?? [])
          .map((e) => e.toString())
          .where((s) => s.isNotEmpty)
          .toList();
      final host = cdns.isNotEmpty ? cdns.first : 'tx2.a.kwimgs.com';
      final list = atlas['list'] as List<dynamic>? ?? [];
      var idx = 0;
      for (final rel in list) {
        final p = rel.toString();
        if (p.isEmpty) continue;
        final full = p.startsWith('http')
            ? p
            : 'https://$host${p.startsWith('/') ? '' : '/'}$p';
        idx++;
        gallery.add(GalleryItem(index: idx, previewUrl: full, downloadUrl: full));
        cover ??= full;
      }
    }

    if (variants.isEmpty && gallery.isEmpty) {
      if (supportsNativeMux && hlsCandidates.isNotEmpty) {
        variants.addAll(hlsCandidates);
      } else if (sawManifest) {
        throw Exception('快手该作品仅提供 HLS（.m3u8）流媒体，手机直连不支持合并，请连接服务端下载');
      } else {
        return null;
      }
    }

    return ExtractedMedia(
      taskId: 'off_ks_$photoId',
      platform: 'kuaishou',
      platformLabel: '快手 · 手机直连',
      sourceUrl: sourceUrl,
      resolvedUrl: resolvedUrl,
      title: title.length > 80 ? title.substring(0, 80) : title,
      author: author,
      coverUrl: cover,
      mediaKind: variants.isNotEmpty ? 'video' : 'gallery',
      variants: variants,
      subtitles: const [],
      gallery: gallery,
      extractorEngine: 'offline_dart_kuaishou',
      directHeaders: const {
        'User-Agent': _mobileUa,
        'Referer': 'https://www.kuaishou.com/',
      },
    );
  }

  static Future<ExtractedMedia> _extractKuaishouOffline(
    String url, {
    String? cookie,
  }) async {
    Object? manifestFailure;
    Object? lastError;
    int? lastCode;
    var sawCaptcha = false;
    var missingPost = false;
    for (final ua in const [_desktopUa, _mobileUa]) {
      final hdrs = <String, String>{
        'User-Agent': ua,
        'Accept-Language': 'zh-CN,zh;q=0.9',
        if (cookie != null && cookie.trim().isNotEmpty) 'Cookie': cookie.trim(),
      };
      try {
        final (resolved, html, code) = await _fetchHtmlFollowRedirects(
          url,
          headers: hdrs,
          allowedCookieDomains: const ['kuaishou.com'],
        );
        lastCode = code;
        lastError = null;
        if (html.contains('滑块') || html.toLowerCase().contains('captcha')) {
          sawCaptcha = true;
        }
        if (code < 400) {
          if (RegExp(r'>\s*找不到该作品(?:，为你推荐了热门作品)?\s*<').hasMatch(html)) {
            missingPost = true;
            continue;
          }
          final parsed = parseKuaishouHtml(html, url, resolved);
          if (parsed != null) return parsed;
        }
      } catch (e) {
        if (e.toString().contains('.m3u8')) {
          manifestFailure = e;
        } else {
          lastError = e;
        }
      }
    }
    if (manifestFailure != null) {
      throw manifestFailure;
    }
    if (missingPost && !sawCaptcha) {
      throw _OfflineFailure('快手作品不存在或链接已失效');
    }
    if (lastError is TimeoutException) {
      throw lastError;
    }
    throw _OfflineFailure(
      sawCaptcha
          ? '快手触发了验证，暂时无法解析'
          : (lastCode != null && lastCode >= 400
              ? 'HTTP $lastCode'
              : (lastError != null ? '$lastError' : '未能从快手页面解析到作品内容')),
      statusCode: (lastCode != null && lastCode >= 400) ? lastCode : null,
      htmlHint: sawCaptcha ? 'captcha' : null,
    );
  }

  static Future<ExtractedMedia> _extractWeiboOffline(
    String url, {
    String? cookie,
  }) async {
    var resolved = url;
    final idRe = RegExp(r'(?:detail|status)/(\d+)|weibo\.com/\d+/([A-Za-z0-9]+)');
    var idMatch = idRe.firstMatch(resolved);
    if (idMatch == null) {
      final (fin, _, _) = await _fetchHtmlFollowRedirects(
        url,
        headers: {
          'User-Agent': _mobileUa,
          if (cookie != null && cookie.trim().isNotEmpty) 'Cookie': cookie.trim(),
        },
        allowedCookieDomains: const ['weibo.com', 'weibo.cn'],
      );
      resolved = fin;
      idMatch = idRe.firstMatch(resolved);
    }
    final id = idMatch?.group(1) ?? idMatch?.group(2);
    if (id == null) throw Exception('无法识别微博作品 ID');

    final resp = await _platformApi(
      Uri.parse('https://m.weibo.cn/statuses/show?id=$id'),
      headers: {
        'User-Agent': _mobileUa,
        'Referer': 'https://m.weibo.cn/detail/$id',
        'Accept': 'application/json',
        'X-Requested-With': 'XMLHttpRequest',
        if (cookie != null && cookie.trim().isNotEmpty) 'Cookie': cookie.trim(),
      },
    ).timeout(const Duration(seconds: 12));
    final body = jsonDecode(utf8.decode(resp.bodyBytes)) as Map<String, dynamic>;
    final data = body['data'] as Map<String, dynamic>?;
    if (data == null) {
      if (body['errno']?.toString() == '100006' ||
          const {'请先登录', '未登录', '登录已过期'}.contains(body['msg'])) {
        throw const _OfflineFailure('微博需要登录', statusCode: 401, htmlHint: 'auth_rejected');
      }
      throw Exception('微博接口未返回作品信息，请检查作品是否仍可访问');
    }

    final pageInfo = data['page_info'] as Map<String, dynamic>? ?? {};
    final mediaInfo = pageInfo['media_info'] as Map<String, dynamic>? ?? {};
    final variants = <MediaVariant>[];
    final seenUrls = <String>{};

    // Multi-bitrate playback_list first (up to 1080P/4K)
    final pbList = mediaInfo['playback_list'] as List<dynamic>? ?? [];
    for (final entry in pbList.whereType<Map<String, dynamic>>()) {
      final playInfo = entry['play_info'] as Map<String, dynamic>? ?? {};
      final u = (playInfo['url'] ?? '').toString();
      if (u.startsWith('http') && !_isManifestStreamUrl(u) && seenUrls.add(u)) {
        final qDesc = (playInfo['quality_desc'] ?? playInfo['label'] ?? 'HD').toString();
        final h = playInfo['height'] is int ? playInfo['height'] as int : null;
        variants.add(MediaVariant(
          id: 'off_wb_${variants.length + 1}',
          label: '$qDesc MP4',
          format: 'mp4',
          quality: h != null ? '${h}p' : qDesc,
          height: h,
          isAudioOnly: false,
          downloadUrl: u,
        ));
      }
    }

    for (final entry in const [
      ('1080p', 'mp4_1080p_mp4'),
      ('720p', 'mp4_720p_mp4'),
      ('HD', 'mp4_hd_mp4'),
      ('HD', 'stream_url_hd'),
      ('SD', 'stream_url'),
    ]) {
      final u = (mediaInfo[entry.$2] ?? '').toString();
      if (u.startsWith('http') && !_isManifestStreamUrl(u) && seenUrls.add(u)) {
        variants.add(MediaVariant(
          id: 'off_wb_${variants.length + 1}',
          label: '${entry.$1} MP4',
          format: 'mp4',
          quality: entry.$1,
          isAudioOnly: false,
          downloadUrl: u,
        ));
      }
    }

    final gallery = <GalleryItem>[];
    final pics = data['pics'] as List<dynamic>? ?? [];
    var pIdx = 0;
    for (final p in pics.whereType<Map<String, dynamic>>()) {
      final large = (p['large'] as Map<String, dynamic>?)?['url']?.toString();
      final thumb = p['url']?.toString() ?? large;
      final dl = large ?? thumb;
      final liveVid = p['videoSrc']?.toString();
      if (dl != null && dl.startsWith('http')) {
        pIdx++;
        gallery.add(GalleryItem(
          index: pIdx,
          previewUrl: thumb ?? dl,
          downloadUrl: dl,
          liveVideoUrl: (liveVid != null && liveVid.startsWith('http')) ? liveVid : null,
        ));
      }
    }

    if (variants.isEmpty && gallery.isEmpty) {
      throw Exception('未找到微博视频或图集直链');
    }

    final user = data['user'] as Map<String, dynamic>? ?? {};
    final rawTitle =
        (data['text'] ?? '微博作品').toString().replaceAll(RegExp(r'<[^>]+>'), '').trim();
    final cover = (pageInfo['page_pic'] as Map<String, dynamic>?)?['url']
            ?.toString() ??
        (gallery.isNotEmpty ? gallery.first.previewUrl : null);
    return ExtractedMedia(
      taskId: 'off_wb_$id',
      platform: 'weibo',
      platformLabel: '微博 · 手机直连',
      sourceUrl: url,
      resolvedUrl: resolved,
      title: rawTitle.isEmpty
          ? '微博作品_$id'
          : (rawTitle.length > 70 ? rawTitle.substring(0, 70) : rawTitle),
      author: (user['screen_name'] ?? '微博用户').toString(),
      coverUrl: cover,
      mediaKind: variants.isNotEmpty ? 'video' : 'gallery',
      variants: variants,
      subtitles: const [],
      gallery: gallery,
      extractorEngine: 'offline_dart_weibo',
      directHeaders: const {'User-Agent': _mobileUa, 'Referer': 'https://m.weibo.cn/'},
    );
  }

  static const List<int> _wbiMixinTab = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
    27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
    37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
    22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
  ];
  static String? _cachedWbiMixinKey;
  static DateTime? _cachedWbiAt;

  static String _wbiStem(String url) {
    final seg = url.split('/').last;
    final dot = seg.lastIndexOf('.');
    return dot > 0 ? seg.substring(0, dot) : seg;
  }

  static String computeWbiMixinKey(String imgUrl, String subUrl) {
    final raw = '${_wbiStem(imgUrl)}${_wbiStem(subUrl)}';
    final buf = StringBuffer();
    for (final idx in _wbiMixinTab) {
      if (idx < raw.length) {
        buf.write(raw[idx]);
        if (buf.length >= 32) break;
      }
    }
    return buf.toString();
  }

  static Map<String, String> signBilibiliWbiParams(
    Map<String, String> params,
    String mixinKey, {
    int? wtsOverride,
  }) {
    final wts = (wtsOverride ?? (DateTime.now().millisecondsSinceEpoch ~/ 1000))
        .toString();
    final filtered = <String, String>{
      ...params,
      'wts': wts,
    };
    final keys = filtered.keys.toList()..sort();
    final cleanRe = RegExp(r"[!'()*]");
    final query = keys.map((k) {
      final v = filtered[k]!.replaceAll(cleanRe, '');
      return '${Uri.encodeQueryComponent(k)}=${Uri.encodeQueryComponent(v)}';
    }).join('&');
    final wRid = md5.convert(utf8.encode('$query$mixinKey')).toString();
    return {...filtered, 'w_rid': wRid};
  }

  static Future<String?> _fetchBilibiliWbiKey(Map<String, String> hdrs) async {
    final now = DateTime.now();
    if (_cachedWbiMixinKey != null &&
        _cachedWbiAt != null &&
        now.difference(_cachedWbiAt!) < const Duration(minutes: 15)) {
      return _cachedWbiMixinKey;
    }
    try {
      final resp = await _platformApi(
        Uri.parse('https://api.bilibili.com/x/web-interface/nav'),
        headers: hdrs,
        allowErrorStatus: true,
      );
      if (resp.statusCode != 200) return null;
      final body = jsonDecode(utf8.decode(resp.bodyBytes));
      final data = body is Map ? body['data'] : null;
      final wbi = data is Map ? data['wbi_img'] : null;
      if (wbi is Map) {
        final imgUrl = (wbi['img_url'] ?? '').toString();
        final subUrl = (wbi['sub_url'] ?? '').toString();
        if (imgUrl.isNotEmpty && subUrl.isNotEmpty) {
          final key = computeWbiMixinKey(imgUrl, subUrl);
          if (key.length == 32) {
            _cachedWbiMixinKey = key;
            _cachedWbiAt = now;
            return key;
          }
        }
      }
    } catch (_) {}
    return null;
  }

  static Future<ExtractedMedia> _extractBilibiliOffline(
    String url, {
    String? cookie,
  }) async {
    var resolved = url;
    final bvRe = RegExp(r'(?:^|/)(BV[0-9A-Za-z]{10})(?:/|$)');
    var bvMatch = bvRe.firstMatch(Uri.parse(resolved).path);
    if (bvMatch == null) {
      final (fin, _, _) = await _fetchHtmlFollowRedirects(
        url,
        headers: const {'User-Agent': _mobileUa},
        allowedCookieDomains: const ['bilibili.com'],
      );
      resolved = fin;
      bvMatch = bvRe.firstMatch(Uri.parse(resolved).path);
    }
    final bvid = bvMatch?.group(1);
    if (bvid == null) {
      throw Exception('未能从 B站链接中识别出 BV 号');
    }

    final params = Uri.parse(url).queryParametersAll['p'] ??
        Uri.parse(resolved).queryParametersAll['p'] ?? const ['1'];
    final rawPage = params.singleOrNull ?? '';
    final pageParam = int.tryParse(rawPage);
    if (!RegExp(r'^\d+$').hasMatch(rawPage) || pageParam == null || pageParam < 1) {
      throw Exception('B站分 P 参数无效，请检查链接');
    }
    final hdrs = <String, String>{
      'User-Agent': _desktopUa,
      'Referer': 'https://www.bilibili.com/video/$bvid',
      if (cookie != null && cookie.trim().isNotEmpty) 'Cookie': cookie.trim(),
    };

    void checkAccess(Object? code) {
      if (code == -101 || code == 401) {
        throw const _OfflineFailure('哔哩哔哩需要登录', statusCode: 401, htmlHint: 'auth_rejected');
      }
      if (code == -412 || code == 412) {
        throw const _OfflineFailure('哔哩哔哩触发了验证', statusCode: 412, htmlHint: 'captcha');
      }
      if (code == -10403 || code == 403) {
        throw const _OfflineFailure('哔哩哔哩观看权限不足，请确认已登录账号的会员权限',
            statusCode: 403, htmlHint: 'login');
      }
    }

    final viewResp = await _platformApi(Uri.parse('https://api.bilibili.com/x/web-interface/view?bvid=$bvid'),
            headers: hdrs)
        .timeout(const Duration(seconds: 12));
    final viewJson = jsonDecode(utf8.decode(viewResp.bodyBytes)) as Map<String, dynamic>;
    final vData = viewJson['data'] as Map<String, dynamic>?;
    if (vData == null) {
      checkAccess(viewJson['code']);
      throw Exception('B站视频信息获取失败: ${viewJson['message'] ?? viewResp.statusCode}');
    }

    final pages = vData['pages'] as List? ?? const [];
    final numbered = pages.whereType<Map>().any((p) => p.containsKey('page'));
    final page = numbered
        ? pages.whereType<Map>().where((p) => '${p['page']}' == '$pageParam').singleOrNull
        : pages.isEmpty && pageParam == 1 && (vData['videos'] ?? 1) == 1
            ? vData
            : pages.elementAtOrNull(pageParam - 1);
    final cid = page is Map ? int.tryParse('${page['cid']}') : null;
    if (page is! Map || cid == null || cid <= 0) {
      throw Exception('未找到 B站第 $pageParam P，请检查分 P 范围');
    }
    final duration = page['duration'] ?? (pages.length <= 1 ? vData['duration'] : null);
    final dur = duration is num ? duration.toDouble() : null;
    final base = 'https://api.bilibili.com/x/player/playurl?bvid=$bvid&cid=$cid&qn=80';
    int? lastBiliCode;
    Future<Map?> playUri(Uri uri) async {
      final response = await _platformApi(uri, headers: hdrs, allowErrorStatus: true);
      if (response.statusCode != 200) {
        lastBiliCode = response.statusCode;
        return null;
      }
      final body = jsonDecode(utf8.decode(response.bodyBytes));
      if (body is! Map) return null;
      final code = body['code'] is int ? body['code'] as int : 0;
      if (code != 0) {
        lastBiliCode = code;
        return null;
      }
      final data = body['data'];
      if (data is! Map || '${data['cid'] ?? cid}' != '$cid' ||
          (data['bvid'] ?? bvid) != bvid) {
        return null;
      }
      return data;
    }

    Future<Map?> play(String options) => playUri(Uri.parse('$base&$options'));

    final initial = await play('platform=html5&high_quality=1');
    final originalLength = initial?['timelength'];
    Map? completeMp4(Map? data) {
      final segments = data?['durl'];
      if (segments is! List || segments.length != 1) return null;
      final file = segments.single;
      if (file is! Map || (file['order'] ?? 1) != 1) return null;
      final uri = Uri.tryParse('${file['url']}');
      final format = data?['format']?.toString().toLowerCase();
      if (uri == null || !['http', 'https'].contains(uri.scheme) || uri.host.isEmpty ||
          !(format?.contains('mp4') ?? uri.path.toLowerCase().endsWith('.mp4'))) {
        return null;
      }
      final original = initial?['durl'];
      final split = original is List && original.length > 1;
      final length = file['length'] ?? (split ? null : data?['timelength']);
      if (split) {
        // A response-wide timelength also appears on truncated CDN mirrors.
        if (length is! num || !length.isFinite || length <= 0) return null;
        num sum = 0;
        var allLengths = true;
        for (final segment in original) {
          if (segment is! Map) return null;
          final part = Uri.tryParse('${segment['url']}');
          if (part?.host == uri.host && part?.path == uri.path) return null;
          final ms = segment['length'];
          if (ms is num && ms.isFinite && ms > 0) {
            if (length <= ms) return null;
            sum += ms;
          } else {
            allLengths = false;
          }
        }
        // Millisecond evidence must agree exactly. Page duration is in seconds.
        if (allLengths && length != sum) return null;
        if (originalLength is num && originalLength > 0) {
          if (length != originalLength) return null;
        } else if (!allLengths && (dur == null || dur <= 0 || length != dur * 1000)) {
          return null;
        }
      }
      if (length is num) {
        for (final expected in [originalLength, data?['timelength'], dur == null ? null : dur * 1000]) {
          if (expected is num && expected > 0 && (length - expected).abs() > 1500) {
            return null;
          }
        }
      }
      return file;
    }

    String codecFamily(String raw) {
      final low = raw.toLowerCase();
      if (low.startsWith('avc') || low.contains('h264')) return 'H.264';
      if (low.startsWith('hev') || low.startsWith('hvc') || low.contains('h265')) return 'HEVC';
      if (low.startsWith('av01') || low.contains('av1')) return 'AV1';
      return raw.isNotEmpty ? raw : 'MP4';
    }

    int codecMuxPriority(String fam) => switch (fam) {
          'H.264' => 0,
          'HEVC' => 1,
          'AV1' => 2,
          _ => 3,
        };

    final dashVariants = <MediaVariant>[];
    if (supportsNativeMux) {
      try {
        final sdkInt = await _getAndroidSdkInt();
        final allowAv1 = sdkInt >= 34;
        Map? dashData;
        final wbiKey = await _fetchBilibiliWbiKey(hdrs);
        if (wbiKey != null) {
          final signed = signBilibiliWbiParams({
            'bvid': bvid,
            'cid': '$cid',
            'qn': '127',
            'fnval': '4048',
            'fnver': '0',
            'fourk': '1',
          }, wbiKey);
          dashData = await playUri(
            Uri.https('api.bilibili.com', '/x/player/wbi/playurl', signed),
          );
        }
        dashData ??= await playUri(
          Uri.parse('https://api.bilibili.com/x/player/playurl?bvid=$bvid&cid=$cid&qn=127&fnval=4048&fnver=0&fourk=1&otype=json'),
        );
        dashData ??= await play('fnval=16&fourk=1&otype=json');
        final dash = dashData?['dash'];
        if (dash is Map) {
          final audios = (dash['audio'] as List? ?? const [])
              .whereType<Map>()
              .where((a) {
                final u = (a['baseUrl'] ?? a['base_url'] ?? '').toString();
                return u.startsWith('http');
              })
              .toList()
            ..sort((a, b) =>
                ((b['bandwidth'] as num?) ?? 0).compareTo((a['bandwidth'] as num?) ?? 0));
          final bestAudio = audios.isNotEmpty
              ? (audios.first['baseUrl'] ?? audios.first['base_url']).toString()
              : null;
          if (bestAudio != null) {
            final bestByKey = <String, Map>{};
            for (final v in (dash['video'] as List? ?? const []).whereType<Map>()) {
              final vUrl = (v['baseUrl'] ?? v['base_url'] ?? '').toString();
              if (!vUrl.startsWith('http')) continue;
              final h = v['height'] is int ? v['height'] as int : 0;
              final fam = codecFamily((v['codecs'] ?? '').toString());
              // Android MediaMuxer only supports AV1 (video/av01) starting on Android 14 (API 34).
              if (fam == 'AV1' && !allowAv1) continue;
              final key = '${h}_$fam';
              final prev = bestByKey[key];
              final bw = (v['bandwidth'] as num?) ?? 0;
              final prevBw = (prev?['bandwidth'] as num?) ?? -1;
              if (prev == null || bw > prevBw) {
                bestByKey[key] = v;
              }
            }
            final sortedVideos = bestByKey.values.toList()
              ..sort((a, b) {
                final hCmp = ((b['height'] as int?) ?? 0)
                    .compareTo((a['height'] as int?) ?? 0);
                if (hCmp != 0) return hCmp;
                final pCmp = codecMuxPriority(codecFamily((a['codecs'] ?? '').toString()))
                    .compareTo(codecMuxPriority(codecFamily((b['codecs'] ?? '').toString())));
                if (pCmp != 0) return pCmp;
                return ((b['bandwidth'] as num?) ?? 0)
                    .compareTo((a['bandwidth'] as num?) ?? 0);
              });
            for (final v in sortedVideos) {
              final vUrl = (v['baseUrl'] ?? v['base_url']).toString();
              final h = v['height'] is int ? v['height'] as int : null;
              final w = v['width'] is int ? v['width'] as int : null;
              final rawCodec = (v['codecs'] ?? '').toString();
              final fam = codecFamily(rawCodec);
              final q = h != null ? '${h}p' : 'HD';
              dashVariants.add(MediaVariant(
                id: 'off_bili_dash_${dashVariants.length + 1}',
                label: '$q $fam · 本机 DASH 合流',
                format: 'mp4',
                quality: q,
                width: w,
                height: h,
                vcodec: rawCodec.isNotEmpty ? rawCodec : null,
                isAudioOnly: false,
                downloadUrl: vUrl,
                dashAudioUrl: bestAudio,
              ));
            }
          }
        }
      } on Exception {
        // Fall through to progressive MP4 check below.
      }
    }

    var stream = initial;
    var file = completeMp4(stream);
    if (file == null && dashVariants.isEmpty) {
      // fnval=1 requests a progressive MP4 for the same page, never DASH fragments.
      try {
        stream = await play('platform=pc&fnval=1&fnver=0&otype=json');
        file = completeMp4(stream);
      } on Exception {
        file = null;
      }
    }
    final allVariants = <MediaVariant>[...dashVariants];
    if (file != null) {
      final mp4Url = file['url'] as String;
      final fsize = file['size'] is int ? file['size'] as int : null;
      final quality =
          stream?['quality'] == null ? 'MP4' : 'QN${stream!['quality']}';
      allVariants.add(
        MediaVariant(
          id: 'off_bili_mp4',
          label: '$quality · MP4 直链',
          format: 'mp4',
          quality: quality,
          filesize: fsize,
          isAudioOnly: false,
          downloadUrl: mp4Url,
        ),
      );
    }
    if (allVariants.isEmpty) {
      checkAccess(lastBiliCode);
      throw Exception('B站第 $pageParam P 为分段或无法确认完整 MP4，请连接服务端下载');
    }
    final part = page['part']?.toString().trim() ?? '';
    final title = '${vData['title'] ?? 'Bilibili_$bvid'}${pages.length > 1 ? ' · P$pageParam $part' : ''}';
    final owner = (vData['owner'] as Map<String, dynamic>? ?? {});
    final author = (owner['name'] ?? 'B站 UP主').toString();
    final cover = _normHttps(vData['pic']?.toString());


    return ExtractedMedia(
      taskId: 'off_bili_${bvid}_$pageParam',
      platform: 'bilibili',
      platformLabel: 'Bilibili · 手机直连',
      sourceUrl: url,
      resolvedUrl: 'https://www.bilibili.com/video/$bvid?p=$pageParam',
      title: title,
      author: author,
      coverUrl: cover,
      durationSeconds: dur,
      mediaKind: 'video',
      variants: allVariants,
      subtitles: const [],
      gallery: const [],
      extractorEngine: 'offline_dart_bilibili',
      directHeaders: {
        'User-Agent': _desktopUa,
        'Referer': 'https://www.bilibili.com/video/$bvid',
      },
    );
  }

}
