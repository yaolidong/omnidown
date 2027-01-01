# OmniDown 下一代双核升级设计（引擎代差 + NAS 离线媒体库闭环）

## 目标与意图

在保留现有 3.6.1 稳定性修复、小红书原画+字幕、微信公众号全媒体、抖音下架识别与全部既有安全边界的前提下，将 OmniDown 从“优秀的客户端拉流下载器”升级为具备 **NAS 服务端离线归档媒体库 + 电影级 MP4/字幕/弹幕交付 + 硬件加速 + 零手动级联嗅探与扩展被动捕获** 的全栈下载系统。

## 全局约束与安全边界

- 保留当前工作树中全部未提交改动与既有接口兼容性，不触碰真实账号、凭据或生产 NAS 数据。
- 严格禁止简化实现：硬件编码探测必须经过真实 FFmpeg 编码校验，MP4 元数据/封面/章节必须真实写入并可被 FFprobe 验证，B 站弹幕 ASS 转换必须包含防重叠轨道碰撞排版，NAS 落盘必须原子写入并生成 Emby/Jellyfin 兼容 `.nfo`。
- 安全纵深防御不降级：
  - 所有出站 HTTP 请求（含通知 Webhook、备用 CDN、弹幕拉取）必须经过 `validate_public_url` SSRF 校验及跨站请求头隔离（`scoped_headers` / `public_headers`）。
  - NAS 落盘目录固定限制在 `OMNIDOWN_DOWNLOAD_DIR`（默认 `<data_dir>/downloads`）内，严格拒绝 `..`、绝对路径、符号链接逃逸；所有 `/api/v1/nas/*`、`/api/v1/settings/notifications*`、`/api/v1/events`、`/api/v1/queue/push` 均在 `OmniDownSecurityMiddleware` 保护下，未设 `OMNIDOWN_API_KEY` 时只允许 loopback 访问。
  - 订阅自动归档严格保持匿名读取，不读取用户 Cookie，不持久化小红书 `xsec_token` 签名。
  - 保持现有 500+ 后端离线测试与浏览器扩展测试 100% 兼容通过。

## 架构方案对比与选型

1. **方案 A（仅做纯前端/客户端增强）**：只加 Web/Flutter 界面与元数据提示，无法解决 NAS 离线下载、手机关屏挂机、服务器硬件转码与被动流嗅探等核心痛点，难以形成代差。
2. **方案 B（引入独立 Redis/Celery + 外部媒体服务器）**：部署沉重，破坏 OmniDown 单容器/单 Sidecar 零依赖开箱体验。
3. **选定方案 C（单进程高内聚模块化双核架构）**：复用现有 FastAPI + SQLite WAL + 有界 `asyncio.Semaphore` 任务调度 + `OmniDownSecurityMiddleware`，拆分为职责清晰的新模块：`hwaccel.py`、`media_metadata.py`、`danmaku.py`、`notifications.py`、`events.py`、`nas_library.py`，并无缝接入 `proxy.py`、`subtitles.py`、`subscriptions.py`、`extractors/`、`backend/web/`、`browser_extension/`、`client_flutter/`。零外部基础设施依赖，Docker 与桌面 Sidecar 均可开箱运行。

## 核心模块详细设计

### 1. 硬件加速自动探测与多 CDN 全链路容灾
- `backend/app/hwaccel.py`：探测当前 FFmpeg 可用的 H.264 硬件编码器（macOS `h264_videotoolbox`；Linux/Windows 依次 `h264_nvenc`、`h264_qsv`、`h264_vaapi`、`h264_amf`；兜底 `libx264`），使用 1 帧真实 `lavfi` 编码测试验证宿主机驱动可用性并缓存结果。支持 `OMNIDOWN_HWACCEL=auto|off|<encoder>`。转码失败时自动回退 `libx264`。
- `backend/app/proxy.py` & `backend/app/accelerator.py`：
  - `_resolve_reachable_url` 对多 CDN `candidate_urls` 依次执行 `validate_public_url` + 探测；对于 `.m3u8` 或对 `Range: bytes=0-1023` 返回 `400/405/416` 的严格边缘节点自动降级为无 `Range` 探测，绝不误杀可用流；
  - `_prefetch_with_fallback` 在 Aria2 / HTTP 全量预拉阶段若首候选节点中途失败（断流/403/5xx），自动按顺序回退下一备用 CDN 完成预拉，统一覆盖 `/stream`、`_mux_or_transcode_mp4`、`_build_audio_file`、`convert_video_to_gif`、`_process_job`、`/zip` 与 NAS 离线归档。

### 2. 电影级 MP4 元数据、内嵌封面、语言码标准与章节写入
- `backend/app/media_metadata.py`：
  - `build_ffmetadata_text` / `write_ffmetadata_file`：生成严格转义的 `FFMETADATA1` 文件，支持按裁剪或 SponsorBlock 保留区间 `keep_intervals` 自动重映射章节起止时间并剔除被剪片段；
  - `normalize_iso639_2(lang: str | None) -> str`：将 BCP-47 字幕语言标签（如 `zh-Hans`/`zh-CN`/`en-US`/`ja`/`ko`）映射为 MP4 `mov_text` 合法的 3 字母 ISO-639-2 语言码（`zho`/`eng`/`jpn`/`kor` 等），避免 `zh-` 等非法截断码；
  - `remux_mp4_with_metadata(...)`：对渐进式直下 MP4 以零重编码 `-c copy` 快速写入容器元标签、章节与 `attached_pic` 封面（封面异常自动降级无封面重试）。
- `ProxyEntry` 新增 `chapters: list[dict[str, Any]]`、`meta_description: str | None` 与 `danmaku_cid: str | None`；全部 6 个专用提取器（抖音、小红书、微信、X、微博、快手）与 `universal_ytdlp.py` 统一透传 `meta_description`。
- `_mux_or_transcode_mp4` 在无需 `aac_adtstoasc` 时先尝试保留封面去除 `aac_adtstoasc`，避免普通 DASH MP4+M4A 合流误丢封面。

### 3. 双语合并字幕、带时间戳逐字稿与 B 站原生弹幕引擎
- `backend/app/subtitles.py`：扩展通用字幕解析（SRT/VTT/TTML/JSON3）为规范 `SubtitleCue`；实现 `cues_to_srt`、`cues_to_vtt`、`merge_bilingual_srt`（按时间轴重叠智能对齐主/副字幕）与 `cues_to_markdown` / `cues_to_text`（按停顿聚合段落并输出 `[MM:SS]` 时间戳逐字稿）。
- `/api/v1/subtitle` 支持 `format=srt|vtt|md|txt` 与可选 `secondary_token`（`srt`/`vtt`/`md`/`txt` 均完整支持双语输出与标准格式转换）；`/api/v1/jobs` 支持 `secondary_subtitle_token` 内封双语软字幕并写入规范 ISO-639-2 语言码与轨道标题。
- `backend/app/danmaku.py`：解析 B 站 `cid` 与公开弹幕 XML（兼容 raw deflate / zlib / gzip / plain XML），实现防重叠轨道分配的滚动/顶部/底部弹幕 `danmaku_to_ass` 转换器并清理标题/字体名换行防止破坏 `[Script Info]`；`fetch_bilibili_danmaku_xml` 验证响应为有效 XML（拦截 HTTP 200 风控 JSON）后再返回，否则自动回退备用弹幕接口；`universal_ytdlp.py` 解析 B 站视频时自动注入 `danmaku_url` 与 `ProxyEntry.danmaku_cid`。

### 4. NAS 服务端离线直存媒体库、安全播放票据与多通道完工推送
- `backend/app/notifications.py`：支持 Bark、Telegram Bot、通用 Webhook 三种通道，配置以 `0600` 权限持久化于 `<data_dir>/notifications.json`，接口仅返回脱敏摘要；支持显式清除单通道凭据（`clear_bark`/`clear_telegram`/`clear_webhook`）；发送前强制校验 `validate_public_url`。
- `backend/app/security.py`：保持 `/stream`、`/zip`、`/audio`、`/gif`、`/subtitle`、`/danmaku`、`/events`、`/jobs/*/download`、`/clients/*` 及 `?download=true` 严格单次票据（Single-use）；同时针对已开启 API Key 时的 `<video>` 内联分片播放（仅限 `/api/v1/nas/files/{id}` 无查询参数及 `/cover`），签发严格绑定该单文件只读 GET 路径的短周期可续传播放票据（默认 900s），解决浏览器 `Range` 拖动播放二次请求 401 断流问题且不扩大任何 API 权限。
- `backend/app/nas_library.py`：
  - SQLite `nas_downloads` 表持久化离线任务与入库媒体索引；有界并发 worker（`OMNIDOWN_NAS_CONCURRENCY`，默认 2）；路由生命周期 `lifespan` 在启动时将上次服务中断残留的 `queued`/`running` 孤儿任务标记为 `failed`（可一键重试），关闭时优雅取消活动任务。
  - `_assert_inside_root` 在 `.resolve()` 之前先对未解析路径的每一级段执行 `is_symlink()` 检查，再以 `.resolve().is_relative_to(root_res)` 双重阻断路径穿越与符号链接逃逸。
  - `POST /api/v1/nas/save` 支持传 `token` 或直接传 `url`，`direct` 模式在拉取时走 `_prefetch_with_fallback` 多 CDN 容灾、执行 `verify_media_output` 校验拦截上游 HTML 错误页、并对渐进式 MP4 零重编码写入容器元数据与 `attached_pic` 封面。
  - 图集归档按真实目录路径自动编号去重（`dir`, `dir_2`…），并在 `extra_paths_json` 或目录归属下保证 `DELETE ?delete_files=true` 彻底清理图集全部图片、实况视频与 `.nfo`。
  - 落盘产物包含：主媒体文件、同名封面 `.jpg`、同名外挂字幕 `.srt` / B 站弹幕 `.danmaku.ass`（即使仅传 `token` 也通过 `ProxyEntry.danmaku_cid` 触发）、以及 Emby/Jellyfin/Kodi 兼容 `<stem>.nfo`；完成后自动写入 `download_archive` 并发送通知及 SSE 更新。
  - `docker-compose.yml` 补充 `OMNIDOWN_DOWNLOAD_DIR=/app/downloads` 及 `./downloads:/app/downloads` 挂载。

### 5. 自动级联 UGE、SSE 实时事件流、订阅自动入库与全端升级
- `extractors/__init__.py` & `main.py`：`ExtractRequest` 新增 `auto_uge_fallback: bool = True`，通用站点 `yt-dlp` 失败时自动级联 UGE 深度嗅探；`/api/v1/health` 补入 `weixin` 平台；`/api/v1/system/diagnostics` 和 `/api/v1/system/engine` 暴露硬件编码器与 NAS 状态。
- `backend/app/events.py`：异步 SSE 事件总线，提供 `GET /api/v1/events` 与 `POST /api/v1/queue/push`，推送 `queue_push`、`nas_update`、`nas_deleted`、`subscription_update`。
- `subscriptions.py`：新增 `auto_nas` 列与 `POST /api/v1/subscriptions/{key}/auto-nas` 开关，发现新作时可选自动触发匿名 NAS 离线归档（严格校验域名/无片段、不读 Cookie、不落库 `xsec_token`）。
- `browser_extension/`：
  - `manifest.json` 启用 `webRequest`；
  - `background.js` 在 MV3 Service Worker 唤醒时先串行从 `chrome.storage.session` 水合 `capturedStreams` 再更新，防止休眠重启覆盖其他标签页记录；`tabs.onUpdated` 同时清理同页刷新（`status: "loading"`）和 SPA 切页（`changeInfo.url` 变化）；提供 `OMNIDOWN_GET_CAPTURED_STREAMS`、`OMNIDOWN_PUSH_TO_QUEUE`、`OMNIDOWN_SAVE_TO_NAS` 消息及右键直存 NAS 角标状态反馈；
  - `popup.js` 打开时在「UGE 嗅探流」按钮展示当前页已被动捕获数，融合后台捕获流 + 页面 DOM 扫描，新增「推送至工作台」「直接存到 NAS」按钮，100% 保留 `test_extension_popup.py` 全部安全不变量。
- `backend/web/`：统一升级静态资源版本号至 `?v=3.6.1-r4` 与 SW 缓存名 `omnidown-shell-v3.6.1-r4`；`app.js` 在健康检查后建立 SSE、支持指数退避自动重连、保存 API Key 后自动重连、响应 `nas_deleted`、关闭 NAS 弹窗时销毁播放器实例停止音视频；`nas.js` 支持三标签管理与通知通道一键清除；`subscriptions.js` 集成「自动存 NAS」开关。
- `client_flutter/lib/`：顶栏新增 NAS 队列直达按钮；`_openNasTasksSheet()` 支持链接直推 NAS、刷新、重试、取消与删文件（完整对接 `retryNasTask`/`deleteNasTask`）；`_openCreatorStudioSheet()` 同步补齐双语副字幕内封与「交由 NAS 离线处理」入口。

## 验证策略

每个模块严格遵循 TDD（先写失败测试 → 观测失败 → 完整实现 → 观测通过），最终执行：
1. 后端全量离线回归（`uv run --with-requirements requirements.txt pytest`）；
2. 真实 FFmpeg 端到端产出验证（用真实 FFprobe 检查输出 MP4 的 metadata、chapters、attached_pic、硬件/软件编码、双语 mov_text 字幕、B 站弹幕 ASS 文件、NAS 落盘 `.nfo`/封面/字幕目录结构）；
3. Node 语法与扩展单元测试 + Playwright 离线扩展弹窗与 Web 联测。
