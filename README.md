# OmniDown v3.0

**OmniDown v3.0** 是一款全面对标 **Downie 4/5**、**Cobalt**、**Seal / YTDLnis**、**Stacher** 与 **TikTokDownloader** 的全平台无水印视频、音频、字幕与图文下载器，覆盖 **macOS、Windows、Linux、Android、Web/PWA 及 Chrome/Edge 浏览器扩展**。

---

## 核心特性 (v3.0 Full Feature Matrix)

### 1. 六大引擎无水印解析管道（v3.0 扩展）
- **抖音 (Douyin)**：`v.douyin.com` 短链追踪 → `_ROUTER_DATA` / `RENDER_DATA`（含 Playwright 移动端兜底）→ `playwm` 转无水印 `play` H.264 / `snssdk` 原画流、图文原图集、LivePhoto 与原声 BGM，支持**博主主页与合集嗅探**。
- **小红书 (Xiaohongshu / RedNote)**：保留 `xsec_token` → 兼容国内外 `window.__INITIAL_STATE__` → 无水印 `masterUrl` 视频、`originVideoKey` 原画、多图 ZIP 打包、实况 LivePhoto 与博主主页。
- **快手 (Kuaishou · v3.0 新增)**：`v.kuaishou.com` / `short-video` → 解析 `__APOLLO_STATE__` / `INIT_STATE` 多码率 `adaptationSet` 1080P 无水印流与 `atlas` 原图集。
- **微博 (Weibo · v3.0 新增)**：支持 `weibo.com`、`m.weibo.cn`、`1034:...` 视频号 → 多码率 `playback_list`（最高 4K / 1080P）、九宫格原图、微博实况 LivePhoto 以及 **微博博主主页免浏览器极速采集**。
- **X / Twitter**：`vxtwitter` / `fxtwitter` + `yt-dlp` 双通道融合，支持单条推文多视频选集、**动图一键导出真 `.GIF`** 与原画多图。
- **通用站点 (1000+)**：`yt-dlp` + **UGE (User-Guided Extraction) 无头浏览器深度媒体流嗅探**兜底。

### 2. 创作者生产力工坊与高速引擎（v2.2 新增）
- **时间轴片段精准裁剪 (`00:10 ~ 00:45`) & 章节快选**：支持 HTTP Range 流式截取任意时间区间，点击 YouTube/B站章节标签一键自动填入起止时间。
- **Cobalt 级全格式矩阵**：
  - 视频：`兼容 H.264 (.mp4)`、`原流极速封装 (.mp4)`、**`纯画面静音流 (.mp4)`**、**`调色板优化高清真动图 (.gif)`**；
  - 音频：**`MP3 320k`**、**`M4A 原生`**、**`FLAC 无损`**（均自动内嵌专辑封面与 ID3/Vorbis 标签）、**`WAV 剪辑原声`**、**`OPUS`**。
- **内封软字幕 (`mov_text`) 与外挂 `.SRT`**：既可独立下载 WebVTT 自动转换的 `.SRT`，也可一键将多语言软字幕直接封入 `.mp4` 容器。
- **SponsorBlock 智能去广告**：自动识别 YouTube 与 Bilibili（`bsbsb.top`）恰饭口播/片头片尾广告段，转码时通过 FFmpeg 滤镜精准剔除。
- **Aria2 多线程分块提速 & HLS 多协程并发拉流**：全片任务自动调用 `aria2c -x 8 -s 8` 多连接预拉取及 `.m3u8` 8 协程并发拉分片。

### 3. 工程稳健性、移动端闭环与安全部署（v2.1 新增）
- **桌面安装包真·零依赖开箱 + 在线热更新**：
  - GitHub Actions 通过 `imageio-ffmpeg` 将**静态编译版 `ffmpeg` 直接内嵌至 macOS `.dmg` 与 Windows `.zip` 的 Sidecar 二进制**，全新电脑无需安装任何外部依赖即可双击运行；
  - 内置 **SHA-256 校验纯 Python Wheel 在线热更新器**（`POST /api/v1/system/update-ytdlp`），无需安装 Python/pip、无需重下客户端即可随时热更 `yt-dlp` 解析规则。
- **本机桌面浏览器 Cookie 一键直读**：桌面端支持一键从本机 Chrome / Edge / Brave / Firefox / Safari 导入全平台已登录 Cookie（无需打开 F12 复制）。
- **Android 原生体验闭环**：
  - 下载落盘后自动触发 `MediaScannerConnection` **秒级刷新系统相册**（微信/剪映立即可见）；
  - **系统通知栏实时下载进度条** + `PARTIAL_WAKE_LOCK` 后台下载防休眠保活；
  - **纯本地离线解析兜底 (`OfflineExtractor`)**：户外 5G 无服务端连接时，手机本地依然可直接无水印解析下载抖音、小红书、X 与微博公开分享链接。
- **SQLite 持久化、增量去重账本与公网安全鉴权**：
  - `backend/data/omnidown.db` (WAL) 持久化下载 Token（服务重启不丢任务）与历史已下载账本（主页/列表支持一键**「仅选未下载 · 增量追更」**）；
  - 支持环境变量 `OMNIDOWN_API_KEY` 访问密钥保护、每 IP 滑动窗口限流与 `/tmp` 临时缓存配额自动清理。

---

## 快速启动 (Quick Start)

### 1. Docker Compose（服务端 / NAS 部署，支持可选访问密码）
```bash
OMNIDOWN_API_KEY=your_optional_secret docker compose up -d --build
```

### 2. 本地运行后端 + Web/PWA
```bash
cd backend
python3 -m pip install -r requirements.txt
export PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright
uvicorn app.main:app --host 0.0.0.0 --port 8080
```

### 3. 构建原生客户端 (Flutter)
```bash
cd client_flutter
flutter pub get
flutter build apk --release      # Android APK (分享直达 + 相册刷新 + 通知栏进度 + 离线解析)
flutter build macos --release    # macOS (.dmg 菜单栏常驻 + 置顶悬浮 + 内嵌 FFmpeg/Sidecar)
flutter build windows --release  # Windows (置顶悬浮 + 内嵌 FFmpeg/Sidecar)
flutter build linux --release    # Linux GTK 桌面端
```
