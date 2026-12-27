import 'dart:async';
import 'dart:io';

import 'package:flutter/foundation.dart';
import 'package:material_ui/material_ui.dart';
import 'package:flutter/services.dart';
import 'package:shared_preferences/shared_preferences.dart';

import 'api_service.dart';
import 'models.dart';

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
  static const _prefServerKey = 'omnidown_server_url';
  static const _prefPresetKey = 'omnidown_preset';
  static const _prefAutoDlKey = 'omnidown_auto_download';

  final TextEditingController _inputCtrl = TextEditingController();
  late OmniDownApiService _api;

  final List<_QueueEntry> _queue = [];
  String _preset = 'best'; // best | audio | manual
  bool _autoDownload = false;
  bool _isExtracting = false;
  String _healthStatus = '正在连接解析引擎…';
  bool _healthOk = false;
  String? _clipboardSuggestion;
  String _lastSeenClipboard = '';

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
    final savedUrl = prefs.getString(_prefServerKey);
    final savedPreset = prefs.getString(_prefPresetKey);
    final savedAuto = prefs.getBool(_prefAutoDlKey);

    if (mounted) {
      setState(() {
        if (savedUrl != null && savedUrl.trim().isNotEmpty) {
          _api = OmniDownApiService(savedUrl.trim());
        }
        if (savedPreset != null &&
            ['best', 'audio', 'manual'].contains(savedPreset)) {
          _preset = savedPreset;
        }
        if (savedAuto != null) {
          _autoDownload = savedAuto;
        }
      });
    }

    _setupAndroidShareChannel();
    await _refreshHealth();
    await _checkClipboardForLinks();
  }

  void _setupAndroidShareChannel() {
    if (kIsWeb || !Platform.isAndroid) return;
    _shareChannel.setMethodCallHandler((call) async {
      if (call.method == 'onSharedText') {
        final text = call.arguments?.toString();
        if (text != null && text.trim().isNotEmpty) {
          _handleIncomingSharedText(text.trim());
        }
      }
    });
    _shareChannel.invokeMethod<String>('getInitialSharedText').then((text) {
      if (text != null && text.trim().isNotEmpty) {
        _handleIncomingSharedText(text.trim());
      }
    }).catchError((_) {});
  }

  void _handleIncomingSharedText(String text) {
    _inputCtrl.text = text;
    _showSnack('已接收系统分享链接，正在解析…');
    _runExtract(text);
  }

  Future<void> _checkClipboardForLinks() async {
    try {
      final data = await Clipboard.getData(Clipboard.kTextPlain);
      final text = (data?.text ?? '').trim();
      if (text.isEmpty || text == _lastSeenClipboard) return;
      final hasSupported = RegExp(
        r'https?://(v\.douyin\.com|www\.douyin\.com|www\.iesdouyin\.com|xhslink\.com|www\.xiaohongshu\.com|rednote\.com|x\.com|twitter\.com|t\.co|youtube\.com|youtu\.be|bilibili\.com|b23\.tv)',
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
    try {
      final info = await _api.checkHealth();
      if (!mounted) return;
      setState(() {
        _healthOk = true;
        _healthStatus =
            '已连接 · yt-dlp ${info['yt_dlp_version'] ?? ''}${info['ffmpeg_available'] == true ? ' · FFmpeg' : ''}';
      });
    } catch (e) {
      if (!mounted) return;
      setState(() {
        _healthOk = false;
        _healthStatus = '引擎离线 · 请检查服务器地址';
      });
    }
  }

  Future<void> _savePrefs() async {
    final prefs = await SharedPreferences.getInstance();
    await prefs.setString(_prefServerKey, _api.baseUrl);
    await prefs.setString(_prefPresetKey, _preset);
    await prefs.setBool(_prefAutoDlKey, _autoDownload);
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
      final result = await _api.extract(text, preset: _preset);
      if (!mounted) return;
      setState(() {
        for (final err in result.errors) {
          _queue.insert(0, _QueueEntry.error(err));
        }
        for (final item in result.items) {
          _queue.insert(0, _QueueEntry.media(item));
        }
      });

      if (result.items.isNotEmpty) {
        _inputCtrl.clear();
        _showSnack('成功解析 ${result.items.length} 个任务');
        if (_autoDownload) {
          for (final item in result.items) {
            _downloadDefault(item);
          }
        }
      } else if (result.errors.isNotEmpty) {
        _showSnack('解析失败，请查看卡片提示', isError: true);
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

  void _downloadDefault(ExtractedMedia item) {
    if (_preset == 'audio' && item.audioExtractUrl != null) {
      _startDownload(item, item.audioExtractUrl!, '.mp3');
      return;
    }
    if (item.mediaKind == 'gallery' && item.zipDownloadUrl != null) {
      _startDownload(item, item.zipDownloadUrl!, '_gallery.zip');
      return;
    }
    if (item.variants.isNotEmpty) {
      final v = item.variants.firstWhere(
        (x) => !x.isAudioOnly,
        orElse: () => item.variants.first,
      );
      _startDownload(item, v.downloadUrl, '.${v.format}');
    }
  }

  Future<void> _startDownload(
    ExtractedMedia item,
    String relativeUrl,
    String suffix,
  ) async {
    if (kIsWeb) {
      _showSnack('Web 版请直接使用内置 Web/PWA 界面下载');
      return;
    }
    final filename =
        '${item.title.replaceAll(RegExp(r'[\\/:*?"<>|\r\n]+'), '_').trim()}$suffix';

    setState(() {
      item.isDownloading = true;
      item.progress = 0;
      item.statusText = '准备下载…';
    });

    try {
      final saved = await _api.downloadToDevice(
        relativeOrFullUrl: relativeUrl,
        suggestedFilename: filename,
        onProgress: (p, label) {
          if (!mounted) return;
          setState(() {
            item.progress = p;
            item.statusText = label;
          });
        },
      );
      if (!mounted) return;
      setState(() {
        item.isDownloading = false;
        item.isCompleted = true;
        item.progress = 1;
        item.savedPath = saved;
        item.statusText = '已保存：$saved';
      });
      _showSnack('下载完成：$saved');
    } catch (e) {
      if (!mounted) return;
      setState(() {
        item.isDownloading = false;
        item.statusText = '下载失败：$e';
      });
      _showSnack('下载失败：$e', isError: true);
    }
  }

  Future<void> _openSettingsDialog() async {
    final serverCtrl = TextEditingController(text: _api.baseUrl);
    final douyinCookieCtrl = TextEditingController();
    final xhsCookieCtrl = TextEditingController();
    final xCookieCtrl = TextEditingController();

    Map<String, dynamic> cookieStatus = {};
    try {
      final res = await _api.fetchCookieStatus();
      cookieStatus = (res['cookies'] as Map<String, dynamic>? ?? {});
    } catch (_) {}

    if (!mounted) return;
    await showModalBottomSheet<void>(
      context: context,
      isScrollControlled: true,
      showDragHandle: true,
      builder: (ctx) {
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
                  '服务端与 Cookie 设置',
                  style: TextStyle(fontSize: 18, fontWeight: FontWeight.w700),
                ),
                const SizedBox(height: 12),
                TextField(
                  controller: serverCtrl,
                  decoration: const InputDecoration(
                    labelText: 'OmniDown 后端地址',
                    hintText: 'http://10.0.2.2:8080 或你的云端域名',
                    border: OutlineInputBorder(),
                  ),
                ),
                const SizedBox(height: 12),
                TextField(
                  controller: douyinCookieCtrl,
                  obscureText: true,
                  decoration: InputDecoration(
                    labelText: '抖音 Cookie（可选）',
                    hintText: (cookieStatus['douyin']?['configured'] == true)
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
                    labelText: '小红书 Cookie（可选）',
                    hintText:
                        (cookieStatus['xiaohongshu']?['configured'] == true)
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
                    hintText:
                        (cookieStatus['twitter_x']?['configured'] == true)
                            ? '已配置（留空保持不变）'
                            : '粘贴 Cookie 字符串',
                    border: const OutlineInputBorder(),
                  ),
                ),
                const SizedBox(height: 16),
                FilledButton.icon(
                  onPressed: () async {
                    final newUrl = serverCtrl.text.trim();
                    if (newUrl.isNotEmpty) {
                      setState(() {
                        _api = OmniDownApiService(newUrl);
                      });
                      await _savePrefs();
                    }
                    try {
                      if (douyinCookieCtrl.text.trim().isNotEmpty) {
                        await _api.saveCookie(
                            'douyin', douyinCookieCtrl.text.trim());
                      }
                      if (xhsCookieCtrl.text.trim().isNotEmpty) {
                        await _api.saveCookie(
                            'xiaohongshu', xhsCookieCtrl.text.trim());
                      }
                      if (xCookieCtrl.text.trim().isNotEmpty) {
                        await _api.saveCookie(
                            'twitter_x', xCookieCtrl.text.trim());
                      }
                    } catch (e) {
                      _showSnack('同步 Cookie 失败: $e', isError: true);
                    }
                    if (ctx.mounted) Navigator.pop(ctx);
                    await _refreshHealth();
                  },
                  icon: const Icon(Icons.check),
                  label: const Text('保存并测试连接'),
                ),
              ],
            ),
          ),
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
      case 'twitter_x':
        return widget.isDark ? const Color(0xFFE5E7EB) : const Color(0xFF181A1D);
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
            Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                const Text(
                  'OmniDown',
                  style: TextStyle(fontSize: 16, fontWeight: FontWeight.w700),
                ),
                Text(
                  _healthStatus,
                  style: TextStyle(
                    fontSize: 11,
                    color: _healthOk ? const Color(0xFF22A05B) : cs.outline,
                  ),
                ),
              ],
            ),
          ],
        ),
        actions: [
          IconButton(
            tooltip: '刷新连接',
            onPressed: _refreshHealth,
            icon: const Icon(Icons.refresh_rounded),
          ),
          IconButton(
            tooltip: '服务器与 Cookie 设置',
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
            constraints: BoxConstraints(maxWidth: isWide ? 940 : double.infinity),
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
                                  '检测到剪贴板中有视频链接',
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
                                      '粘贴 X、抖音、小红书分享口令或视频链接（支持多行批量）…',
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
                                    label: Text(_isExtracting ? '解析中…' : '立即解析'),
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
                              onPressed: () => setState(() => _queue.clear()),
                              child: const Text('清空'),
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
                                  '在抖音、小红书或 X 点击「分享 → OmniDown」即可直接加入队列',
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
                  padding: const EdgeInsets.symmetric(
                      horizontal: 16, vertical: 10),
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
                    spacing: 10,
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
                      Row(
                        mainAxisSize: MainAxisSize.min,
                        children: [
                          const Text('自动下载', style: TextStyle(fontSize: 12.5)),
                          const SizedBox(width: 6),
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
              Text(err.error,
                  style: const TextStyle(
                      color: Color(0xFFD94F4F), fontWeight: FontWeight.w600)),
              const SizedBox(height: 4),
              Text(err.url,
                  style: TextStyle(
                      fontSize: 11.5,
                      color: Theme.of(context).colorScheme.outline)),
              if (err.hint != null) ...[
                const SizedBox(height: 4),
                Text(err.hint!, style: const TextStyle(fontSize: 12)),
              ],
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
                          const Spacer(),
                          IconButton(
                            visualDensity: VisualDensity.compact,
                            icon: const Icon(Icons.close, size: 17),
                            onPressed: () =>
                                setState(() => _queue.remove(entry)),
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
                        : () =>
                            _startDownload(item, v.downloadUrl, '.${v.format}'),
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
                        : () =>
                            _startDownload(item, item.audioExtractUrl!, '.mp3'),
                    icon: const Icon(Icons.audiotrack_rounded, size: 15),
                    label: const Text('提取 MP3'),
                  ),
                if (item.zipDownloadUrl != null && item.gallery.isNotEmpty)
                  FilledButton.icon(
                    onPressed: item.isDownloading
                        ? null
                        : () => _startDownload(
                            item, item.zipDownloadUrl!, '_gallery.zip'),
                    icon: const Icon(Icons.folder_zip_outlined, size: 15),
                    label: Text('打包 ZIP (${item.gallery.length})'),
                  ),
              ],
            ),
            if (item.isDownloading || item.statusText.isNotEmpty) ...[
              const SizedBox(height: 10),
              LinearProgressIndicator(
                value: item.isDownloading && item.progress > 0
                    ? item.progress
                    : (item.isCompleted ? 1 : null),
                color: item.isCompleted ? const Color(0xFF22A05B) : null,
                borderRadius: BorderRadius.circular(99),
              ),
              const SizedBox(height: 4),
              Text(
                item.statusText,
                style: TextStyle(
                  fontSize: 11.5,
                  color: item.isCompleted
                      ? const Color(0xFF22A05B)
                      : Theme.of(context).colorScheme.outline,
                ),
              ),
            ],
          ],
        ),
      ),
    );
  }
}
