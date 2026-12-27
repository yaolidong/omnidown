# OmniDown

**OmniDown** 是一款受 **Downie 4/5**、**Cobalt** 与 **Seal** 启发的跨平台无水印视频与图文下载器，覆盖 **macOS、Windows、Android 与 Web/PWA**。

OmniDown is a Downie / Cobalt / Seal inspired cross-platform watermark-free video & media downloader supporting **X (Twitter)**, **抖音 (Douyin)**, **小红书 (Xiaohongshu / RedNote)**, and **1000+ universal sites** via `yt-dlp`.

---

## 核心特性 (Features)

- **Downie 风格极简交互**：顶部智能 Omnibox（支持拖拽链接至窗口、全局 `Cmd/Ctrl+V`、分享口令自动清洗与多行批量解析）+ 任务队列卡片流 + 底部全局预设栏。
- **多引擎无水印解析管道**：
  - **抖音 (Douyin)**：`v.douyin.com` 短链追踪 → `_ROUTER_DATA` / `RENDER_DATA`（含 Playwright 移动端兜底）→ `playwm` 转无水印 `play` H.264 / `snssdk` 原画流，同时支持图文原图集、LivePhoto 与原声 BGM。
  - **小红书 (Xiaohongshu / RedNote)**：保留 `xsec_token` 参数 → 解析 `window.__INITIAL_STATE__`（自动清洗 JS `undefined`）→ 无水印 `masterUrl` 视频、`originVideoKey` 原画、多图 ZIP 打包与实况 LivePhoto。
  - **X / Twitter**：`api.vxtwitter.com` 秒级直出 + `yt-dlp` 多码率双通道融合，支持视频、GIF 与多图。
  - **通用站点 (1000+)**：最新 `yt-dlp` + `ffmpeg` 支持 DASH/HLS 音视频无损合并与纯 MP3 音频提取。
- **防盗链流式代理**：`/api/v1/stream`（带 HTTP Range 断点续传与安全 token 校验，杜绝 SSRF 开放代理）、`/api/v1/thumb`、`/api/v1/audio`（FFmpeg 转 MP3）、`/api/v1/zip`（图集一键打包）。
- **Android 系统分享菜单直达**：原生 Flutter Android 端注册 `ACTION_SEND` (`text/plain`)，在抖音/小红书/X 点击「分享 → OmniDown」即可直接唤起解析。
- **PWA Share Target**：Web 端支持一键安装到 Mac / Windows / Android 桌面与主屏幕。

---

## 快速启动 (Quick Start)

### 方式 1：Docker Compose（推荐）
```bash
docker compose up -d --build
```
访问 `http://localhost:8080` 即可使用 Web/PWA 与 API。

### 方式 2：本地运行后端 + Web/PWA
```bash
cd backend
python3 -m pip install -r requirements.txt
export PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright  # 若使用预装浏览器
uvicorn app.main:app --host 0.0.0.0 --port 8080
```

### 方式 3：运行 / 构建原生客户端 (Flutter)
```bash
cd client_flutter
flutter pub get
flutter build apk --release      # Android APK
flutter build macos --release    # macOS (需在 macOS 环境或通过 GitHub Actions)
flutter build windows --release  # Windows (需在 Windows 环境或通过 GitHub Actions)
flutter build linux --release    # Linux 桌面端
```

---

## 跨平台 CI/CD 与打包

推送代码至 GitHub 后，`.github/workflows/release-all-platforms.yml` 会自动：
1. 运行后端 `pytest` 单元测试与接口测试；
2. 构建 **`OmniDown-Android.apk`**（`ubuntu-latest`）；
3. 构建 **`OmniDown-macOS.dmg`**（`macos-latest`）；
4. 构建 **`OmniDown-Windows-x64.zip`**（`windows-latest`）；
5. 推送 `v*` 标签时自动发布 GitHub Release。

---

## 运维与诊断 Skill

项目内置自定义 Agent Skill `.agents/skills/omnidown-extractor-ops`，也可直接命令行调用诊断脚本：
```bash
python3 .agents/skills/omnidown-extractor-ops/scripts/diagnose_url.py "https://x.com/CTVJLaidlaw/status/1600649710662213632"
```

---

## 安全说明

- 所有解析入口均经过 `validate_public_url` SSRF 校验，拒绝本地/私网/元数据地址。
- 流式代理仅接受后端签发的不透明短时 `token`，不直接代理外部传入的任意 URL。
- 用户可选配置的平台 Cookie 存储在 `backend/data/cookies.json`（权限 `0600`，已在 `.gitignore` 中忽略），`GET /api/v1/settings/cookies` 仅返回脱敏状态预览。
- Android `ACTION_SEND` 入口仅读取 `text/plain` 的 `EXTRA_TEXT` 字符串并做长度限制，不执行任何 Intent 重定向。
- 仅用于个人合法合规的学习、备份与素材管理，请遵守各平台用户协议及版权规定。
