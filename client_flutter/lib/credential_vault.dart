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
    required this.rootDomains,
    required this.authCookieNames,
    this.defaultDesktopUa = false,
    this.supportsStandalone = true,
  });

  final String id;
  final String label;
  final String domainHint;
  final String loginUrl;
  /// Ordered from lowest to highest precedence (primary login domain LAST).
  final List<String> cookieDomains;
  /// Canonical root domains for cookie scoping & logout expiration.
  final List<String> rootDomains;
  /// Any of these cookie names indicates an authenticated (non-guest) session.
  final List<String> authCookieNames;
  final bool defaultDesktopUa;
  final bool supportsStandalone;
}

class WebLoginResult {
  const WebLoginResult({
    required this.cookie,
    required this.count,
    this.platform,
  });

  final String cookie;
  final int count;
  final String? platform;
}

class _VaultReadException implements Exception {
  const _VaultReadException(this.message);
  final String message;

  @override
  String toString() => 'VaultReadException: $message';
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
      cookieDomains: [
        'https://twitter.com',
        'https://api.x.com',
        'https://x.com',
      ],
      rootDomains: ['x.com', 'twitter.com'],
      authCookieNames: ['auth_token'],
      defaultDesktopUa: false,
      supportsStandalone: true,
    ),
    AuthPlatformSpec(
      id: 'douyin',
      label: '抖音',
      domainHint: 'douyin.com',
      loginUrl: 'https://www.douyin.com/',
      cookieDomains: [
        'https://m.douyin.com',
        'https://www.iesdouyin.com',
        'https://www.douyin.com',
      ],
      rootDomains: ['douyin.com', 'iesdouyin.com'],
      authCookieNames: [
        'sessionid',
        'sessionid_ss',
        'passport_auth_status',
        'uid_tt',
      ],
      defaultDesktopUa: true,
      supportsStandalone: true,
    ),
    AuthPlatformSpec(
      id: 'xiaohongshu',
      label: '小红书',
      domainHint: 'xiaohongshu.com',
      loginUrl: 'https://www.xiaohongshu.com/explore',
      cookieDomains: [
        'https://app.xhs.cn',
        'https://m.xiaohongshu.com',
        'https://www.xiaohongshu.com',
      ],
      rootDomains: ['xiaohongshu.com', 'rednote.com', 'xhs.cn'],
      authCookieNames: ['web_session'],
      defaultDesktopUa: true,
      supportsStandalone: true,
    ),
    AuthPlatformSpec(
      id: 'bilibili',
      label: '哔哩哔哩',
      domainHint: 'bilibili.com',
      loginUrl: 'https://passport.bilibili.com/login',
      cookieDomains: [
        'https://api.bilibili.com',
        'https://m.bilibili.com',
        'https://www.bilibili.com',
      ],
      rootDomains: ['bilibili.com'],
      authCookieNames: ['SESSDATA'],
      defaultDesktopUa: false,
      supportsStandalone: true,
    ),
    AuthPlatformSpec(
      id: 'kuaishou',
      label: '快手',
      domainHint: 'kuaishou.com',
      loginUrl: 'https://www.kuaishou.com/',
      cookieDomains: [
        'https://m.kuaishou.com',
        'https://www.kuaishou.com',
      ],
      rootDomains: ['kuaishou.com'],
      authCookieNames: [
        'passToken',
        'kuaishou.server.web_st',
        'userId',
      ],
      defaultDesktopUa: true,
      supportsStandalone: true,
    ),
    AuthPlatformSpec(
      id: 'weibo',
      label: '微博',
      domainHint: 'weibo.cn',
      loginUrl: 'https://passport.weibo.cn/signin/login',
      cookieDomains: [
        'https://weibo.com',
        'https://m.weibo.cn',
      ],
      rootDomains: ['weibo.cn', 'weibo.com'],
      authCookieNames: ['SUB', 'SUBP'],
      defaultDesktopUa: false,
      supportsStandalone: true,
    ),
    AuthPlatformSpec(
      id: 'youtube',
      label: 'YouTube',
      domainHint: 'youtube.com',
      loginUrl: 'https://m.youtube.com/',
      cookieDomains: [
        'https://www.youtube.com',
        'https://m.youtube.com',
      ],
      rootDomains: ['youtube.com'],
      authCookieNames: ['SAPISID', '__Secure-3PSID', 'LOGIN_INFO'],
      defaultDesktopUa: false,
      supportsStandalone: false,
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

  static bool hasAnyAuthCookie(String cookieHeader, List<String> requiredNames) {
    if (requiredNames.isEmpty) return cookieHeader.trim().isNotEmpty;
    final wanted = requiredNames.toSet();
    for (final part in cleanCookieValue(cookieHeader).split(';')) {
      final item = part.trim();
      final eq = item.indexOf('=');
      if (eq <= 0) continue;
      final name = item.substring(0, eq).trim();
      final value = item.substring(eq + 1).trim();
      if (value.isNotEmpty && wanted.contains(name)) return true;
    }
    return false;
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
    } on PlatformException catch (e) {
      throw _VaultReadException(e.message ?? e.code);
    }
  }

  Future<bool> _writeRaw(String key, String value) async {
    if (kIsWeb) return false;
    try {
      final ok = await _vaultChannel.invokeMethod<bool>('write', {
        'key': key,
        'value': value,
      });
      return ok == true;
    } on MissingPluginException {
      // Headless unit test without a native vault mock handler.
      return !kIsWeb && Platform.environment.containsKey('FLUTTER_TEST');
    } on PlatformException {
      return false;
    }
  }

  Future<bool> _deleteRaw(String key) async {
    if (kIsWeb) return false;
    try {
      final ok = await _vaultChannel.invokeMethod<bool>('delete', {'key': key});
      return ok == true;
    } on MissingPluginException {
      return !kIsWeb && Platform.environment.containsKey('FLUTTER_TEST');
    } on PlatformException {
      return false;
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
    try {
      final map = await _loadApiKeyMap();
      final key = map[origin];
      return (key != null && key.isNotEmpty) ? key : null;
    } on _VaultReadException {
      return null;
    }
  }

  Future<bool> saveApiKeyForServer(String serverUrl, String? apiKey) async {
    final origin = _originOf(serverUrl);
    if (origin == null) return true;
    final Map<String, String> map;
    try {
      map = await _loadApiKeyMap();
    } on _VaultReadException {
      // Never overwrite the entire multi-origin map on a transient vault read error.
      return false;
    }
    final cleaned = apiKey?.trim() ?? '';
    if (cleaned.isEmpty) {
      map.remove(origin);
    } else {
      map[origin] = cleaned;
    }
    if (map.isEmpty) {
      return _deleteRaw(_apiKeyMapKey);
    }
    return _writeRaw(_apiKeyMapKey, jsonEncode(map));
  }

  Future<Map<String, String>> loadLocalCookies() async {
    final String? raw;
    try {
      raw = await _readRaw(_localCookiesKey);
    } on _VaultReadException {
      return <String, String>{};
    }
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

  Future<bool> saveLocalCookies(Map<String, String> cookies) async {
    final filtered = <String, String>{};
    for (final entry in cookies.entries) {
      if (!allowedPlatformIds.contains(entry.key)) continue;
      final cleaned = cleanCookieValue(entry.value);
      if (cleaned.isNotEmpty) filtered[entry.key] = cleaned;
    }
    if (filtered.isEmpty) {
      return _deleteRaw(_localCookiesKey);
    }
    return _writeRaw(_localCookiesKey, jsonEncode(filtered));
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
        'rootDomains': spec.rootDomains,
        'authCookieNames': spec.authCookieNames,
        'desktopMode': spec.defaultDesktopUa,
      },
    );
    if (res == null) return null;
    final cookie = cleanCookieValue((res['cookie'] ?? '').toString());
    if (cookie.isEmpty) return null;
    final count = (res['count'] is int)
        ? res['count'] as int
        : cookie.split(';').where((e) => e.contains('=')).length;
    return WebLoginResult(cookie: cookie, count: count, platform: spec.id);
  }

  /// Recovers a login result persisted by WebLoginActivity in case Android killed
  /// MainActivity while the in-app WebView was open (common on HyperOS/MIUI).
  Future<WebLoginResult?> consumePendingWebLogin() async {
    if (!supportsNativeWebLogin) return null;
    try {
      final res = await _authChannel
          .invokeMapMethod<String, dynamic>('consumePendingWebLogin');
      if (res == null) return null;
      final platform = (res['platform'] ?? '').toString();
      final cookie = cleanCookieValue((res['cookie'] ?? '').toString());
      if (!allowedPlatformIds.contains(platform) || cookie.isEmpty) {
        return null;
      }
      final count = (res['count'] is int)
          ? res['count'] as int
          : cookie.split(';').where((e) => e.contains('=')).length;
      return WebLoginResult(cookie: cookie, count: count, platform: platform);
    } on MissingPluginException {
      return null;
    } on PlatformException {
      return null;
    }
  }

  Future<void> clearNativeWebCookies(AuthPlatformSpec spec) async {
    if (!supportsNativeWebLogin) return;
    try {
      await _authChannel.invokeMethod<bool>('clearWebCookies', {
        'cookieDomains': spec.cookieDomains,
        'rootDomains': spec.rootDomains,
        'loginUrl': spec.loginUrl,
      });
    } on MissingPluginException {
      // Ignore.
    } on PlatformException {
      // Ignore.
    }
  }

  Future<void> clearAllNativeWebCookies() async {
    if (!supportsNativeWebLogin) return;
    try {
      await _authChannel.invokeMethod<bool>('clearAllWebCookies');
    } on MissingPluginException {
      // Ignore.
    } on PlatformException {
      // Ignore.
    }
  }
}
