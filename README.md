# OmniDown v4.0.0

**OmniDown v4.0.0** 是一款全面对标 **Downie 4/5**、**Cobalt**、**Seal / YTDLnis**、**Stacher** 与 **TikTokDownloader** 的全平台无水印视频、音频、字幕与图文下载器，覆盖 **macOS、Windows、Linux、Android、Web/PWA 及 Chrome/Edge 浏览器扩展**，并内置 **NAS 服务端离线归档媒体库**。

---

## 4.0.0 引擎代差升级与 NAS 离线媒体库闭环

- **NAS 服务端离线直存与媒体库闭环**　新增 `/api/v1/nas/save`、`/api/v1/nas/tasks`、`/api/v1/nas/library` 与 `/api/v1/nas/files/{id}` 全套离线归档接口（支持按模板落盘至 `OMNIDOWN_DOWNLOAD_DIR`，原子重命名防损坏，自动生成封面 `.jpg`、外挂 `.srt`/双语字幕、B 站 `.danmaku.ass` 与 Emby/Jellyfin/Kodi 兼容 `.nfo`，并支持受 API Key 保护的内联 `Range` 拖动播放票据）；内置 **Bark / Telegram / 通用 Webhook** 多通道完工推送与单通道凭据清理；博主订阅支持开启「自动存 NAS」（严格匿名模式，不落库签名）。
- **硬件加速自动探测、全链路多 CDN 容灾与电影级 MP4 交付**　启动时自动探测并 1 帧实测验证本机 H.264 硬件编码器（macOS `h264_videotoolbox` / Linux & Windows `h264_nvenc` / `h264_qsv` / `h264_vaapi` / `h264_amf`），运行异常自动无缝回退 `libx264`；多 CDN 自动故障转移统一覆盖 `/stream`、预拉、合流、转码、音频、GIF、图集 ZIP 与 NAS 直存，并兼容严格边缘节点的无 `Range` 降级探测；MP4 导出全面写入标题/作者/描述/来源/章节（裁剪与 SponsorBlock 去广告自动重映射章节时间轴）与 `attached_pic` 内嵌封面，并规范化 BCP-47 至 ISO-639-2 三字母字幕语言码。
- **双语合并字幕、带时间戳逐字稿与 B 站原生弹幕 ASS 引擎**　统一解析 SRT / WebVTT / YouTube JSON3 / TTML，支持时间轴重叠对齐的双语字幕（SRT / WebVTT 下载与 MP4 `mov_text` 软字幕内封）以及按停顿分段的 Markdown/TXT 时间戳逐字稿；新增 B 站原生弹幕 XML → ASS 渲染器（含防重叠多轨道排版与 HTTP 200 风控响应自动回退备用节点）。
- **全平台解析增强、自动级联 UGE 与扩展被动嗅探**　打通小红书 4K/1080p 原画 + SRT 字幕 + 双 UA 回退、微信公众号全媒体提取（同步补齐 `/api/v1/health` 平台条目）、抖音精准下架识别与 X/Twitter 多视频稳定性修复；通用站点失败时按 `auto_uge_fallback` 自动级联无头浏览器深度嗅探；新增 SSE 实时事件总线（`/api/v1/events`）；Chrome/Edge 扩展升级 MV3 后台被动媒体流捕获、实时角标计数、休眠会话水合与一键推送工作台/直存 NAS；Web 工作台与 Flutter 跨端同步接入 NAS 媒体库队列、工坊双语内封与逐字稿/弹幕入口。

## 3.6.1 全面审计加固与跨端可靠性修复

- **后端安全与 SSRF / 代理链路深度加固**　新增 `Host` 头 DNS Rebinding 防护（覆盖回环、Docker 桥接、局域网客户端与严格 `OMNIDOWN_ALLOWED_HOSTS` 白名单，且拦截非法 `Host` 的 `OPTIONS` 预检）；放行 HTTPS 反向代理同主机 `Origin` 并全线开启 `Sec-Fetch-Site: cross-site` 跨站保护；SSRF 阻断非规范 IP（八进制/十六进制/整数）、Unicode 点号、反斜杠、IPv6 过渡/NAT64 地址及 `curl_cffi` 逐跳重定向与 HTTPS 降级；升级 `yt-dlp[default]` 并同时启用 Deno（>=2.3.0）与 Node 22+ JS 运行时；完整支持 HTTP(S) 与 SOCKS5 代理透传至 FFmpeg / FFprobe / aria2c / Playwright，敏感代理凭据在所有报错中自动脱敏。
- **跨端登录、凭证库与 X/B 站离线提取升级**　手机离线直连 X 认证接口迁移至第一方 GraphQL，修复登录失败被误判为「已删除」的问题；B 站直连补齐 WBI 签名（支持 1080P+/大会员画质），按 Android SDK 版本过滤 AV1（API < 34）并优先 H.264；网页登录自动检测正式登录 Cookie 并跨进程防杀恢复，登出同步清理根域、`Secure` Cookie 与 `WebStorage`；修复设置页切换服务器地址时的密钥串写与读取异常误覆写，macOS Keychain 升级不再因签名变更触发 `-25293` 锁死。
- **Android 原生合流、桌面端体验与队列可靠性**　重写 Android `NativeMuxer`，保留 B 帧 PTS、视频旋转元数据、音视频交错写入、独立探测基线时间戳与协同取消，防残缺流死循环；HLS 分片下载补齐直播/多音轨校验、4 路并发拉取与在途暂停/取消即时中断；Windows 新增浏览器地址栏 OLE 拖放（支持 `.url`/`.txt` 有界读取）、关闭最小化到托盘、单实例保护与高 DPI 精简模式；macOS / Windows 安装包内置单文件 `Deno` 并修复 macOS 内外顺序签名验证与优雅退出清理。

## 3.6.0 跨端凭证、代理兼容与独立直连升级

- **手机内置网页登录与系统加密凭证库**　Android 新增内置 WebView 站点登录（支持直接采集含 `HttpOnly` 的登录态，自动拦截跳外链 App 并支持桌面/手机 UA 切换），免手动复制 Cookie；服务端密钥（`API Key`）与本机 Cookie 统一改由系统安全存储加密持久化（Android Keystore AES-256-GCM / macOS Keychain / Windows DPAPI），重启应用不再丢失；Cookie 与浏览器一键导入完整覆盖 **X、抖音、小红书、哔哩哔哩、快手、微博、YouTube** 七大平台独立域名作用域。
- **代理与 Fake-IP 环境兼容**　后端 SSRF 防护支持 `OMNIDOWN_HTTP_PROXY` 代理透传与 `OMNIDOWN_ALLOW_FAKE_IP=1` 放行本地 TUN Fake-IP（`198.18.0.0/15`），桌面端内置 Sidecar 默认兼容 Surge / Clash / Mihomo / sing-box 增强模式，同时保留私网与回环地址拦截；收紧本地 API CORS 并增加跨站 `Origin` 校验。
- **macOS / Windows 桌面体验齐平**　修复 macOS 正式 DMG 沙盒阻断内置 Sidecar 与读取浏览器 Cookie 的问题，补充 `/opt/homebrew/bin` 与父进程退出看门狗；Windows 新增系统托盘菜单与 `.url`/`.txt` 文件拖入解析；macOS / Windows 均支持原生系统文件夹选择弹窗。
- **下载成功率、报错精度与 Android 原生合流**　Docker 镜像内置单文件 `Deno` 满足 YouTube JS 运行时自检；同清晰度自动保留 H.264 / HEVC / AV1 多编码选项；修正 X `/video/N` 媒体位置索引；抖音、小红书、快手及手机直连保留真实失败原因，服务端 408 超时不再静默降级为离线直连，不支持断点续传的站点暂停时明确提示；Android 端新增零依赖原生 `MediaMuxer`，独立直连即可完成 **B 站高画质 DASH 音视频合流**与**快手未加密 HLS 转封装 MP4**。
- **队列筛选与批量操作**　下载队列新增“失败 / 下载中 / 已暂停”筛选标签，并提供“重试失败 / 全部暂停 / 全部开始”一键批量操作。

## 3.5.1 稳定性修复

- **下载队列**　同一浏览器的多个页面分别保存任务。升级后请关闭旧版页面再打开新版，避免旧页面继续写入旧队列。服务端归档提示可跨刷新保留。在播放列表中重新勾选已保存作品可以再次下载。
- **输出选择**　自动下载会核对成员、格式、画质和编码，手动选择优先。通用链接会保留网址中的作品标识。较早版本无法区分的记录可查看，但可能需要重新下载。建议客户端和服务端一起升级。
- **裁剪工坊**　输入跟随选中的视频和画质。内封字幕只适用于 MP4，切到音频或 GIF 会清除字幕选项。剪掉中间广告后，字幕按实际保留的时间段重新对齐。
- **手机直连**　B 站按分 P 核对视频，遇到多段时尝试同一分 P 的完整 MP4。无法确认时会提示连接服务端。直连保留原编码，需要 H.264 转码时请连接服务端重新解析。
- **保存与重试**　自定义路径失效后可以取消任务并改回默认目录。Android 会核对相册中已经发布的文件，导出失败可重试，取消时只清理本任务的私有暂存副本。服务端图集 ZIP 会解码检查图片和实况视频，损坏的成员会阻止整包交付。

## 3.5.0 下载与恢复

- 原生端和 Web 会保留待处理任务。重新打开后点“继续”，客户端先核对原任务、媒体成员、输出规格和本地文件。服务端进程重启时未完成的转码会标记为中断，重试会重新转码。只有强 ETag、分片摘要、长度和区间均可核对时才追加字节，否则从头下载。浏览器需要 HTTPS 或本机安全上下文才可持久化校验分片。若链接失效后找不到原规格或同一段视频，需重新选择。
- 同一作品的不同输出规格分别记录。单张图、字幕或剪辑只确认当前文件，混合帖需保存全部独立视频和完整图集。旧版记录会保留供查看，无法确认是否完整交付的记录不再自动跳过，升级后可能遇到重复下载。
- 已经交给浏览器保存的大文件由浏览器管理。请在下载列表核对文件，保存成功后再点“确认已保存”。关闭无痕窗口、清除站点数据或删除应用数据会丢失本地进度。
- Android 下载使用前台服务，进度按活动任务汇总。请允许通知。系统可能因省电限制、后台时限或强制停止中断传输，重开后可手动继续。图集按已导出的项目恢复，导出失败可重试。
- 升级会清除客户端原先明文保存的服务密钥和本机 Cookie。密钥仅在当前会话使用，请先确认能重新取得密钥。原生端手动输入的站点 Cookie 仅用于本机直连。浏览器扩展默认匿名，每次发送前单独授权。服务端主动导入的 Cookie 仍由服务端管理。
- 自建客户端请同步升级后端。访问密钥通过请求头传递，浏览器原生下载使用与具体资源绑定、90 秒有效的一次性票据。队列中仍含原链接和短期媒体地址，请保护好本机应用数据和服务端数据目录。可在设置里检查服务端 DNS、FFmpeg、FFprobe、aria2 和 Chromium。

## 3.4.1 稳定性更新

- 只有完整保存才能归档。网页交给浏览器处理后，请检查文件再点“确认已保存”。单张图片、片段和从视频提取的音频不影响整部作品的去重。旧版误记的历史需要手动复查。
- B 站分 P 独立去重。复杂 HLS 交给 FFmpeg。转码查询独立限流，遇到 429 等待后继续查询同一任务。
- 手动选择优先，自动下载在手动模式下停用。清空已完成会保留失败、排队、暂停和下载中的项目。

### Android 安装和发布

旧版 APK 使用过不同的调试证书。切换前请先备份文件，记录服务地址、偏好及待下载链接，确认数据已移出应用私有目录。系统若提示签名冲突，需要卸载旧版后安装，卸载会清除应用数据。后续请选择同一架构的固定签名安装包升级。

本地 release 构建只生成未签名 APK。受信任的 GitHub Actions 构建从两个仓库 Secret 读取 PKCS12 和口令，用仓库变量 `OMNIDOWN_ANDROID_CERT_SHA256` 核验证书。PR 不签名。只有推送版本标签时才会创建 Release。各平台独立上传文件与 SHA-256 清单，缺件可在同一运行中单独重试失败的任务。

## 核心特性

### 1. 六大引擎无水印解析管道（v3.0/v3.1）
- **抖音 (Douyin)**：`v.douyin.com` 短链追踪 → `_ROUTER_DATA` / `RENDER_DATA`（含 Playwright 移动端兜底）→ `playwm` 转无水印 `play` H.264 / `snssdk` 原画流、图文原图集、LivePhoto 与原声 BGM，支持**博主主页与合集嗅探**。
- **小红书 (Xiaohongshu / RedNote)**：保留 `xsec_token` → 兼容国内外 `window.__INITIAL_STATE__` → 无水印 `masterUrl` 视频、`originVideoKey` 原画、多图 ZIP 打包、实况 LivePhoto 与博主主页。
- **快手 (Kuaishou)**：`v.kuaishou.com` / `short-video` → 解析 `__APOLLO_STATE__` / `INIT_STATE` 多码率 `adaptationSet` 1080P 无水印流与 `atlas` 原图集（服务端与手机离线模式双支持）。
- **微博 (Weibo)**：支持 `weibo.com`、`m.weibo.cn`、`1034:...` 视频号 → 多码率 `playback_list`（最高 4K / 1080P）、九宫格原图、微博实况 LivePhoto 以及 **微博博主主页免浏览器极速采集**。
- **X / Twitter**：`vxtwitter` / `fxtwitter` + `yt-dlp` 双通道融合，支持单条推文多视频选集、**动图一键导出真 `.GIF`** 与原画多图。
- **通用站点 (1000+)**：`yt-dlp` + **UGE (User-Guided Extraction) 无头浏览器深度媒体流嗅探**兜底。

### 2. 创作者生产力工坊与高速引擎（v2.2/v3.1）
- **时间轴片段精准裁剪 (`00:10 ~ 00:45`) & DASH 音视频/软字幕多流帧级对齐**：支持 DASH 分离音视频流与内封软字幕的同步裁剪与纯音频轨直取，点击 YouTube/B站章节标签一键自动填入起止时间。
- **Cobalt 级全格式矩阵**：
  - 视频：`兼容 H.264 (.mp4)`、`原流极速封装 (.mp4)`、**`纯画面静音流 (.mp4)`**、**`调色板优化高清真动图 (.gif)`**；
  - 音频：**`MP3 320k`**、**`M4A 原生`**、**`FLAC 无损`**（均自动内嵌专辑封面与 ID3/Vorbis 标签）、**`WAV 剪辑原声`**、**`OPUS`**。
- **内封软字幕 (`mov_text`) 与外挂 `.SRT`**：既可独立下载 WebVTT 自动转换的 `.SRT`，也可一键将多语言软字幕直接封入 `.mp4` 容器。
- **SponsorBlock 智能去广告**：自动识别 YouTube 与 Bilibili（`bsbsb.top`）恰饭口播/片头片尾广告段，转码时通过 FFmpeg 滤镜精准剔除。
- **Aria2 多线程分块提速 & HLS 多协程并发拉流**：全片任务自动调用 `aria2c -x 8 -s 8` 多连接预拉取及 `.m3u8` 8 协程并发拉分片，配合有界 FFmpeg 转码并发队列防止高负载卡死。

### 3. 工程稳健性、移动端闭环与纵深安全（v2.1/v3.1）
- **桌面安装包真·零依赖开箱 + 运行期模块实时热更新**：
  - GitHub Actions 通过 `imageio-ffmpeg` 将**静态编译版 `ffmpeg` 直接内嵌至 macOS `.dmg` 与 Windows `.zip` 的 Sidecar 二进制**，并对守护进程标准输出管道自动排空防阻塞；
  - 内置 **PyPI 官方源 + SHA-256 双重校验纯 Python Wheel 在线热更新器**（`POST /api/v1/system/update-ytdlp`），热更后自动重绑定内存解析模块，零重启即时生效。
- **本机桌面浏览器 Cookie 一键直读 + 扩展鉴权同步**：桌面端支持一键从 Chrome / Edge / Brave / Firefox / Safari 导入登录 Cookie；Chrome/Edge 扩展全面支持 `API Key` 远程鉴权与精确域名边界匹配。
- **Android 10–15 原生体验闭环**：
  - 适配 Android 10–15 作用域存储，通过 `MediaStore` 后台线程无权限自动写入公共相册/音乐/下载目录（`Movies/OmniDown`、`Pictures/OmniDown`、`Music/OmniDown`），微信/剪映立即可见且卸载不丢文件；
  - **系统通知栏实时下载进度条** + `PARTIAL_WAKE_LOCK` 后台下载防休眠保活；
  - **六平台纯本地离线解析兜底 (`OfflineExtractor`)**：无服务端时手机本地可直接无水印解析下载抖音、小红书、快手、微博、B 站与 X 公开分享链接。
- **纵深安全防护与 SQLite 持久化账本**：
  - 全链路 HTTP 重定向跳点 SSRF 拦截（含 120s 域名级 DNS 缓存）、Playwright 子资源路由 SSRF 拦截、FFmpeg/Cookie 控制字符防 CRLF 注入；
  - 防 `X-Forwarded-For` 伪造限流绕过（默认仅在 `OMNIDOWN_TRUST_PROXY=1` 时信任反代头），未设 `OMNIDOWN_API_KEY` 时自动隔离本机敏感接口至环回地址并脱敏绝对路径。

---

## 快速启动 (Quick Start)

### 1. Docker Compose（服务端 / NAS 部署，支持可选访问密码）
```bash
# 在未纳入版本控制的 .env 中设置 OMNIDOWN_API_KEY，再启动服务
docker compose up -d --build
```

向局域网或公网开放前请先启用访问密钥和 HTTPS，核对 `/api/v1/health` 的 `auth_required` 为真，未认证访问 `/api/v1/archive` 应返回 401。仅在受控反向代理后启用 `OMNIDOWN_TRUST_PROXY`。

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
