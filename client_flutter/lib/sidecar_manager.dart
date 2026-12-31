import 'dart:async';
import 'dart:io';

import 'package:flutter/foundation.dart';
import 'package:http/http.dart' as http;

/// Manages an embedded local OmniDown backend sidecar process on macOS / Windows / Linux
/// so desktop releases run double-click standalone (like Downie 4) without manual server setup.
class OmniDownSidecarManager {
  Process? _process;
  bool _startedByUs = false;
  bool _stopping = false;

  bool get isRunning => _startedByUs && _process != null;

  static bool get isDesktop =>
      !kIsWeb && (Platform.isMacOS || Platform.isWindows || Platform.isLinux);

  Future<bool> _isBackendAlive(String baseUrl) async {
    try {
      final resp = await http
          .get(Uri.parse('$baseUrl/api/v1/health'))
          .timeout(const Duration(milliseconds: 900));
      return resp.statusCode == 200;
    } catch (_) {
      return false;
    }
  }

  List<List<String>> _candidateCommands(int port) {
    final exeFile = File(Platform.resolvedExecutable);
    final exeDir = exeFile.parent;
    final binName =
        Platform.isWindows ? 'omnidown-server.exe' : 'omnidown-server';

    final candidates = <List<String>>[];

    // 1. Bundled sidecar binary alongside executable (Windows / Linux / macOS Contents/MacOS)
    final sibling = File('${exeDir.path}${Platform.pathSeparator}$binName');
    if (sibling.existsSync()) {
      candidates.add([
        sibling.path,
        '--host',
        '127.0.0.1',
        '--port',
        '$port',
        '--parent-pid',
        '$pid',
      ]);
    }

    // 2. macOS Contents/Resources/sidecar/omnidown-server
    if (Platform.isMacOS) {
      final resBin = File(
          '${exeDir.parent.path}${Platform.pathSeparator}Resources${Platform.pathSeparator}$binName');
      if (resBin.existsSync()) {
        candidates.add([
          resBin.path,
          '--host',
          '127.0.0.1',
          '--port',
          '$port',
          '--parent-pid',
          '$pid',
        ]);
      }
    }

    // 3. Developer checkout fallback (../backend/sidecar_entry.py)
    for (final py in ['python3', 'python']) {
      final devScript = File(
          '${Directory.current.parent.path}${Platform.pathSeparator}backend${Platform.pathSeparator}sidecar_entry.py');
      if (devScript.existsSync()) {
        candidates.add([
          py,
          devScript.path,
          '--host',
          '127.0.0.1',
          '--port',
          '$port',
          '--parent-pid',
          '$pid',
        ]);
      }
    }

    return candidates;
  }

  static String _cleanHost(String host) => host.trim().toLowerCase();

  int? _runningPort;

  /// Ensures a local backend is running if `baseUrl` points to localhost/127.0.0.1/::1.
  Future<bool> ensureLocalBackendIfNeeded(String baseUrl) async {
    if (!isDesktop || Platform.environment.containsKey('FLUTTER_TEST')) {
      return false;
    }
    final uri = Uri.tryParse(baseUrl);
    if (uri == null) return false;
    final host = _cleanHost(uri.host);
    if (host != '127.0.0.1' && host != 'localhost' && host != '::1') {
      return false;
    }

    final port = uri.hasPort ? uri.port : 8080;
    if (_startedByUs && _process != null && _runningPort != null && _runningPort != port) {
      await stopGracefully();
    }

    if (await _isBackendAlive(baseUrl)) {
      if (_startedByUs && _process != null && _runningPort == port) {
        return true;
      }
      // Guard against fast-restart race: an old sidecar's parent-watchdog can exit
      // within ~2s. Recheck shortly if we don't own the listening process.
      await Future<void>.delayed(const Duration(milliseconds: 350));
      if (await _isBackendAlive(baseUrl)) {
        return true;
      }
    }

    for (final cmd in _candidateCommands(port)) {
      Process? proc;
      try {
        proc = await Process.start(
          cmd.first,
          cmd.sublist(1),
          mode: ProcessStartMode.normal,
        );
        // Always drain stdout/stderr pipes so Uvicorn logs never fill the 64KB OS buffer and deadlock
        unawaited(proc.stdout.drain<void>().catchError((_) {}));
        unawaited(proc.stderr.drain<void>().catchError((_) {}));

        var exitedEarly = false;
        unawaited(proc.exitCode.then((_) {
          exitedEarly = true;
          if (identical(_process, proc)) {
            _process = null;
            _startedByUs = false;
            _runningPort = null;
          }
        }));

        // Allow up to 18 seconds for PyInstaller --onefile first-run unpack (e.g. Windows Defender scan)
        for (var i = 0; i < 36; i++) {
          if (exitedEarly) break;
          await Future<void>.delayed(const Duration(milliseconds: 500));
          if (await _isBackendAlive(baseUrl)) {
            _process = proc;
            _startedByUs = true;
            _runningPort = port;
            return true;
          }
        }
        try {
          proc.kill();
        } catch (_) {}
      } catch (_) {
        try {
          proc?.kill();
        } catch (_) {}
      }
    }
    return false;
  }

  /// Gracefully terminates our managed sidecar (including child FFmpeg/aria2c/PyInstaller processes)
  /// so app exit leaves no orphan processes or stale port locks.
  Future<void> stopGracefully() async {
    final proc = _process;
    if (!_startedByUs || proc == null || _stopping) return;
    _stopping = true;
    final childPid = proc.pid;
    try {
      if (Platform.isWindows) {
        // Kill the entire process tree (PyInstaller bootloader + inner Python + FFmpeg/aria2c)
        // cleanly so _MEI temp unpack dir & child workers are not orphaned.
        await Process.run(
          'taskkill',
          ['/T', '/PID', '$childPid'],
        ).timeout(const Duration(seconds: 2)).catchError(
            (_) => ProcessResult(0, 1, '', ''));
        final exited = await proc.exitCode
            .then((_) => true)
            .timeout(const Duration(milliseconds: 800), onTimeout: () => false);
        if (!exited) {
          await Process.run(
            'taskkill',
            ['/F', '/T', '/PID', '$childPid'],
          ).timeout(const Duration(seconds: 2)).catchError(
              (_) => ProcessResult(0, 1, '', ''));
        }
      } else {
        proc.kill(ProcessSignal.sigterm);
        final exited = await proc.exitCode
            .then((_) => true)
            .timeout(const Duration(milliseconds: 2200), onTimeout: () => false);
        if (!exited) {
          proc.kill(ProcessSignal.sigkill);
        }
      }
    } catch (_) {
      try {
        proc.kill();
      } catch (_) {}
    } finally {
      _process = null;
      _startedByUs = false;
      _runningPort = null;
      _stopping = false;
    }
  }

  void dispose() {
    final proc = _process;
    if (!_startedByUs || proc == null) return;
    final childPid = proc.pid;
    _process = null;
    _startedByUs = false;
    _runningPort = null;
    try {
      if (Platform.isWindows) {
        Process.runSync('taskkill', ['/F', '/T', '/PID', '$childPid']);
      } else {
        proc.kill(ProcessSignal.sigterm);
      }
    } catch (_) {
      try {
        proc.kill();
      } catch (_) {}
    }
  }
}
