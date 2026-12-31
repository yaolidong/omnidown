import 'dart:convert';
import 'dart:io';

import 'package:flutter/foundation.dart';
import 'package:flutter/services.dart';

class AuthPlatformSpec {
  const AuthPlatformSpec({
    required this.id,
    required this.label,
    required this.domainHint,
    required this.loginUrl,
    required this.cookieDomains,
    this.defaultDesktopUa = false,
  });

  final String id;
  final String label;
  final String domainHint;
  final String loginUrl;
  final List<String> cookieDomains;
  final bool defaultDesktopUa;
}

class WebLoginResult {
  const WebLoginResult({required this.cookie, required this.count});

  final String cookie;
  final int count;
}

/// OS-backed encrypted credential store (Android Keystore AES-GCM, macOS Keychain, Windows DPAPI)
/// and native mobile WebView login bridge (captures HttpOnly cookies safely).
class CredentialVault {
  const CredentialVault();

  static const MethodChannel _vaultChannel =
      MethodChannel('com.omnidown.app/vault');
  static const MethodChannel _authChannel =
      MethodChannel('com.omnidown.app/auth');

  static const String _apiKeyMapKey = 'omnidown_api_keys_v2';
  static const String _localCookiesKey = 'omnidown_local_cookies_v2';

  static const List<AuthPlatformSpec> platforms = <AuthPlatformSpec>[
    AuthPlatformSpec(
      id: 'twitter_x',
      label: 'X / Twitter',
      domainHint: 'x.com',
      loginUrl: 'https://x.com/i/flow/login',
      cookieDomains: ['https://x.com', 'https://twitter.com', 'https://api.x.com'],
      defaultDesktopUa: false,
    ),
    AuthPlatformSpec(
      id: 'douyin',
      label: '抖音',
      domainHint: 'douyin.com',
      loginUrl: 'https://www.douyin.com/',
      cookieDomains: [
        'https://www.douyin.com',
        'https://www.iesdouyin.com',
        'https://m.douyin.com',
      ],
      defaultDesktopUa: true,
    ),
    AuthPlatformSpec(
      id: 'xiaohongshu',
      label: '小红书',
      domainHint: 'xiaohongshu.com',
      loginUrl: 'https://www.xiaohongshu.com/explore',
      cookieDomains: [
        'https://www.xiaohongshu.com',
        'https://m.xiaohongshu.com',
        'https://app.xhs.cn',
      ],
      defaultDesktopUa: true,
    ),
    AuthPlatformSpec(
      id: 'bilibili',
      label: '哔哩哔哩',
      domainHint: 'bilibili.com',
      loginUrl: 'https://passport.bilibili.com/login',
      cookieDomains: [
        'https://www.bilibili.com',
        'https://m.bilibili.com',
        'https://api.bilibili.com',
      ],
      defaultDesktopUa: false,
    ),
    AuthPlatformSpec(
      id: 'kuaishou',
      label: '快手',
      domainHint: 'kuaishou.com',
      loginUrl: 'https://www.kuaishou.com/',
      cookieDomains: ['https://www.kuaishou.com', 'https://m.kuaishou.com'],
      defaultDesktopUa: true,
    ),
    AuthPlatformSpec(
      id: 'weibo',
      label: '微博',
      domainHint: 'weibo.cn',
      loginUrl: 'https://passport.weibo.cn/signin/login',
      cookieDomains: ['https://m.weibo.cn', 'https://weibo.com'],
      defaultDesktopUa: false,
    ),
    AuthPlatformSpec(
      id: 'youtube',
      label: 'YouTube',
      domainHint: 'youtube.com',
      loginUrl: 'https://m.youtube.com/',
      cookieDomains: ['https://www.youtube.com', 'https://m.youtube.com'],
      defaultDesktopUa: false,
    ),
  ];

  static final Set<String> allowedPlatformIds =
      platforms.map((p) => p.id).toSet();

  static AuthPlatformSpec? platformById(String id) {
    for (final spec in platforms) {
      if (spec.id == id) return spec;
    }
    return null;
  }

  static bool get supportsNativeWebLogin => !kIsWeb && Platform.isAndroid;

  static String? _originOf(String serverUrl) {
    final trimmed = serverUrl.trim();
    if (trimmed.isEmpty) return null;
    final uri = Uri.tryParse(trimmed);
    if (uri == null ||
        !const {'http', 'https'}.contains(uri.scheme.toLowerCase()) ||
        uri.host.isEmpty) {
      return null;
    }
    return uri.origin.toLowerCase();
  }

  static String cleanCookieValue(String raw) =>
      raw.replaceAll('\r', '').replaceAll('\n', '').replaceAll('\t', ' ').trim();

  static String mergeCookieStrings(Iterable<String> rawHeaders) {
    final merged = <String, String>{};
    for (final raw in rawHeaders) {
      final cleaned = cleanCookieValue(raw);
      if (cleaned.isEmpty) continue;
      for (final part in cleaned.split(';')) {
        final item = part.trim();
        final eq = item.indexOf('=');
        if (eq <= 0) continue;
        final name = item.substring(0, eq).trim();
        final value = item.substring(eq + 1).trim();
        if (name.isEmpty || value.isEmpty) continue;
        merged[name] = value;
      }
    }
    return merged.entries.map((e) => '${e.key}=${e.value}').join('; ');
  }

  static bool looksLikeLoginError(String error, String? hint) {
    final combined = '$error ${hint ?? ''}'.toLowerCase();
    return combined.contains('登录') ||
        combined.contains('login') ||
        combined.contains('cookie') ||
        combined.contains('滑块') ||
        combined.contains('验证') ||
        combined.contains('风控') ||
        combined.contains('年龄限制') ||
        combined.contains('412') ||
        combined.contains('401') ||
        combined.contains('403') ||
        combined.contains('nsfw');
  }

  Future<String?> _readRaw(String key) async {
    if (kIsWeb) return null;
    try {
      return await _vaultChannel.invokeMethod<String>('read', {'key': key});
    } on MissingPluginException {
      return null;
    } on PlatformException {
      return null;
    }
  }

  Future<void> _writeRaw(String key, String value) async {
    if (kIsWeb) return;
    try {
      await _vaultChannel.invokeMethod<bool>('write', {
        'key': key,
        'value': value,
      });
    } on MissingPluginException {
      // Headless unit test without mock handler.
    } on PlatformException {
      // Ignore vault write failure rather than falling back to plaintext storage.
    }
  }

  Future<void> _deleteRaw(String key) async {
    if (kIsWeb) return;
    try {
      await _vaultChannel.invokeMethod<bool>('delete', {'key': key});
    } on MissingPluginException {
      // Ignore.
    } on PlatformException {
      // Ignore.
    }
  }

  Future<Map<String, String>> _loadApiKeyMap() async {
    final raw = await _readRaw(_apiKeyMapKey);
    if (raw == null || raw.isEmpty) return <String, String>{};
    try {
      final decoded = jsonDecode(raw);
      if (decoded is! Map) return <String, String>{};
      return {
        for (final entry in decoded.entries)
          if (entry.key is String &&
              entry.value is String &&
              (entry.value as String).trim().isNotEmpty)
            entry.key as String: (entry.value as String).trim(),
      };
    } catch (_) {
      return <String, String>{};
    }
  }

  Future<String?> loadApiKeyForServer(String serverUrl) async {
    final origin = _originOf(serverUrl);
    if (origin == null) return null;
    final map = await _loadApiKeyMap();
    final key = map[origin];
    return (key != null && key.isNotEmpty) ? key : null;
  }

  Future<void> saveApiKeyForServer(String serverUrl, String? apiKey) async {
    final origin = _originOf(serverUrl);
    if (origin == null) return;
    final map = await _loadApiKeyMap();
    final cleaned = apiKey?.trim() ?? '';
    if (cleaned.isEmpty) {
      map.remove(origin);
    } else {
      map[origin] = cleaned;
    }
    if (map.isEmpty) {
      await _deleteRaw(_apiKeyMapKey);
    } else {
      await _writeRaw(_apiKeyMapKey, jsonEncode(map));
    }
  }

  Future<Map<String, String>> loadLocalCookies() async {
    final raw = await _readRaw(_localCookiesKey);
    if (raw == null || raw.isEmpty) return <String, String>{};
    try {
      final decoded = jsonDecode(raw);
      if (decoded is! Map) return <String, String>{};
      final out = <String, String>{};
      for (final entry in decoded.entries) {
        final key = entry.key.toString();
        if (!allowedPlatformIds.contains(key)) continue;
        final cleaned = cleanCookieValue(entry.value?.toString() ?? '');
        if (cleaned.isNotEmpty) out[key] = cleaned;
      }
      return out;
    } catch (_) {
      return <String, String>{};
    }
  }

  Future<void> saveLocalCookies(Map<String, String> cookies) async {
    final filtered = <String, String>{};
    for (final entry in cookies.entries) {
      if (!allowedPlatformIds.contains(entry.key)) continue;
      final cleaned = cleanCookieValue(entry.value);
      if (cleaned.isNotEmpty) filtered[entry.key] = cleaned;
    }
    if (filtered.isEmpty) {
      await _deleteRaw(_localCookiesKey);
    } else {
      await _writeRaw(_localCookiesKey, jsonEncode(filtered));
    }
  }

  Future<WebLoginResult?> openNativeWebLogin(AuthPlatformSpec spec) async {
    if (!supportsNativeWebLogin) return null;
    final res = await _authChannel.invokeMapMethod<String, dynamic>(
      'openWebLogin',
      {
        'platform': spec.id,
        'title': spec.label,
        'loginUrl': spec.loginUrl,
        'cookieDomains': spec.cookieDomains,
        'desktopMode': spec.defaultDesktopUa,
      },
    );
    if (res == null) return null;
    final cookie = cleanCookieValue((res['cookie'] ?? '').toString());
    if (cookie.isEmpty) return null;
    final count = (res['count'] is int)
        ? res['count'] as int
        : cookie.split(';').where((e) => e.contains('=')).length;
    return WebLoginResult(cookie: cookie, count: count);
  }

  Future<void> clearNativeWebCookies(AuthPlatformSpec spec) async {
    if (!supportsNativeWebLogin) return;
    try {
      await _authChannel.invokeMethod<bool>('clearWebCookies', {
        'cookieDomains': spec.cookieDomains,
      });
    } on MissingPluginException {
      // Ignore.
    } on PlatformException {
      // Ignore.
    }
  }
}
