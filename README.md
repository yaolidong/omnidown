# OmniDown v2.0

**OmniDown** 是一款对标 **Downie 4/5**、结合 **Cobalt** 与 **Seal** 设计优势的跨平台无水印视频与图文下载器，全面覆盖 **macOS、Windows、Linux、Android、Web/PWA 及 Chrome/Edge 浏览器扩展**。

OmniDown v2.0 is a cross-platform watermark-free video, audio, subtitle & gallery downloader supporting **X (Twitter)**, **抖音 (Douyin)**, **小红书 (Xiaohongshu / RedNote)**, and **1000+ universal sites** (`yt-dlp` + User-Guided Extraction `UGE` sniffer).

---

## 核心特性 (v2.0 Feature Highlights)

### 1. 多引擎无水印解析管道
- **抖音 (Douyin)**：`v.douyin.com` 短链追踪 → `_ROUTER_DATA` / `RENDER_DATA`（含 Playwright 移动端兜底）→ `playwm` 转无水印 `play` H.264 / `snssdk` 原画流，同时支持图文原图集、LivePhoto 实况视频与原声 BGM。
- **小红书 (Xiaohongshu / RedNote)**：保留 `xsec_token` 参数 → 兼容 `xiaohongshu.com` 与海外 `rednote.com` `window.__INITIAL_STATE__` → 无水印 `masterUrl` 视频、`originVideoKey` 原画、多图 ZIP 一键打包与实况 LivePhoto。
- **X / Twitter**：`api.vxtwitter.com` / `api.fxtwitter.com` + `yt-dlp` 多码率双通道融合，完整支持**单条推文多视频选集**、GIF 与原画多图。
- **通用站点 (1000+)**：最新 `yt-dlp` + `ffmpeg` 支持 YouTube / Bilibili 等播放列表与多 P 选集、字幕提取及 DASH/HLS 音视频无损合并。

### 2. 对标 Downie 4 的进阶全链路能力 (v2.0 新增)
- **Chrome / Edge Manifest V3 浏览器扩展 (`browser_extension/`)**：
  - 右键菜单与工具栏弹窗**一键发送当前页面至 OmniDown**；
  - **自动提取当前浏览器已登录 Cookie** 随请求同步（无需手动在 DevTools 复制 Cookie，轻松应对抖音/小红书/B站/YouTube 登录态风控）；
  - **标签页内 UGE 媒体流直接嗅探**：扫描当前 DOM `<video>` / `<source>` 与 Performance Resource 捕获的 `.m3u8` / `.mp4` 流一键导入下载。
- **下载队列调度与断点续传控制**：
  - 支持任务**暂停、基于 `HTTP Range` (`.part`) 的断点续传、取消**；
  - 可配置最大并发下载数（`1 ~ 5`）；
  - Web 端**超大文件（如 4K 视频）自动切换浏览器原生流式直下**，避免内存 `Blob` 峰值占用。
- **播放列表 / 多 P 合集 / 多视频推文选集弹窗**：
  - 点击「列表/多P」（`POST /api/v1/playlist/inspect`）即可展开全部分集，支持全选、反选与按需批量入队。
- **后处理工作流（字幕 / MP3 封面标签 / 强制 H.264 / 实时进度）**：
  - **外挂字幕下载**：自动识别多语言字幕并实时将 WebVTT 转换为标准 `.SRT`（`GET /api/v1/subtitle`）；
  - **MP3 音乐内嵌专辑封面与 ID3v2 标签**：提取音频时自动拉取视频封面并写入 `APIC` 封面图及 `Title` / `Artist` / `Album` 元数据；
  - **强制 H.264 兼容转码**：针对 VP9 / AV1 编码视频一键转换为 Premiere / Final Cut / QuickTime 原生兼容的 H.264 MP4；
  - **异步 FFmpeg 进度队列**（`/api/v1/jobs`）：前端实时轮询显示服务端合成/转码百分比。
- **自定义保存目录与动态命名模板**：
  - 支持 `{platform}`、`{author}`、`{title}`、`{quality}`、`{date}` 变量与按平台自动分子目录（内置防路径穿越清洗）。
- **UGE (User-Guided Extraction) 网页媒体流深度嗅探**：
  - 对 `yt-dlp` 未覆盖的小众网站，支持后端无头浏览器网络层嗅探（`POST /api/v1/uge/sniff`）+ 页面预览截图，解析失败卡片提供一键「尝试 UGE 深度嗅探提取」兜底按钮。
- **原生桌面深度集成与独立 Sidecar 自启动**：
  - **macOS**：系统顶部菜单栏常驻图标（`↓ OmniDown`，关闭主窗口后台待命、一键从剪贴板解析）、窗口置顶悬浮（Always-on-Top）、迷你拖拽悬浮窗、浏览器链接直接拖入窗口解析；
  - **Windows / Linux**：窗口置顶（`HWND_TOPMOST` / GTK `keep_above`）、迷你悬浮窗模式、下载完成后**一键「打开文件」与「打开所在文件夹」**（Finder `open -R` / Explorer `/select,`）；
  - **双击即用 Sidecar**：GitHub Actions 自动用 PyInstaller 将后端打包为 `omnidown-server` 内嵌进 macOS `.dmg` 与 Windows `.zip`，客户端启动时由 `OmniDownSidecarManager` 自动拉起本地解析服务。

---

## 快速启动 (Quick Start)

### 方式 1：Docker Compose（推荐服务端 / NAS 部署）
```bash
docker compose up -d --build
```
访问 `http://localhost:8080` 即可使用 Web/PWA、下载 Android APK 与浏览器扩展 ZIP。

### 方式 2：本地运行后端 + Web/PWA
```bash
cd backend
python3 -m pip install -r requirements.txt
export PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright  # 若使用预装浏览器
uvicorn app.main:app --host 0.0.0.0 --port 8080
```

### 方式 3：安装 Chrome / Edge 浏览器扩展
1. 在 OmniDown Web 顶部点击「客户端与扩展」下载 `omnidown-browser-extension.zip` 并解压（或直接选择仓库内 `browser_extension/` 目录）；
2. 打开浏览器 `chrome://extensions` 或 `edge://extensions`，开启右上角**开发者模式**；
3. 点击**加载已解压的扩展程序**，选择解压后的目录即可。

### 方式 4：运行 / 构建原生客户端 (Flutter)
```bash
cd client_flutter
flutter pub get
flutter build apk --release      # Android APK (支持系统分享菜单 ACTION_SEND)
flutter build macos --release    # macOS (含菜单栏常驻、置顶、拖拽与 Sidecar)
flutter build windows --release  # Windows (含置顶悬浮窗与 Sidecar)
flutter build linux --release    # Linux GTK 桌面端
```

---

## 跨平台 CI/CD 与自动打包

推送代码至 GitHub 后，`.github/workflows/release-all-platforms.yml` 会自动执行：
1. **Backend Tests & Browser Extension**：运行 36 项 `pytest` 自动化测试并打包 **`OmniDown-Browser-Extension.zip`**；
2. **Build Android APK**：静态分析、`flutter test` 并构建 **`OmniDown-Android.apk`**；
3. **Build macOS (.dmg + Sidecar)**：PyInstaller 打包 `omnidown-server` 内嵌至 `.app/Contents/MacOS/` 并封装 **`OmniDown-macOS.dmg`**；
4. **Build Windows (x64 + Sidecar)**：PyInstaller 打包 `omnidown-server.exe` 内嵌至 Release 目录并封装 **`OmniDown-Windows-x64.zip`**；
5. 推送 `v*` 标签时自动汇总全部产物发布 GitHub Release。

---

## 运维诊断 Skill 与安全说明

- **内置诊断 Skill**：`.agents/skills/omnidown-extractor-ops`，支持命令行一键诊断平台提取状态：
  ```bash
  python3 .agents/skills/omnidown-extractor-ops/scripts/diagnose_url.py "https://x.com/CTVJLaidlaw/status/1600649710662213632"
  ```
- **安全边界**：全入口 `validate_public_url` SSRF 防护；流式代理仅接受后端签发的不透明短时 `token`；动态路径模板严格过滤 `..` 路径穿越；Cookie 本地 `0600` 权限存储且接口脱敏展示；Android `ACTION_SEND` 仅读取纯文本链接，杜绝 Intent 重定向风险。
