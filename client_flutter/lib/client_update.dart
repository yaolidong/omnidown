import 'dart:async';
import 'dart:convert';

import 'package:flutter/foundation.dart';
import 'package:http/http.dart' as http;
import 'package:material_ui/material_ui.dart';
import 'package:url_launcher/url_launcher.dart';

import 'ui_theme.dart';

const _current = String.fromEnvironment('FLUTTER_BUILD_NAME');
const _repo = 'yaolidong/omnidown';
final _latest = Uri.https('api.github.com', '/repos/$_repo/releases/latest');
Uri _page(String tag) => Uri.https('github.com', '/$_repo/releases/tag/$tag');

final _stable = RegExp(r'^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$');

@visibleForTesting
bool isNewerClientVersion(String candidate, String current) {
  if (!_stable.hasMatch(candidate) || !_stable.hasMatch(current)) {
    throw const FormatException();
  }
  final next = candidate.split('.');
  final installed = current.split('.');
  for (var i = 0; i < 3; i++) {
    final order = int.parse(next[i]).compareTo(int.parse(installed[i]));
    if (order != 0) return order > 0;
  }
  return false;
}

Future<String?> _fetchRelease(http.Client client) async {
  final request = http.Request('GET', _latest)
    ..followRedirects = false
    ..headers['accept'] = 'application/vnd.github+json';
  final response = await client.send(request);
  if (response.statusCode != 200) {
    throw http.ClientException('HTTP ${response.statusCode}');
  }
  final data = jsonDecode(await response.stream.bytesToString());
  if (data case {
    'draft': false,
    'prerelease': false,
    'tag_name': String tag,
    'html_url': String url,
  }) {
    if (tag.startsWith('v') && tag.length <= 60) {
      final newer = isNewerClientVersion(tag.substring(1), _current);
      if (url == _page(tag).toString()) return newer ? tag : null;
    }
  }
  throw const FormatException();
}

String get _guide => switch (defaultTargetPlatform) {
  TargetPlatform.android => '小米 ARM64 机型选 OmniDown-xiaomi-arm64.apk，其他机型或不确定时选通用包 OmniDown-Android.apk。',
  TargetPlatform.macOS => '下载 OmniDown-macOS.dmg，打开后将应用拖入“应用程序”。',
  TargetPlatform.windows => '下载 OmniDown-Windows-x64.zip，完整解压后运行。',
  _ => '请在发布页选择适合当前系统的安装包。',
};

Future<bool> _launch(Uri page) =>
    launchUrl(page, mode: LaunchMode.externalApplication);

class ClientUpdateButton extends StatefulWidget {
  const ClientUpdateButton({super.key, this.openPage = _launch});

  final Future<bool> Function(Uri) openPage;

  @override
  State<ClientUpdateButton> createState() => _ClientUpdateButtonState();
}

class _ClientUpdateButtonState extends State<ClientUpdateButton> {
  http.Client? _client;
  bool _opening = false;
  String? _tag;
  String? _error;
  bool _checked = false;

  @override
  void dispose() {
    _client?.close();
    super.dispose();
  }

  Future<void> _check() async {
    if (_client != null || _opening) return;
    if (!_stable.hasMatch(_current)) {
      setState(() => _error = '无法识别客户端版本，请使用官方正式版后重试。');
      return;
    }
    final client = http.Client();
    setState(() {
      _client = client;
      _tag = null;
      _error = null;
      _checked = false;
    });
    try {
      _tag = await _fetchRelease(client).timeout(const Duration(seconds: 10));
      _checked = true;
    } on TimeoutException {
      _error = '连接 GitHub 超时，请检查网络后重试。';
    } on FormatException {
      _error = '无法验证官方正式版信息，请稍后重试。';
    } catch (_) {
      _error = '无法获取 GitHub 发布信息，请检查网络或稍后重试。';
    } finally {
      if (mounted) {
        client.close();
        setState(() => _client = null);
      }
    }
  }

  Future<void> _open() async {
    final tag = _tag;
    if (tag == null || _opening || _client != null) return;
    setState(() {
      _opening = true;
      _error = null;
    });
    var opened = false;
    try {
      opened = await widget.openPage(_page(tag));
    } catch (_) {
      // Some platforms throw when no external handler is registered.
    }
    if (!mounted) return;
    setState(() {
      _opening = false;
      if (!opened) _error = '无法打开发布页，请设置默认浏览器后重试。';
    });
  }

  @override
  Widget build(BuildContext context) {
    final palette = OmniPalette.of(
      Theme.of(context).brightness == Brightness.dark,
    );
    final checking = _client != null;
    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        OmniMicroPillButton(
          palette: palette,
          icon: Icons.system_update_alt_rounded,
          label: checking ? '检查中…' : '检查客户端更新',
          onTap: checking || _opening ? null : _check,
        ),
        if (_checked || _error != null)
          Padding(
            padding: const EdgeInsets.symmetric(vertical: 8),
            child: Semantics(
              liveRegion: true,
              child: Text(
                _error ??
                    (_tag == null
                        ? '当前 v$_current，暂无更新。'
                        : '当前 v$_current，发现正式版 $_tag。\n$_guide'),
                style: TextStyle(
                  fontSize: 13,
                  height: 1.5,
                  color: _error == null
                      ? palette.textSecondary
                      : palette.danger,
                ),
              ),
            ),
          ),
        if (_tag != null)
          OmniMicroPillButton(
            palette: palette,
            primary: true,
            icon: Icons.open_in_new_rounded,
            label: _opening ? '正在打开…' : '打开官方发布页',
            onTap: _opening ? null : _open,
          ),
      ],
    );
  }
}
