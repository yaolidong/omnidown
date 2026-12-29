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

void main() {
  WidgetsFlutterBinding.ensureInitialized();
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
    const amber = Color(0xFFE0822B);
    const emerald = Color(0xFF22A05B);

    final darkScheme = ColorScheme.fromSeed(
      seedColor: amber,
      brightness: Brightness.dark,
      surface: const Color(0xFF1B1E23),
    ).copyWith(
      primary: amber,
      onPrimary: const Color(0xFF16110B),
      secondary: emerald,
      surfaceContainerLowest: const Color(0xFF101215),
      surfaceContainer: const Color(0xFF1B1E23),
      surfaceContainerHigh: const Color(0xFF23272E),
    );

    final lightScheme = ColorScheme.fromSeed(
      seedColor: const Color(0xFFCC6D19),
      brightness: Brightness.light,
      surface: const Color(0xFFFFFFFF),
    ).copyWith(
      primary: const Color(0xFFCC6D19),
      onPrimary: Colors.white,
      secondary: const Color(0xFF1B874B),
    );

    return MaterialApp(
      title: 'OmniDown',
      debugShowCheckedModeBanner: false,
      themeMode: _themeMode,
      darkTheme: ThemeData(
        useMaterial3: true,
        colorScheme: darkScheme,
        scaffoldBackgroundColor: const Color(0xFF131518),
        cardTheme: CardThemeData(
          color: const Color(0xFF1B1E23),
          elevation: 0,
          shape: RoundedRectangleBorder(
            borderRadius: BorderRadius.circular(14),
            side: BorderSide(color: Colors.white.withValues(alpha: 0.085)),
          ),
        ),
      ),
      theme: ThemeData(
        useMaterial3: true,
        colorScheme: lightScheme,
        scaffoldBackgroundColor: const Color(0xFFF5F4F0),
        cardTheme: CardThemeData(
          color: Colors.white,
          elevation: 0,
          shape: RoundedRectangleBorder(
            borderRadius: BorderRadius.circular(14),
            side: BorderSide(color: Colors.black.withValues(alpha: 0.1)),
          ),
        ),
      ),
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
  final OmniDownSidecarManager _sidecar = OmniDownSidecarManager();
  late OmniDownApiService _api;

  final List<_QueueEntry> _queue = [];
  final Map<String, DownloadCancelToken> _activeTokens = {};
  final List<_QueuedDownloadTask> _waitQueue = [];
  int _runningDownloads = 0;

  String _preset = 'best';
  bool _autoDownload = false;
  bool _forceH264 = false;
  String _namingTemplate = '{author}_{title}';
  bool _organizeByPlatform = false;
  int _maxConcurrency = 2;
  bool _alwaysOnTop = false;
  bool _compactMode = false;

  bool _isExtracting = false;
  String _healthStatus = '正在初始化解析引擎…';
  bool _healthOk = false;
  String? _clipboardSuggestion;
  String _lastSeenClipboard = '';

  bool get _isDesktop => OmniDownSidecarManager.isDesktop;
  bool get _isAndroid => !kIsWeb && Platform.isAndroid;

  @override
  void initState() {
    super.initState();
    WidgetsBinding.instance.addObserver(this);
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
        _healthStatus = 'v3.2 手机独立直连引擎已就绪 · 抖音/小红书/快手/微博/B站/X 免电脑入相册';
      });
      return;
    }
    try {
      final info = await _api.checkHealth();
      if (!mounted) return;
      setState(() {
        _healthOk = true;
        _healthStatus =
            '已连服务端 v${info['version'] ?? '3.2'} · yt-dlp ${info['yt_dlp_version'] ?? ''}${_sidecar.isRunning ? ' · 内置引擎' : ''}';
      });
    } catch (_) {
      if (!mounted) return;
      setState(() {
        _healthOk = _isAndroid;
        _healthStatus = _isAndroid
            ? '服务端未连通 · 已自动无缝切换手机独立直连引擎'
            : '引擎离线 · 本地离线直连兜底已就绪';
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
          _queue.insert(0, _QueueEntry.media(item));
        }
      });
      await _persistHistory();

      if (result.items.isNotEmpty) {
        _inputCtrl.clear();
        _showSnack(result.usedOfflineEngine
            ? '已通过本机离线引擎直连解析 ${result.items.length} 个作品'
            : '成功解析 ${result.items.length} 个任务');
        if (_autoDownload) {
          for (final item in result.items) {
            _downloadDefault(item);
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
    if (_preset == 'audio' && item.audioExtractUrl != null) {
      _enqueueDownload(
        item,
        item.audioExtractUrl!,
        '.mp3',
        quality: 'MP3',
        isVideo: false,
      );
      return;
    }
    if (item.mediaKind == 'gallery' && item.gallery.isNotEmpty) {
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
    if (item.variants.isNotEmpty) {
      final v = item.variants.firstWhere(
        (x) => !x.isAudioOnly,
        orElse: () => item.variants.first,
      );
      _enqueueDownload(
        item,
        v.downloadUrl,
        '.${v.format}',
        quality: v.quality,
        isVideo: !v.isAudioOnly,
      );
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

    Map<String, dynamic> cookieStatus = {};
    List<dynamic> localBrowsers = [];
    try {
      final res = await _api.fetchCookieStatus();
      cookieStatus = (res['cookies'] as Map<String, dynamic>? ?? {});
      localBrowsers = (res['local_browsers'] as List<dynamic>? ?? []);
    } catch (_) {}

    if (!mounted) return;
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
                top: 8,
                bottom: MediaQuery.of(ctx).viewInsets.bottom + 24,
              ),
              child: SingleChildScrollView(
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.stretch,
                  mainAxisSize: MainAxisSize.min,
                  children: [
                    const Text(
                      '下载偏好、引擎热更新与服务端设置 (v3.1)',
                      style:
                          TextStyle(fontSize: 17, fontWeight: FontWeight.w700),
                    ),
                    const SizedBox(height: 12),
                    TextField(
                      controller: tplCtrl,
                      decoration: const InputDecoration(
                        labelText: '动态文件命名模板（支持 / 创建子文件夹）',
                        helperText:
                            '变量: {platform} {author} {title} {quality} {date}',
                        border: OutlineInputBorder(),
                      ),
                    ),
                    const SizedBox(height: 8),
                    SwitchListTile(
                      contentPadding: EdgeInsets.zero,
                      title: const Text('按来源平台自动分文件夹归档',
                          style: TextStyle(fontSize: 13.5)),
                      value: orgPlatform,
                      onChanged: (v) => setSheetState(() => orgPlatform = v),
                    ),
                    TextField(
                      controller: saveDirCtrl,
                      decoration: const InputDecoration(
                        labelText: '自定义保存目录（留空使用系统 Downloads/OmniDown）',
                        border: OutlineInputBorder(),
                      ),
                    ),
                    const SizedBox(height: 12),
                    Wrap(
                      crossAxisAlignment: WrapCrossAlignment.center,
                      spacing: 10,
                      runSpacing: 8,
                      children: [
                        const Text('同时下载并发数：'),
                        SegmentedButton<int>(
                          segments: const [
                            ButtonSegment(value: 1, label: Text('1')),
                            ButtonSegment(value: 2, label: Text('2')),
                            ButtonSegment(value: 3, label: Text('3')),
                            ButtonSegment(value: 5, label: Text('5')),
                          ],
                          selected: {conc},
                          onSelectionChanged: (s) =>
                              setSheetState(() => conc = s.first),
                        ),
                        OutlinedButton.icon(
                          onPressed: updatingKernel
                              ? null
                              : () async {
                                  setSheetState(() => updatingKernel = true);
                                  try {
                                    final r = await _api.hotUpdateYtDlp();
                                    _showSnack(
                                        r['message']?.toString() ?? '内核已最新');
                                    await _refreshHealth();
                                  } catch (e) {
                                    _showSnack('$e', isError: true);
                                  } finally {
                                    setSheetState(() => updatingKernel = false);
                                  }
                                },
                          icon: const Icon(Icons.bolt_rounded, size: 16),
                          label: Text(
                              updatingKernel ? '热更新中…' : '在线热更新 yt-dlp'),
                        ),
                      ],
                    ),
                    const Divider(height: 24),
                    TextField(
                      controller: serverCtrl,
                      decoration: const InputDecoration(
                        labelText: 'OmniDown 后端地址（手机留空即启用独立直连引擎）',
                        hintText: '留空免电脑直解六大平台；或填电脑/云服务器地址',
                        border: OutlineInputBorder(),
                      ),
                    ),
                    const SizedBox(height: 10),
                    TextField(
                      controller: apiKeyCtrl,
                      obscureText: true,
                      decoration: const InputDecoration(
                        labelText: '服务端访问密钥 API Key（可选）',
                        hintText: '本地默认免密；公网/NAS 部署填写 OMNIDOWN_API_KEY',
                        border: OutlineInputBorder(),
                      ),
                    ),
                    if (_isDesktop && localBrowsers.isNotEmpty) ...[
                      const SizedBox(height: 12),
                      const Text('从本机浏览器一键导入全平台登录态：',
                          style: TextStyle(
                              fontSize: 12.5, fontWeight: FontWeight.w600)),
                      const SizedBox(height: 6),
                      Wrap(
                        spacing: 8,
                        runSpacing: 6,
                        children: localBrowsers
                            .whereType<Map<String, dynamic>>()
                            .map((b) {
                          final bid = (b['id'] ?? 'chrome').toString();
                          final lbl = (b['label'] ?? bid).toString();
                          return ActionChip(
                            label: Text(lbl),
                            onPressed: () async {
                              try {
                                final r =
                                    await _api.importLocalBrowserCookies(bid);
                                _showSnack(
                                    '已从 $lbl 同步 ${r['total_platforms_imported']} 个平台 Cookie');
                              } catch (e) {
                                _showSnack('$e', isError: true);
                              }
                            },
                          );
                        }).toList(),
                      ),
                    ],
                    const SizedBox(height: 10),
                    TextField(
                      controller: douyinCookieCtrl,
                      obscureText: true,
                      decoration: InputDecoration(
                        labelText: '抖音 Cookie（可选，手机直连同样生效）',
                        hintText: (cookieStatus['douyin']?['configured'] ==
                                    true ||
                                (_api.localCookies['douyin']?.isNotEmpty ??
                                    false))
                            ? '已配置（留空保持不变）'
                            : '粘贴 Cookie 字符串',
                        border: const OutlineInputBorder(),
                      ),
                    ),
                    const SizedBox(height: 10),
                    TextField(
                      controller: xhsCookieCtrl,
                      obscureText: true,
                      decoration: InputDecoration(
                        labelText: '小红书 Cookie（可选，手机直连同样生效）',
                        hintText: (cookieStatus['xiaohongshu']?['configured'] ==
                                    true ||
                                (_api.localCookies['xiaohongshu']?.isNotEmpty ??
                                    false))
                            ? '已配置（留空保持不变）'
                            : '粘贴 Cookie 字符串',
                        border: const OutlineInputBorder(),
                      ),
                    ),
                    const SizedBox(height: 10),
                    TextField(
                      controller: ksCookieCtrl,
                      obscureText: true,
                      decoration: InputDecoration(
                        labelText: '快手 Cookie（可选，手机直连同样生效）',
                        hintText: (cookieStatus['kuaishou']?['configured'] ==
                                    true ||
                                (_api.localCookies['kuaishou']?.isNotEmpty ??
                                    false))
                            ? '已配置（留空保持不变）'
                            : '粘贴 Cookie 字符串',
                        border: const OutlineInputBorder(),
                      ),
                    ),
                    const SizedBox(height: 10),
                    TextField(
                      controller: wbCookieCtrl,
                      obscureText: true,
                      decoration: InputDecoration(
                        labelText: '微博 Cookie（可选，手机直连同样生效）',
                        hintText: (cookieStatus['weibo']?['configured'] ==
                                    true ||
                                (_api.localCookies['weibo']?.isNotEmpty ??
                                    false))
                            ? '已配置（留空保持不变）'
                            : '粘贴 Cookie 字符串',
                        border: const OutlineInputBorder(),
                      ),
                    ),
                    const SizedBox(height: 10),
                    TextField(
                      controller: xCookieCtrl,
                      obscureText: true,
                      decoration: InputDecoration(
                        labelText: 'X / Twitter Cookie（可选）',
                        hintText: (cookieStatus['twitter_x']?['configured'] ==
                                    true ||
                                (_api.localCookies['twitter_x']?.isNotEmpty ??
                                    false))
                            ? '已配置（留空保持不变）'
                            : '粘贴 Cookie 字符串',
                        border: const OutlineInputBorder(),
                      ),
                    ),
                    const SizedBox(height: 16),
                    FilledButton.icon(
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
                      icon: const Icon(Icons.check),
                      label: const Text('保存设置'),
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
    final vidVar = item.variants.firstWhere(
      (v) => !v.isAudioOnly,
      orElse: () => item.variants.first,
    );
    final tok = _api.extractToken(vidVar.downloadUrl);
    if (tok == null) {
      _showSnack('离线直连任务不支持服务端转码工坊，请连接 OmniDown 服务端使用', isError: true);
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
                top: 8,
                bottom: MediaQuery.of(ctx).viewInsets.bottom + 24,
              ),
              child: SingleChildScrollView(
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.stretch,
                  mainAxisSize: MainAxisSize.min,
                  children: [
                    const Text(
                      '片段裁剪与多格式工坊 (v2.2)',
                      style:
                          TextStyle(fontSize: 16.5, fontWeight: FontWeight.w700),
                    ),
                    const SizedBox(height: 10),
                    if (item.chapters.isNotEmpty) ...[
                      const Text('点击章节快速填入起止时间：',
                          style: TextStyle(fontSize: 12)),
                      const SizedBox(height: 6),
                      Wrap(
                        spacing: 6,
                        runSpacing: 6,
                        children: item.chapters.take(10).map((ch) {
                          return ActionChip(
                            label: Text(
                                '${ch.title} (${_fmtSeconds(ch.startSeconds)})',
                                style: const TextStyle(fontSize: 11.5)),
                            onPressed: () {
                              startCtrl.text = _fmtSeconds(ch.startSeconds);
                              endCtrl.text = _fmtSeconds(ch.endSeconds);
                            },
                          );
                        }).toList(),
                      ),
                      const SizedBox(height: 10),
                    ],
                    Row(
                      children: [
                        Expanded(
                          child: TextField(
                            controller: startCtrl,
                            decoration: const InputDecoration(
                              labelText: '开始时间 (可选)',
                              hintText: '如 00:10',
                              border: OutlineInputBorder(),
                            ),
                          ),
                        ),
                        const SizedBox(width: 10),
                        Expanded(
                          child: TextField(
                            controller: endCtrl,
                            decoration: const InputDecoration(
                              labelText: '结束时间 (可选)',
                              hintText: '如 00:45',
                              border: OutlineInputBorder(),
                            ),
                          ),
                        ),
                      ],
                    ),
                    const SizedBox(height: 12),
                    const Text('输出格式：',
                        style: TextStyle(
                            fontSize: 12.5, fontWeight: FontWeight.w600)),
                    const SizedBox(height: 6),
                    Wrap(
                      spacing: 6,
                      runSpacing: 6,
                      children: modeOptions.map((opt) {
                        return ChoiceChip(
                          label: Text(opt.value,
                              style: const TextStyle(fontSize: 12)),
                          selected: mode == opt.key,
                          onSelected: (_) =>
                              setSheetState(() => mode = opt.key),
                        );
                      }).toList(),
                    ),
                    if (item.subtitles.any((s) => s.token != null)) ...[
                      const SizedBox(height: 12),
                      const Text('内封软字幕到 MP4（可选）：',
                          style: TextStyle(
                              fontSize: 12.5, fontWeight: FontWeight.w600)),
                      const SizedBox(height: 6),
                      Wrap(
                        spacing: 6,
                        runSpacing: 6,
                        children: [
                          ChoiceChip(
                            label: const Text('不内封',
                                style: TextStyle(fontSize: 12)),
                            selected: subToken == null,
                            onSelected: (_) =>
                                setSheetState(() => subToken = null),
                          ),
                          ...item.subtitles
                              .where((s) => s.token != null)
                              .map((s) => ChoiceChip(
                                    label: Text(s.label,
                                        style: const TextStyle(fontSize: 12)),
                                    selected: subToken == s.token,
                                    onSelected: (_) =>
                                        setSheetState(() => subToken = s.token),
                                  )),
                        ],
                      ),
                    ],
                    if (item.sponsorSegments.isNotEmpty)
                      SwitchListTile(
                        contentPadding: EdgeInsets.zero,
                        title: Text(
                            'SponsorBlock 自动剪除广告段 (${item.sponsorSegments.length} 处)',
                            style: const TextStyle(fontSize: 13)),
                        value: removeSponsor,
                        onChanged: (v) =>
                            setSheetState(() => removeSponsor = v),
                      ),
                    const SizedBox(height: 14),
                    FilledButton.icon(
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
                      icon: const Icon(Icons.auto_fix_high_rounded, size: 18),
                      label: const Text('提交工坊处理并下载'),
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
    switch (platform) {
      case 'douyin':
        return const Color(0xFF54E2E6);
      case 'xiaohongshu':
        return const Color(0xFFFF5B6E);
      case 'kuaishou':
        return const Color(0xFFFF7A3D);
      case 'weibo':
        return const Color(0xFFF5A524);
      case 'twitter_x':
        return widget.isDark
            ? const Color(0xFFE5E7EB)
            : const Color(0xFF181A1D);
      default:
        return const Color(0xFFE0A64B);
    }
  }

  @override
  Widget build(BuildContext context) {
    final isWide = MediaQuery.of(context).size.width >= 720;
    final cs = Theme.of(context).colorScheme;

    return Scaffold(
      appBar: AppBar(
        titleSpacing: 16,
        backgroundColor: Theme.of(context).scaffoldBackgroundColor,
        title: Row(
          children: [
            Container(
              width: 32,
              height: 32,
              decoration: BoxDecoration(
                color: const Color(0xFF23272E),
                borderRadius: BorderRadius.circular(8),
              ),
              child: const Icon(Icons.download_rounded,
                  color: Color(0xFFE0822B), size: 20),
            ),
            const SizedBox(width: 10),
            Flexible(
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  const Text(
                    'OmniDown',
                    style: TextStyle(fontSize: 16, fontWeight: FontWeight.w700),
                  ),
                  Text(
                    _healthStatus,
                    overflow: TextOverflow.ellipsis,
                    style: TextStyle(
                      fontSize: 11,
                      color: _healthOk ? const Color(0xFF22A05B) : cs.outline,
                    ),
                  ),
                ],
              ),
            ),
          ],
        ),
        actions: [
          if (_isDesktop) ...[
            IconButton(
              tooltip: _alwaysOnTop ? '取消窗口置顶' : '窗口置顶 (Downie 悬浮)',
              onPressed: _toggleAlwaysOnTop,
              icon: Icon(
                _alwaysOnTop ? Icons.push_pin : Icons.push_pin_outlined,
                color: _alwaysOnTop ? const Color(0xFFE0822B) : null,
              ),
            ),
            IconButton(
              tooltip: _compactMode ? '展开完整窗口' : '迷你拖拽悬浮窗',
              onPressed: _toggleCompactMode,
              icon: Icon(_compactMode
                  ? Icons.open_in_full_rounded
                  : Icons.close_fullscreen_rounded),
            ),
          ],
          IconButton(
            tooltip: '刷新连接',
            onPressed: _refreshHealth,
            icon: const Icon(Icons.refresh_rounded),
          ),
          IconButton(
            tooltip: '下载偏好与命名设置',
            onPressed: _openSettingsDialog,
            icon: const Icon(Icons.tune_rounded),
          ),
          IconButton(
            tooltip: '切换主题',
            onPressed: widget.onToggleTheme,
            icon: Icon(widget.isDark
                ? Icons.light_mode_outlined
                : Icons.dark_mode_outlined),
          ),
          const SizedBox(width: 4),
        ],
      ),
      body: SafeArea(
        child: Center(
          child: ConstrainedBox(
            constraints:
                BoxConstraints(maxWidth: isWide ? 940 : double.infinity),
            child: Column(
              children: [
                Expanded(
                  child: ListView(
                    padding: const EdgeInsets.fromLTRB(16, 12, 16, 20),
                    children: [
                      if (_clipboardSuggestion != null)
                        Container(
                          margin: const EdgeInsets.only(bottom: 12),
                          padding: const EdgeInsets.symmetric(
                              horizontal: 14, vertical: 10),
                          decoration: BoxDecoration(
                            color: cs.primary.withValues(alpha: 0.14),
                            borderRadius: BorderRadius.circular(12),
                            border: Border.all(
                                color: cs.primary.withValues(alpha: 0.35)),
                          ),
                          child: Row(
                            children: [
                              Icon(Icons.content_paste_go,
                                  color: cs.primary, size: 20),
                              const SizedBox(width: 10),
                              const Expanded(
                                child: Text(
                                  '检测到剪贴板中有媒体链接',
                                  style: TextStyle(
                                      fontSize: 13,
                                      fontWeight: FontWeight.w600),
                                ),
                              ),
                              TextButton(
                                onPressed: () =>
                                    _runExtract(_clipboardSuggestion),
                                child: const Text('一键解析'),
                              ),
                            ],
                          ),
                        ),
                      Card(
                        child: Padding(
                          padding: const EdgeInsets.all(14),
                          child: Column(
                            crossAxisAlignment: CrossAxisAlignment.stretch,
                            children: [
                              TextField(
                                controller: _inputCtrl,
                                minLines: 2,
                                maxLines: 4,
                                decoration: const InputDecoration(
                                  hintText:
                                      '粘贴 X、抖音、小红书口令、播放列表或拖入链接（支持多行批量）…',
                                  border: OutlineInputBorder(),
                                ),
                              ),
                              const SizedBox(height: 12),
                              Wrap(
                                alignment: WrapAlignment.spaceBetween,
                                crossAxisAlignment: WrapCrossAlignment.center,
                                spacing: 8,
                                runSpacing: 8,
                                children: [
                                  Wrap(
                                    spacing: 8,
                                    runSpacing: 8,
                                    children: [
                                      OutlinedButton.icon(
                                        onPressed: () async {
                                          final d = await Clipboard.getData(
                                              Clipboard.kTextPlain);
                                          if (d?.text != null) {
                                            _inputCtrl.text = d!.text!;
                                          }
                                        },
                                        icon: const Icon(Icons.paste_rounded,
                                            size: 16),
                                        label: const Text('粘贴'),
                                      ),
                                      OutlinedButton.icon(
                                        onPressed: _isExtracting
                                            ? null
                                            : _openPlaylistInspector,
                                        icon: const Icon(
                                            Icons.playlist_play_rounded,
                                            size: 18),
                                        label: const Text('列表/多P'),
                                      ),
                                      OutlinedButton.icon(
                                        onPressed: _isExtracting
                                            ? null
                                            : () => _runUgeSniff(),
                                        icon: const Icon(
                                            Icons.travel_explore_rounded,
                                            size: 16),
                                        label: const Text('UGE 嗅探'),
                                      ),
                                      OutlinedButton.icon(
                                        onPressed: () {
                                          _inputCtrl.text =
                                              'https://x.com/CTVJLaidlaw/status/1600649710662213632';
                                        },
                                        icon: const Icon(Icons.link_rounded,
                                            size: 16),
                                        label: const Text('示例'),
                                      ),
                                    ],
                                  ),
                                  FilledButton.icon(
                                    onPressed: _isExtracting
                                        ? null
                                        : () => _runExtract(),
                                    icon: _isExtracting
                                        ? const SizedBox(
                                            width: 16,
                                            height: 16,
                                            child: CircularProgressIndicator(
                                                strokeWidth: 2),
                                          )
                                        : const Icon(Icons.download_rounded,
                                            size: 18),
                                    label:
                                        Text(_isExtracting ? '解析中…' : '立即解析'),
                                  ),
                                ],
                              ),
                            ],
                          ),
                        ),
                      ),
                      const SizedBox(height: 18),
                      Row(
                        mainAxisAlignment: MainAxisAlignment.spaceBetween,
                        children: [
                          Text(
                            '下载任务队列 (${_queue.length})',
                            style: const TextStyle(
                                fontSize: 15, fontWeight: FontWeight.w600),
                          ),
                          if (_queue.isNotEmpty)
                            TextButton(
                              onPressed: () {
                                for (final e in _queue) {
                                  if (e.media != null) _cancelItem(e.media!);
                                }
                                setState(() => _queue.clear());
                                _persistHistory();
                              },
                              child: const Text('清空历史'),
                            ),
                        ],
                      ),
                      const SizedBox(height: 8),
                      if (_queue.isEmpty)
                        Card(
                          child: Padding(
                            padding: const EdgeInsets.symmetric(
                                vertical: 40, horizontal: 20),
                            child: Column(
                              children: [
                                Icon(Icons.video_library_outlined,
                                    size: 40, color: cs.outline),
                                const SizedBox(height: 10),
                                const Text(
                                  '队列空闲中',
                                  style: TextStyle(
                                      fontSize: 15,
                                      fontWeight: FontWeight.w600),
                                ),
                                const SizedBox(height: 4),
                                Text(
                                  _isDesktop
                                      ? '直接将浏览器链接拖入窗口，或使用菜单栏「从剪贴板立即解析」'
                                      : '在抖音、小红书或 X 点击「分享 → OmniDown」即可直接加入队列',
                                  textAlign: TextAlign.center,
                                  style: TextStyle(
                                      fontSize: 12.5, color: cs.outline),
                                ),
                              ],
                            ),
                          ),
                        )
                      else
                        ..._queue.map(_buildQueueCard),
                    ],
                  ),
                ),
                // Sticky Bottom Downie Preset Bar
                Container(
                  padding:
                      const EdgeInsets.symmetric(horizontal: 16, vertical: 10),
                  decoration: BoxDecoration(
                    color: Theme.of(context).colorScheme.surfaceContainer,
                    border: Border(
                      top: BorderSide(
                          color: Colors.white.withValues(alpha: 0.08)),
                    ),
                  ),
                  child: Wrap(
                    alignment: WrapAlignment.spaceBetween,
                    crossAxisAlignment: WrapCrossAlignment.center,
                    spacing: 12,
                    runSpacing: 8,
                    children: [
                      SegmentedButton<String>(
                        segments: const [
                          ButtonSegment(value: 'best', label: Text('最佳 MP4')),
                          ButtonSegment(value: 'audio', label: Text('仅 MP3')),
                          ButtonSegment(value: 'manual', label: Text('手动')),
                        ],
                        selected: {_preset},
                        onSelectionChanged: (s) {
                          setState(() => _preset = s.first);
                          _savePrefs();
                        },
                      ),
                      Wrap(
                        crossAxisAlignment: WrapCrossAlignment.center,
                        spacing: 12,
                        children: [
                          Row(
                            mainAxisSize: MainAxisSize.min,
                            children: [
                              const Text('H.264',
                                  style: TextStyle(fontSize: 12.5)),
                              const SizedBox(width: 4),
                              Switch(
                                value: _forceH264,
                                onChanged: (v) {
                                  setState(() => _forceH264 = v);
                                  _savePrefs();
                                },
                              ),
                            ],
                          ),
                          Row(
                            mainAxisSize: MainAxisSize.min,
                            children: [
                              const Text('自动下载',
                                  style: TextStyle(fontSize: 12.5)),
                              const SizedBox(width: 4),
                              Switch(
                                value: _autoDownload,
                                onChanged: (v) {
                                  setState(() => _autoDownload = v);
                                  _savePrefs();
                                },
                              ),
                            ],
                          ),
                        ],
                      ),
                    ],
                  ),
                ),
              ],
            ),
          ),
        ),
      ),
    );
  }

  Widget _buildQueueCard(_QueueEntry entry) {
    if (entry.error != null) {
      final err = entry.error!;
      return Card(
        margin: const EdgeInsets.only(bottom: 10),
        child: Padding(
          padding: const EdgeInsets.all(14),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Row(
                children: [
                  Expanded(
                    child: Text(
                      err.error,
                      style: const TextStyle(
                          color: Color(0xFFD94F4F),
                          fontWeight: FontWeight.w600),
                    ),
                  ),
                  IconButton(
                    visualDensity: VisualDensity.compact,
                    icon: const Icon(Icons.close, size: 17),
                    onPressed: () => setState(() => _queue.remove(entry)),
                  ),
                ],
              ),
              const SizedBox(height: 4),
              Text(err.url,
                  style: TextStyle(
                      fontSize: 11.5,
                      color: Theme.of(context).colorScheme.outline)),
              if (err.hint != null) ...[
                const SizedBox(height: 4),
                Text(err.hint!, style: const TextStyle(fontSize: 12)),
              ],
              const SizedBox(height: 8),
              OutlinedButton.icon(
                onPressed: _isExtracting ? null : () => _runUgeSniff(err.url),
                icon: const Icon(Icons.travel_explore_rounded, size: 15),
                label: const Text('尝试 UGE 深度嗅探提取'),
              ),
            ],
          ),
        ),
      );
    }

    final item = entry.media!;
    final pColor = _platformColor(item.platform);

    return Card(
      margin: const EdgeInsets.only(bottom: 12),
      child: Padding(
        padding: const EdgeInsets.all(14),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Row(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                ClipRRect(
                  borderRadius: BorderRadius.circular(9),
                  child: SizedBox(
                    width: 108,
                    height: 68,
                    child: item.coverUrl != null
                        ? Image.network(
                            _api.resolveUrl(item.coverUrl!),
                            headers: item.directHeaders,
                            fit: BoxFit.cover,
                            errorBuilder: (_, _, _) => Container(
                              color: Colors.black26,
                              child: const Icon(Icons.movie_outlined),
                            ),
                          )
                        : Container(
                            color: Colors.black26,
                            child: const Icon(Icons.movie_outlined),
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
                              color: pColor.withValues(alpha: 0.16),
                              borderRadius: BorderRadius.circular(6),
                            ),
                            child: Text(
                              item.platformLabel,
                              style: TextStyle(
                                  fontSize: 11,
                                  fontWeight: FontWeight.w600,
                                  color: pColor),
                            ),
                          ),
                          if (item.alreadyDownloaded && !item.isCompleted) ...[
                            const SizedBox(width: 6),
                            Container(
                              padding: const EdgeInsets.symmetric(
                                  horizontal: 6, vertical: 2),
                              decoration: BoxDecoration(
                                color: Colors.white.withValues(alpha: 0.08),
                                borderRadius: BorderRadius.circular(6),
                              ),
                              child: const Text(
                                '已下载过',
                                style: TextStyle(fontSize: 10.5),
                              ),
                            ),
                          ],
                          const Spacer(),
                          IconButton(
                            visualDensity: VisualDensity.compact,
                            icon: const Icon(Icons.close, size: 17),
                            onPressed: () {
                              _cancelItem(item);
                              setState(() => _queue.remove(entry));
                              _persistHistory();
                            },
                          ),
                        ],
                      ),
                      const SizedBox(height: 4),
                      Text(
                        item.title,
                        maxLines: 2,
                        overflow: TextOverflow.ellipsis,
                        style: const TextStyle(
                            fontSize: 14, fontWeight: FontWeight.w600),
                      ),
                      const SizedBox(height: 2),
                      Text(
                        '${item.author}${item.authorHandle != null ? ' · ${item.authorHandle}' : ''}',
                        style: TextStyle(
                          fontSize: 12,
                          color: Theme.of(context).colorScheme.outline,
                        ),
                      ),
                    ],
                  ),
                ),
              ],
            ),
            const SizedBox(height: 10),
            Wrap(
              spacing: 8,
              runSpacing: 8,
              children: [
                ...item.variants.map(
                  (v) => FilledButton.tonalIcon(
                    onPressed: item.isDownloading
                        ? null
                        : () => _enqueueDownload(
                              item,
                              v.downloadUrl,
                              '.${v.format}',
                              quality: v.quality,
                              isVideo: !v.isAudioOnly,
                            ),
                    icon: Icon(
                      v.isAudioOnly
                          ? Icons.music_note_rounded
                          : Icons.download_rounded,
                      size: 15,
                    ),
                    label: Text(v.label),
                  ),
                ),
                if (item.audioExtractUrl != null &&
                    !item.variants.any((v) => v.format == 'mp3'))
                  OutlinedButton.icon(
                    onPressed: item.isDownloading
                        ? null
                        : () => _enqueueDownload(
                              item,
                              item.audioExtractUrl!,
                              '.mp3',
                              quality: 'MP3',
                              isVideo: false,
                            ),
                    icon: const Icon(Icons.audiotrack_rounded, size: 15),
                    label: const Text('MP3 (含封面)'),
                  ),
                if (item.gifConvertUrl != null &&
                    (item.variants.any((v) => v.isGifSource) ||
                        (item.durationSeconds != null &&
                            item.durationSeconds! <= 30)))
                  OutlinedButton.icon(
                    onPressed: item.isDownloading
                        ? null
                        : () => _enqueueDownload(
                              item,
                              item.gifConvertUrl!,
                              '.gif',
                              quality: 'GIF',
                              isVideo: false,
                            ),
                    icon: const Icon(Icons.gif_box_outlined, size: 16),
                    label: const Text('导出真 GIF'),
                  ),
                if (item.gallery.isNotEmpty &&
                    (_isAndroid || item.zipDownloadUrl == null))
                  FilledButton.icon(
                    onPressed: item.isDownloading
                        ? null
                        : () => _saveAllGalleryToAlbum(item),
                    icon: const Icon(Icons.photo_library_outlined, size: 15),
                    label: Text('保存全部至相册 (${item.gallery.length}张)'),
                  ),
                if (item.zipDownloadUrl != null && item.gallery.isNotEmpty)
                  OutlinedButton.icon(
                    onPressed: item.isDownloading
                        ? null
                        : () => _enqueueDownload(
                              item,
                              item.zipDownloadUrl!,
                              '_gallery.zip',
                              quality: 'ZIP',
                              isVideo: false,
                            ),
                    icon: const Icon(Icons.folder_zip_outlined, size: 15),
                    label: Text('打包 ZIP (${item.gallery.length})'),
                  ),
                ...item.subtitles.map(
                  (sub) => OutlinedButton.icon(
                    onPressed: item.isDownloading
                        ? null
                        : () => _enqueueDownload(
                              item,
                              sub.downloadUrl,
                              '.${sub.lang}.srt',
                              quality: sub.lang,
                              isVideo: false,
                            ),
                    icon: const Icon(Icons.subtitles_outlined, size: 15),
                    label: Text('CC ${sub.label}'),
                  ),
                ),
                if (item.mediaKind == 'video' &&
                    item.variants.any((v) =>
                        !v.isAudioOnly &&
                        _api.extractToken(v.downloadUrl) != null))
                  OutlinedButton.icon(
                    onPressed: item.isDownloading
                        ? null
                        : () => _openCreatorStudioSheet(item),
                    icon: const Icon(Icons.content_cut_rounded, size: 15),
                    label: const Text('裁剪/格式'),
                  ),
              ],
            ),
            // 9-Grid Gallery & LivePhoto Preview (P0 Parity)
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
                    borderRadius: BorderRadius.circular(8),
                    child: Stack(
                      fit: StackFit.expand,
                      children: [
                        Image.network(
                          _api.resolveUrl(g.previewUrl),
                          headers: item.directHeaders,
                          fit: BoxFit.cover,
                          errorBuilder: (_, _, _) => Container(
                            color: Colors.black26,
                            child: const Icon(Icons.image_outlined),
                          ),
                        ),
                        Positioned(
                          right: 4,
                          bottom: 4,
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
                                          horizontal: 5, vertical: 2),
                                      decoration: BoxDecoration(
                                        color: Colors.black87,
                                        borderRadius: BorderRadius.circular(4),
                                      ),
                                      child: const Text('实况',
                                          style: TextStyle(
                                              fontSize: 10,
                                              color: Colors.white)),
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
                                      horizontal: 5, vertical: 2),
                                  decoration: BoxDecoration(
                                    color: Colors.white.withValues(alpha: 0.9),
                                    borderRadius: BorderRadius.circular(4),
                                  ),
                                  child: const Text('保存',
                                      style: TextStyle(
                                          fontSize: 10,
                                          color: Colors.black,
                                          fontWeight: FontWeight.w600)),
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
            // Pause / Resume / Cancel Progress & Open File / Folder Controls
            if (item.isDownloading ||
                item.isPaused ||
                item.isQueued ||
                item.statusText.isNotEmpty) ...[
              const SizedBox(height: 10),
              LinearProgressIndicator(
                value: (item.isDownloading || item.isPaused) &&
                        item.progress > 0
                    ? item.progress
                    : (item.isCompleted ? 1 : null),
                color: item.isCompleted ? const Color(0xFF22A05B) : null,
                borderRadius: BorderRadius.circular(99),
              ),
              const SizedBox(height: 6),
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
                      color: item.isCompleted
                          ? const Color(0xFF22A05B)
                          : Theme.of(context).colorScheme.outline,
                    ),
                  ),
                  Row(
                    mainAxisSize: MainAxisSize.min,
                    children: [
                      if (item.isDownloading || item.isQueued) ...[
                        TextButton(
                          onPressed: () => _pauseItem(item),
                          child: const Text('暂停'),
                        ),
                        TextButton(
                          onPressed: () => _cancelItem(item),
                          child: const Text('取消'),
                        ),
                      ] else if (item.isPaused) ...[
                        TextButton(
                          onPressed: () => _resumeItem(item),
                          child: const Text('继续续传'),
                        ),
                        TextButton(
                          onPressed: () => _cancelItem(item),
                          child: const Text('取消'),
                        ),
                      ] else if (item.isCompleted &&
                          item.savedPath != null &&
                          !kIsWeb) ...[
                        TextButton.icon(
                          onPressed: () =>
                              OmniDownApiService.openSavedFile(item.savedPath!),
                          icon: const Icon(Icons.play_circle_outline, size: 16),
                          label: const Text('打开文件'),
                        ),
                        if (_isDesktop)
                          TextButton.icon(
                            onPressed: () => OmniDownApiService.revealInFolder(
                                item.savedPath!),
                            icon: const Icon(Icons.folder_open_outlined,
                                size: 16),
                            label: const Text('所在文件夹'),
                          ),
                      ],
                    ],
                  ),
                ],
              ),
            ],
          ],
        ),
      ),
    );
  }
}
