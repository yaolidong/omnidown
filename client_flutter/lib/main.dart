import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'package:flutter/foundation.dart';
import 'package:flutter/services.dart';
import 'package:material_ui/material_ui.dart';
import 'package:shared_preferences/shared_preferences.dart';

import 'api_service.dart';
import 'models.dart';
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
        id = m.taskId;

  _QueueEntry.error(ExtractErrorItem e)
      : media = null,
        error = e,
        id = 'err_${DateTime.now().microsecondsSinceEpoch}';
}

class _QueuedDownloadTask {
  final ExtractedMedia item;
  final String url;
  final String suffix;
  final String quality;
  final bool isVideo;
  final Map<String, dynamic>? jobPayload;

  const _QueuedDownloadTask({
    required this.item,
    required this.url,
    required this.suffix,
    required this.quality,
    required this.isVideo,
    this.jobPayload,
  });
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
  static const _prefHistoryKey = 'omnidown_history_v2';
  static const _prefLocalCookiesKey = 'omnidown_local_cookies_v1';

  final TextEditingController _inputCtrl = TextEditingController();
  final FocusNode _inputFocus = FocusNode();
  final OmniDownSidecarManager _sidecar = OmniDownSidecarManager();
  late OmniDownApiService _api;

  final List<_QueueEntry> _queue = [];
  final Map<String, DownloadCancelToken> _activeTokens = {};
  final Map<String, int> _selectedVariantIdx = {};
  final List<_QueuedDownloadTask> _waitQueue = [];
  int _runningDownloads = 0;

  String _preset = 'best';
  String _queueFilter = 'all';
  bool _autoDownload = false;
  bool _forceH264 = false;
  String _namingTemplate = '{author}_{title}';
  bool _organizeByPlatform = false;
  int _maxConcurrency = 2;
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
    _inputFocus.addListener(() {
      if (mounted) setState(() => _inputFocused = _inputFocus.hasFocus);
    });
    _api = OmniDownApiService(OmniDownApiService.defaultBaseUrl());
    _initStateAsync();
  }

  @override
  void dispose() {
    WidgetsBinding.instance.removeObserver(this);
    for (final tok in _activeTokens.values) {
      tok.cancel();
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
    }
  }

  Future<void> _initStateAsync() async {
    final prefs = await SharedPreferences.getInstance();
    var savedUrl = prefs.getString(_prefServerKey);
    if (_isAndroid && savedUrl != null && savedUrl.trim() == 'http://10.0.2.2:8080') {
      savedUrl = '';
    }
    final savedKey = prefs.getString(_prefApiKey);
    final savedDir = prefs.getString(_prefSaveDirKey);
    final savedTpl = prefs.getString(_prefTemplateKey);
    final savedOrg = prefs.getBool(_prefOrganizeKey);
    final savedPreset = prefs.getString(_prefPresetKey);
    final savedAuto = prefs.getBool(_prefAutoDlKey);
    final savedH264 = prefs.getBool(_prefH264Key);
    final savedConc = prefs.getInt(_prefConcurrencyKey);
    final savedHistory = prefs.getString(_prefHistoryKey);
    final savedCookiesRaw = prefs.getString(_prefLocalCookiesKey);

    final loadedCookies = <String, String>{};
    if (savedCookiesRaw != null && savedCookiesRaw.isNotEmpty) {
      try {
        final decoded = jsonDecode(savedCookiesRaw) as Map<String, dynamic>;
        decoded.forEach((k, v) {
          final sv = v?.toString().trim() ?? '';
          if (sv.isNotEmpty) loadedCookies[k] = sv;
        });
      } catch (_) {}
    }

    final loadedItems = <_QueueEntry>[];
    if (savedHistory != null && savedHistory.isNotEmpty) {
      try {
        final rawList = jsonDecode(savedHistory) as List<dynamic>;
        for (final entry in rawList) {
          if (entry is Map<String, dynamic>) {
            loadedItems.add(_QueueEntry.media(ExtractedMedia.fromJson(entry)));
          }
        }
      } catch (_) {}
    }

    if (mounted) {
      setState(() {
        final effectiveUrl = (savedUrl != null)
            ? savedUrl.trim()
            : OmniDownApiService.defaultBaseUrl();
        _api = OmniDownApiService(
          effectiveUrl,
          customSaveDir: savedDir,
          apiKey: savedKey,
          localCookies: loadedCookies,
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
        if (savedH264 != null) _forceH264 = savedH264;
        if (savedConc != null && savedConc >= 1 && savedConc <= 5) {
          _maxConcurrency = savedConc;
        }
        _queue.addAll(loadedItems);
      });
    }

    _setupAndroidShareChannel();
    if (_isAndroid && !Platform.environment.containsKey('FLUTTER_TEST')) {
      _mediaChannel.invokeMethod('requestNotificationPermission').catchError((_) {});
    }
    _setupDesktopChannel();

    await _sidecar.ensureLocalBackendIfNeeded(_api.baseUrl);
    await _refreshHealth();
    await _checkClipboardForLinks();
  }

  Future<void> _persistHistory() async {
    try {
      final prefs = await SharedPreferences.getInstance();
      final mediaJson = _queue
          .where((e) => e.media != null)
          .take(60)
          .map((e) => e.media!.toJson())
          .toList();
      await prefs.setString(_prefHistoryKey, jsonEncode(mediaJson));
    } catch (_) {}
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
        r'https?://(v\.douyin\.com|www\.douyin\.com|www\.iesdouyin\.com|xhslink\.com|xhslink\.cn|www\.xiaohongshu\.com|rednote\.com|v\.kuaishou\.com|www\.kuaishou\.com|weibo\.com|m\.weibo\.cn|x\.com|twitter\.com|t\.co|youtube\.com|youtu\.be|bilibili\.com|www\.bilibili\.com|b23\.tv)',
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
            '服务端 v${info['version'] ?? '3.4.1'}${_sidecar.isRunning ? ' · 内置引擎' : ''}';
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
    await prefs.setString(_prefApiKey, _api.apiKey ?? '');
    await prefs.setString(_prefSaveDirKey, _api.customSaveDir ?? '');
    await prefs.setString(_prefTemplateKey, _namingTemplate);
    await prefs.setBool(_prefOrganizeKey, _organizeByPlatform);
    await prefs.setString(_prefPresetKey, _preset);
    await prefs.setBool(_prefAutoDlKey, _autoDownload);
    await prefs.setBool(_prefH264Key, _forceH264);
    await prefs.setInt(_prefConcurrencyKey, _maxConcurrency);
    await prefs.setString(_prefLocalCookiesKey, jsonEncode(_api.localCookies));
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

  Future<void> _runExtract([String? overrideText]) async {
    final text = (overrideText ?? _inputCtrl.text).trim();
    if (text.isEmpty) {
      _showSnack('请粘贴视频链接或分享口令', isError: true);
      return;
    }

    setState(() {
      _isExtracting = true;
      _clipboardSuggestion = null;
      _lastSeenClipboard = text;
    });

    try {
      final result =
          await _api.extract(text, preset: _preset, forceH264: _forceH264);
      if (!mounted) return;
      setState(() {
        for (final err in result.errors) {
          _queue.insert(0, _QueueEntry.error(err));
        }
        for (final item in result.items) {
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
        _inputCtrl.clear();
        _showSnack(result.usedOfflineEngine
            ? '已通过本机离线引擎直连解析 ${result.items.length} 个作品'
            : '成功解析 ${result.items.length} 个任务');
        if (_autoDownload && _preset != 'manual') {
          for (final item in result.items) {
            if (!item.alreadyDownloaded) _downloadDefault(item);
          }
        }
      } else if (result.errors.isNotEmpty) {
        _showSnack('常规解析受限，可点击卡片上的「UGE 深度嗅探」', isError: true);
      }
    } catch (e) {
      _showSnack('解析请求出错: $e', isError: true);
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
      final media = await _api.ugeSniff(target);
      if (!mounted) return;
      setState(() {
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
                                  ? const Text('历史已下载过',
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
                                _runExtract(urls);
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

  void _downloadDefault(ExtractedMedia item) {
    final selected = _selectedVariantIdx[item.taskId];
    final choice = item.selectedOutput(_preset, selected);
    if (selected == null && _preset != 'audio' &&
        item.mediaKind == 'gallery' && item.gallery.isNotEmpty) {
      if (_isAndroid || item.zipDownloadUrl == null) {
        _saveAllGalleryToAlbum(item);
        return;
      }
      if (item.zipDownloadUrl != null) {
        _enqueueDownload(
          item,
          item.zipDownloadUrl!,
          '_gallery.zip',
          quality: 'ZIP',
          isVideo: false,
        );
        return;
      }
    }
    if (choice == null) {
      _showSnack('没有可用音轨，请手动选择其他格式', isError: true);
      return;
    }
    _enqueueDownload(item, choice.url, choice.suffix,
        quality: choice.quality, isVideo: choice.isVideo);
  }

  Future<void> _recordDelivery(ExtractedMedia item) async {
    item.alreadyDownloaded = true;
    try {
      await _api.markArchived(item);
    } catch (_) {
      _showSnack('文件已保存，去重记录未同步', isError: true);
    }
  }

  Future<void> _saveAllGalleryToAlbum(ExtractedMedia item) async {
    if (item.gallery.isEmpty || item.isDownloading) return;
    _runningDownloads += 1;
    final token = DownloadCancelToken();
    _activeTokens[item.taskId] = token;

    final targets = <(String url, String suffix, String quality, bool isVid)>[];
    for (final g in item.gallery) {
      final idxPad = g.index.toString().padLeft(2, '0');
      targets.add((g.downloadUrl, '_$idxPad.jpg', 'IMG${g.index}', false));
      if (g.liveVideoUrl != null && g.liveVideoUrl!.isNotEmpty) {
        targets.add((g.liveVideoUrl!, '_live_$idxPad.mp4', 'LIVE${g.index}', true));
      }
    }

    setState(() {
      item.isQueued = false;
      item.isPaused = false;
      item.isDownloading = true;
      item.progress = 0.02;
      item.statusText = '正在批量保存 ${targets.length} 项原图/实况至相册…';
    });
    _notifyAndroidProgress(item.title, item.statusText, 2, true);

    var savedCount = 0;
    String lastSavedPath = '';
    try {
      for (var i = 0; i < targets.length; i++) {
        if (token.isCanceled) throw const DownloadCanceledException();
        final (u, suf, q, isVid) = targets[i];
        final relPath = OmniDownApiService.formatRelativePathFromTemplate(
          template: _namingTemplate,
          item: item,
          suffix: suf,
          quality: q,
          organizeByPlatform: _organizeByPlatform,
        );
        final rawSaved = await _api.downloadToDevice(
          relativeOrFullUrl: u,
          relativeTargetPath: relPath,
          cancelToken: token,
          forceH264: false,
          isVideo: isVid,
          extraHeaders: item.directHeaders,
          onProgress: (subPct, _) {
            if (!mounted) return;
            final overall = ((i + subPct) / targets.length).clamp(0.02, 0.99);
            setState(() {
              item.progress = overall;
              item.statusText =
                  '正在保存第 ${i + 1} / ${targets.length} 项至系统相册 (${(overall * 100).round()}%)…';
            });
          },
        );
        lastSavedPath = await _exportAndScanAndroidMedia(rawSaved);
        savedCount++;
        final pctInt = ((savedCount / targets.length) * 100).round().clamp(1, 99);
        _notifyAndroidProgress(
          item.title,
          '已入库 $savedCount / ${targets.length} 张至相册',
          pctInt,
          true,
        );
      }

      await _recordDelivery(item);
      _notifyAndroidProgress(
        '图集已存入相册：${item.title}',
        '共 $savedCount 项原图/实况已写入系统相册',
        100,
        false,
      );
      if (!mounted) return;
      setState(() {
        item.isDownloading = false;
        item.isCompleted = true;
        item.progress = 1.0;
        item.savedPath = lastSavedPath;
        item.statusText = '已将 $savedCount 项原图/实况全部存入系统相册';
      });
      await _persistHistory();
      _showSnack('已将 $savedCount 项原图/实况保存至系统相册！');
    } on DownloadCanceledException {
      if (_isAndroid && !Platform.environment.containsKey('FLUTTER_TEST')) {
        _mediaChannel.invokeMethod('cancelDownloadNotification').catchError((_) {});
      }
      if (!mounted) return;
      setState(() {
        item.isDownloading = false;
        item.progress = 0;
        item.statusText = '已取消批量保存';
      });
    } catch (e) {
      _notifyAndroidProgress('图集保存失败：${item.title}', '$e', 0, false);
      if (!mounted) return;
      setState(() {
        item.isDownloading = false;
        item.statusText = '图集保存失败（已存 $savedCount 项）：$e';
      });
      _showSnack('图集保存异常: $e', isError: true);
    } finally {
      _activeTokens.remove(item.taskId);
      _runningDownloads = (_runningDownloads - 1).clamp(0, 99);
      _pumpWaitQueue();
    }
  }

  void _enqueueDownload(
    ExtractedMedia item,
    String relativeUrl,
    String suffix, {
    String quality = 'HD',
    bool isVideo = true,
    Map<String, dynamic>? jobPayload,
  }) {
    if (kIsWeb) {
      _showSnack('Web 版请直接使用内置 Web/PWA 界面下载');
      return;
    }
    if (item.isDownloading || item.isQueued) return;
    if (isVideo && _forceH264 && jobPayload == null &&
        relativeUrl.contains('/api/v1/stream')) {
      suffix = '.mp4';
    }
    item.isCompleted = false;
    item.activeIsVideo = isVideo;
    item.activeDownloadUrl = relativeUrl;
    item.activeSuffix = suffix;
    item.activeQuality = quality;
    item.activeJobPayload = jobPayload;

    if (_runningDownloads >= _maxConcurrency) {
      setState(() {
        item.isQueued = true;
        item.isPaused = false;
        item.statusText = '排队等待中（并发上限 $_maxConcurrency）…';
      });
      _waitQueue.removeWhere((q) => q.item.taskId == item.taskId);
      _waitQueue.add(_QueuedDownloadTask(
        item: item,
        url: relativeUrl,
        suffix: suffix,
        quality: quality,
        isVideo: isVideo,
        jobPayload: jobPayload,
      ));
      return;
    }

    _executeDownload(
      item,
      relativeUrl,
      suffix,
      quality: quality,
      isVideo: isVideo,
      jobPayload: jobPayload,
    );
  }

  void _pumpWaitQueue() {
    while (_runningDownloads < _maxConcurrency && _waitQueue.isNotEmpty) {
      final next = _waitQueue.removeAt(0);
      if (next.item.isQueued) {
        _executeDownload(
          next.item,
          next.url,
          next.suffix,
          quality: next.quality,
          isVideo: next.isVideo,
          jobPayload: next.jobPayload,
        );
      }
    }
  }

  void _notifyAndroidProgress(String title, String status, int pct, bool ongoing) {
    if (!_isAndroid || Platform.environment.containsKey('FLUTTER_TEST')) return;
    _mediaChannel.invokeMethod('updateDownloadNotification', {
      'title': title,
      'status': status,
      'progress': pct,
      'ongoing': ongoing,
    }).catchError((_) {});
  }

  Future<String> _exportAndScanAndroidMedia(String savedPath) async {
    if (!_isAndroid || Platform.environment.containsKey('FLUTTER_TEST')) {
      return savedPath;
    }
    try {
      final exported = await _mediaChannel.invokeMethod<String>(
        'exportToPublicMediaStore',
        {'path': savedPath},
      );
      if (exported != null && exported.trim().isNotEmpty) {
        return exported;
      }
    } catch (_) {
      _mediaChannel
          .invokeMethod('scanMediaFile', {'path': savedPath})
          .catchError((_) {});
    }
    return savedPath;
  }

  Future<void> _executeDownload(
    ExtractedMedia item,
    String relativeUrl,
    String suffix, {
    required String quality,
    required bool isVideo,
    Map<String, dynamic>? jobPayload,
  }) async {
    _runningDownloads += 1;
    final token = DownloadCancelToken();
    _activeTokens[item.taskId] = token;

    final relativePath = OmniDownApiService.formatRelativePathFromTemplate(
      template: _namingTemplate,
      item: item,
      suffix: suffix,
      quality: quality,
      organizeByPlatform: _organizeByPlatform,
    );

    setState(() {
      item.isQueued = false;
      item.isPaused = false;
      item.isDownloading = true;
      item.statusText = item.progress > 0 ? '断点续传中…' : '连接媒体流…';
    });
    _notifyAndroidProgress(item.title, item.statusText, 2, true);

    var lastNotifMs = 0;
    try {
      final rawSaved = await _api.downloadToDevice(
        relativeOrFullUrl: relativeUrl,
        relativeTargetPath: relativePath,
        cancelToken: token,
        forceH264: _forceH264,
        isVideo: isVideo,
        extraHeaders: item.directHeaders,
        customJobPayload: jobPayload,
        onProgress: (p, label) {
          if (!mounted) return;
          setState(() {
            item.progress = p;
            item.statusText = label;
          });
          final nowMs = DateTime.now().millisecondsSinceEpoch;
          if (nowMs - lastNotifMs > 500) {
            lastNotifMs = nowMs;
            _notifyAndroidProgress(
                item.title, label, (p * 100).round().clamp(1, 99), true);
          }
        },
      );
      final saved = await _exportAndScanAndroidMedia(rawSaved);
      if (item.isWholeOutput(relativeUrl, customJob: jobPayload != null)) {
        await _recordDelivery(item);
      }
      _notifyAndroidProgress('下载完成：${item.title}', '已写入公共媒体库与系统相册', 100, false);
      if (!mounted) return;
      setState(() {
        item.isDownloading = false;
        item.isPaused = false;
        item.isCompleted = true;
        item.progress = 1;
        item.savedPath = saved;
        item.statusText = _isAndroid ? '已保存至系统公共相册/媒体库：$saved' : '已保存：$saved';
      });
      await _persistHistory();
      _showSnack('下载完成：$saved');
    } on DownloadPausedException catch (p) {
      _notifyAndroidProgress('已暂停：${item.title}', '可随时继续断点续传', 0, false);
      if (!mounted) return;
      setState(() {
        item.isDownloading = false;
        item.isPaused = true;
        item.statusText = '已暂停（已落盘 ${(p.bytesSaved / 1024).round()} KB，可随时续传）';
      });
    } on DownloadCanceledException {
      if (_isAndroid && !Platform.environment.containsKey('FLUTTER_TEST')) {
        _mediaChannel.invokeMethod('cancelDownloadNotification').catchError((_) {});
      }
      if (!mounted) return;
      setState(() {
        item.isDownloading = false;
        item.isPaused = false;
        item.progress = 0;
        item.statusText = '已取消';
      });
    } catch (e) {
      _notifyAndroidProgress('下载失败：${item.title}', '$e', 0, false);
      if (!mounted) return;
      setState(() {
        item.isDownloading = false;
        item.statusText = '下载失败：$e';
      });
      _showSnack('下载失败：$e', isError: true);
    } finally {
      _activeTokens.remove(item.taskId);
      _runningDownloads = (_runningDownloads - 1).clamp(0, 99);
      _pumpWaitQueue();
    }
  }

  void _pauseItem(ExtractedMedia item) {
    if (item.isQueued) {
      _waitQueue.removeWhere((q) => q.item.taskId == item.taskId);
      setState(() {
        item.isQueued = false;
        item.isPaused = true;
        item.statusText = '已暂停排队';
      });
      return;
    }
    _activeTokens[item.taskId]?.pause();
  }

  void _resumeItem(ExtractedMedia item) {
    if (item.activeDownloadUrl == null) {
      _downloadDefault(item);
      return;
    }
    _enqueueDownload(
      item,
      item.activeDownloadUrl!,
      item.activeSuffix ?? '.mp4',
      quality: item.activeQuality ?? 'HD',
      isVideo: item.activeIsVideo,
      jobPayload: item.activeJobPayload,
    );
  }

  void _cancelItem(ExtractedMedia item) {
    _waitQueue.removeWhere((q) => q.item.taskId == item.taskId);
    final tok = _activeTokens[item.taskId];
    if (tok != null) {
      tok.cancel();
    } else {
      setState(() {
        item.isQueued = false;
        item.isPaused = false;
        item.isDownloading = false;
        item.progress = 0;
        item.statusText = '';
      });
    }
  }

  Future<void> _openSettingsDialog() async {
    final p = OmniPalette.of(widget.isDark);
    final serverCtrl = TextEditingController(text: _api.baseUrl);
    final apiKeyCtrl = TextEditingController(text: _api.apiKey ?? '');
    final saveDirCtrl = TextEditingController(text: _api.customSaveDir ?? '');
    final tplCtrl = TextEditingController(text: _namingTemplate);
    final douyinCookieCtrl = TextEditingController();
    final xhsCookieCtrl = TextEditingController();
    final ksCookieCtrl = TextEditingController();
    final wbCookieCtrl = TextEditingController();
    final xCookieCtrl = TextEditingController();
    var orgPlatform = _organizeByPlatform;
    var conc = _maxConcurrency;
    var updatingKernel = false;
    var showCookies = false;

    Map<String, dynamic> cookieStatus = {};
    List<dynamic> localBrowsers = [];
    try {
      final res = await _api.fetchCookieStatus();
      cookieStatus = (res['cookies'] as Map<String, dynamic>? ?? {});
      localBrowsers = (res['local_browsers'] as List<dynamic>? ?? []);
    } catch (_) {}

    int configuredCookieCount() {
      const keys = ['douyin', 'xiaohongshu', 'kuaishou', 'weibo', 'twitter_x'];
      var n = 0;
      for (final k in keys) {
        if (cookieStatus[k]?['configured'] == true ||
            (_api.localCookies[k]?.isNotEmpty ?? false)) {
          n++;
        }
      }
      return n;
    }

    if (!mounted) return;
    await showModalBottomSheet<void>(
      context: context,
      isScrollControlled: true,
      showDragHandle: true,
      builder: (ctx) {
        return StatefulBuilder(
          builder: (ctx, setSheetState) {
            final cookieCount = configuredCookieCount();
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
                            'v3.4.1',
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
                                ? '留空自动写入小米系统相册 Movies / Pictures'
                                : '留空默认保存至系统 Downloads/OmniDown',
                          ),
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
                                  label: '访问密钥 API Key（可选）',
                                  hint: '本地免密；公网部署填密钥',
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
                                              setSheetState(() =>
                                                  updatingKernel = false);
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

                    // Group 3: Collapsible Platform Cookies Drawer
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
                                  Icon(Icons.key_rounded,
                                      size: 16, color: p.accent),
                                  const SizedBox(width: 8),
                                  Expanded(
                                    child: Text(
                                      '平台登录态 Cookie（手机直连生效）',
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
                                        '已配 $cookieCount 项',
                                        style: TextStyle(
                                          fontSize: 10.5,
                                          fontWeight: FontWeight.w600,
                                          color: p.emerald,
                                        ),
                                      ),
                                    ),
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
                                  if (_isDesktop &&
                                      localBrowsers.isNotEmpty) ...[
                                    Text(
                                      '从本机浏览器一键导入：',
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
                                            try {
                                              final r = await _api
                                                  .importLocalBrowserCookies(
                                                      bid);
                                              _showSnack(
                                                  '已从 $lbl 同步 ${r['total_platforms_imported']} 个平台 Cookie');
                                            } catch (e) {
                                              _showSnack('$e', isError: true);
                                            }
                                          },
                                        );
                                      }).toList(),
                                    ),
                                    const SizedBox(height: 10),
                                  ],
                                  OmniInsetField(
                                    palette: p,
                                    controller: douyinCookieCtrl,
                                    obscureText: true,
                                    label: '抖音 Cookie',
                                    hint: (cookieStatus['douyin']
                                                    ?['configured'] ==
                                                true ||
                                            (_api.localCookies['douyin']
                                                    ?.isNotEmpty ??
                                                false))
                                        ? '已配置（留空保持不变）'
                                        : '粘贴 Cookie 字符串',
                                  ),
                                  const SizedBox(height: 8),
                                  OmniInsetField(
                                    palette: p,
                                    controller: xhsCookieCtrl,
                                    obscureText: true,
                                    label: '小红书 Cookie',
                                    hint: (cookieStatus['xiaohongshu']
                                                    ?['configured'] ==
                                                true ||
                                            (_api.localCookies['xiaohongshu']
                                                    ?.isNotEmpty ??
                                                false))
                                        ? '已配置（留空保持不变）'
                                        : '粘贴 Cookie 字符串',
                                  ),
                                  const SizedBox(height: 8),
                                  OmniInsetField(
                                    palette: p,
                                    controller: ksCookieCtrl,
                                    obscureText: true,
                                    label: '快手 Cookie',
                                    hint: (cookieStatus['kuaishou']
                                                    ?['configured'] ==
                                                true ||
                                            (_api.localCookies['kuaishou']
                                                    ?.isNotEmpty ??
                                                false))
                                        ? '已配置（留空保持不变）'
                                        : '粘贴 Cookie 字符串',
                                  ),
                                  const SizedBox(height: 8),
                                  OmniInsetField(
                                    palette: p,
                                    controller: wbCookieCtrl,
                                    obscureText: true,
                                    label: '微博 Cookie',
                                    hint: (cookieStatus['weibo']
                                                    ?['configured'] ==
                                                true ||
                                            (_api.localCookies['weibo']
                                                    ?.isNotEmpty ??
                                                false))
                                        ? '已配置（留空保持不变）'
                                        : '粘贴 Cookie 字符串',
                                  ),
                                  const SizedBox(height: 8),
                                  OmniInsetField(
                                    palette: p,
                                    controller: xCookieCtrl,
                                    obscureText: true,
                                    label: 'X / Twitter Cookie',
                                    hint: (cookieStatus['twitter_x']
                                                    ?['configured'] ==
                                                true ||
                                            (_api.localCookies['twitter_x']
                                                    ?.isNotEmpty ??
                                                false))
                                        ? '已配置（留空保持不变）'
                                        : '粘贴 Cookie 字符串',
                                  ),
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
                          final newUrl = serverCtrl.text.trim();
                          final newKey = apiKeyCtrl.text.trim().isEmpty
                              ? null
                              : apiKeyCtrl.text.trim();
                          final newDir = saveDirCtrl.text.trim().isEmpty
                              ? null
                              : saveDirCtrl.text.trim();
                          final updatedCookies =
                              Map<String, String>.from(_api.localCookies);
                          final pairs = <String, String>{
                            'douyin': douyinCookieCtrl.text.trim(),
                            'xiaohongshu': xhsCookieCtrl.text.trim(),
                            'kuaishou': ksCookieCtrl.text.trim(),
                            'weibo': wbCookieCtrl.text.trim(),
                            'twitter_x': xCookieCtrl.text.trim(),
                          };
                          for (final kv in pairs.entries) {
                            if (kv.value.isNotEmpty) {
                              updatedCookies[kv.key] = kv.value;
                            }
                          }

                          setState(() {
                            _api = OmniDownApiService(
                              newUrl,
                              customSaveDir: newDir,
                              apiKey: newKey,
                              localCookies: updatedCookies,
                            );
                            _namingTemplate = tplCtrl.text.trim().isEmpty
                                ? '{author}_{title}'
                                : tplCtrl.text.trim();
                            _organizeByPlatform = orgPlatform;
                            _maxConcurrency = conc;
                          });
                          await _savePrefs();
                          _pumpWaitQueue();

                          if (!_api.isStandaloneMode) {
                            try {
                              for (final kv in pairs.entries) {
                                if (kv.value.isNotEmpty) {
                                  await _api.saveCookie(kv.key, kv.value);
                                }
                              }
                            } catch (e) {
                              _showSnack('已保存手机本地 Cookie（远端同步跳过: $e）');
                            }
                          }
                          if (ctx.mounted) Navigator.pop(ctx);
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

  Future<void> _openCreatorStudioSheet(ExtractedMedia item) async {
    final p = OmniPalette.of(widget.isDark);
    final vidVar = item.variants.firstWhere(
      (v) => !v.isAudioOnly,
      orElse: () => item.variants.first,
    );
    final tok = _api.extractToken(vidVar.downloadUrl);
    if (tok == null) {
      _showSnack('手机直连任务无需转码即可直存原片；高级裁剪请连接服务端使用', isError: true);
      return;
    }

    final startCtrl = TextEditingController();
    final endCtrl = TextEditingController();
    var mode = 'h264_mp4';
    String? subToken;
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
                          onTap: () => setSheetState(() => mode = opt.key),
                        );
                      }).toList(),
                    ),
                    if (item.subtitles.any((s) => s.token != null)) ...[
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
                            onTap: () => setSheetState(() => subToken = null),
                          ),
                          ...item.subtitles
                              .where((s) => s.token != null)
                              .map((s) => OmniMicroPillButton(
                                    palette: p,
                                    primary: subToken == s.token,
                                    label: s.label,
                                    onTap: () =>
                                        setSheetState(() => subToken = s.token),
                                  )),
                        ],
                      ),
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
                          final st = startCtrl.text.trim();
                          final ed = endCtrl.text.trim();
                          final suffix = modeExts[mode] ?? '.mp4';
                          final payload = <String, dynamic>{
                            'token': tok,
                            'mode': mode,
                            'start_time': st.isEmpty ? null : st,
                            'end_time': ed.isEmpty ? null : ed,
                            'subtitle_token': subToken,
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
                            isVideo: !['mp3', 'm4a', 'flac', 'wav', 'opus', 'gif']
                                .contains(mode),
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
      default:
        return dark ? const Color(0xFFD4A86A) : const Color(0xFF9C6D30);
    }
  }

  List<_QueueEntry> get _filteredQueue {
    if (_queueFilter == 'all') return _queue;
    return _queue.where((e) {
      final m = e.media;
      if (m == null) return _queueFilter == 'all';
      if (_queueFilter == 'video') return m.mediaKind == 'video';
      if (_queueFilter == 'gallery') return m.mediaKind == 'gallery';
      if (_queueFilter == 'completed') return m.isCompleted;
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
                      Row(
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
                          const Spacer(),
                          if (_queue.isNotEmpty)
                            InkWell(
                              borderRadius: BorderRadius.circular(6),
                              onTap: () {
                                setState(() => _queue.removeWhere(
                                    (entry) => entry.media?.canClearHistory == true));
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
                              '当前筛选分类下暂无任务',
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

                // Sleek Single-Row Minimalist Bottom Preset Dock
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
                      child: SingleChildScrollView(
                        scrollDirection: Axis.horizontal,
                        child: ConstrainedBox(
                          constraints: BoxConstraints(
                            minWidth: MediaQuery.of(context).size.width - 28 > 0
                                ? (isWide
                                    ? 872
                                    : MediaQuery.of(context).size.width - 28)
                                : 0,
                          ),
                          child: Row(
                            mainAxisAlignment: MainAxisAlignment.spaceBetween,
                            children: [
                              OmniSegmentedCapsule<String>(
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
                              ),
                              const SizedBox(width: 10),
                              Row(
                                mainAxisSize: MainAxisSize.min,
                                children: [
                                  OmniTogglePill(
                                    palette: p,
                                    label: 'H.264',
                                    value: _forceH264,
                                    onChanged: (v) {
                                      setState(() => _forceH264 = v);
                                      _savePrefs();
                                    },
                                  ),
                                  const SizedBox(width: 6),
                                  OmniTogglePill(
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
                                  ),
                                ],
                              ),
                            ],
                          ),
                        ),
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
      showDragHandle: true,
      builder: (ctx) {
        return SafeArea(
          child: Padding(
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
                            _selectedVariantIdx[item.taskId] = c.index;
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
        );
      },
    );
  }

  Future<void> _openCardToolsSheet(ExtractedMedia item) async {
    final p = OmniPalette.of(widget.isDark);
    final canGif = item.gifConvertUrl != null &&
        (item.variants.any((v) => v.isGifSource) ||
            (item.durationSeconds != null && item.durationSeconds! <= 30));
    final canStudio = item.mediaKind == 'video' &&
        item.variants.any(
            (v) => !v.isAudioOnly && _api.extractToken(v.downloadUrl) != null);
    final canZip = item.zipDownloadUrl != null && item.gallery.isNotEmpty;

    await showModalBottomSheet<void>(
      context: context,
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
          child: Padding(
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
                InkWell(
                  borderRadius: BorderRadius.circular(99),
                  onTap: () => setState(() => _queue.remove(entry)),
                  child: Padding(
                    padding: const EdgeInsets.all(4),
                    child: Icon(Icons.close_rounded,
                        size: 16, color: p.textMuted),
                  ),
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
            if (err.hint != null) ...[
              const SizedBox(height: 4),
              Text(
                err.hint!,
                style: TextStyle(fontSize: 12, color: p.textSecondary),
              ),
            ],
            if (!_api.isStandaloneMode) ...[
              const SizedBox(height: 10),
              OmniMicroPillButton(
                palette: p,
                icon: Icons.radar_rounded,
                label: '尝试 UGE 深度嗅探',
                onTap: _isExtracting ? null : () => _runUgeSniff(err.url),
              ),
            ],
          ],
        ),
      );
    }

    final item = entry.media!;
    final pColor = _platformColor(item.platform);
    final String? coverBadge = item.gallery.isNotEmpty
        ? '${item.gallery.length} 张'
        : (item.durationSeconds != null && item.durationSeconds! > 0
            ? _fmtSeconds(item.durationSeconds!.toDouble())
            : null);

    final choices = item.outputChoices;
    final activeChoice = item.selectedOutput(
        _preset, _selectedVariantIdx[item.taskId]);

    final canGif = item.gifConvertUrl != null &&
        (item.variants.any((v) => v.isGifSource) ||
            (item.durationSeconds != null && item.durationSeconds! <= 30));
    final canStudio = item.mediaKind == 'video' &&
        item.variants.any(
            (v) => !v.isAudioOnly && _api.extractToken(v.downloadUrl) != null);
    final canZipSecondary = item.zipDownloadUrl != null &&
        item.gallery.isNotEmpty &&
        _isAndroid;
    final hasMoreTools =
        canGif || canStudio || canZipSecondary || item.subtitles.isNotEmpty;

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
                          ? Image.network(
                              _api.resolveUrl(item.coverUrl!),
                              headers: item.directHeaders,
                              fit: BoxFit.cover,
                              errorBuilder: (_, _, _) => Container(
                                color: p.inset,
                                child: Icon(Icons.movie_outlined,
                                    color: p.textMuted, size: 22),
                              ),
                            )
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
                          onTap: () {
                            _cancelItem(item);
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
          // Focused Single-Row Action Bar: 1 Primary CTA + 1 Compact Format Picker + Discreet More Menu
          Wrap(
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
                    onTap: item.isDownloading
                        ? null
                        : () => _saveAllGalleryToAlbum(item),
                  )
                else
                  OmniMicroPillButton(
                    palette: p,
                    primary: true,
                    icon: Icons.folder_zip_outlined,
                    label: '打包下载 (${item.gallery.length}张)',
                    onTap: item.isDownloading
                        ? null
                        : () => _enqueueDownload(
                              item,
                              item.zipDownloadUrl!,
                              '_gallery.zip',
                              quality: 'ZIP',
                              isVideo: false,
                            ),
                  ),
                if (activeChoice != null)
                  OmniMicroPillButton(
                    palette: p,
                    icon: Icons.music_note_rounded,
                    label: activeChoice.label,
                    onTap: item.isDownloading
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
                  onTap: item.isDownloading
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
                    onTap: item.isDownloading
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
                  onTap: item.isDownloading
                      ? null
                      : () => _openFormatPickerSheet(item, choices, -2),
                ),
              if (hasMoreTools)
                OmniMicroPillButton(
                  palette: p,
                  icon: Icons.more_horiz_rounded,
                  label: '更多',
                  onTap: item.isDownloading
                      ? null
                      : () => _openCardToolsSheet(item),
                ),
            ],
          ),

          // 9-Grid Gallery & LivePhoto Preview
          if (item.gallery.isNotEmpty) ...[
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
                      Image.network(
                        _api.resolveUrl(g.previewUrl),
                        headers: item.directHeaders,
                        fit: BoxFit.cover,
                        errorBuilder: (_, _, _) => Container(
                          color: p.inset,
                          child: Icon(Icons.image_outlined,
                              color: p.textMuted, size: 20),
                        ),
                      ),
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
                    ] else if (item.isPaused) ...[
                      OmniMicroPillButton(
                        palette: p,
                        primary: true,
                        label: '继续续传',
                        onTap: () => _resumeItem(item),
                      ),
                      const SizedBox(width: 6),
                      OmniMicroPillButton(
                        palette: p,
                        label: '取消',
                        onTap: () => _cancelItem(item),
                      ),
                    ] else if (item.isCompleted &&
                        item.savedPath != null &&
                        !kIsWeb) ...[
                      OmniMicroPillButton(
                        palette: p,
                        icon: Icons.play_arrow_rounded,
                        label: '打开文件',
                        onTap: () =>
                            OmniDownApiService.openSavedFile(item.savedPath!),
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

