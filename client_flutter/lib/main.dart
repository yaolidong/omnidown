import 'dart:async';
import 'dart:convert';
import 'dart:io';
import 'dart:ui' show AppExitResponse;

import 'package:flutter/foundation.dart';
import 'package:flutter/services.dart';
import 'package:material_ui/material_ui.dart';
import 'package:shared_preferences/shared_preferences.dart';

import 'api_service.dart';
import 'client_update.dart';
import 'credential_vault.dart';
import 'models.dart';
import 'offline_extractor.dart';
import 'sidecar_manager.dart';
import 'ui_theme.dart';

void main() {
  WidgetsFlutterBinding.ensureInitialized();
  SystemChrome.setEnabledSystemUIMode(SystemUiMode.edgeToEdge);
  runApp(const OmniDownApp());
}

class OmniDownApp extends StatefulWidget {
  const OmniDownApp({super.key});

  @override
  State<OmniDownApp> createState() => _OmniDownAppState();
}

class _OmniDownAppState extends State<OmniDownApp> {
  ThemeMode _themeMode = ThemeMode.dark;

  void _toggleTheme() {
    setState(() {
      _themeMode =
          _themeMode == ThemeMode.dark ? ThemeMode.light : ThemeMode.dark;
    });
  }

  @override
  Widget build(BuildContext context) {
    return MaterialApp(
      title: 'OmniDown',
      debugShowCheckedModeBanner: false,
      themeMode: _themeMode,
      darkTheme: OmniPalette.dark.toThemeData(),
      theme: OmniPalette.light.toThemeData(),
      home: HomePage(
        isDark: _themeMode == ThemeMode.dark,
        onToggleTheme: _toggleTheme,
      ),
    );
  }
}

class _QueueEntry {
  final ExtractedMedia? media;
  final ExtractErrorItem? error;
  final String id;

  _QueueEntry.media(ExtractedMedia m)
      : media = m,
        error = null,
        id = m.queueId;

  _QueueEntry.error(ExtractErrorItem e)
      : media = null,
        error = e,
        id = 'err_${DateTime.now().microsecondsSinceEpoch}';

  // Store only a replayable page URL. Unknown query parameters may be
  // capabilities, and stripping them could select a different video.
  static String? retryUrl(String raw) {
    if (raw.length > 4096 || RegExp(r'\s').hasMatch(raw)) return null;
    final uri = Uri.tryParse(raw);
    if (uri == null || !const {'http', 'https'}.contains(uri.scheme) ||
        uri.host.isEmpty || uri.userInfo.isNotEmpty || uri.hasFragment) {
      return null;
    }
    if (!uri.hasQuery) return uri.toString();
    bool belongsTo(String domain) =>
        uri.host == domain || uri.host.endsWith('.$domain');
    try {
      final fields = uri.queryParametersAll;
      if ((belongsTo('x.com') || belongsTo('twitter.com')) &&
          fields.keys.every(const {'s', 't', 'AN'}.contains)) {
        return uri.toString().split('?').first;
      }
      if (fields.length != 1 || fields.values.single.length != 1) return null;
      final value = fields.values.single.single;
      if (belongsTo('bilibili.com') && fields.containsKey('p') &&
          RegExp(r'^[1-9][0-9]{0,5}$').hasMatch(value)) {
        return uri.toString();
      }
      if (belongsTo('youtube.com') && fields.containsKey('v') &&
          RegExp(r'^[a-zA-Z0-9_-]{11}$').hasMatch(value)) {
        return uri.toString();
      }
    } on FormatException {
      return null;
    }
    return null;
  }
}

Future<void> handleDownloadPause(
  ExtractedMedia item,
  DownloadCancelToken token,
  DownloadPausedException paused,
  Future<void> Function() discard,
) async {
  // A cancel can arrive while the transfer is awaiting cache cleanup.
  if (token.isCanceled) return discard();
  item.isPaused = true;
  item.lastPauseResumable = paused.resumable;
  item.statusText = paused.resumable
      ? '已暂停，继续时将核对文件'
      : '已暂停（该站点不支持断点续传，恢复将重新下载）';
}

class HomePage extends StatefulWidget {
  final bool isDark;
  final VoidCallback onToggleTheme;

  const HomePage({
    super.key,
    required this.isDark,
    required this.onToggleTheme,
  });

  @override
  State<HomePage> createState() => _HomePageState();
}

class _HomePageState extends State<HomePage> with WidgetsBindingObserver {
  static const _shareChannel = MethodChannel('com.omnidown.app/share');
  static const _mediaChannel = MethodChannel('com.omnidown.app/media');
  static const _desktopChannel = MethodChannel('com.omnidown.app/desktop');

  static const _prefServerKey = 'omnidown_server_url';
  static const _prefApiKey = 'omnidown_api_key';
  static const _prefSaveDirKey = 'omnidown_save_dir';
  static const _prefTemplateKey = 'omnidown_naming_tpl';
  static const _prefOrganizeKey = 'omnidown_organize_platform';
  static const _prefPresetKey = 'omnidown_preset';
  static const _prefAutoDlKey = 'omnidown_auto_download';
  static const _prefH264Key = 'omnidown_force_h264';
  static const _prefConcurrencyKey = 'omnidown_max_concurrency';
  static const _prefRangesKey = 'omnidown_parallel_ranges';
  static const _prefSitesKey = 'omnidown_site_presets';
  static const _prefHistoryKey = 'omnidown_history_v2';
  static const _prefLocalCookiesKey = 'omnidown_local_cookies_v1';

  final TextEditingController _inputCtrl = TextEditingController();
  final FocusNode _inputFocus = FocusNode();
  final OmniDownSidecarManager _sidecar = OmniDownSidecarManager();
  final CredentialVault _vault = const CredentialVault();
  Future<void>? _startupCredentials;
  bool _waitingForSettings = false;
  bool _loginInProgress = false;
  bool _keyUnreadable = false;
  bool _cookiesUnreadable = false;
  final _sessionCookies = <String, String>{};
  late final AppLifecycleListener _lifecycleListener;
  late OmniDownApiService _api;

  final List<_QueueEntry> _queue = [];
  final Map<String, DownloadCancelToken> _activeTokens = {};
  final List<ExtractedMedia> _waitQueue = [];
  final Map<String, Future<Uint8List>> _previews = {};
  Future<void> _historyWrites = Future.value();
  bool _historyWarning = false;
  int _runningDownloads = 0;

  String _preset = 'best';
  String _queueFilter = 'all';
  bool _autoDownload = false;
  bool _forceH264 = false;
  String _namingTemplate = '{author}_{title}';
  bool _organizeByPlatform = false;
  int _maxConcurrency = 2;
  bool _parallelRanges = false;
  Map<String, String> _sitePresets = {};
  String? _queueSearch;

  String _presetFor(ExtractedMedia item) => _sitePresets[item.platform] ?? _preset;
  bool _alwaysOnTop = false;
  bool _compactMode = false;

  bool _isExtracting = false;
  bool _inputFocused = false;
  String _healthStatus = '正在就绪…';
  bool _healthOk = false;
  String? _clipboardSuggestion;
  String _lastSeenClipboard = '';

  bool get _isDesktop => OmniDownSidecarManager.isDesktop;
  bool get _isAndroid => !kIsWeb && Platform.isAndroid;

  @override
  void initState() {
    super.initState();
    WidgetsBinding.instance.addObserver(this);
    _lifecycleListener = AppLifecycleListener(
      onExitRequested: () async {
        await _shutdownGracefully();
        return AppExitResponse.exit;
      },
    );
    _inputFocus.addListener(() {
      if (mounted) setState(() => _inputFocused = _inputFocus.hasFocus);
    });
    _api = OmniDownApiService(OmniDownApiService.defaultBaseUrl());
    _startupCredentials = _initStateAsync();
    unawaited(_startupCredentials!.then((_) {
      _startupCredentials = null;
      return _finishStartup();
    }));
  }

  Future<void> _shutdownGracefully() async {
    for (final tok in _activeTokens.values) {
      tok.pause();
    }
    try {
      await _persistHistory().timeout(const Duration(seconds: 2));
    } catch (_) {}
    await _sidecar.stopGracefully();
  }

  @override
  void dispose() {
    _lifecycleListener.dispose();
    WidgetsBinding.instance.removeObserver(this);
    for (final tok in _activeTokens.values) {
      tok.pause();
    }
    if (_isAndroid) {
      for (final id in _activeTokens.keys) {
        _mediaChannel.invokeMethod('cancelDownloadNotification', {'taskId': id}).catchError((_) {});
      }
    }
    _sidecar.dispose();
    _inputFocus.dispose();
    _inputCtrl.dispose();
    super.dispose();
  }

  @override
  void didChangeAppLifecycleState(AppLifecycleState state) {
    if (state == AppLifecycleState.resumed) {
      _checkClipboardForLinks();
    } else {
      unawaited(_persistHistory());
    }
  }

  Future<void> _initStateAsync() async {
    final prefs = await SharedPreferences.getInstance();
    var savedUrl = prefs.getString(_prefServerKey);
    if (_isAndroid && savedUrl != null && savedUrl.trim() == 'http://10.0.2.2:8080') {
      savedUrl = '';
    }
    // A previous release kept secrets in plaintext. Never replay them on upgrade.
    if (prefs.containsKey(_prefApiKey)) await prefs.remove(_prefApiKey);
    if (prefs.containsKey(_prefLocalCookiesKey)) await prefs.remove(_prefLocalCookiesKey);
    if (savedUrl != null && !_validServer(savedUrl)) {
      savedUrl = '';
      await prefs.remove(_prefServerKey);
    }
    final dir = prefs.getString(_prefSaveDirKey);
    final savedDir = dir == '' ? null : dir;
    final savedTpl = prefs.getString(_prefTemplateKey);
    final savedOrg = prefs.getBool(_prefOrganizeKey);
    final savedPreset = prefs.getString(_prefPresetKey);
    final savedAuto = prefs.getBool(_prefAutoDlKey);
    final savedH264 = prefs.getBool(_prefH264Key);
    final savedConc = prefs.getInt(_prefConcurrencyKey);
    final savedSites = <String, String>{};
    try {
      final values = jsonDecode(prefs.getString(_prefSitesKey) ?? '{}');
      if (values is Map) {
        for (final site in CredentialVault.allowedPlatformIds) {
          if (const ['best', 'audio', 'manual'].contains(values[site])) {
            savedSites[site] = values[site];
          }
        }
      }
    } on FormatException {
      // Ignore only the malformed preferences, preserving the queue.
    }
    final savedHistory = prefs.getString(_prefHistoryKey);
    final loadedItems = <_QueueEntry>[];
    if (savedHistory != null && savedHistory.isNotEmpty) {
      try {
        final rawList = jsonDecode(savedHistory) as List<dynamic>;
        for (final entry in rawList) {
          if (entry is Map<String, dynamic>) {
            try {
              if (entry.containsKey('failed_extract_url')) {
                final raw = entry['failed_extract_url'];
                final url = raw is String ? _QueueEntry.retryUrl(raw) : null;
                if (url != null) {
                  final login = entry['needs_auth'] == true;
                  loadedItems.add(_QueueEntry.error(ExtractErrorItem(
                    url: url,
                    platform: OfflineExtractor.detectPlatform(url),
                    error: login ? '上次解析需要登录或验证' : '上次解析失败',
                    hint: '可点「重试失败」重新解析。',
                  )));
                }
                continue;
              }
              final media = ExtractedMedia.fromJson(entry);
              if (!entry.containsKey('delivered')) {
                media.isCompleted = media.alreadyDownloaded = false;
                if (media.savedPath != null) media.statusText = '旧版保存记录，完整性待核对';
              }
              loadedItems.add(_QueueEntry.media(media));
            } on TypeError {
              // A single incompatible record must not discard later tasks.
              continue;
            }
          }
        }
      } catch (_) {}
    }

    final effectiveUrl = (savedUrl != null)
        ? savedUrl.trim()
        : OmniDownApiService.defaultBaseUrl();

    if (mounted) {
      setState(() {
        _api = OmniDownApiService(
          effectiveUrl,
          customSaveDir: savedDir,
        );
        if (savedTpl != null && savedTpl.trim().isNotEmpty) {
          _namingTemplate = savedTpl.trim();
        }
        if (savedOrg != null) _organizeByPlatform = savedOrg;
        if (savedPreset != null &&
            ['best', 'audio', 'manual'].contains(savedPreset)) {
          _preset = savedPreset;
        }
        if (savedAuto != null) _autoDownload = savedAuto;
        _forceH264 = savedH264 == true && !_api.isStandaloneMode;
        if (savedH264 == true && _api.isStandaloneMode) {
          _showSnack('直连不支持 H.264 转码，已关闭。下载将保留原编码');
        }
        if (savedConc != null && savedConc >= 1 && savedConc <= 5) {
          _maxConcurrency = savedConc;
        }
        _parallelRanges = prefs.getBool(_prefRangesKey) ?? false;
        _sitePresets = savedSites;
        _queue.addAll(loadedItems);
      });
    }

    if (!mounted) return;
    if (savedH264 == true && _api.isStandaloneMode) {
      await prefs.setBool(_prefH264Key, false);
    }
    if (loadedItems.isNotEmpty) await _persistHistory();
    if (!mounted) return;
    final startupApi = _api;
    final savedKey = await _vault.readServerKey(startupApi.baseUrl);
    final savedCookies = await _vault.readLocalCookies();
    if (!mounted) return;
    if (startupApi == _api) {
      setState(() {
        _keyUnreadable = !savedKey.readable;
        _cookiesUnreadable = savedCookies == null;
        startupApi.apiKey = savedKey.key;
        startupApi.localCookies = {...?savedCookies, ...startupApi.localCookies};
      });
    }
  }

  Future<void> _finishStartup() async {
    if (!mounted) return;
    final pendingLogin = await _vault.consumePendingWebLogin();
    if (mounted && pendingLogin != null && pendingLogin.platform != null) {
      final spec = CredentialVault.platformById(pendingLogin.platform!);
      if (spec != null) await _storeLogin(spec, pendingLogin.cookie);
    }
    if (!mounted) return;
    _setupAndroidShareChannel();
    if (_isAndroid && !Platform.environment.containsKey('FLUTTER_TEST')) {
      _mediaChannel.invokeMethod('requestNotificationPermission').catchError((_) {});
    }
    _setupDesktopChannel();

    await _sidecar.ensureLocalBackendIfNeeded(_api.baseUrl);
    if (_isAndroid &&
        _runningDownloads == 0 &&
        !Platform.environment.containsKey('FLUTTER_TEST')) {
      unawaited(
        _api.resolveDownloadDirectory().then((dir) => cleanupOrphanMuxTemps(dir)).catchError((_) {}),
      );
    }
    await _refreshHealth();
    await _checkClipboardForLinks();
  }

  // Serialize writes so an older progress update cannot overwrite a completion.
  Future<void> saveQueueCheckpoint() {
    final write = _historyWrites.then((_) async {
      final prefs = await SharedPreferences.getInstance();
      var completed = 0;
      final rows = <Map<String, dynamic>>[];
      for (final entry in _queue) {
        final item = entry.media;
        if (item == null) {
          final err = entry.error!;
          final url = _QueueEntry.retryUrl(err.url);
          if (url != null) {
            rows.add({
              'failed_extract_url': url,
              if (CredentialVault.looksLikeLoginError(err.error, err.hint))
                'needs_auth': true,
            });
          }
        } else if (!item.canClearHistory || ++completed <= 60) {
          rows.add(item.toJson());
        }
      }
      if (!await prefs.setString(_prefHistoryKey, jsonEncode(rows))) {
        throw const DownloadFailure('无法保存任务进度，请检查空间后重试');
      }
    });
    // Exports must see failures, but a failed write must not block later writes.
    _historyWrites = write.catchError((Object _) {});
    return write;
  }

  Future<void> _persistHistory() {
    return saveQueueCheckpoint().catchError((Object _) {
      if (!_historyWarning) _showSnack('无法保存任务记录，退出后可能需要重新解析', isError:true);
      _historyWarning = true;
    });
  }

  bool _validServer(String input) {
    if (input.trim().isEmpty) return true;
    final uri = Uri.tryParse(input.trim());
    return uri != null && ['https','http'].contains(uri.scheme) && uri.host.isNotEmpty &&
        uri.userInfo.isEmpty && !uri.hasQuery && !uri.hasFragment;
  }

  void _setupAndroidShareChannel() {
    if (kIsWeb || !Platform.isAndroid) return;
    _shareChannel.setMethodCallHandler((call) async {
      if (call.method == 'onSharedText') {
        final text = call.arguments?.toString();
        if (text != null && text.trim().isNotEmpty) {
          _handleIncomingExternalText(text.trim(), '已接收系统分享链接，正在解析…');
        }
      }
    });
    _shareChannel.invokeMethod<String>('getInitialSharedText').then((text) {
      if (text != null && text.trim().isNotEmpty) {
        _handleIncomingExternalText(text.trim(), '已接收系统分享链接，正在解析…');
      }
    }).catchError((_) {});
  }

  void _setupDesktopChannel() {
    if (!_isDesktop) return;
    _desktopChannel.setMethodCallHandler((call) async {
      if (call.method == 'onDroppedText') {
        final text = call.arguments?.toString();
        if (text != null && text.trim().isNotEmpty) {
          _handleIncomingExternalText(text.trim(), '已捕获拖入链接，正在解析…');
        }
      } else if (call.method == 'onMenuPasteExtract') {
        final data = await Clipboard.getData(Clipboard.kTextPlain);
        final text = (data?.text ?? '').trim();
        if (text.isNotEmpty) {
          _handleIncomingExternalText(text, '菜单栏剪贴板极速解析中…');
        }
      } else if (call.method == 'onAppWillTerminate') {
        for (final tok in _activeTokens.values) {
          tok.pause();
        }
        unawaited(_persistHistory());
        _sidecar.dispose();
      }
    });
  }

  Future<void> _toggleAlwaysOnTop() async {
    if (!_isDesktop) return;
    final next = !_alwaysOnTop;
    try {
      await _desktopChannel.invokeMethod('setAlwaysOnTop', next);
      setState(() => _alwaysOnTop = next);
      _showSnack(next ? '已开启窗口置顶' : '已取消窗口置顶');
    } catch (_) {}
  }

  Future<void> _toggleCompactMode() async {
    if (!_isDesktop) return;
    final next = !_compactMode;
    try {
      await _desktopChannel.invokeMethod('setCompactMode', next);
      setState(() => _compactMode = next);
    } catch (_) {}
  }

  void _handleIncomingExternalText(String text, String toastMsg) {
    _inputCtrl.text = text;
    _showSnack(toastMsg);
    _runExtract(text);
  }

  Future<void> _checkClipboardForLinks() async {
    try {
      final data = await Clipboard.getData(Clipboard.kTextPlain);
      final text = (data?.text ?? '').trim();
      if (text.isEmpty || text == _lastSeenClipboard) return;
      final hasSupported = RegExp(
        r'https?://(v\.douyin\.com|www\.douyin\.com|www\.iesdouyin\.com|xhslink\.com|xhslink\.cn|www\.xiaohongshu\.com|rednote\.com|v\.kuaishou\.com|www\.kuaishou\.com|weibo\.com|m\.weibo\.cn|x\.com|twitter\.com|t\.co|youtube\.com|youtu\.be|bilibili\.com|www\.bilibili\.com|b23\.tv|mp\.weixin\.qq\.com|channels\.weixin\.qq\.com)',
        caseSensitive: false,
      ).hasMatch(text);
      if (hasSupported && mounted) {
        setState(() {
          _clipboardSuggestion = text;
        });
      }
    } catch (_) {}
  }

  Future<void> _refreshHealth() async {
    if (_api.isStandaloneMode) {
      if (!mounted) return;
      setState(() {
        _healthOk = true;
        _healthStatus = '独立直连已就绪';
      });
      return;
    }
    try {
      final info = await _api.checkHealth();
      if (!mounted) return;
      setState(() {
        _healthOk = true;
        _healthStatus =
            '服务端 v${info['version'] ?? '3.6.1'}${_sidecar.isRunning ? ' · 内置引擎' : ''}';
      });
    } catch (_) {
      if (!mounted) return;
      setState(() {
        _healthOk = _isAndroid;
        _healthStatus = _isAndroid ? '独立直连兜底就绪' : '离线直连就绪';
      });
    }
  }

  Future<void> _savePrefs() async {
    final prefs = await SharedPreferences.getInstance();
    await prefs.setString(_prefServerKey, _api.baseUrl);
    await prefs.setString(_prefSaveDirKey, _api.customSaveDir ?? '');
    await prefs.setString(_prefTemplateKey, _namingTemplate);
    await prefs.setBool(_prefOrganizeKey, _organizeByPlatform);
    await prefs.setString(_prefPresetKey, _preset);
    await prefs.setBool(_prefAutoDlKey, _autoDownload);
    await prefs.setBool(_prefH264Key, _forceH264);
    await prefs.setInt(_prefConcurrencyKey, _maxConcurrency);
    await prefs.setBool(_prefRangesKey, _parallelRanges);
    await prefs.setString(_prefSitesKey, jsonEncode(_sitePresets));
  }

  void _showSnack(String message, {bool isError = false}) {
    if (!mounted) return;
    ScaffoldMessenger.of(context).showSnackBar(
      SnackBar(
        content: Text(message),
        backgroundColor: isError ? const Color(0xFFB33737) : null,
        behavior: SnackBarBehavior.floating,
      ),
    );
  }

  Future<bool> _runExtract(
    [
    String? overrideText,
    bool explicit = false,
    bool clearInput = true,
  ]) async {
    final text = (overrideText ?? _inputCtrl.text).trim();
    if (text.isEmpty) {
      _showSnack('请粘贴视频链接或分享口令', isError: true);
      return false;
    }

    setState(() {
      _isExtracting = true;
      _clipboardSuggestion = null;
      _lastSeenClipboard = text;
    });

    try {
      final api = _api;
      final requestedH264 = _forceH264;
      final result = await api.extract(
        text,
        preset: _preset,
        forceH264: requestedH264,
      );
      if (!mounted) return false;
      if (api != _api) {
        _showSnack('服务设置已更改，请重新解析');
        return false;
      }
      // Replace answered links in the same history write as their new results.
      // A network failure or a missing batch result leaves the old card intact.
      final answered = {
        for (final err in result.errors) err.url,
        for (final item in result.items) item.sourceUrl,
      };
      setState(() {
        _queue.removeWhere((e) => e.error != null && answered.contains(e.error!.url));
        for (final err in result.errors) {
          _queue.insert(0, _QueueEntry.error(err));
        }
        for (final item in result.items) {
          item.parsedService = result.usedOfflineEngine ? null : api.baseUrl;
          if (_api.isStandaloneMode && _queue.any((entry) =>
              entry.media?.sourceUrl == item.sourceUrl &&
              entry.media?.alreadyDownloaded == true)) {
            item.alreadyDownloaded = true;
          }
          _queue.insert(0, _QueueEntry.media(item));
        }
      });
      await _persistHistory();

      if (result.items.isNotEmpty) {
        if (clearInput) _inputCtrl.clear();
        if (!mounted || api != _api) return true;
        final blocked = result.usedOfflineEngine && (requestedH264 || _forceH264);
        _showSnack(blocked
            ? '服务端不可用，直连不支持 H.264 转码。请恢复连接后重新解析，或关闭 H.264 保存原片'
            : result.usedOfflineEngine
                ? '已通过本机离线引擎直连解析 ${result.items.length} 个作品'
                : '成功解析 ${result.items.length} 个任务', isError: blocked);
        if (_autoDownload && _preset != 'manual') {
          for (final item in result.items) {
            final preset = _presetFor(item);
            if (preset == 'manual') continue;
            if (blocked && item.selectedOutput(preset, item.selectedIndex)?.isVideo == true) continue;
            if (!item.shouldSkipOutput(preset,
                explicit: explicit, forceH264: _forceH264, album: _isAndroid,
                history: _queue.map((e) => e.media).whereType<ExtractedMedia>())) {
              _downloadDefault(item);
            }
          }
        }
      } else if (result.errors.isNotEmpty) {
        _showSnack(
          api.isStandaloneMode || result.usedOfflineEngine
              ? '直连解析失败，请查看卡片中的原因和重试建议'
              : '常规解析受限，可点击卡片上的「UGE 深度嗅探」',
          isError: true,
        );
      }
      return true;
    } catch (e) {
      _showSnack('解析请求出错: $e', isError: true);
      return false;
    } finally {
      if (mounted) {
        setState(() {
          _isExtracting = false;
        });
      }
    }
  }

  Future<void> _runUgeSniff([String? overrideUrl]) async {
    final target = (overrideUrl ?? _inputCtrl.text).trim();
    if (target.isEmpty) {
      _showSnack('请先输入需要嗅探的网页地址', isError: true);
      return;
    }
    setState(() => _isExtracting = true);
    _showSnack('正在启动 UGE 无头浏览器嗅探页面媒体流…');
    try {
      final api = _api;
      final media = await api.ugeSniff(target);
      if (!mounted) return;
      if (api != _api) {
        _showSnack('服务设置已更改，请重新解析');
        return;
      }
      media.parsedService = api.baseUrl;
      setState(() {
        _queue.removeWhere((e) => e.error?.url == target);
        _queue.insert(0, _QueueEntry.media(media));
      });
      await _persistHistory();
      _showSnack('UGE 嗅探成功，捕获到 ${media.variants.length} 条流');
    } catch (e) {
      _showSnack('UGE 嗅探失败: $e', isError: true);
    } finally {
      if (mounted) setState(() => _isExtracting = false);
    }
  }

  Future<void> _openPlaylistInspector() async {
    final target = _inputCtrl.text.trim();
    if (target.isEmpty) {
      _showSnack('请先粘贴播放列表、多P合集或博主主页链接', isError: true);
      return;
    }
    setState(() => _isExtracting = true);
    try {
      final res = await _api.inspectPlaylist(target);
      if (!mounted) return;
      if (!res.isPlaylist && res.entries.length == 1) {
        _showSnack('该链接为单个视频，已转入直接解析');
        await _runExtract(res.entries.first.url);
        return;
      }

      await showModalBottomSheet<void>(
        context: context,
        isScrollControlled: true,
        showDragHandle: true,
        builder: (ctx) {
          return StatefulBuilder(
            builder: (ctx, setSheetState) {
              final selCount = res.entries.where((e) => e.selected).length;
              return SafeArea(
                child: Padding(
                  padding: const EdgeInsets.fromLTRB(20, 4, 20, 20),
                  child: Column(
                    mainAxisSize: MainAxisSize.min,
                    crossAxisAlignment: CrossAxisAlignment.stretch,
                    children: [
                      Text(
                        res.playlistTitle,
                        style: const TextStyle(
                            fontSize: 16, fontWeight: FontWeight.w700),
                      ),
                      const SizedBox(height: 4),
                      Wrap(
                        crossAxisAlignment: WrapCrossAlignment.center,
                        spacing: 4,
                        children: [
                          TextButton(
                            onPressed: () {
                              setSheetState(() {
                                for (final e in res.entries) {
                                  e.selected = true;
                                }
                              });
                            },
                            child: const Text('全选'),
                          ),
                          TextButton(
                            onPressed: () {
                              setSheetState(() {
                                for (final e in res.entries) {
                                  e.selected = !e.selected;
                                }
                              });
                            },
                            child: const Text('反选'),
                          ),
                          TextButton(
                            onPressed: () {
                              setSheetState(() {
                                for (final e in res.entries) {
                                  e.selected = !e.alreadyDownloaded;
                                }
                              });
                            },
                            child: const Text('仅选未下载'),
                          ),
                          Text('已选 $selCount / ${res.entries.length}'),
                        ],
                      ),
                      ConstrainedBox(
                        constraints: const BoxConstraints(maxHeight: 340),
                        child: ListView.builder(
                          shrinkWrap: true,
                          itemCount: res.entries.length,
                          itemBuilder: (_, idx) {
                            final entry = res.entries[idx];
                            return CheckboxListTile(
                              dense: true,
                              value: entry.selected,
                              title: Text(
                                '${entry.index}. ${entry.title}',
                                maxLines: 1,
                                overflow: TextOverflow.ellipsis,
                              ),
                              subtitle: entry.alreadyDownloaded
                                  ? const Text('历史已下载过，勾选可重新下载',
                                      style: TextStyle(fontSize: 11))
                                  : null,
                              onChanged: (v) {
                                setSheetState(
                                    () => entry.selected = v ?? false);
                              },
                            );
                          },
                        ),
                      ),
                      const SizedBox(height: 12),
                      FilledButton(
                        onPressed: selCount == 0
                            ? null
                            : () {
                                final urls = res.entries
                                    .where((e) => e.selected)
                                    .map((e) => e.url)
                                    .join('\n');
                                Navigator.pop(ctx);
                                _runExtract(urls, true);
                              },
                        child: Text('批量加入队列 ($selCount)'),
                      ),
                    ],
                  ),
                ),
              );
            },
          );
        },
      );
    } catch (e) {
      _showSnack('读取播放列表/主页失败: $e', isError: true);
    } finally {
      if (mounted) setState(() => _isExtracting = false);
    }
  }

  bool _downloadDefault(ExtractedMedia item) {
    final selected = item.selectedIndex;
    final preset = _presetFor(item);
    final choice = item.selectedOutput(preset, selected);
    if (selected == null && preset != 'audio' &&
        item.mediaKind == 'gallery' && item.gallery.isNotEmpty) {
      if (_isAndroid || item.zipDownloadUrl == null) {
        return _saveAllGalleryToAlbum(item);
      }
      if (item.zipDownloadUrl != null) {
        return _enqueueDownload(
          item,
          item.zipDownloadUrl!,
          '_gallery.zip',
          quality: 'ZIP',
          isVideo: false,
        );
      }
    }
    if (choice == null) {
      _showSnack('没有可用音轨，请手动选择其他格式', isError: true);
      return false;
    }
    return _enqueueDownload(item, choice.url, choice.suffix,
        quality: choice.quality, isVideo: choice.isVideo);
  }

  Future<void> _recordDelivery(ExtractedMedia item, OmniDownApiService api, String outputKey) async {
    item.alreadyDownloaded = true;
    try {
      await api.markArchived(item, outputKey:outputKey);
    } catch (_) {
      _showSnack('文件已保存，去重记录未同步', isError: true);
    }
  }

  bool _saveAllGalleryToAlbum(ExtractedMedia item) {
    if (item.gallery.isEmpty) return false;
    final first = item.albumOutputs.first;
    return _enqueueDownload(
      item,
      first.url,
      first.suffix,
      quality: first.quality,
      isVideo: first.isVideo,
      album: true,
    );
  }

  bool _enqueueDownload(
    ExtractedMedia item,
    String relativeUrl,
    String suffix, {
    String quality = 'HD',
    bool isVideo = true,
    Map<String, dynamic>? jobPayload,
    bool album = false,
  }) {
    if (!item.matchesService(_api.baseUrl)) {
      _showSnack(_sourceWarning(item), isError: true);
      return false;
    }
    if (kIsWeb) {
      _showSnack('Web 版请直接使用内置 Web/PWA 界面下载');
      return false;
    }
    if (item.hasPendingWork) {
      _showSnack('请先继续或取消当前任务，再下载其他规格');
      return false;
    }
    final convert = !album && isVideo && _forceH264 && jobPayload == null;
    if (convert && !_canProcessVideo(item, relativeUrl)) {
      _showSnack('此直链不支持 H.264 转码，请连接服务端重新解析或关闭 H.264 保存原片', isError: true);
      return false;
    }
    item
      ..activeIsVideo = isVideo
      ..activeDownloadUrl = relativeUrl
      ..activeSuffix = convert ? '.mp4' : suffix
      ..activeQuality = quality
      ..activeJobPayload = jobPayload
      ..activeService = _api.baseUrl
      ..activeForceH264 = convert
      ..activeRelativePath = null
      ..jobId = null
      ..requestId = null
      ..progress = 0
      ..savingGallery = album
      ..galleryCursor = 0;
    _schedule(item);
    return true;
  }

  void _schedule(ExtractedMedia item) {
    if (item.isQueued || item.isDownloading) return;
    setState(() {
      item.isCompleted = item.isPaused = item.isFailed = false;
      item.isQueued = true;
      item.statusText = '排队等待中（并发上限 $_maxConcurrency）';
      _waitQueue.add(item);
    });
    unawaited(_persistHistory());
    _pumpWaitQueue();
  }

  void _pumpWaitQueue() {
    while (mounted &&
        _runningDownloads < _maxConcurrency &&
        _waitQueue.isNotEmpty) {
      final next = _waitQueue.removeAt(0);
      if (next.isQueued) unawaited(_executeDownload(next));
    }
  }

  void _notifyAndroidProgress(ExtractedMedia item, bool ongoing) {
    if (!_isAndroid || Platform.environment.containsKey('FLUTTER_TEST')) return;
    _mediaChannel
        .invokeMethod('updateDownloadNotification', {
          'taskId': item.queueId,
          'title': item.title,
          'status': item.statusText,
          'progress': (item.progress * 100).round().clamp(0, 100),
          'ongoing': ongoing,
        })
        .catchError((_) {
          if (ongoing && !_backgroundWarning) {
            _backgroundWarning = true;
            _showSnack('系统未允许后台服务，请保持应用在前台', isError: true);
          }
        });
  }

  bool _backgroundWarning = false;

  Future<void> _releaseExport(String key, String path, {bool cancel = false}) async {
    final args = {'path': path, 'transferKey': key};
    try {
      await saveQueueCheckpoint();
      if (cancel) await _mediaChannel.invokeMethod('discardExport', args);
      await _mediaChannel.invokeMethod('forgetExport', args);
    } on Exception {
      // Keep the receipt when history or storage is unavailable.
      if (mounted) _showSnack('未能保存导出状态或清理暂存文件', isError: true);
    }
  }

  Future<String> _exportMedia(String path, String key) async {
    if (!_isAndroid) return path;
    try {
      final saved = await _mediaChannel.invokeMethod<String>(
        'exportToPublicMediaStore',
        {'path': path, 'transferKey': key},
      );
      if (saved != null && saved.trim().isNotEmpty) return saved;
    } on PlatformException {
      // Keep the private file. Retrying the export does not re-download it.
    }
    throw const DownloadFailure('导出失败，文件仍在应用内，请检查空间后重试');
  }

  Future<void> _refreshOutput(
    OmniDownApiService api,
    ExtractedMedia item,
    DownloadCancelToken token,
  ) async {
    if (item.sourceUrl.isEmpty) throw const DownloadFailure('原始地址缺失，请重新解析');
    final result = await api.extract(
      item.sourceUrl,
      preset: 'manual',
      forceH264: item.activeForceH264,
    );
    token.check();
    final fresh = result.items
        .where((v) => v.sourceUrl == item.sourceUrl)
        .singleOrNull;
    if (fresh == null || !item.refreshOutput(fresh)) {
      throw const DownloadFailure('无法确认原规格，请取消后重新解析并选择');
    }
    await _persistHistory();
  }

  Future<void> _executeDownload(ExtractedMedia item) async {
    _runningDownloads++;
    final api = _api;
    final token = DownloadCancelToken();
    _activeTokens[item.queueId] = token;
    setState(() {
      item.isQueued = false;
      item.isDownloading = true;
      item.statusText = item.pendingExport != null ? '重新导出中…' : '正在核对任务和文件…';
    });
    _notifyAndroidProgress(item, true);
    final ticker = Stopwatch()..start();
    var lastCheckpoint = 0;
    var lastNotification = 0;
    final count = item.savingGallery ? item.albumOutputs.length : 1;
    final publish = _isAndroid && (api.customSaveDir?.trim().isEmpty ?? true);
    String? completedExport;
    try {
      if (item.activeService != null && item.activeService != api.baseUrl) {
        throw const DownloadFailure('服务地址已改变，请切回原服务继续或取消任务');
      }
      if (count == 0 ||
          item.galleryCursor < 0 ||
          item.galleryCursor > count ||
          (item.galleryCursor == count && item.savedPath == null)) {
        throw const DownloadFailure('无法确认已保存的文件，请重新解析');
      }
      for (
        var i = item.savingGallery ? item.galleryCursor : 0;
        i < count;
        i++
      ) {
        token.check();
        if (item.savingGallery) {
          final target = item.albumOutputs[i];
          item
            ..activeDownloadUrl = target.url
            ..activeSuffix = target.suffix
            ..activeQuality = target.quality
            ..activeIsVideo = target.isVideo;
        }
        final relative = item.activeRelativePath ??=
            OmniDownApiService.formatRelativePathFromTemplate(
              template: _namingTemplate,
              item: item,
              suffix: item.activeSuffix!,
              quality: item.activeQuality ?? 'HD',
              organizeByPlatform: _organizeByPlatform,
            );
        final recovered = await recoverExport(item, (key, path) async {
          if (!publish) return null;
          return _mediaChannel.invokeMethod<String>('recoverExport', {
            'path': path, 'transferKey': key,
          });
        });
        await _persistHistory();
        for (var refreshes = 0; item.pendingExport == null; refreshes++) {
          token.check();
          try {
            final activeVariant = item.savingGallery
                ? null
                : item.variantForUrl(item.activeDownloadUrl!);
            item.pendingExport = await api.downloadToDevice(
              relativeOrFullUrl: item.activeDownloadUrl!,
              relativeTargetPath: relative,
              transferKey: item.transferKey,
              item: item,
              onCheckpoint: _persistHistory,
              cancelToken: token,
              forceH264: item.activeForceH264,
              isVideo: item.activeIsVideo,
              dashAudioUrl: activeVariant?.dashAudioUrl,
              isHls: activeVariant?.isHls ?? false,
              parallelRanges: _parallelRanges && !item.savingGallery,
              extraHeaders: item.directHeaders,
              customJobPayload: item.activeJobPayload,
              onProgress: (progress, label) {
                if (!mounted || token.isCanceled || token.isPaused) return;
                setState(() {
                  item.progress = ((i + progress) / count).clamp(0.0, 0.99);
                  item.statusText = item.savingGallery
                      ? '${i + 1}/$count · $label'
                      : label;
                });
                final now = ticker.elapsedMilliseconds;
                if (now - lastNotification >= 750) {
                  lastNotification = now;
                  _notifyAndroidProgress(item, true);
                }
                if (now - lastCheckpoint >= 2000) {
                  lastCheckpoint = now;
                  unawaited(_persistHistory());
                }
              },
            );
          } on DownloadFailure catch (e) {
            if (!e.expired || refreshes > 0) rethrow;
            token.check();
            await _refreshOutput(api, item, token);
          }
        }
        final key = item.transferKey;
        final path = item.pendingExport!;
        if (publish) {
          await saveQueueCheckpoint();
        } else {
          await _persistHistory();
        }
        token.check();
        item.savedPath = recovered ?? (publish ? await _exportMedia(path, key) : path);
        if (item.savingGallery) {
          item.pendingExport = null;
          item.galleryCursor = i + 1;
          item.activeRelativePath = null;
          if (publish) {
            await _releaseExport(key, path);
          } else {
            await _persistHistory();
          }
        } else if (publish) {
          // Concurrent progress writes must retain the receipt until the
          // single-file task stops serializing an in-flight transfer.
          completedExport = path;
        } else {
          item.pendingExport = null;
        }
      }
      if (token.isCanceled) throw const DownloadCanceledException();
      final outputKey = item.confirmDelivery();
      item
        ..isCompleted = outputKey != null
        ..progress = 1
        ..jobId = null
        ..requestId = null
        ..statusText = outputKey == null ? '已保存所选文件，作品其余内容仍可下载' :
            item.savingGallery ? '已保存全部 $count 项图片和实况' : '已保存所选作品';
      if (outputKey != null) {
        // A completed row must never be persisted with pending_export set
        // while the archive request is in flight.
        if (completedExport != null) item.pendingExport = null;
        await _recordDelivery(item, api, outputKey);
      }
    } on DownloadPausedException catch (paused) {
      if (token.isCanceled) completedExport = null;
      await handleDownloadPause(item, token, paused, () => _discard(item, api));
    } on DownloadCanceledException {
      completedExport = null;
      await _discard(item, api);
    } catch (e) {
      if (token.isCanceled) {
        await _discard(item,api);
        return;
      }
      item.isFailed = true;
      final detail = e is DownloadFailure
          ? e.message
          : e is FileSystemException
          ? '请检查保存目录和磁盘空间'
          : '请检查网络或重新解析';
      final prefix = item.savingGallery
          ? '已保存 ${item.galleryCursor}/$count 项，'
          : '';
      item.statusText = '$prefix$detail';
      _showSnack(item.statusText, isError: true);
    } finally {
      item.isDownloading = false;
      if (completedExport != null && !item.isFailed) {
        item.pendingExport = null;
        unawaited(_releaseExport(item.transferKey, completedExport));
      }
      _activeTokens.remove(item.queueId);
      _runningDownloads--;
      _notifyAndroidProgress(item, false);
      if (mounted) setState(() {});
      if (completedExport == null || item.isFailed) unawaited(_persistHistory());
      _pumpWaitQueue();
    }
  }

  bool _canPauseItem(ExtractedMedia m) =>
      m.isQueued || (m.isDownloading && _activeTokens.containsKey(m.queueId));

  bool _canStartPendingItem(ExtractedMedia m) {
    if (m.isCompleted || m.isDownloading || m.isQueued || m.isFailed) {
      return false;
    }
    if (m.isPaused) return m.canResumeOn(_api.baseUrl);
    return !m.hasPendingWork && m.matchesService(_api.baseUrl);
  }

  bool _canRetryFailedMedia(ExtractedMedia m) {
    if (!m.isFailed) return false;
    if (m.cancelPending) return true;
    if (m.activeDownloadUrl != null && m.activeSuffix != null) {
      return m.canResumeOn(_api.baseUrl);
    }
    return m.matchesService(_api.baseUrl);
  }

  void _pauseAllActive() {
    final active = _queue
        .map((e) => e.media)
        .whereType<ExtractedMedia>()
        .where(_canPauseItem)
        .toList();
    for (final m in active) {
      _pauseItem(m);
    }
    if (active.isNotEmpty) {
      _showSnack('已暂停 ${active.length} 个任务');
    }
  }

  void _startAllPending() {
    var started = 0;
    for (final entry in List<_QueueEntry>.from(_queue)) {
      final m = entry.media;
      if (m == null || !_canStartPendingItem(m)) {
        continue;
      }
      if (m.isPaused && m.canResumeOn(_api.baseUrl)) {
        _resumeItem(m);
        started++;
      } else if (!m.isPaused && !m.hasPendingWork) {
        if (_downloadDefault(m)) started++;
      }
    }
    if (started > 0) {
      _showSnack('已加入下载队列 $started 项');
    }
  }

  Future<void> _retryAllFailed() async {
    final failedEntries = _queue
        .where((e) =>
            e.error != null ||
            (e.media != null && _canRetryFailedMedia(e.media!)))
        .toList();
    if (failedEntries.isEmpty) return;
    final errorUrls = <String>{};
    var mediaRetried = 0;
    var cancelsRetried = 0;
    for (final entry in failedEntries) {
      if (entry.error != null) {
        errorUrls.add(entry.error!.url);
      } else if (entry.media != null) {
        final m = entry.media!;
        if (m.cancelPending) {
          // Never re-download a task waiting for cancel confirmation.
          await _cancelItem(m);
          cancelsRetried++;
        } else if (m.canResumeOn(_api.baseUrl)) {
          _resumeItem(m);
          mediaRetried++;
        } else if (m.matchesService(_api.baseUrl)) {
          if (_downloadDefault(m)) mediaRetried++;
        }
      }
    }
    if (mediaRetried > 0 || cancelsRetried > 0) {
      final parts = <String>[
        if (mediaRetried > 0) '重试 $mediaRetried 个失败下载',
        if (cancelsRetried > 0) '重试 $cancelsRetried 个取消确认',
      ];
      _showSnack('正在${parts.join('，')}');
    }
    if (errorUrls.isNotEmpty) {
      // Keep original error cards intact until extraction actually succeeds so
      // timeouts/network drops never lose failed URLs; also don't wipe user input.
      await _runExtract(errorUrls.join('\n'), false, false);
    }
  }

  void _pauseItem(ExtractedMedia item) {
    if (item.isQueued) {
      _waitQueue.remove(item);
      setState(() {
        item.isQueued = false;
        item.isPaused = true;
        item.statusText = '已暂停排队';
      });
      unawaited(_persistHistory());
    } else {
      _activeTokens[item.queueId]?.pause();
    }
  }

  void _resumeItem(ExtractedMedia item) {
    if (item.activeDownloadUrl == null || item.activeSuffix == null) {
      _showSnack('任务信息不完整，请取消后重新解析', isError: true);
      return;
    }
    _schedule(item);
  }

  Future<void> _discard(ExtractedMedia item, OmniDownApiService api) async {
    final path = item.pendingExport;
    if (item.activeRelativePath != null || item.jobId != null || item.requestId != null) {
      final sameServer = api.baseUrl == item.activeService;
      try {
        if (!sameServer && (item.jobId != null || item.requestId != null)) {
          throw const DownloadFailure('请切回原服务');
        }
        await api.cancelTransfer(item, item.transferKey);
      } catch (_) {
        item
          ..isFailed = true
          ..isPaused = false
          ..cancelPending = true
          ..statusText = sameServer ? '取消尚未确认，请检查网络后重试' : '请切回原服务重试取消';
        _showSnack(item.statusText, isError:true);
        return;
      }
    }
    item.cancelPending = false;
    item
      ..isQueued = false
      ..isFailed = false
      ..isPaused = false
      ..jobId = null
      ..requestId = null
      ..pendingExport = null
      ..activeRelativePath = null
      ..progress = 0
      ..statusText = '已取消';
    if (_isAndroid && path != null && (api.customSaveDir?.trim().isEmpty ?? true)) {
      item.isDownloading = false;
      // Let the caller retire its token before a new request can start. The
      // serialized checkpoint and path match protect a newer attempt.
      unawaited(_releaseExport(item.transferKey, path, cancel: true));
    }
  }

  Future<void> _cancelItem(ExtractedMedia item) async {
    if (!item.hasPendingWork) return;
    _waitQueue.remove(item);
    final token = _activeTokens[item.queueId];
    if (token != null) {
      token.cancel();
      return;
    }
    if (item.isDownloading) return;
    setState(() {
      item.isDownloading = true;
      item.isQueued = false;
    });
    await _discard(item, _api);
    item.isDownloading = false;
    if (mounted) setState(() {});
    await _persistHistory();
  }

  Future<void> _openFile(String path) async {
    try {
      if (_isAndroid && path.startsWith('content://')) {
        await _mediaChannel.invokeMethod('openMedia', {'path': path});
      } else {
        await OmniDownApiService.openSavedFile(path);
      }
    } catch (_) {
      _showSnack('无法打开文件，请确认文件仍在保存目录中', isError: true);
    }
  }

  Widget _preview(
    ExtractedMedia item,
    String path,
    OmniPalette p,
    IconData icon,
  ) {
    Widget fallback() => ColoredBox(
      color: p.inset,
      child: Icon(icon, color: p.textMuted, size: 22),
    );
    if (path.isEmpty || !item.matchesService(_api.baseUrl)) return fallback();
    final url = _api.resolveUrl(path);
    if (_api.isServiceUrl(url) && _api.headersFor(url).isNotEmpty) {
      if (_previews.length >= 80 && !_previews.containsKey(url)) {
        _previews.remove(_previews.keys.first);
      }
      final bytes = _previews.putIfAbsent(url, () => _api.thumbnail(url));
      return FutureBuilder<Uint8List>(
        future: bytes,
        builder: (_, snapshot) => snapshot.hasData
            ? Image.memory(
                snapshot.data!,
                fit: BoxFit.cover,
                errorBuilder: (_, _, _) => fallback(),
              )
            : fallback(),
      );
    }
    return Image.network(
      url,
      fit: BoxFit.cover,
      headers: {
        for (final h
            in (item.directHeaders ?? const <String, String>{}).entries)
          if (const {
            'user-agent',
            'referer',
            'origin',
          }.contains(h.key.toLowerCase()))
            h.key: h.value.split('?').first,
      },
      errorBuilder: (_, _, _) => fallback(),
    );
  }

  Future<void> _showDiagnostics(BuildContext context) async {
    String text;
    try {
      final info = await _api.diagnostics();
      final dns = switch (info['dns']) {
        'ok' => '正常',
        'fake_ip' => 'Fake-IP（可用）',
        'reserved' => '保留地址，请检查服务端网络',
        _ => '无法解析',
      };
      text = [
        'DNS · $dns',
        for (final name in ['FFmpeg', 'FFprobe', 'aria2'])
          '$name · ${info['${name.toLowerCase()}_available'] == true ? '可用' : '未检测到'}',
        info['chromium_available'] == true
            ? '深度嗅探浏览器 · 可用'
            : '深度嗅探浏览器不可用，可在服务端安装 Chrome 或 Edge，或使用浏览器扩展',
        info['js_runtime_available'] == true
            ? '脚本运行环境 · 可用'
            : '缺少脚本运行环境，YouTube 可能无法解析',
        if (info['proxy_configured'] == true) '出站代理 · 已配置',
        if (info['fake_ip_allowed'] == true) 'Fake-IP 兼容 · 已开启',
      ].join('\n');
    } catch (_) {
      text = '无法连接诊断接口，请检查已保存的服务地址、密钥和服务端版本。';
    }
    if (!context.mounted) return;
    await showDialog<void>(
      context: context,
      builder: (ctx) => AlertDialog(
        title: const Text('服务端自检'),
        content: Text(text),
        actions: [
          TextButton(
            onPressed: () => Navigator.pop(ctx),
            child: const Text('关闭'),
          ),
        ],
      ),
    );
  }

  Future<void> _storeLogin(AuthPlatformSpec spec, String cookie) async {
    final saved = await _vault.updateLocalCookies({spec.id: cookie});
    if (!mounted) return;
    setState(() {
      if (saved == null) {
        _sessionCookies[spec.id] = cookie;
      } else {
        _sessionCookies.remove(spec.id);
        _cookiesUnreadable = false;
      }
      _api.localCookies = {...(saved ?? _api.localCookies), ..._sessionCookies};
    });
    _showSnack(
      saved == null
          ? '${spec.label} 安全存储失败，仅本次会话可用'
          : '${spec.label} 凭证已保存到本机，尚未验证。需要时可在设置中逐站同步',
      isError: saved == null,
    );
  }

  Future<bool> _performNativeWebLogin(
    AuthPlatformSpec spec, {
    String? retryUrl,
  }) async {
    final loginApi = _api;
    if (_loginInProgress) return false;
    _loginInProgress = true;
    try {
      final res = await _vault.openNativeWebLogin(spec);
      if (res == null || res.cookie.isEmpty) return false;
      await _storeLogin(spec, res.cookie);
      if (retryUrl != null && mounted && loginApi == _api && _api.isStandaloneMode) {
        await _runExtract(retryUrl, false, false);
      }
      return true;
    } catch (_) {
      if (mounted) _showSnack('网页登录失败，请重试', isError: true);
      return false;
    } finally {
      _loginInProgress = false;
    }
  }

  Future<void> _openSettingsDialog({bool expandAuth = false}) async {
    final startup = _startupCredentials;
    if (startup != null) {
      if (_waitingForSettings) return;
      _waitingForSettings = true;
      try {
        await startup;
      } finally {
        _waitingForSettings = false;
      }
      if (!mounted) return;
    }
    final p = OmniPalette.of(widget.isDark);
    final target = _api;
    if (_keyUnreadable) {
      final retry = await _vault.readServerKey(target.baseUrl);
      if (!mounted || target != _api) return;
      _keyUnreadable = !retry.readable;
      if (retry.readable) target.apiKey = retry.key;
    }
    if (_cookiesUnreadable) {
      final retry = await _vault.readLocalCookies();
      if (!mounted || target != _api) return;
      _cookiesUnreadable = retry == null;
      if (retry != null) target.localCookies = {...retry, ..._sessionCookies};
    }
    final savedKey = target.apiKey ?? '';
    final savedUrl = target.baseUrl.replaceFirst(RegExp(r'/+$'), '');
    final serverCtrl = TextEditingController(text: target.baseUrl);
    final apiKeyCtrl = TextEditingController(text: _api.apiKey ?? '');
    final saveDirCtrl = TextEditingController(text: _api.customSaveDir ?? '');
    final tplCtrl = TextEditingController(text: _namingTemplate);
    final manualCookieCtrls = <String, TextEditingController>{
      for (final spec in CredentialVault.platforms)
        spec.id: TextEditingController(),
    };
    var clearAllLocalCookies = false;
    var showManualPaste = false;
    var saving = false;
    var editingRevision = 0;
    var lookupFailed = _keyUnreadable;
    var sheetClosed = false;
    bool canUseTarget() => mounted && !sheetClosed && !saving &&
        target == _api && !target.isStandaloneMode && !_keyUnreadable &&
        !lookupFailed && (target.apiKey ?? '') == savedKey &&
        serverCtrl.text.trim().replaceFirst(RegExp(r'/+$'), '') == savedUrl &&
        apiKeyCtrl.text.trim() == savedKey;
    var apiKeyDirty = false;
    var settingKeyProgrammatically = false;
    var lookupSeq = 0;
    var pickingDir = false;
    var orgPlatform = _organizeByPlatform;
    var conc = _maxConcurrency;
    var parallel = _parallelRanges;
    var editSites = false;
    final sitePresets = Map.of(_sitePresets);
    var updatingKernel = false;
    var showCookies = expandAuth;

    Map<String, dynamic> cookieStatus = {};
    List<dynamic> localBrowsers = [];
    if (canUseTarget()) {
      try {
        final res = await target.fetchCookieStatus();
        if (!canUseTarget()) return;
        cookieStatus = (res['cookies'] as Map<String, dynamic>? ?? {});
        localBrowsers = (res['local_browsers'] as List<dynamic>? ?? []);
      } catch (_) {}
    }

    int configuredCookieCount() {
      var n = 0;
      for (final spec in CredentialVault.platforms) {
        if (canUseTarget() && cookieStatus[spec.id]?['configured'] == true ||
            (_api.localCookies[spec.id]?.isNotEmpty ?? false)) {
          n++;
        }
      }
      return n;
    }

    void Function(void Function())? sheetSetState;
    var lastServerCandidate = savedUrl;
    var lastApiKeyText = apiKeyCtrl.text;

    void onApiKeyChanged() {
      if (settingKeyProgrammatically) return;
      final current = apiKeyCtrl.text;
      if (current == lastApiKeyText) return;
      lastApiKeyText = current;
      apiKeyDirty = true;
      editingRevision++;
      sheetSetState?.call(() {});
    }

    void onServerUrlChanged() {
      final candidate = serverCtrl.text.trim().replaceFirst(RegExp(r'/+$'), '');
      if (candidate == lastServerCandidate) return;
      lastServerCandidate = candidate;
      final seq = ++lookupSeq;
      apiKeyDirty = false;
      editingRevision++;
      lookupFailed = false;
      // Clear the previous server's key synchronously before the async vault lookup
      // so clicking Save immediately can never write server A's key under server B.
      settingKeyProgrammatically = true;
      apiKeyCtrl.clear();
      lastApiKeyText = '';
      settingKeyProgrammatically = false;
      sheetSetState?.call(() {});
      if (candidate.isEmpty) {
        return;
      }
      unawaited(_vault.readServerKey(candidate).then((saved) {
        if (sheetClosed || seq != lookupSeq || apiKeyDirty) return;
        lookupFailed = !saved.readable;
        final value = saved.key ?? '';
        settingKeyProgrammatically = true;
        apiKeyCtrl.text = value;
        lastApiKeyText = value;
        settingKeyProgrammatically = false;
        sheetSetState?.call(() {});
      }));
    }

    apiKeyCtrl.addListener(onApiKeyChanged);
    serverCtrl.addListener(onServerUrlChanged);

    void disposeControllers() {
      if (sheetClosed) return;
      sheetClosed = true;
      serverCtrl.removeListener(onServerUrlChanged);
      apiKeyCtrl.removeListener(onApiKeyChanged);
      apiKeyCtrl.clear();
      for (final ctrl in manualCookieCtrls.values) {
        ctrl.clear();
        ctrl.dispose();
      }
      serverCtrl.dispose();
      apiKeyCtrl.dispose();
      saveDirCtrl.dispose();
      tplCtrl.dispose();
    }

    if (!mounted) {
      disposeControllers();
      return;
    }
    await showModalBottomSheet<void>(
      context: context,
      isScrollControlled: true,
      showDragHandle: true,
      builder: (ctx) {
        return _SheetLifecycle(
          onDispose: disposeControllers,
          child: StatefulBuilder(
            builder: (ctx, setSheetState) {
              sheetSetState = setSheetState;
              final cookieCount = configuredCookieCount();
              final remoteEnabled = canUseTarget();
              final supportsNativeFolderPicker =
                  !kIsWeb &&
                  (defaultTargetPlatform == TargetPlatform.macOS ||
                      defaultTargetPlatform == TargetPlatform.windows);
              return Padding(
              padding: EdgeInsets.only(
                left: 20,
                right: 20,
                top: 4,
                bottom: MediaQuery.of(ctx).viewInsets.bottom + 24,
              ),
              child: SingleChildScrollView(
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.stretch,
                  mainAxisSize: MainAxisSize.min,
                  children: [
                    Row(
                      children: [
                        Expanded(
                          child: Column(
                            crossAxisAlignment: CrossAxisAlignment.start,
                            children: [
                              Text(
                                '偏好与引擎设置',
                                style: TextStyle(
                                  fontSize: 17,
                                  fontWeight: FontWeight.w700,
                                  letterSpacing: -0.3,
                                  color: p.textPrimary,
                                ),
                              ),
                              const SizedBox(height: 2),
                              Text(
                                '文件归档规则 · 独立/远端双引擎 · 平台凭证',
                                style: TextStyle(
                                  fontSize: 12,
                                  color: p.textMuted,
                                ),
                              ),
                            ],
                          ),
                        ),
                        Container(
                          padding: const EdgeInsets.symmetric(
                              horizontal: 8, vertical: 3),
                          decoration: BoxDecoration(
                            color: p.elevated,
                            borderRadius: BorderRadius.circular(99),
                            border: Border.all(color: p.hairline),
                          ),
                          child: Text(
                            'v${const String.fromEnvironment('FLUTTER_BUILD_NAME', defaultValue: '3.6.1')}',
                            style: TextStyle(
                              fontSize: 11,
                              fontWeight: FontWeight.w600,
                              color: p.accent,
                            ),
                          ),
                        ),
                      ],
                    ),
                    const SizedBox(height: 16),

                    const ClientUpdateButton(),
                    const SizedBox(height: 12),
                    // Group 1: Storage & Naming
                    Container(
                      padding: const EdgeInsets.all(14),
                      decoration: BoxDecoration(
                        color: p.elevated.withValues(alpha: p.isDark ? 0.35 : 0.42),
                        borderRadius: BorderRadius.circular(15),
                        border: Border.all(color: p.hairline),
                      ),
                      child: Column(
                        crossAxisAlignment: CrossAxisAlignment.stretch,
                        children: [
                          OmniInsetField(
                            palette: p,
                            controller: tplCtrl,
                            label: '文件命名模板（支持 / 自动分目录）',
                            helper: '可用变量：{platform} {author} {title} {quality} {date}',
                          ),
                          const SizedBox(height: 12),
                          OmniInsetField(
                            palette: p,
                            controller: saveDirCtrl,
                            label: '自定义存储路径（可选）',
                            hint: _isAndroid
                                ? '留空自动导出到系统相册，指定目录则只保存到该目录'
                                : '留空默认保存至系统 Downloads/OmniDown',
                          ),
                          if (supportsNativeFolderPicker) ...[
                            const SizedBox(height: 8),
                            Align(
                              alignment: Alignment.centerRight,
                              child: OmniMicroPillButton(
                                palette: p,
                                icon: Icons.folder_open_rounded,
                                label: pickingDir ? '选择中…' : '选择文件夹',
                                onTap: pickingDir
                                    ? null
                                    : () async {
                                        setSheetState(() => pickingDir = true);
                                        try {
                                          final picked = await _desktopChannel
                                              .invokeMethod<String>(
                                            'pickDirectory',
                                            saveDirCtrl.text.trim().isEmpty
                                                ? null
                                                : saveDirCtrl.text.trim(),
                                          );
                                          if (!ctx.mounted) return;
                                          if (picked != null &&
                                              picked.trim().isNotEmpty) {
                                            setSheetState(() {
                                              saveDirCtrl.text = picked.trim();
                                            });
                                          }
                                        } catch (e) {
                                          _showSnack('打开目录选择器失败：$e',
                                              isError: true);
                                        } finally {
                                          if (ctx.mounted) {
                                            setSheetState(
                                                () => pickingDir = false);
                                          }
                                        }
                                      },
                              ),
                            ),
                          ],
                          const SizedBox(height: 12),
                          Row(
                            mainAxisAlignment: MainAxisAlignment.spaceBetween,
                            children: [
                              Text(
                                '按平台自动分文件夹归档',
                                style: TextStyle(
                                  fontSize: 13,
                                  fontWeight: FontWeight.w500,
                                  color: p.textPrimary,
                                ),
                              ),
                              OmniTogglePill(
                                palette: p,
                                label: orgPlatform ? '已开启' : '关闭',
                                value: orgPlatform,
                                onChanged: (v) =>
                                    setSheetState(() => orgPlatform = v),
                              ),
                            ],
                          ),
                          const SizedBox(height: 10),
                          Row(
                            mainAxisAlignment: MainAxisAlignment.spaceBetween,
                            children: [
                              Text(
                                '同时下载并发数',
                                style: TextStyle(
                                  fontSize: 13,
                                  fontWeight: FontWeight.w500,
                                  color: p.textPrimary,
                                ),
                              ),
                              OmniSegmentedCapsule<int>(
                                palette: p,
                                items: const [
                                  (1, '1'),
                                  (2, '2'),
                                  (3, '3'),
                                  (5, '5'),
                                ],
                                selected: conc,
                                onChanged: (v) =>
                                    setSheetState(() => conc = v),
                              ),
                            ],
                          ),
                          const SizedBox(height: 12),
                          Align(
                            alignment: Alignment.centerLeft,
                            child: OmniTogglePill(
                              palette: p,
                              label: '大文件分段下载',
                              value: parallel,
                              onChanged: (v) => setSheetState(() => parallel = v),
                            ),
                          ),
                          const SizedBox(height: 5),
                          Text('支持断点校验的直链文件达到 16 MiB 时，最多同时下载 3 段。',
                              style: TextStyle(fontSize: 11.5, color: p.textSecondary)),
                          const SizedBox(height: 10),
                          Align(
                            alignment: Alignment.centerLeft,
                            child: OmniMicroPillButton(
                              palette: p,
                              icon: editSites ? Icons.expand_less : Icons.expand_more,
                              label: '按站点设置下载偏好',
                              onTap: () => setSheetState(() => editSites = !editSites),
                            ),
                          ),
                          if (editSites) ...[
                            const SizedBox(height: 8),
                            Text('跟随底部预设，或为各站单独选择。手动模式下不会自动下载。',
                                style: TextStyle(fontSize: 12, color: p.textSecondary)),
                            for (final spec in CredentialVault.platforms)
                              Padding(
                                key: ValueKey('preset-${spec.id}'),
                                padding: const EdgeInsets.only(top: 10),
                                child: Wrap(
                                  alignment: WrapAlignment.spaceBetween,
                                  crossAxisAlignment: WrapCrossAlignment.center,
                                  runSpacing: 4,
                                  children: [
                                    Text(spec.label, style: TextStyle(fontSize: 13, color: p.textPrimary)),
                                    OmniSegmentedCapsule<String>(
                                      palette: p,
                                      items: const [('default', '跟随'), ('best', '最佳'), ('audio', '音频'), ('manual', '手动')],
                                      selected: sitePresets[spec.id] ?? 'default',
                                      onChanged: (v) => setSheetState(() {
                                        if (v == 'default') {
                                          sitePresets.remove(spec.id);
                                        } else {
                                          sitePresets[spec.id] = v;
                                        }
                                      }),
                                    ),
                                  ],
                                ),
                              ),
                          ],
                        ],
                      ),
                    ),
                    const SizedBox(height: 12),

                    // Group 2: Engine & Server Connection
                    Container(
                      padding: const EdgeInsets.all(14),
                      decoration: BoxDecoration(
                        color: p.elevated.withValues(alpha: p.isDark ? 0.35 : 0.42),
                        borderRadius: BorderRadius.circular(15),
                        border: Border.all(color: p.hairline),
                      ),
                      child: Column(
                        crossAxisAlignment: CrossAxisAlignment.stretch,
                        children: [
                          OmniInsetField(
                            palette: p,
                            controller: serverCtrl,
                            label: '远端服务端地址（手机留空即启用独立直连引擎）',
                            hint: '留空免电脑直解六大平台；或填 http://192.168.x.x:8080',
                          ),
                          const SizedBox(height: 10),
                          Row(
                            crossAxisAlignment: CrossAxisAlignment.end,
                            children: [
                              Expanded(
                                child: OmniInsetField(
                                  palette: p,
                                  controller: apiKeyCtrl,
                                  obscureText: true,
                                  label: '访问密钥（按服务地址加密保存）',
                                  hint: '切换服务自动回填；留空并保存可移除当前密钥',
                                ),
                              ),
                              if (!_api.isStandaloneMode) ...[
                                const SizedBox(width: 8),
                                Padding(
                                  padding: const EdgeInsets.only(bottom: 3),
                                  child: OmniMicroPillButton(
                                    palette: p,
                                    icon: Icons.bolt_rounded,
                                    label: updatingKernel ? '更新中…' : '更新内核',
                                    onTap: updatingKernel
                                        ? null
                                        : () async {
                                            setSheetState(
                                                () => updatingKernel = true);
                                            try {
                                              final r =
                                                  await _api.hotUpdateYtDlp();
                                              _showSnack(
                                                  r['message']?.toString() ??
                                                      '内核已最新');
                                              await _refreshHealth();
                                            } catch (e) {
                                              _showSnack('$e', isError: true);
                                            } finally {
                                              if (ctx.mounted) {
                                                setSheetState(() =>
                                                    updatingKernel = false);
                                              }
                                            }
                                          },
                                  ),
                                ),
                              ],
                            ],
                          ),
                        ],
                      ),
                    ),
                    const SizedBox(height: 12),

                    if (!_api.isStandaloneMode)
                      TextButton.icon(onPressed:()=>_showDiagnostics(ctx),
                        icon:const Icon(Icons.monitor_heart_outlined),label:const Text('检查网络和服务端组件')),
                    // Group 3: Collapsible Account Login & Platform Credentials
                    Container(
                      decoration: BoxDecoration(
                        color: p.elevated.withValues(alpha: p.isDark ? 0.35 : 0.42),
                        borderRadius: BorderRadius.circular(15),
                        border: Border.all(color: p.hairline),
                      ),
                      child: Column(
                        crossAxisAlignment: CrossAxisAlignment.stretch,
                        children: [
                          InkWell(
                            borderRadius: BorderRadius.circular(15),
                            onTap: () => setSheetState(
                                () => showCookies = !showCookies),
                            child: Padding(
                              padding: const EdgeInsets.symmetric(
                                  horizontal: 14, vertical: 13),
                              child: Row(
                                children: [
                                  Icon(Icons.verified_user_outlined,
                                      size: 16, color: p.accent),
                                  const SizedBox(width: 8),
                                  Expanded(
                                    child: Text(
                                      '账号登录与站点凭证',
                                      style: TextStyle(
                                        fontSize: 13,
                                        fontWeight: FontWeight.w600,
                                        color: p.textPrimary,
                                      ),
                                    ),
                                  ),
                                  if (cookieCount > 0)
                                    Container(
                                      margin: const EdgeInsets.only(right: 6),
                                      padding: const EdgeInsets.symmetric(
                                          horizontal: 7, vertical: 2),
                                      decoration: BoxDecoration(
                                        color: p.emeraldSoft,
                                        borderRadius: BorderRadius.circular(99),
                                      ),
                                      child: Text(
                                        '已登录 $cookieCount 项',
                                        style: TextStyle(
                                          fontSize: 10.5,
                                          fontWeight: FontWeight.w600,
                                          color: p.emerald,
                                        ),
                                      ),
                                    ),
                                  if (cookieCount > 0)
                                    Text('未验证', style: TextStyle(
                                      fontSize: 10.5, color: p.textSecondary,
                                    )),
                                  Icon(
                                    showCookies
                                        ? Icons.keyboard_arrow_up_rounded
                                        : Icons.keyboard_arrow_down_rounded,
                                    size: 19,
                                    color: p.textSecondary,
                                  ),
                                ],
                              ),
                            ),
                          ),
                          if (showCookies)
                            Padding(
                              padding:
                                  const EdgeInsets.fromLTRB(14, 0, 14, 14),
                              child: Column(
                                crossAxisAlignment: CrossAxisAlignment.stretch,
                                children: [
                                  Text(
                                    '网页登录和手动粘贴仅保存到本机。已登录项按保存记录统计，登录有效性尚未验证。'
                                    '\n${remoteEnabled ? "同步及服务端删除目标：$savedUrl" : target.isStandaloneMode && serverCtrl.text.trim().isEmpty ? "本机直连" : "远端操作已暂停，请先保存地址和密钥"}'
                                    '${lookupFailed || _cookiesUnreadable ? "\n安全存储暂不可读，请解锁后重新打开设置" : ""}',
                                    style: TextStyle(
                                      fontSize: 11.5,
                                      color: p.textSecondary,
                                    ),
                                  ),
                                  const SizedBox(height: 10),
                                  if (remoteEnabled && _isDesktop &&
                                      localBrowsers.isNotEmpty) ...[
                                    Text(
                                      '从服务端浏览器导入到 $savedUrl（含 X / B 站 / YouTube）',
                                      style: TextStyle(
                                          fontSize: 11.5,
                                          color: p.textSecondary),
                                    ),
                                    const SizedBox(height: 6),
                                    Wrap(
                                      spacing: 6,
                                      runSpacing: 6,
                                      children: localBrowsers
                                          .whereType<Map<String, dynamic>>()
                                          .map((b) {
                                        final bid =
                                            (b['id'] ?? 'chrome').toString();
                                        final lbl =
                                            (b['label'] ?? bid).toString();
                                        return OmniMicroPillButton(
                                          palette: p,
                                          icon: Icons.sync_rounded,
                                          label: lbl,
                                          onTap: () async {
                                            if (!canUseTarget()) return;
                                            final revision = editingRevision;
                                            try {
                                              final r = await target
                                                  .importLocalBrowserCookies(
                                                      bid);
                                              if (!canUseTarget() || revision != editingRevision) return;
                                              if (r['cookies'] is Map &&
                                                  ctx.mounted) {
                                                setSheetState(() {
                                                  cookieStatus =
                                                      Map<String, dynamic>.from(
                                                          r['cookies'] as Map);
                                                });
                                              }
                                              _showSnack(
                                                  '已从 $lbl 同步 ${r['total_platforms_imported']} 个平台凭证');
                                            } catch (e) {
                                              _showSnack('导入失败，请检查服务端', isError: true);
                                            }
                                          },
                                        );
                                      }).toList(),
                                    ),
                                    const SizedBox(height: 10),
                                  ],
                                  for (final spec in CredentialVault.platforms) ...[
                                    Builder(builder: (context) {
                                      final hasLocal =
                                          (_api.localCookies[spec.id]?.isNotEmpty ??
                                              false);
                                      final hasServer = remoteEnabled &&
                                          cookieStatus[spec.id]?['configured'] ==
                                              true;
                                      final serverMode = remoteEnabled;
                                      final String statusLabel;
                                      final Color statusColor;
                                      if (_sessionCookies.containsKey(spec.id)) {
                                        statusLabel = '仅本次会话可用';
                                        statusColor = p.textSecondary;
                                      } else if (hasLocal || hasServer) {
                                        final location = hasLocal && hasServer
                                            ? '本机及服务端'
                                            : hasLocal ? '本机' : '服务端';
                                        statusLabel = '$location已保存，未验证';
                                        statusColor = p.textSecondary;
                                      } else {
                                        statusLabel = _cookiesUnreadable ? '本机暂不可读' : '未配置';
                                        statusColor = p.textMuted;
                                      }
                                      final allowWebLogin = CredentialVault
                                              .supportsNativeWebLogin &&
                                          spec.supportsStandalone;
                                      return Container(
                                        margin: const EdgeInsets.only(bottom: 7),
                                        padding: const EdgeInsets.symmetric(
                                            horizontal: 10, vertical: 8),
                                        decoration: BoxDecoration(
                                          color: p.surface,
                                          borderRadius:
                                              BorderRadius.circular(11),
                                          border: Border.all(color: p.hairline),
                                        ),
                                        child: Row(
                                          children: [
                                            Expanded(
                                              child: Column(
                                                crossAxisAlignment:
                                                    CrossAxisAlignment.start,
                                                children: [
                                                  Text(
                                                    spec.label,
                                                    style: TextStyle(
                                                      fontSize: 13,
                                                      fontWeight:
                                                          FontWeight.w600,
                                                      color: p.textPrimary,
                                                    ),
                                                  ),
                                                  const SizedBox(height: 1),
                                                  Text(
                                                    '${spec.domainHint} · $statusLabel',
                                                    style: TextStyle(
                                                      fontSize: 11,
                                                      color: statusColor,
                                                    ),
                                                  ),
                                                ],
                                              ),
                                            ),
                                            if (allowWebLogin) ...[
                                              OmniMicroPillButton(
                                                palette: p,
                                                icon: Icons.login_rounded,
                                                label: hasLocal ? '重登' : '网页登录',
                                                onTap: () async {
                                                  await _performNativeWebLogin(spec);
                                                  if (ctx.mounted) setSheetState(() {});
                                                },
                                              ),
                                              const SizedBox(width: 4),
                                            ],
                                            if (serverMode && hasLocal) ...[
                                              OmniMicroPillButton(
                                                palette: p,
                                                icon: Icons
                                                    .cloud_upload_outlined,
                                                label: '同步服务端',
                                                onTap: () async {
                                                  if (!canUseTarget()) return;
                                                  final revision = editingRevision;
                                                  final ck =
                                                      _api.localCookies[spec.id];
                                                  if (ck == null ||
                                                      ck.isEmpty) {
                                                    return;
                                                  }
                                                  try {
                                                    final res = await target
                                                        .saveServerCookie(
                                                            spec.id, ck);
                                                    if (!canUseTarget() || revision != editingRevision) return;
                                                    if (res['cookies'] is Map &&
                                                        ctx.mounted) {
                                                      setSheetState(() {
                                                        cookieStatus =
                                                            Map<String,
                                                                    dynamic>.from(
                                                                res['cookies']
                                                                    as Map);
                                                      });
                                                    }
                                                    _showSnack(
                                                        '已将 ${spec.label} 凭证同步到 $savedUrl，尚未验证');
                                                  } catch (e) {
                                                    _showSnack('同步失败，请检查 $savedUrl',
                                                        isError: true);
                                                  }
                                                },
                                              ),
                                              const SizedBox(width: 4),
                                            ],
                                            if (hasServer || (hasLocal && (remoteEnabled || target.isStandaloneMode)))
                                              InkWell(
                                                borderRadius:
                                                    BorderRadius.circular(8),
                                                onTap: () async {
                                                  if (saving || (hasServer && !canUseTarget())) return;
                                                  final revision = editingRevision;
                                                  if (hasLocal) {
                                                    final saved = await _vault.updateLocalCookies(
                                                      {}, remove: [spec.id],
                                                    );
                                                    if (saved == null) {
                                                      _showSnack('本机删除失败，未删除服务端凭证', isError: true);
                                                      return;
                                                    }
                                                    _sessionCookies.remove(spec.id);
                                                    _api.localCookies = {...saved, ..._sessionCookies};
                                                    await _vault.clearNativeWebCookies(spec);
                                                  }
                                                  if (ctx.mounted) setSheetState(() {});
                                                  if (hasServer) {
                                                    if (!ctx.mounted || !canUseTarget() || revision != editingRevision) return;
                                                    try {
                                                      final res = await target.deleteServerCookie(spec.id);
                                                      if (!ctx.mounted || !canUseTarget() || revision != editingRevision) return;
                                                      setSheetState(() {
                                                        cookieStatus.remove(spec.id);
                                                        if (res['cookies'] is Map) {
                                                          cookieStatus = Map<String, dynamic>.from(res['cookies'] as Map);
                                                        }
                                                      });
                                                    } catch (_) {
                                                      _showSnack('$savedUrl 删除失败', isError: true);
                                                      return;
                                                    }
                                                  }
                                                  _showSnack('已清除 ${spec.label} 凭证');
                                                },
                                                child: Padding(
                                                  padding:
                                                      const EdgeInsets.all(6),
                                                  child: Icon(
                                                    Icons.delete_outline_rounded,
                                                    size: 17,
                                                    color: p.textMuted,
                                                  ),
                                                ),
                                              ),
                                          ],
                                        ),
                                      );
                                    }),
                                  ],
                                  if (_api.localCookies.isNotEmpty)
                                    Align(
                                      alignment: Alignment.centerRight,
                                      child: TextButton(
                                        onPressed: () => setSheetState(() =>
                                            clearAllLocalCookies =
                                                !clearAllLocalCookies),
                                        child: Text(clearAllLocalCookies
                                            ? '保存后清除全部本机凭证 · 撤销'
                                            : '清除全部本机凭证'),
                                      ),
                                    ),
                                  InkWell(
                                    borderRadius: BorderRadius.circular(10),
                                    onTap: () => setSheetState(() =>
                                        showManualPaste = !showManualPaste),
                                    child: Padding(
                                      padding: const EdgeInsets.symmetric(
                                          vertical: 6),
                                      child: Row(
                                        children: [
                                          Icon(
                                            showManualPaste
                                                ? Icons
                                                    .keyboard_arrow_up_rounded
                                                : Icons
                                                    .keyboard_arrow_down_rounded,
                                            size: 17,
                                            color: p.textMuted,
                                          ),
                                          const SizedBox(width: 4),
                                          Text(
                                            '高级：手动粘贴 Cookie（可选）',
                                            style: TextStyle(
                                              fontSize: 12,
                                              color: p.textSecondary,
                                            ),
                                          ),
                                        ],
                                      ),
                                    ),
                                  ),
                                  if (showManualPaste) ...[
                                    const Text('保存后可重新打开设置，按站点选择同步服务端。'),
                                    for (final spec
                                        in CredentialVault.platforms) ...[
                                      const SizedBox(height: 6),
                                      OmniInsetField(
                                        palette: p,
                                        controller: manualCookieCtrls[spec.id]!,
                                        obscureText: true,
                                        label: '${spec.label} Cookie',
                                        hint: (cookieStatus[spec.id]
                                                        ?['configured'] ==
                                                    true ||
                                                (_api.localCookies[spec.id]
                                                        ?.isNotEmpty ??
                                                    false))
                                            ? '已配置（留空保持不变）'
                                            : '粘贴 ${spec.domainHint} Cookie 字符串',
                                      ),
                                    ],
                                  ],
                                ],
                              ),
                            ),
                        ],
                      ),
                    ),
                    const SizedBox(height: 16),
                    SizedBox(
                      height: 44,
                      child: ElevatedButton(
                        style: ElevatedButton.styleFrom(
                          backgroundColor: p.ctaBg,
                          foregroundColor: p.ctaFg,
                          elevation: 0,
                          shape: RoundedRectangleBorder(
                            borderRadius: BorderRadius.circular(12),
                          ),
                        ),
                        onPressed: () async {
                          final newUrl = serverCtrl.text.trim().replaceFirst(RegExp(r'/+$'),'');
                          if (!_validServer(newUrl)) {
                            _showSnack('服务地址只能包含 HTTP(S) 地址和路径，不要加入密钥或查询参数',isError:true);
                            return;
                          }
                          if (saving || target != _api) return;
                          final revision = editingRevision;
                          final changeKey = newUrl.isNotEmpty && apiKeyDirty;
                          String? newKey = changeKey ? apiKeyCtrl.text.trim() : target.apiKey;
                          if (newUrl.isEmpty || newKey == '') newKey = null;
                          final newDir = saveDirCtrl.text.trim().isEmpty
                              ? null
                              : saveDirCtrl.text.trim();
                          if (newDir != _api.customSaveDir && _queue.any((e) => e.media?.hasPendingWork == true)) {
                            _showSnack('请先完成或取消待处理任务，再更改保存目录',isError:true);
                            return;
                          }
                          final newlyPasted = <String, String>{};
                          for (final spec in CredentialVault.platforms) {
                            final val = CredentialVault.cleanCookieValue(
                                manualCookieCtrls[spec.id]!.text);
                            if (val.isNotEmpty) newlyPasted[spec.id] = val;
                          }
                          final clear = clearAllLocalCookies;
                          bool current() => mounted && ctx.mounted && !sheetClosed &&
                              target == _api && revision == editingRevision;
                          setSheetState(() => saving = true);
                          try {
                            if (changeKey) {
                              if (!await _vault.saveApiKeyForServer(newUrl, newKey)) {
                                _showSnack('密钥保存失败，请检查安全存储后重试', isError: true);
                                return;
                              }
                            } else if (newUrl != savedUrl || _keyUnreadable) {
                              final result = await _vault.readServerKey(newUrl);
                              if (!result.readable) {
                                _showSnack('密钥暂不可读，请解锁后重试', isError: true);
                                return;
                              }
                              newKey = result.key;
                            }
                            if (!current()) return;
                            if (clear || newlyPasted.isNotEmpty) {
                              final saved = await _vault.updateLocalCookies(newlyPasted, clear: clear);
                              if (saved == null) {
                                _showSnack('本机凭证保存失败，请检查安全存储后重试', isError: true);
                                return;
                              }
                              if (clear) _sessionCookies.clear();
                              newlyPasted.keys.forEach(_sessionCookies.remove);
                              _cookiesUnreadable = false;
                              _api.localCookies = {...saved, ..._sessionCookies};
                              if (clear) await _vault.clearAllNativeWebCookies();
                            }
                          } finally {
                            if (ctx.mounted) setSheetState(() => saving = false);
                          }
                          if (!current()) return;
                          final updatedCookies = _api.localCookies;
                          setState(() {
                            _keyUnreadable = false;
                            _previews.clear();
                            _api = OmniDownApiService(
                              newUrl,
                              customSaveDir: newDir,
                              apiKey: newKey,
                              localCookies: updatedCookies,
                            );
                            if (_api.isStandaloneMode && _forceH264) {
                              _forceH264 = false;
                              _showSnack('已切换到直连，H.264 转码已关闭，下载将保留原编码');
                            }
                            _namingTemplate = tplCtrl.text.trim().isEmpty
                                ? '{author}_{title}'
                                : tplCtrl.text.trim();
                            _organizeByPlatform = orgPlatform;
                            _maxConcurrency = conc;
                            _parallelRanges = parallel;
                            _sitePresets = Map.of(sitePresets);
                          });
                          await _savePrefs();

                          if (!_api.isStandaloneMode && _api.isLocalSidecarUrl) {
                            await _sidecar.ensureLocalBackendIfNeeded(_api.baseUrl);
                          }

                          _pumpWaitQueue();

                          if (ctx.mounted) Navigator.pop(ctx);
                          if (newlyPasted.isNotEmpty) {
                            _showSnack('凭证已保存到本机，尚未验证。需要时可在设置中逐站同步');
                          }
                          await _refreshHealth();
                        },
                        child: const Text(
                          '保存偏好设置',
                          style: TextStyle(
                              fontSize: 14, fontWeight: FontWeight.w600),
                        ),
                      ),
                    ),
                  ],
                ),
              ),
            );
            },
          ),
        );
      },
    );
  }

  String _fmtSeconds(double sec) {
    final s = sec.floor();
    final m = s ~/ 60;
    final rem = s % 60;
    return '$m:${rem.toString().padLeft(2, '0')}';
  }

  String _sourceWarning(ExtractedMedia item) => item.parsedService == null
      ? '无法确认原解析服务，请重新解析'
      : '服务地址已改变，请切回原服务或重新解析';

  bool _canProcessVideo(ExtractedMedia item, String url) =>
      item.matchesService(_api.baseUrl) &&
      !item.extractorEngine.startsWith('offline_') && _api.isServiceUrl(url) &&
      ExtractedMedia.isConversionStream(url, _api.baseUrl);

  Future<void> _openCreatorStudioSheet(ExtractedMedia item) async {
    final p = OmniPalette.of(widget.isDark);
    final videos = item.variants.indexed.where((entry) =>
        !entry.$2.isAudioOnly && _canProcessVideo(item, entry.$2.downloadUrl)).toList();
    if (videos.isEmpty) {
      _showSnack('手机直连任务无需转码即可直存原片；高级裁剪请连接服务端使用', isError: true);
      return;
    }

    var input = videos.where((v) => v.$1 == item.selectedIndex).firstOrNull ?? videos.first;
    final startCtrl = TextEditingController();
    final endCtrl = TextEditingController();
    var mode = 'h264_mp4';
    String? subToken;
    String? secondarySubToken;
    var removeSponsor = item.sponsorSegments.isNotEmpty;

    const modeOptions = <MapEntry<String, String>>[
      MapEntry('h264_mp4', '兼容 H.264 (.mp4)'),
      MapEntry('mux_mp4', '原流无损 (.mp4)'),
      MapEntry('mute_mp4', '静音纯画面 (.mp4)'),
      MapEntry('gif', '高清真动图 (.gif)'),
      MapEntry('mp3', 'MP3 320k 含封面'),
      MapEntry('m4a', 'M4A 原生音频'),
      MapEntry('flac', 'FLAC 无损音乐'),
      MapEntry('wav', 'WAV 剪辑原声'),
      MapEntry('opus', 'OPUS 音频'),
    ];
    const modeExts = <String, String>{
      'h264_mp4': '.mp4',
      'mux_mp4': '.mp4',
      'mute_mp4': '_muted.mp4',
      'gif': '.gif',
      'mp3': '.mp3',
      'm4a': '.m4a',
      'flac': '.flac',
      'wav': '.wav',
      'opus': '.opus',
    };

    await showModalBottomSheet<void>(
      context: context,
      isScrollControlled: true,
      showDragHandle: true,
      builder: (ctx) {
        return StatefulBuilder(
          builder: (ctx, setSheetState) {
            return Padding(
              padding: EdgeInsets.only(
                left: 20,
                right: 20,
                top: 6,
                bottom: MediaQuery.of(ctx).viewInsets.bottom + 24,
              ),
              child: SingleChildScrollView(
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.stretch,
                  mainAxisSize: MainAxisSize.min,
                  children: [
                    Text(
                      '片段裁剪与多格式工坊',
                      style: TextStyle(
                        fontSize: 17,
                        fontWeight: FontWeight.w700,
                        letterSpacing: -0.3,
                        color: p.textPrimary,
                      ),
                    ),
                    const SizedBox(height: 12),
                    const Text('输入视频与画质'),
                    Wrap(
                      spacing: 6,
                      runSpacing: 6,
                      children: [
                        for (final video in videos)
                          OmniMicroPillButton(
                            palette: p,
                            primary: input.$1 == video.$1,
                            label: '${video.$1 + 1} · ${video.$2.label} · ${video.$2.quality}',
                            onTap: () => setSheetState(() => input = video),
                          ),
                      ],
                    ),
                    const SizedBox(height: 12),
                    if (item.chapters.isNotEmpty) ...[
                      Text('章节快捷定位',
                          style: TextStyle(
                              fontSize: 12,
                              fontWeight: FontWeight.w600,
                              color: p.textSecondary)),
                      const SizedBox(height: 6),
                      Wrap(
                        spacing: 6,
                        runSpacing: 6,
                        children: item.chapters.take(10).map((ch) {
                          return OmniMicroPillButton(
                            palette: p,
                            label:
                                '${ch.title} (${_fmtSeconds(ch.startSeconds)})',
                            onTap: () {
                              startCtrl.text = _fmtSeconds(ch.startSeconds);
                              endCtrl.text = _fmtSeconds(ch.endSeconds);
                            },
                          );
                        }).toList(),
                      ),
                      const SizedBox(height: 12),
                    ],
                    Row(
                      children: [
                        Expanded(
                          child: OmniInsetField(
                            palette: p,
                            controller: startCtrl,
                            label: '开始时间（可选）',
                            hint: '00:10',
                          ),
                        ),
                        const SizedBox(width: 10),
                        Expanded(
                          child: OmniInsetField(
                            palette: p,
                            controller: endCtrl,
                            label: '结束时间（可选）',
                            hint: '00:45',
                          ),
                        ),
                      ],
                    ),
                    const SizedBox(height: 14),
                    Text('输出格式',
                        style: TextStyle(
                            fontSize: 12,
                            fontWeight: FontWeight.w600,
                            color: p.textSecondary)),
                    const SizedBox(height: 7),
                    Wrap(
                      spacing: 6,
                      runSpacing: 6,
                      children: modeOptions.map((opt) {
                        final sel = mode == opt.key;
                        return OmniMicroPillButton(
                          palette: p,
                          primary: sel,
                          label: opt.value,
                          onTap: () => setSheetState(() {
                            mode = opt.key;
                            if (!mode.endsWith('_mp4')) {
                              subToken = null;
                              secondarySubToken = null;
                            }
                          }),
                        );
                      }).toList(),
                    ),
                    if (mode.endsWith('_mp4') && item.subtitles.any((s) => s.token != null)) ...[
                      const SizedBox(height: 14),
                      Text('内封软字幕',
                          style: TextStyle(
                              fontSize: 12,
                              fontWeight: FontWeight.w600,
                              color: p.textSecondary)),
                      const SizedBox(height: 7),
                      Wrap(
                        spacing: 6,
                        runSpacing: 6,
                        children: [
                          OmniMicroPillButton(
                            palette: p,
                            primary: subToken == null,
                            label: '不内封',
                            onTap: () => setSheetState(() {
                              subToken = null;
                              secondarySubToken = null;
                            }),
                          ),
                          ...item.subtitles
                              .where((s) => s.token != null)
                              .map((s) => OmniMicroPillButton(
                                    palette: p,
                                    primary: subToken == s.token,
                                    label: s.label,
                                    onTap: () => setSheetState(() {
                                      subToken = s.token;
                                      if (secondarySubToken == subToken) {
                                        secondarySubToken = null;
                                      }
                                    }),
                                  )),
                        ],
                      ),
                      if (subToken != null &&
                          item.subtitles
                              .where((s) => s.token != null && s.token != subToken)
                              .isNotEmpty) ...[
                        const SizedBox(height: 10),
                        Text('双语副字幕（可选）',
                            style: TextStyle(
                                fontSize: 12,
                                fontWeight: FontWeight.w600,
                                color: p.textSecondary)),
                        const SizedBox(height: 6),
                        Wrap(
                          spacing: 6,
                          runSpacing: 6,
                          children: [
                            OmniMicroPillButton(
                              palette: p,
                              primary: secondarySubToken == null,
                              label: '仅单语',
                              onTap: () =>
                                  setSheetState(() => secondarySubToken = null),
                            ),
                            ...item.subtitles
                                .where((s) => s.token != null && s.token != subToken)
                                .map((s) => OmniMicroPillButton(
                                      palette: p,
                                      primary: secondarySubToken == s.token,
                                      label: s.label,
                                      onTap: () => setSheetState(
                                          () => secondarySubToken = s.token),
                                    )),
                          ],
                        ),
                      ],
                    ],
                    if (item.sponsorSegments.isNotEmpty) ...[
                      const SizedBox(height: 12),
                      Row(
                        mainAxisAlignment: MainAxisAlignment.spaceBetween,
                        children: [
                          Text(
                            'SponsorBlock 剪除广告段 (${item.sponsorSegments.length} 处)',
                            style:
                                TextStyle(fontSize: 12.5, color: p.textPrimary),
                          ),
                          OmniTogglePill(
                            palette: p,
                            label: removeSponsor ? '已开启' : '关闭',
                            value: removeSponsor,
                            onChanged: (v) =>
                                setSheetState(() => removeSponsor = v),
                          ),
                        ],
                      ),
                    ],
                    const SizedBox(height: 16),
                    SizedBox(
                      height: 44,
                      child: ElevatedButton.icon(
                        style: ElevatedButton.styleFrom(
                          backgroundColor: p.ctaBg,
                          foregroundColor: p.ctaFg,
                          elevation: 0,
                          shape: RoundedRectangleBorder(
                            borderRadius: BorderRadius.circular(12),
                          ),
                        ),
                        onPressed: () {
                          if (!item.matchesService(_api.baseUrl)) {
                            Navigator.pop(ctx);
                            _showSnack(_sourceWarning(item), isError: true);
                            return;
                          }
                          final st = startCtrl.text.trim();
                          final ed = endCtrl.text.trim();
                          final suffix = modeExts[mode] ?? '.mp4';
                          final vidVar = input.$2;
                          final payload = <String, dynamic>{
                            'token': _api.extractToken(vidVar.downloadUrl),
                            'mode': mode,
                            'start_time': st.isEmpty ? null : st,
                            'end_time': ed.isEmpty ? null : ed,
                            if (mode.endsWith('_mp4')) 'subtitle_token': subToken,
                            if (mode.endsWith('_mp4') &&
                                secondarySubToken != null)
                              'secondary_subtitle_token': secondarySubToken,
                            'remove_sponsor': removeSponsor,
                            'sponsor_segments': removeSponsor
                                ? item.sponsorSegments
                                    .map((s) => s.toJson())
                                    .toList()
                                : <dynamic>[],
                            'use_aria2': true,
                          };
                          Navigator.pop(ctx);
                          _enqueueDownload(
                            item,
                            vidVar.downloadUrl,
                            suffix,
                            quality: mode.toUpperCase(),
                            isVideo: mode.endsWith('_mp4'),
                            jobPayload: payload,
                          );
                        },
                        icon: const Icon(Icons.auto_fix_high_rounded, size: 17),
                        label: const Text(
                          '提交处理并下载',
                          style: TextStyle(
                              fontSize: 14, fontWeight: FontWeight.w600),
                        ),
                      ),
                    ),
                    if (!_api.isStandaloneMode) ...[
                      const SizedBox(height: 8),
                      SizedBox(
                        height: 42,
                        child: OutlinedButton.icon(
                          style: OutlinedButton.styleFrom(
                            foregroundColor: p.textPrimary,
                            side: BorderSide(color: p.hairline),
                            shape: RoundedRectangleBorder(
                              borderRadius: BorderRadius.circular(12),
                            ),
                          ),
                          onPressed: () async {
                            if (!item.matchesService(_api.baseUrl)) {
                              Navigator.pop(ctx);
                              _showSnack(_sourceWarning(item), isError: true);
                              return;
                            }
                            final st = startCtrl.text.trim();
                            final ed = endCtrl.text.trim();
                            final vidVar = input.$2;
                            final tok = _api.extractToken(vidVar.downloadUrl);
                            final tpl = _namingTemplate.contains('/')
                                ? _namingTemplate
                                : '{platform}/{author}/$_namingTemplate';
                            Navigator.pop(ctx);
                            try {
                              final task = await _api.saveToNas(
                                token: tok,
                                taskId: item.isDirectCard ? null : item.taskId,
                                mode: mode,
                                namingTemplate: tpl,
                                startTime: st.isEmpty ? null : st,
                                endTime: ed.isEmpty ? null : ed,
                                subtitleToken:
                                    mode.endsWith('_mp4') ? subToken : null,
                                secondarySubtitleToken: mode.endsWith('_mp4')
                                    ? secondarySubToken
                                    : null,
                                removeSponsor: removeSponsor,
                                sponsorSegments: removeSponsor
                                    ? item.sponsorSegments
                                        .map((s) => s.toJson())
                                        .toList()
                                    : null,
                              );
                              if (!mounted) return;
                              _showSnack('已交由 NAS 离线处理并归档：${task.title}');
                            } catch (e) {
                              if (!mounted) return;
                              _showSnack('NAS 入队失败：$e', isError: true);
                            }
                          },
                          icon: const Icon(Icons.dns_outlined, size: 17),
                          label: const Text(
                            '交由 NAS 离线处理并归档',
                            style: TextStyle(
                                fontSize: 13.5, fontWeight: FontWeight.w600),
                          ),
                        ),
                      ),
                    ],
                  ],
                ),
              ),
            );
          },
        );
      },
    );
  }

  Color _platformColor(String platform) {
    final dark = widget.isDark;
    switch (platform) {
      case 'douyin':
        return dark ? const Color(0xFF7AD7DC) : const Color(0xFF0E747B);
      case 'xiaohongshu':
        return dark ? const Color(0xFFF07B88) : const Color(0xFFC23244);
      case 'bilibili':
        return dark ? const Color(0xFF78B7F2) : const Color(0xFF1E6FB8);
      case 'kuaishou':
        return dark ? const Color(0xFFEF9267) : const Color(0xFFC2521F);
      case 'weibo':
        return dark ? const Color(0xFFE5B462) : const Color(0xFFA86F14);
      case 'twitter_x':
        return dark ? const Color(0xFFDADDE3) : const Color(0xFF1A1D22);
      case 'youtube':
        return dark ? const Color(0xFFF27B7B) : const Color(0xFFC4302B);
      case 'weixin':
        return dark ? const Color(0xFF4ADE80) : const Color(0xFF07C160);
      default:
        return dark ? const Color(0xFFD4A86A) : const Color(0xFF9C6D30);
    }
  }

  List<_QueueEntry> get _filteredQueue {
    final query = _queueSearch?.trim().toLowerCase() ?? '';
    if (_queueFilter == 'all' && query.isEmpty) return _queue;
    final terms = query.split(RegExp(r'\s+'));
    return _queue.where((e) {
      final m = e.media;
      if (query.isNotEmpty) {
        final site = m?.platform ?? e.error?.platform ?? '';
        final raw = m?.sourceUrl ?? e.error?.url ?? '';
        final text = [m?.title, m?.author, m?.authorHandle, site, m?.platformLabel,
          CredentialVault.platformById(site)?.label, Uri.tryParse(raw)?.host]
            .whereType<String>().join(' ').toLowerCase();
        if (!terms.every(text.contains)) return false;
      }
      if (_queueFilter == 'all') return true;
      if (_queueFilter == 'failed') {
        return e.error != null || (m?.isFailed ?? false);
      }
      if (m == null) return false;
      if (_queueFilter == 'video') return m.mediaKind == 'video';
      if (_queueFilter == 'gallery') return m.mediaKind == 'gallery';
      if (_queueFilter == 'completed') return m.isCompleted;
      if (_queueFilter == 'downloading') {
        return m.isDownloading || m.isQueued;
      }
      if (_queueFilter == 'paused') return m.isPaused && !m.isFailed;
      return true;
    }).toList();
  }

  Widget _buildHeaderAction({
    required OmniPalette p,
    required String tooltip,
    required IconData icon,
    required VoidCallback onTap,
    bool active = false,
  }) {
    return Padding(
      padding: const EdgeInsets.only(left: 6),
      child: Tooltip(
        message: tooltip,
        child: Material(
          color: Colors.transparent,
          child: InkWell(
            borderRadius: BorderRadius.circular(10),
            onTap: onTap,
            child: Container(
              width: 34,
              height: 34,
              decoration: BoxDecoration(
                color: active ? p.accentSoft : p.surface,
                borderRadius: BorderRadius.circular(10),
                border: Border.all(
                  color: active
                      ? p.accent.withValues(alpha: 0.45)
                      : p.hairline,
                ),
              ),
              child: Icon(
                icon,
                size: 17.5,
                color: active ? p.accent : p.textSecondary,
              ),
            ),
          ),
        ),
      ),
    );
  }

  @override
  Widget build(BuildContext context) {
    final isWide = MediaQuery.of(context).size.width >= 720;
    final p = OmniPalette.of(widget.isDark);
    final overlayStyle = (widget.isDark
            ? SystemUiOverlayStyle.light
            : SystemUiOverlayStyle.dark)
        .copyWith(
      statusBarColor: Colors.transparent,
      systemNavigationBarColor: p.barGlass,
      systemNavigationBarDividerColor: Colors.transparent,
      systemNavigationBarIconBrightness:
          widget.isDark ? Brightness.light : Brightness.dark,
    );

    final visibleEntries = _filteredQueue;

    return AnnotatedRegion<SystemUiOverlayStyle>(
      value: overlayStyle,
      child: Scaffold(
        backgroundColor: p.canvas,
        appBar: AppBar(
          elevation: 0,
          scrolledUnderElevation: 0,
          surfaceTintColor: Colors.transparent,
          backgroundColor: p.canvas,
          titleSpacing: 16,
          toolbarHeight: 58,
          title: Row(
            children: [
              const OmniBrandMark(size: 34),
              const SizedBox(width: 11),
              Flexible(
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  mainAxisSize: MainAxisSize.min,
                  children: [
                    Text(
                      'OmniDown',
                      style: TextStyle(
                        fontSize: 16.5,
                        fontWeight: FontWeight.w700,
                        letterSpacing: -0.45,
                        color: p.textPrimary,
                      ),
                    ),
                    const SizedBox(height: 1),
                    Row(
                      mainAxisSize: MainAxisSize.min,
                      children: [
                        Container(
                          width: 5.5,
                          height: 5.5,
                          decoration: BoxDecoration(
                            shape: BoxShape.circle,
                            color: _healthOk ? p.emerald : p.textMuted,
                          ),
                        ),
                        const SizedBox(width: 5),
                        Flexible(
                          child: Text(
                            _healthStatus,
                            overflow: TextOverflow.ellipsis,
                            style: TextStyle(
                              fontSize: 11,
                              fontWeight: FontWeight.w500,
                              color: p.textSecondary,
                            ),
                          ),
                        ),
                      ],
                    ),
                  ],
                ),
              ),
            ],
          ),
          actions: [
            if (_isDesktop) ...[
              _buildHeaderAction(
                p: p,
                tooltip: _alwaysOnTop ? '取消窗口置顶' : '窗口置顶',
                icon: _alwaysOnTop
                    ? Icons.push_pin_rounded
                    : Icons.push_pin_outlined,
                onTap: _toggleAlwaysOnTop,
                active: _alwaysOnTop,
              ),
              _buildHeaderAction(
                p: p,
                tooltip: _compactMode ? '展开完整窗口' : '迷你拖拽悬浮窗',
                icon: _compactMode
                    ? Icons.open_in_full_rounded
                    : Icons.close_fullscreen_rounded,
                onTap: _toggleCompactMode,
                active: _compactMode,
              ),
            ],
            if (!_api.isStandaloneMode)
              _buildHeaderAction(
                p: p,
                tooltip: 'NAS 离线归档队列',
                icon: Icons.dns_outlined,
                onTap: _openNasTasksSheet,
              ),
            _buildHeaderAction(
              p: p,
              tooltip: '刷新状态',
              icon: Icons.refresh_rounded,
              onTap: _refreshHealth,
            ),
            _buildHeaderAction(
              p: p,
              tooltip: '偏好与引擎设置',
              icon: Icons.tune_rounded,
              onTap: _openSettingsDialog,
            ),
            _buildHeaderAction(
              p: p,
              tooltip: widget.isDark ? '切换浅色外观' : '切换深色外观',
              icon: widget.isDark
                  ? Icons.light_mode_outlined
                  : Icons.dark_mode_outlined,
              onTap: widget.onToggleTheme,
            ),
            const SizedBox(width: 14),
          ],
        ),
        body: Center(
          child: ConstrainedBox(
            constraints:
                BoxConstraints(maxWidth: isWide ? 900 : double.infinity),
            child: Column(
              children: [
                Expanded(
                  child: ListView(
                    padding: const EdgeInsets.fromLTRB(16, 8, 16, 24),
                    children: [
                      // Clipboard Auto-Detect Banner
                      if (_clipboardSuggestion != null)
                        Container(
                          margin: const EdgeInsets.only(bottom: 12),
                          padding: const EdgeInsets.symmetric(
                              horizontal: 14, vertical: 10),
                          decoration: BoxDecoration(
                            color: p.accentSoft,
                            borderRadius: BorderRadius.circular(14),
                            border: Border.all(
                                color: p.accent.withValues(alpha: 0.35)),
                          ),
                          child: Row(
                            children: [
                              Icon(Icons.bolt_rounded,
                                  color: p.accent, size: 18),
                              const SizedBox(width: 8),
                              Expanded(
                                child: Text(
                                  '检测到剪贴板中的分享链接',
                                  style: TextStyle(
                                    fontSize: 12.5,
                                    fontWeight: FontWeight.w600,
                                    color: p.textPrimary,
                                  ),
                                ),
                              ),
                              OmniMicroPillButton(
                                palette: p,
                                primary: true,
                                label: '一键解析',
                                onTap: () => _runExtract(_clipboardSuggestion),
                              ),
                            ],
                          ),
                        ),

                      // Minimalist Borderless Omnibox Composer
                      Container(
                        padding: const EdgeInsets.all(14),
                        decoration: BoxDecoration(
                          color: p.surface,
                          borderRadius: BorderRadius.circular(20),
                          border: Border.all(color: p.hairline),
                          boxShadow: p.isDark
                              ? const [
                                  BoxShadow(
                                    color: Color(0x38000000),
                                    blurRadius: 24,
                                    offset: Offset(0, 10),
                                  ),
                                ]
                              : const [
                                  BoxShadow(
                                    color: Color(0x0D101216),
                                    blurRadius: 20,
                                    offset: Offset(0, 6),
                                  ),
                                ],
                        ),
                        child: Column(
                          crossAxisAlignment: CrossAxisAlignment.stretch,
                          children: [
                            AnimatedContainer(
                              duration: const Duration(milliseconds: 160),
                              padding:
                                  const EdgeInsets.fromLTRB(13, 10, 8, 10),
                              decoration: BoxDecoration(
                                color: p.inset,
                                borderRadius: BorderRadius.circular(13),
                                border: Border.all(
                                  color: _inputFocused
                                      ? p.accent.withValues(alpha: 0.55)
                                      : p.hairline,
                                ),
                              ),
                              child: Row(
                                crossAxisAlignment: CrossAxisAlignment.start,
                                children: [
                                  Expanded(
                                    child: TextField(
                                      controller: _inputCtrl,
                                      focusNode: _inputFocus,
                                      minLines: 2,
                                      maxLines: 4,
                                      style: TextStyle(
                                        fontSize: 13.5,
                                        height: 1.45,
                                        color: p.textPrimary,
                                      ),
                                      decoration: InputDecoration(
                                        isDense: true,
                                        contentPadding: EdgeInsets.zero,
                                        border: InputBorder.none,
                                        hintText: '粘贴分享口令或媒体链接（支持多行批量）…',
                                        hintStyle: TextStyle(
                                          fontSize: 13,
                                          height: 1.45,
                                          color: p.textMuted,
                                        ),
                                      ),
                                    ),
                                  ),
                                  ValueListenableBuilder<TextEditingValue>(
                                    valueListenable: _inputCtrl,
                                    builder: (_, val, _) {
                                      if (val.text.isEmpty) {
                                        return const SizedBox.shrink();
                                      }
                                      return InkWell(
                                        borderRadius: BorderRadius.circular(99),
                                        onTap: () => _inputCtrl.clear(),
                                        child: Padding(
                                          padding: const EdgeInsets.all(4),
                                          child: Icon(
                                            Icons.cancel_rounded,
                                            size: 16,
                                            color: p.textMuted,
                                          ),
                                        ),
                                      );
                                    },
                                  ),
                                ],
                              ),
                            ),
                            const SizedBox(height: 11),
                            Wrap(
                              alignment: WrapAlignment.spaceBetween,
                              crossAxisAlignment: WrapCrossAlignment.center,
                              spacing: 8,
                              runSpacing: 8,
                              children: [
                                Wrap(
                                  spacing: 6,
                                  runSpacing: 6,
                                  children: [
                                    OmniMicroPillButton(
                                      palette: p,
                                      icon: Icons.content_paste_rounded,
                                      label: '粘贴',
                                      onTap: () async {
                                        final d = await Clipboard.getData(
                                            Clipboard.kTextPlain);
                                        if (d?.text != null) {
                                          _inputCtrl.text = d!.text!;
                                        }
                                      },
                                    ),
                                    if (!_api.isStandaloneMode) ...[
                                      OmniMicroPillButton(
                                        palette: p,
                                        icon: Icons.playlist_play_rounded,
                                        label: '列表/多P',
                                        onTap: _isExtracting
                                            ? null
                                            : _openPlaylistInspector,
                                      ),
                                      OmniMicroPillButton(
                                        palette: p,
                                        icon: Icons.radar_rounded,
                                        label: 'UGE 嗅探',
                                        onTap: _isExtracting
                                            ? null
                                            : () => _runUgeSniff(),
                                      ),
                                    ],
                                    if (_queue.isEmpty)
                                      OmniMicroPillButton(
                                        palette: p,
                                        label: '示例',
                                        onTap: () {
                                          _inputCtrl.text =
                                              'https://x.com/CTVJLaidlaw/status/1600649710662213632';
                                        },
                                      ),
                                  ],
                                ),
                                Material(
                                  color: Colors.transparent,
                                  child: InkWell(
                                    borderRadius: BorderRadius.circular(10),
                                    onTap: _isExtracting
                                        ? null
                                        : () => _runExtract(),
                                    child: AnimatedContainer(
                                      duration:
                                          const Duration(milliseconds: 160),
                                      height: 35,
                                      padding: const EdgeInsets.symmetric(
                                          horizontal: 15),
                                      decoration: BoxDecoration(
                                        color: _isExtracting
                                            ? p.ctaBg.withValues(alpha: 0.6)
                                            : p.ctaBg,
                                        borderRadius: BorderRadius.circular(10),
                                      ),
                                      child: Row(
                                        mainAxisSize: MainAxisSize.min,
                                        children: [
                                          if (_isExtracting)
                                            SizedBox(
                                              width: 13.5,
                                              height: 13.5,
                                              child: CircularProgressIndicator(
                                                strokeWidth: 1.8,
                                                color: p.ctaFg,
                                              ),
                                            )
                                          else
                                            Icon(
                                              Icons.south_rounded,
                                              size: 15.5,
                                              color: p.ctaFg,
                                            ),
                                          const SizedBox(width: 6),
                                          Text(
                                            _isExtracting ? '解析中…' : '立即解析',
                                            style: TextStyle(
                                              fontSize: 13,
                                              fontWeight: FontWeight.w600,
                                              letterSpacing: -0.2,
                                              color: p.ctaFg,
                                            ),
                                          ),
                                        ],
                                      ),
                                    ),
                                  ),
                                ),
                              ],
                            ),
                          ],
                        ),
                      ),
                      const SizedBox(height: 20),

                      // Queue Header & Filter Strip
                      Wrap(
                        spacing: 6,
                        runSpacing: 6,
                        crossAxisAlignment: WrapCrossAlignment.center,
                        children: [
                          Text(
                            '下载队列',
                            style: TextStyle(
                              fontSize: 14,
                              fontWeight: FontWeight.w600,
                              letterSpacing: -0.2,
                              color: p.textPrimary,
                            ),
                          ),
                          const SizedBox(width: 7),
                          Container(
                            padding: const EdgeInsets.symmetric(
                                horizontal: 7, vertical: 1.5),
                            decoration: BoxDecoration(
                              color: p.elevated,
                              borderRadius: BorderRadius.circular(99),
                              border: Border.all(color: p.hairline),
                            ),
                            child: Text(
                              '${_queue.length}',
                              style: TextStyle(
                                fontSize: 11,
                                fontWeight: FontWeight.w600,
                                color: p.textSecondary,
                              ),
                            ),
                          ),
                          if (_queue.isNotEmpty || _queueSearch != null)
                            IconButton(
                              tooltip: _queueSearch == null ? '搜索队列' : '关闭搜索',
                              visualDensity: VisualDensity.compact,
                              icon: Icon(_queueSearch == null ? Icons.search : Icons.close, size: 18),
                              onPressed: () => setState(() => _queueSearch = _queueSearch == null ? '' : null),
                            ),
                          if (_queue.isNotEmpty)
                            Builder(builder: (context) {
                              final hasFailed = _queue.any((e) =>
                                  e.error != null ||
                                  (e.media != null &&
                                      _canRetryFailedMedia(e.media!)));
                              final hasActive = _queue.any((e) =>
                                  e.media != null && _canPauseItem(e.media!));
                              final hasPending = _queue.any((e) =>
                                  e.media != null &&
                                  _canStartPendingItem(e.media!));
                              return Wrap(
                                spacing: 4,
                                crossAxisAlignment: WrapCrossAlignment.center,
                                children: [
                                  if (hasFailed)
                                    InkWell(
                                      borderRadius: BorderRadius.circular(6),
                                      onTap: _isExtracting
                                          ? null
                                          : _retryAllFailed,
                                      child: Padding(
                                        padding: const EdgeInsets.symmetric(
                                            horizontal: 6, vertical: 3),
                                        child: Text(
                                          '重试失败',
                                          style: TextStyle(
                                            fontSize: 12,
                                            fontWeight: FontWeight.w600,
                                            color: p.danger,
                                          ),
                                        ),
                                      ),
                                    ),
                                  if (hasActive)
                                    InkWell(
                                      borderRadius: BorderRadius.circular(6),
                                      onTap: _pauseAllActive,
                                      child: Padding(
                                        padding: const EdgeInsets.symmetric(
                                            horizontal: 6, vertical: 3),
                                        child: Text(
                                          '全部暂停',
                                          style: TextStyle(
                                            fontSize: 12,
                                            fontWeight: FontWeight.w600,
                                            color: p.accent,
                                          ),
                                        ),
                                      ),
                                    ),
                                  if (hasPending)
                                    InkWell(
                                      borderRadius: BorderRadius.circular(6),
                                      onTap: _startAllPending,
                                      child: Padding(
                                        padding: const EdgeInsets.symmetric(
                                            horizontal: 6, vertical: 3),
                                        child: Text(
                                          '全部开始',
                                          style: TextStyle(
                                            fontSize: 12,
                                            fontWeight: FontWeight.w600,
                                            color: p.emerald,
                                          ),
                                        ),
                                      ),
                                    ),
                                  InkWell(
                                    borderRadius: BorderRadius.circular(6),
                                    onTap: () {
                                      setState(() => _queue.removeWhere(
                                          (entry) =>
                                              entry.media?.canClearHistory ==
                                              true));
                                      _persistHistory();
                                    },
                                    child: Padding(
                                      padding: const EdgeInsets.symmetric(
                                          horizontal: 6, vertical: 3),
                                      child: Text(
                                        '清空已完成',
                                        style: TextStyle(
                                          fontSize: 12,
                                          color: p.textMuted,
                                        ),
                                      ),
                                    ),
                                  ),
                                ],
                              );
                            }),
                        ],
                      ),
                      if (_queueSearch != null)
                        TextField(
                          key: const ValueKey('queue-search'),
                          autofocus: true,
                          autocorrect: false,
                          enableSuggestions: false,
                          onChanged: (text) => setState(() => _queueSearch = text),
                          decoration: InputDecoration(
                            hintText: '搜索标题、作者或站点',
                            isDense: true, filled: true, fillColor: p.inset,
                            prefixIcon: const Icon(Icons.search, size: 18),
                            border: OutlineInputBorder(borderRadius: BorderRadius.circular(12)),
                          ),
                        ),
                      if (_queue.isNotEmpty) ...[
                        const SizedBox(height: 9),
                        SingleChildScrollView(
                          scrollDirection: Axis.horizontal,
                          child: OmniSegmentedCapsule<String>(
                            palette: p,
                            items: const [
                              ('all', '全部'),
                              ('video', '视频'),
                              ('gallery', '图文'),
                              ('completed', '已完成'),
                              ('failed', '失败'),
                              ('downloading', '下载中'),
                              ('paused', '已暂停'),
                            ],
                            selected: _queueFilter,
                            onChanged: (v) =>
                                setState(() => _queueFilter = v),
                          ),
                        ),
                      ],
                      const SizedBox(height: 10),

                      // Empty State or Media Cards
                      if (_queue.isEmpty)
                        Container(
                          padding: const EdgeInsets.symmetric(
                              vertical: 52, horizontal: 28),
                          decoration: BoxDecoration(
                            color: p.surface.withValues(alpha: p.isDark ? 0.55 : 0.78),
                            borderRadius: BorderRadius.circular(20),
                            border: Border.all(color: p.hairline),
                          ),
                          child: Column(
                            children: [
                              const OmniBrandMark(size: 48, subtle: true),
                              const SizedBox(height: 14),
                              Text(
                                '等待分享或粘贴链接',
                                style: TextStyle(
                                  fontSize: 14.5,
                                  fontWeight: FontWeight.w600,
                                  letterSpacing: -0.2,
                                  color: p.textPrimary,
                                ),
                              ),
                              const SizedBox(height: 6),
                              Text(
                                _isDesktop
                                    ? '拖入任意媒体链接，或粘贴口令直接提取无水印原片'
                                    : '在社交 App 点击「分享 → OmniDown」，或粘贴口令直存系统相册',
                                textAlign: TextAlign.center,
                                style: TextStyle(
                                  fontSize: 12.5,
                                  height: 1.48,
                                  color: p.textSecondary,
                                ),
                              ),
                            ],
                          ),
                        )
                      else if (visibleEntries.isEmpty)
                        Padding(
                          padding: const EdgeInsets.symmetric(vertical: 32),
                          child: Center(
                            child: Text(
                              (_queueSearch?.trim().isNotEmpty ?? false)
                                  ? '未找到匹配的任务' : '当前筛选分类下暂无任务',
                              style: TextStyle(
                                  fontSize: 12.5, color: p.textMuted),
                            ),
                          ),
                        )
                      else
                        ...visibleEntries.map(_buildQueueCard),
                    ],
                  ),
                ),

                // Responsive Minimalist Bottom Preset Dock (zero clipping on narrow mobile screens)
                Container(
                  decoration: BoxDecoration(
                    color: p.barGlass,
                    border: Border(top: BorderSide(color: p.hairline)),
                  ),
                  child: SafeArea(
                    top: false,
                    child: Padding(
                      padding: const EdgeInsets.symmetric(
                          horizontal: 14, vertical: 9),
                      child: LayoutBuilder(
                        builder: (context, constraints) {
                          final presetCapsule = OmniSegmentedCapsule<String>(
                            palette: p,
                            items: const [
                              ('best', '最佳 MP4'),
                              ('audio', '仅 MP3'),
                              ('manual', '手动'),
                            ],
                            selected: _preset,
                            onChanged: (v) {
                              setState(() => _preset = v);
                              _savePrefs();
                            },
                          );
                          final autoToggle = OmniTogglePill(
                            palette: p,
                            label: '自动下载',
                            value: _preset != 'manual' && _autoDownload,
                            onChanged: (v) {
                              if (_preset == 'manual') {
                                _showSnack('手动模式会等待你选择格式');
                                return;
                              }
                              setState(() => _autoDownload = v);
                              _savePrefs();
                            },
                          );
                          final h264Toggle = OmniTogglePill(
                            palette: p,
                            label: 'H.264',
                            value: _forceH264,
                            onChanged: (v) {
                              setState(() => _forceH264 = v);
                              _savePrefs();
                            },
                          );
                          final directHint = Row(
                            mainAxisSize: MainAxisSize.min,
                            children: [
                              Icon(
                                Icons.info_outline_rounded,
                                size: 13,
                                color: p.textMuted,
                              ),
                              const SizedBox(width: 5),
                              Flexible(
                                child: Text(
                                  'H.264 · 直连不支持转码，请连接服务端',
                                  style: TextStyle(
                                    fontSize: 11.5,
                                    color: p.textMuted,
                                    height: 1.25,
                                  ),
                                ),
                              ),
                            ],
                          );

                          final controls = SizedBox(
                            width: double.infinity,
                            child: Wrap(
                              alignment: WrapAlignment.spaceBetween,
                              crossAxisAlignment: WrapCrossAlignment.center,
                              spacing: 8,
                              runSpacing: 8,
                              children: [
                                presetCapsule,
                                Row(
                                  mainAxisSize: MainAxisSize.min,
                                  children: [
                                    if (!_api.isStandaloneMode) ...[
                                      h264Toggle,
                                      const SizedBox(width: 6),
                                    ] else if (constraints.maxWidth >= 620) ...[
                                      directHint,
                                      const SizedBox(width: 10),
                                    ],
                                    autoToggle,
                                  ],
                                ),
                              ],
                            ),
                          );

                          if (_api.isStandaloneMode &&
                              constraints.maxWidth < 620) {
                            return Column(
                              mainAxisSize: MainAxisSize.min,
                              crossAxisAlignment: CrossAxisAlignment.stretch,
                              children: [
                                controls,
                                const SizedBox(height: 6),
                                directHint,
                              ],
                            );
                          }
                          return controls;
                        },
                      ),
                    ),
                  ),
                ),
              ],
            ),
          ),
        ),
      ),
    );
  }

  Future<void> _openFormatPickerSheet(
    ExtractedMedia item,
    List<DownloadChoice> choices,
    int currentIdx,
  ) async {
    final p = OmniPalette.of(widget.isDark);
    await showModalBottomSheet<void>(
      context: context,
      isScrollControlled: true,
      showDragHandle: true,
      builder: (ctx) {
        return SafeArea(
          child: ConstrainedBox(
            constraints: BoxConstraints(
              maxHeight: MediaQuery.sizeOf(ctx).height * 0.85,
            ),
            child: SingleChildScrollView(
              padding: const EdgeInsets.fromLTRB(20, 4, 20, 20),
              child: Column(
                mainAxisSize: MainAxisSize.min,
                crossAxisAlignment: CrossAxisAlignment.stretch,
                children: [
                  Text(
                    '选择清晰度与格式',
                  style: TextStyle(
                    fontSize: 16,
                    fontWeight: FontWeight.w700,
                    letterSpacing: -0.25,
                    color: p.textPrimary,
                  ),
                ),
                const SizedBox(height: 10),
                ...choices.map((c) {
                  final sel = c.index == currentIdx;
                  return Padding(
                    padding: const EdgeInsets.only(bottom: 7),
                    child: Material(
                      color: Colors.transparent,
                      child: InkWell(
                        borderRadius: BorderRadius.circular(12),
                        onTap: () {
                          setState(() {
                            item.selectedIndex = c.index;
                          });
                          Navigator.pop(ctx);
                          _enqueueDownload(
                            item,
                            c.url,
                            c.suffix,
                            quality: c.quality,
                            isVideo: c.isVideo,
                          );
                        },
                        child: Container(
                          padding: const EdgeInsets.symmetric(
                              horizontal: 14, vertical: 11),
                          decoration: BoxDecoration(
                            color: sel ? p.accentSoft : p.inset,
                            borderRadius: BorderRadius.circular(12),
                            border: Border.all(
                              color: sel
                                  ? p.accent.withValues(alpha: 0.45)
                                  : p.hairline,
                            ),
                          ),
                          child: Row(
                            children: [
                              Icon(
                                c.isVideo
                                    ? Icons.videocam_outlined
                                    : Icons.music_note_rounded,
                                size: 17,
                                color: sel ? p.accent : p.textSecondary,
                              ),
                              const SizedBox(width: 10),
                              Expanded(
                                child: Text(
                                  c.label,
                                  style: TextStyle(
                                    fontSize: 13.5,
                                    fontWeight:
                                        sel ? FontWeight.w600 : FontWeight.w500,
                                    color: p.textPrimary,
                                  ),
                                ),
                              ),
                              Text(
                                '点击直接下载',
                                style: TextStyle(
                                  fontSize: 11.5,
                                  color: sel ? p.accent : p.textMuted,
                                ),
                              ),
                            ],
                          ),
                        ),
                      ),
                    ),
                  );
                }),
                ],
              ),
            ),
          ),
        );
      },
    );
  }

  Future<void> _saveItemToNas(ExtractedMedia item) async {
    if (_api.isStandaloneMode) {
      _showSnack('请先在设置中配置 NAS 服务端地址', isError: true);
      return;
    }
    final active = item.selectedOutput(_presetFor(item), item.selectedIndex);
    String? tok;
    if (active != null) {
      final uri = Uri.tryParse(active.url);
      tok = uri?.queryParameters['token'];
    }
    final isGalleryOnly = item.mediaKind == 'gallery' && (tok == null || tok.isEmpty);
    final mode = isGalleryOnly
        ? 'gallery'
        : (_forceH264 && (active?.isVideo ?? true) ? 'h264_mp4' : 'direct');
    final tpl = _namingTemplate.contains('/')
        ? _namingTemplate
        : '{platform}/{author}/$_namingTemplate';
    try {
      final task = await _api.saveToNas(
        token: tok,
        taskId: item.isDirectCard ? null : item.taskId,
        url: (tok == null || tok.isEmpty) ? item.sourceUrl : null,
        mode: mode,
        namingTemplate: tpl,
      );
      if (!mounted) return;
      _showSnack('已推送至 NAS 离线归档队列：${task.title}');
    } catch (e) {
      if (!mounted) return;
      _showSnack('NAS 离线入队失败：$e', isError: true);
    }
  }

  Future<void> _openNasTasksSheet() async {
    if (_api.isStandaloneMode) {
      _showSnack('请先在设置中配置 NAS 服务端地址', isError: true);
      return;
    }
    final p = OmniPalette.of(widget.isDark);
    List<NasTaskItem> items = [];
    String? err;
    var loading = false;
    final quickUrlCtrl = TextEditingController();
    try {
      items = await _api.fetchNasTasks();
    } catch (e) {
      err = e.toString();
    }
    if (!mounted) {
      quickUrlCtrl.dispose();
      return;
    }
    try {
      await showModalBottomSheet<void>(
        context: context,
        showDragHandle: true,
        isScrollControlled: true,
        builder: (ctx) {
          return StatefulBuilder(
            builder: (ctx, setSheetState) {
              Future<void> reload() async {
                setSheetState(() {
                  loading = true;
                  err = null;
                });
                try {
                  final next = await _api.fetchNasTasks();
                  if (!ctx.mounted) return;
                  setSheetState(() {
                    items = next;
                    loading = false;
                  });
                } catch (e) {
                  if (!ctx.mounted) return;
                  setSheetState(() {
                    err = e.toString();
                    loading = false;
                  });
                }
              }

              return SafeArea(
                child: Padding(
                  padding: EdgeInsets.fromLTRB(
                    20,
                    4,
                    20,
                    MediaQuery.of(ctx).viewInsets.bottom + 20,
                  ),
                  child: Column(
                    mainAxisSize: MainAxisSize.min,
                    crossAxisAlignment: CrossAxisAlignment.stretch,
                    children: [
                      Row(
                        children: [
                          Expanded(
                            child: Text(
                              'NAS 离线归档队列',
                              style: TextStyle(
                                fontSize: 16,
                                fontWeight: FontWeight.w700,
                                color: p.textPrimary,
                              ),
                            ),
                          ),
                          IconButton(
                            tooltip: '刷新队列',
                            onPressed: loading ? null : reload,
                            icon: Icon(Icons.refresh_rounded,
                                size: 19, color: p.textSecondary),
                          ),
                        ],
                      ),
                      const SizedBox(height: 6),
                      Row(
                        children: [
                          Expanded(
                            child: OmniInsetField(
                              palette: p,
                              controller: quickUrlCtrl,
                              label: '直接推送链接到 NAS',
                              hint: '粘贴视频链接后台离线归档…',
                            ),
                          ),
                          const SizedBox(width: 8),
                          OmniMicroPillButton(
                            palette: p,
                            primary: true,
                            label: '推 NAS',
                            onTap: () async {
                              final raw = quickUrlCtrl.text.trim();
                              if (!raw.startsWith('http://') &&
                                  !raw.startsWith('https://')) {
                                _showSnack('请输入有效的 HTTP/HTTPS 链接',
                                    isError: true);
                                return;
                              }
                              final tpl = _namingTemplate.contains('/')
                                  ? _namingTemplate
                                  : '{platform}/{author}/$_namingTemplate';
                              try {
                                await _api.saveToNas(
                                    url: raw,
                                    mode: 'direct',
                                    namingTemplate: tpl);
                                quickUrlCtrl.clear();
                                await reload();
                                if (mounted) {
                                  _showSnack('已加入 NAS 离线队列');
                                }
                              } catch (e) {
                                if (mounted) {
                                  _showSnack('NAS 入队失败：$e', isError: true);
                                }
                              }
                            },
                          ),
                        ],
                      ),
                      const SizedBox(height: 10),
                      if (err != null)
                        Text(err!,
                            style: TextStyle(color: p.danger, fontSize: 13))
                      else if (items.isEmpty)
                        Text('暂无 NAS 离线下载记录',
                            style: TextStyle(color: p.textMuted, fontSize: 13))
                      else
                        ConstrainedBox(
                          constraints: const BoxConstraints(maxHeight: 360),
                          child: ListView.separated(
                            shrinkWrap: true,
                            itemCount: items.length,
                            separatorBuilder: (_, _) =>
                                const SizedBox(height: 8),
                            itemBuilder: (_, idx) {
                              final t = items[idx];
                              return Container(
                                padding: const EdgeInsets.all(12),
                                decoration: BoxDecoration(
                                  color: p.inset,
                                  borderRadius: BorderRadius.circular(12),
                                  border: Border.all(color: p.hairline),
                                ),
                                child: Column(
                                  crossAxisAlignment: CrossAxisAlignment.start,
                                  children: [
                                    Text(
                                      '[${t.platformLabel}] ${t.title}',
                                      maxLines: 1,
                                      overflow: TextOverflow.ellipsis,
                                      style: TextStyle(
                                        fontWeight: FontWeight.w600,
                                        fontSize: 13.5,
                                        color: p.textPrimary,
                                      ),
                                    ),
                                    const SizedBox(height: 4),
                                    Text(
                                      '${t.stage}${t.status == 'running' ? ' (${t.progressPct}%)' : ''}${t.relPath != null ? ' · ${t.relPath}' : ''}',
                                      maxLines: 2,
                                      overflow: TextOverflow.ellipsis,
                                      style: TextStyle(
                                        fontSize: 12,
                                        color: t.status == 'failed'
                                            ? p.danger
                                            : p.textSecondary,
                                      ),
                                    ),
                                    if (t.error != null &&
                                        t.error!.isNotEmpty) ...[
                                      const SizedBox(height: 3),
                                      Text(
                                        t.error!,
                                        maxLines: 2,
                                        overflow: TextOverflow.ellipsis,
                                        style: TextStyle(
                                            fontSize: 11.5, color: p.danger),
                                      ),
                                    ],
                                    const SizedBox(height: 8),
                                    Wrap(
                                      spacing: 6,
                                      runSpacing: 6,
                                      children: [
                                        if (t.status == 'failed' ||
                                            t.status == 'cancelled')
                                          OmniMicroPillButton(
                                            palette: p,
                                            primary: true,
                                            label: '重试',
                                            onTap: () async {
                                              try {
                                                await _api.retryNasTask(t.id);
                                                await reload();
                                              } catch (e) {
                                                if (mounted) {
                                                  _showSnack('重试失败：$e',
                                                      isError: true);
                                                }
                                              }
                                            },
                                          ),
                                        OmniMicroPillButton(
                                          palette: p,
                                          label: (t.status == 'running' ||
                                                  t.status == 'queued')
                                              ? '取消任务'
                                              : '移除记录',
                                          onTap: () async {
                                            try {
                                              await _api.deleteNasTask(t.id);
                                              await reload();
                                            } catch (e) {
                                              if (mounted) {
                                                _showSnack('操作失败：$e',
                                                    isError: true);
                                              }
                                            }
                                          },
                                        ),
                                        if (t.status == 'completed')
                                          OmniMicroPillButton(
                                            palette: p,
                                            label: '删盘文件',
                                            onTap: () async {
                                              try {
                                                await _api.deleteNasTask(
                                                  t.id,
                                                  deleteFiles: true,
                                                );
                                                await reload();
                                              } catch (e) {
                                                if (mounted) {
                                                  _showSnack('删除失败：$e',
                                                      isError: true);
                                                }
                                              }
                                            },
                                          ),
                                      ],
                                    ),
                                  ],
                                ),
                              );
                            },
                          ),
                        ),
                    ],
                  ),
                ),
              );
            },
          );
        },
      );
    } finally {
      quickUrlCtrl.dispose();
    }
  }

  Future<void> _openCardToolsSheet(ExtractedMedia item) async {
    final p = OmniPalette.of(widget.isDark);
    final canNas = !_api.isStandaloneMode;
    final canGif = item.gifConvertUrl != null &&
        (item.variants.any((v) => v.isGifSource) ||
            (item.durationSeconds != null && item.durationSeconds! <= 30));
    final canStudio = item.mediaKind == 'video' &&
        item.variants.any(
            (v) => !v.isAudioOnly && _canProcessVideo(item, v.downloadUrl));
    final canZip = item.zipDownloadUrl != null && item.gallery.isNotEmpty;
    final hasBilingual = item.subtitles.length >= 2 &&
        item.subtitles[0].token != null &&
        item.subtitles[1].token != null;
    final hasTranscript =
        item.subtitles.isNotEmpty && item.subtitles[0].token != null;

    await showModalBottomSheet<void>(
      context: context,
      isScrollControlled: true,
      showDragHandle: true,
      builder: (ctx) {
        Widget buildToolRow({
          required IconData icon,
          required String title,
          required VoidCallback onTap,
        }) {
          return Padding(
            padding: const EdgeInsets.only(bottom: 7),
            child: Material(
              color: Colors.transparent,
              child: InkWell(
                borderRadius: BorderRadius.circular(12),
                onTap: () {
                  Navigator.pop(ctx);
                  onTap();
                },
                child: Container(
                  padding:
                      const EdgeInsets.symmetric(horizontal: 14, vertical: 12),
                  decoration: BoxDecoration(
                    color: p.inset,
                    borderRadius: BorderRadius.circular(12),
                    border: Border.all(color: p.hairline),
                  ),
                  child: Row(
                    children: [
                      Icon(icon, size: 17, color: p.textSecondary),
                      const SizedBox(width: 10),
                      Expanded(
                        child: Text(
                          title,
                          style: TextStyle(
                            fontSize: 13.5,
                            fontWeight: FontWeight.w500,
                            color: p.textPrimary,
                          ),
                        ),
                      ),
                      Icon(Icons.chevron_right_rounded,
                          size: 18, color: p.textMuted),
                    ],
                  ),
                ),
              ),
            ),
          );
        }

        return SafeArea(
          child: ConstrainedBox(
            constraints: BoxConstraints(
              maxHeight: MediaQuery.sizeOf(ctx).height * 0.85,
            ),
            child: SingleChildScrollView(
              padding: const EdgeInsets.fromLTRB(20, 4, 20, 20),
              child: Column(
                mainAxisSize: MainAxisSize.min,
                crossAxisAlignment: CrossAxisAlignment.stretch,
                children: [
                  Text(
                    '更多处理与附属资源',
                  style: TextStyle(
                    fontSize: 16,
                    fontWeight: FontWeight.w700,
                    letterSpacing: -0.25,
                    color: p.textPrimary,
                  ),
                ),
                const SizedBox(height: 10),
                if (canNas)
                  buildToolRow(
                    icon: Icons.dns_outlined,
                    title: '离线保存到 NAS 媒体库（NFO + 封面 + 字幕）',
                    onTap: () => _saveItemToNas(item),
                  ),
                if (canNas)
                  buildToolRow(
                    icon: Icons.cloud_done_outlined,
                    title: '查看 NAS 离线归档队列',
                    onTap: _openNasTasksSheet,
                  ),
                if (canStudio)
                  buildToolRow(
                    icon: Icons.content_cut_rounded,
                    title: '片段裁剪与多格式转码工坊',
                    onTap: () => _openCreatorStudioSheet(item),
                  ),
                if (canGif)
                  buildToolRow(
                    icon: Icons.gif_box_outlined,
                    title: '导出高清真 GIF 动图',
                    onTap: () => _enqueueDownload(
                      item,
                      item.gifConvertUrl!,
                      '.gif',
                      quality: 'GIF',
                      isVideo: false,
                    ),
                  ),
                if (canZip)
                  buildToolRow(
                    icon: Icons.folder_zip_outlined,
                    title: '打包下载全部原图 ZIP (${item.gallery.length}张)',
                    onTap: () => _enqueueDownload(
                      item,
                      item.zipDownloadUrl!,
                      '_gallery.zip',
                      quality: 'ZIP',
                      isVideo: false,
                    ),
                  ),
                if (hasBilingual)
                  buildToolRow(
                    icon: Icons.translate_rounded,
                    title:
                        '合并双语字幕 ${item.subtitles[0].lang}+${item.subtitles[1].lang} (.SRT)',
                    onTap: () => _enqueueDownload(
                      item,
                      '/api/v1/subtitle?token=${Uri.encodeQueryComponent(item.subtitles[0].token!)}&secondary_token=${Uri.encodeQueryComponent(item.subtitles[1].token!)}&format=srt',
                      '.bilingual.srt',
                      quality: 'bilingual',
                      isVideo: false,
                    ),
                  ),
                if (hasTranscript)
                  buildToolRow(
                    icon: Icons.article_outlined,
                    title: '导出带时间戳逐字稿 (.MD)',
                    onTap: () => _enqueueDownload(
                      item,
                      '/api/v1/subtitle?token=${Uri.encodeQueryComponent(item.subtitles[0].token!)}&format=md',
                      '.transcript.md',
                      quality: 'transcript',
                      isVideo: false,
                    ),
                  ),
                if (item.danmakuUrl != null)
                  buildToolRow(
                    icon: Icons.comment_outlined,
                    title: '下载 B 站原生弹幕 (.ASS)',
                    onTap: () => _enqueueDownload(
                      item,
                      item.danmakuUrl!,
                      '.danmaku.ass',
                      quality: 'danmaku',
                      isVideo: false,
                    ),
                  ),
                ...item.subtitles.map(
                  (sub) => buildToolRow(
                    icon: Icons.subtitles_outlined,
                    title: '下载外挂字幕 CC ${sub.label}',
                    onTap: () => _enqueueDownload(
                      item,
                      sub.downloadUrl,
                      '.${sub.lang}.srt',
                      quality: sub.lang,
                      isVideo: false,
                    ),
                  ),
                ),
                ],
              ),
            ),
          ),
        );
      },
    );
  }

  Widget _buildQueueCard(_QueueEntry entry) {
    final p = OmniPalette.of(widget.isDark);

    if (entry.error != null) {
      final err = entry.error!;
      return Container(
        margin: const EdgeInsets.only(bottom: 10),
        padding: const EdgeInsets.all(14),
        decoration: BoxDecoration(
          color: p.surface,
          borderRadius: BorderRadius.circular(18),
          border: Border.all(color: p.danger.withValues(alpha: 0.28)),
        ),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Row(
              children: [
                Icon(Icons.error_outline_rounded, size: 16, color: p.danger),
                const SizedBox(width: 6),
                Expanded(
                  child: Text(
                    err.error,
                    style: TextStyle(
                      fontSize: 13.5,
                      color: p.danger,
                      fontWeight: FontWeight.w600,
                    ),
                  ),
                ),
                IconButton(
                  tooltip: '移除失败任务',
                  icon: Icon(Icons.close_rounded, size: 16, color: p.textMuted),
                  onPressed: () {
                    setState(() => _queue.remove(entry));
                    unawaited(_persistHistory());
                  },
                ),
              ],
            ),
            const SizedBox(height: 5),
            Text(
              err.url,
              maxLines: 1,
              overflow: TextOverflow.ellipsis,
              style: TextStyle(fontSize: 11.5, color: p.textMuted),
            ),
            if (_QueueEntry.retryUrl(err.url) == null)
              Text('此链接仅在本次使用期间保留，退出后请重新分享。',
                  style: TextStyle(fontSize: 12, color: p.textSecondary)),
            if (err.hint != null) ...[
              const SizedBox(height: 4),
              Text(
                err.hint!,
                style: TextStyle(fontSize: 12, color: p.textSecondary),
              ),
            ],
            Builder(builder: (context) {
              final spec = CredentialVault.platformById(err.platform);
              final needsAuth = spec != null &&
                  CredentialVault.looksLikeLoginError(err.error, err.hint);
              final canNativeWebLogin = _api.isStandaloneMode &&
                  spec != null &&
                  CredentialVault.supportsNativeWebLogin &&
                  spec.supportsStandalone;
              final showUge = !_api.isStandaloneMode;
              if (!needsAuth && !showUge) return const SizedBox.shrink();
              return Padding(
                padding: const EdgeInsets.only(top: 10),
                child: Wrap(
                  spacing: 8,
                  runSpacing: 6,
                  children: [
                    if (needsAuth)
                      OmniMicroPillButton(
                        palette: p,
                        icon: canNativeWebLogin
                            ? Icons.login_rounded
                            : Icons.verified_user_outlined,
                        label: canNativeWebLogin
                            ? (err.localLoginRejected
                                ? '重新登录 ${spec.label} 并重试'
                                : '网页登录 ${spec.label} 并重试')
                            : '管理 ${spec.label} 凭证',
                        onTap: _isExtracting
                            ? null
                            : () {
                                if (canNativeWebLogin) {
                                  _performNativeWebLogin(
                                    spec,
                                    retryUrl: err.url,
                                  );
                                } else {
                                  _openSettingsDialog(expandAuth: true);
                                }
                              },
                      ),
                    if (showUge)
                      OmniMicroPillButton(
                        palette: p,
                        icon: Icons.radar_rounded,
                        label: '尝试 UGE 深度嗅探',
                        onTap:
                            _isExtracting ? null : () => _runUgeSniff(err.url),
                      ),
                  ],
                ),
              );
            }),
          ],
        ),
      );
    }

    final item = entry.media!;
    final sourceMatches = item.matchesService(_api.baseUrl);
    final pColor = _platformColor(item.platform);
    final String? coverBadge = item.gallery.isNotEmpty
        ? '${item.gallery.length} 张'
        : (item.durationSeconds != null && item.durationSeconds! > 0
            ? _fmtSeconds(item.durationSeconds!.toDouble())
            : null);

    final choices = item.outputChoices;
    final activeChoice = item.selectedOutput(
        _presetFor(item), item.selectedIndex);

    final canGif = item.gifConvertUrl != null &&
        (item.variants.any((v) => v.isGifSource) ||
            (item.durationSeconds != null && item.durationSeconds! <= 30));
    final canStudio = item.mediaKind == 'video' &&
        item.variants.any(
            (v) => !v.isAudioOnly && _canProcessVideo(item, v.downloadUrl));
    final canZipSecondary = item.zipDownloadUrl != null &&
        item.gallery.isNotEmpty &&
        _isAndroid;
    final hasMoreTools = !_api.isStandaloneMode ||
        canGif ||
        canStudio ||
        canZipSecondary ||
        item.subtitles.isNotEmpty ||
        item.danmakuUrl != null;

    return Container(
      margin: const EdgeInsets.only(bottom: 12),
      padding: const EdgeInsets.all(14),
      decoration: BoxDecoration(
        color: p.surface,
        borderRadius: BorderRadius.circular(18),
        border: Border.all(color: p.hairline),
      ),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Row(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              ClipRRect(
                borderRadius: BorderRadius.circular(11),
                child: SizedBox(
                  width: 112,
                  height: 72,
                  child: Stack(
                    fit: StackFit.expand,
                    children: [
                      item.coverUrl != null
                          ? _preview(item, item.coverUrl!, p, Icons.movie_outlined)
                          : Container(
                              color: p.inset,
                              child: Icon(Icons.movie_outlined,
                                  color: p.textMuted, size: 22),
                            ),
                      if (coverBadge != null)
                        Positioned(
                          right: 5,
                          bottom: 5,
                          child: Container(
                            padding: const EdgeInsets.symmetric(
                                horizontal: 5.5, vertical: 1.5),
                            decoration: BoxDecoration(
                              color: const Color(0xBD0A0B0E),
                              borderRadius: BorderRadius.circular(5),
                            ),
                            child: Text(
                              coverBadge,
                              style: const TextStyle(
                                fontSize: 10,
                                fontWeight: FontWeight.w600,
                                color: Colors.white,
                              ),
                            ),
                          ),
                        ),
                    ],
                  ),
                ),
              ),
              const SizedBox(width: 12),
              Expanded(
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    Row(
                      children: [
                        Container(
                          padding: const EdgeInsets.symmetric(
                              horizontal: 7, vertical: 2),
                          decoration: BoxDecoration(
                            color: pColor.withValues(alpha: 0.13),
                            borderRadius: BorderRadius.circular(6),
                          ),
                          child: Text(
                            item.platformLabel,
                            style: TextStyle(
                              fontSize: 10.5,
                              fontWeight: FontWeight.w600,
                              color: pColor,
                            ),
                          ),
                        ),
                        if (item.alreadyDownloaded && !item.isCompleted) ...[
                          const SizedBox(width: 6),
                          Container(
                            padding: const EdgeInsets.symmetric(
                                horizontal: 6, vertical: 2),
                            decoration: BoxDecoration(
                              color: p.elevated,
                              borderRadius: BorderRadius.circular(6),
                            ),
                            child: Text(
                              '已存',
                              style: TextStyle(
                                fontSize: 10,
                                color: p.textMuted,
                              ),
                            ),
                          ),
                        ],
                        const Spacer(),
                        InkWell(
                          borderRadius: BorderRadius.circular(99),
                          onTap: () async {
                            if (item.hasPendingWork) {
                              await _cancelItem(item);
                              if (!mounted || item.hasPendingWork) return;
                            }
                            setState(() => _queue.remove(entry));
                            _persistHistory();
                          },
                          child: Padding(
                            padding: const EdgeInsets.all(3),
                            child: Icon(Icons.close_rounded,
                                size: 16, color: p.textMuted),
                          ),
                        ),
                      ],
                    ),
                    const SizedBox(height: 5),
                    Text(
                      item.title,
                      maxLines: 2,
                      overflow: TextOverflow.ellipsis,
                      style: TextStyle(
                        fontSize: 14,
                        fontWeight: FontWeight.w600,
                        height: 1.32,
                        letterSpacing: -0.2,
                        color: p.textPrimary,
                      ),
                    ),
                    const SizedBox(height: 3),
                    Text(
                      '${item.author}${item.authorHandle != null ? ' · ${item.authorHandle}' : ''}',
                      maxLines: 1,
                      overflow: TextOverflow.ellipsis,
                      style: TextStyle(
                        fontSize: 11.5,
                        color: p.textMuted,
                      ),
                    ),
                  ],
                ),
              ),
            ],
          ),
          const SizedBox(height: 11),
          if (!sourceMatches)
            Text(_sourceWarning(item), style: TextStyle(color: p.textPrimary))
          else Wrap(
            spacing: 7,
            runSpacing: 7,
            crossAxisAlignment: WrapCrossAlignment.center,
            children: [
              if (item.gallery.isNotEmpty) ...[
                if (_isAndroid || item.zipDownloadUrl == null)
                  OmniMicroPillButton(
                    palette: p,
                    primary: true,
                    icon: Icons.photo_library_outlined,
                    label: '保存全部 (${item.gallery.length}张)',
                    onTap: item.hasPendingWork
                        ? null
                        : () => _saveAllGalleryToAlbum(item),
                  )
                else
                  OmniMicroPillButton(
                    palette: p,
                    primary: true,
                    icon: Icons.folder_zip_outlined,
                    label: '打包下载 (${item.gallery.length}张)',
                    onTap: item.hasPendingWork
                        ? null
                        : () => _enqueueDownload(
                              item,
                              item.zipDownloadUrl!,
                              '_gallery.zip',
                              quality: 'ZIP',
                              isVideo: false,
                            ),
                  ),
                if (choices.length > 1)
                  OmniMicroPillButton(
                    palette: p,
                    icon: Icons.unfold_more_rounded,
                    label: '选择媒体 (${choices.length})',
                    onTap: item.hasPendingWork
                        ? null
                        : () => _openFormatPickerSheet(item, choices, activeChoice?.index ?? -2),
                  ),
                if (activeChoice != null)
                  OmniMicroPillButton(
                    palette: p,
                    icon: activeChoice.isVideo ? Icons.videocam_outlined : Icons.music_note_rounded,
                    label: activeChoice.label,
                    onTap: item.hasPendingWork
                        ? null
                        : () => _enqueueDownload(
                              item,
                              activeChoice.url,
                              activeChoice.suffix,
                              quality: activeChoice.quality,
                              isVideo: activeChoice.isVideo,
                            ),
                  ),
              ] else if (activeChoice != null) ...[
                OmniMicroPillButton(
                  palette: p,
                  primary: true,
                  icon: activeChoice.isVideo
                      ? Icons.south_rounded
                      : Icons.music_note_rounded,
                  label: '下载 ${activeChoice.label}',
                  onTap: item.hasPendingWork
                      ? null
                      : () => _enqueueDownload(
                            item,
                            activeChoice.url,
                            activeChoice.suffix,
                            quality: activeChoice.quality,
                            isVideo: activeChoice.isVideo,
                          ),
                ),
                if (choices.length > 1)
                  OmniMicroPillButton(
                    palette: p,
                    icon: Icons.unfold_more_rounded,
                    label: '切换规格 (${choices.length})',
                    onTap: item.hasPendingWork
                        ? null
                        : () => _openFormatPickerSheet(
                            item, choices, activeChoice.index),
                  ),
              ],
              if (activeChoice == null && choices.isNotEmpty && item.gallery.isEmpty)
                OmniMicroPillButton(
                  palette: p,
                  icon: Icons.unfold_more_rounded,
                  label: '无音轨，选择其他格式',
                  onTap: item.hasPendingWork
                      ? null
                      : () => _openFormatPickerSheet(item, choices, -2),
                ),
              if (hasMoreTools)
                OmniMicroPillButton(
                  palette: p,
                  icon: Icons.more_horiz_rounded,
                  label: '更多',
                  onTap: item.hasPendingWork
                      ? null
                      : () => _openCardToolsSheet(item),
                ),
            ],
          ),

          // 9-Grid Gallery & LivePhoto Preview
          if (sourceMatches && item.gallery.isNotEmpty) ...[
            const SizedBox(height: 12),
            GridView.builder(
              shrinkWrap: true,
              physics: const NeverScrollableScrollPhysics(),
              itemCount: item.gallery.length,
              gridDelegate: const SliverGridDelegateWithMaxCrossAxisExtent(
                maxCrossAxisExtent: 120,
                mainAxisSpacing: 8,
                crossAxisSpacing: 8,
                childAspectRatio: 1,
              ),
              itemBuilder: (_, idx) {
                final g = item.gallery[idx];
                return ClipRRect(
                  borderRadius: BorderRadius.circular(10),
                  child: Stack(
                    fit: StackFit.expand,
                    children: [
                      _preview(item,g.previewUrl,p,Icons.image_outlined),
                      Positioned(
                        right: 5,
                        bottom: 5,
                        child: Row(
                          mainAxisSize: MainAxisSize.min,
                          children: [
                            if (g.liveVideoUrl != null)
                              Padding(
                                padding: const EdgeInsets.only(right: 4),
                                child: InkWell(
                                  onTap: () => _enqueueDownload(
                                    item,
                                    g.liveVideoUrl!,
                                    '_live_${g.index}.mp4',
                                    quality: 'Live',
                                    isVideo: true,
                                  ),
                                  child: Container(
                                    padding: const EdgeInsets.symmetric(
                                        horizontal: 5.5, vertical: 2),
                                    decoration: BoxDecoration(
                                      color: const Color(0xCC0A0B0E),
                                      borderRadius: BorderRadius.circular(5),
                                    ),
                                    child: const Text(
                                      '实况',
                                      style: TextStyle(
                                        fontSize: 10,
                                        fontWeight: FontWeight.w500,
                                        color: Color(0xFFF5DFBE),
                                      ),
                                    ),
                                  ),
                                ),
                              ),
                            InkWell(
                              onTap: () => _enqueueDownload(
                                item,
                                g.downloadUrl,
                                '_${g.index.toString().padLeft(2, '0')}.jpg',
                                quality: 'IMG${g.index}',
                                isVideo: false,
                              ),
                              child: Container(
                                padding: const EdgeInsets.symmetric(
                                    horizontal: 6, vertical: 2),
                                decoration: BoxDecoration(
                                  color: Colors.white.withValues(alpha: 0.92),
                                  borderRadius: BorderRadius.circular(5),
                                ),
                                child: const Text(
                                  '保存',
                                  style: TextStyle(
                                    fontSize: 10,
                                    color: Color(0xFF111318),
                                    fontWeight: FontWeight.w600,
                                  ),
                                ),
                              ),
                            ),
                          ],
                        ),
                      ),
                    ],
                  ),
                );
              },
            ),
          ],

          // Progress & Task Lifecycle Controls
          if (item.isDownloading ||
              item.isPaused ||
              item.isQueued ||
              item.statusText.isNotEmpty) ...[
            const SizedBox(height: 11),
            ClipRRect(
              borderRadius: BorderRadius.circular(99),
              child: LinearProgressIndicator(
                minHeight: 3.5,
                backgroundColor: p.inset,
                value: (item.isDownloading || item.isPaused) &&
                        item.progress > 0
                    ? item.progress
                    : (item.isCompleted ? 1 : null),
                color: item.isCompleted ? p.emerald : p.accent,
              ),
            ),
            const SizedBox(height: 7),
            Wrap(
              alignment: WrapAlignment.spaceBetween,
              crossAxisAlignment: WrapCrossAlignment.center,
              spacing: 8,
              runSpacing: 6,
              children: [
                Text(
                  item.statusText,
                  style: TextStyle(
                    fontSize: 11.5,
                    color: item.isCompleted ? p.emerald : p.textSecondary,
                  ),
                ),
                Row(
                  mainAxisSize: MainAxisSize.min,
                  children: [
                    if (item.isDownloading || item.isQueued) ...[
                      OmniMicroPillButton(
                        palette: p,
                        label: '暂停',
                        onTap: () => _pauseItem(item),
                      ),
                      const SizedBox(width: 6),
                      OmniMicroPillButton(
                        palette: p,
                        label: '取消',
                        onTap: () => _cancelItem(item),
                      ),
                    ] else if (item.cancelPending) ...[
                      OmniMicroPillButton(palette:p,primary:true,label:'重试取消',onTap:()=>_cancelItem(item)),
                    ] else if (item.isPaused || item.isFailed) ...[
                      OmniMicroPillButton(
                        palette: p,
                        primary: true,
                        label: item.isFailed ? '重试' : '继续',
                        // A legacy transfer can only continue on its recorded service.
                        onTap: sourceMatches || (item.parsedService == null &&
                                item.activeService == _api.baseUrl && !_api.isStandaloneMode)
                            ? () => _resumeItem(item)
                            : null,
                      ),
                      const SizedBox(width: 6),
                      OmniMicroPillButton(
                        palette: p,
                        label: '取消',
                        onTap: () => _cancelItem(item),
                      ),
                    ] else if (item.savedPath != null &&
                        !kIsWeb) ...[
                      OmniMicroPillButton(
                        palette: p,
                        icon: Icons.play_arrow_rounded,
                        label: '打开文件',
                        onTap: () =>
                            _openFile(item.savedPath!),
                      ),
                      if (_isDesktop) ...[
                        const SizedBox(width: 6),
                        OmniMicroPillButton(
                          palette: p,
                          icon: Icons.folder_open_outlined,
                          label: '所在文件夹',
                          onTap: () => OmniDownApiService.revealInFolder(
                              item.savedPath!),
                        ),
                      ],
                    ],
                  ],
                ),
              ],
            ),
          ],
        ],
      ),
    );
  }
}

class _SheetLifecycle extends StatefulWidget {
  const _SheetLifecycle({required this.onDispose, required this.child});

  final VoidCallback onDispose;
  final Widget child;

  @override
  State<_SheetLifecycle> createState() => _SheetLifecycleState();
}

class _SheetLifecycleState extends State<_SheetLifecycle> {
  @override
  void dispose() {
    widget.onDispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) => widget.child;
}


