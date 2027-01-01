# OmniDown 下一代双核升级实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 为 OmniDown 构建完整的硬件加速与多 CDN 全链路容灾、电影级 MP4 元数据/封面/章节写入、双语字幕/逐字稿/B 站弹幕 ASS 引擎、NAS 服务端离线直存媒体库与完工推送通知、自动级联 UGE 嗅探、SSE 实时事件流，以及浏览器扩展被动嗅探角标与 Web/Flutter 全端联动。

**Architecture:** 在现有 FastAPI + SQLite WAL + `OmniDownSecurityMiddleware` 单进程架构下，拆分为 6 个独立高内聚后端模块（`hwaccel.py`、`media_metadata.py`、`danmaku.py`、`notifications.py`、`events.py`、`nas_library.py`），并将多 CDN 容灾、MP4 封装增强、双语字幕与自动 UGE 级联接入现有管道，随后同步升级 Chrome 扩展、Web 工作台与 Flutter 客户端。

**Tech Stack:** Python 3.12, FastAPI, Pydantic v2, SQLite WAL, FFmpeg/FFprobe, httpx, curl_cffi, Vanilla JS (Web + MV3 Extension), Flutter/Dart, pytest + Playwright.

**Spec:** [2027-01-01-omnidown-v4-nextgen-design.md](../specs/2027-01-01-omnidown-v4-nextgen-design.md)

## Global Constraints

- 禁止简化实现；保留现有工作树中全部未提交改动，不破坏既有 500+ 测试与扩展/订阅安全约束。
- 所有出站 HTTP 请求（含备用 CDN、弹幕拉取、通知 Webhook）必须执行 `validate_public_url` SSRF 校验及跨站请求头隔离。
- 所有 NAS 文件写入必须限定在 `OMNIDOWN_DOWNLOAD_DIR`（默认 `<data_dir>/downloads`）内，使用原子重命名，拒绝路径穿越与符号链接逃逸。
- `/api/v1/nas/*`、`/api/v1/settings/notifications*`、`/api/v1/events`、`/api/v1/queue/push` 均需满足安全中间件认证与 loopback 隔离。
- 订阅自动归档保持严格匿名且不持久化小红书 `xsec_token`。

## Review Focus

- 硬件编码器列表存在但宿主机无可用 GPU/权限时（如容器内缺 `/dev/dri` 或无显示服务），`hwaccel.py` 必须通过真实 1 帧空跑检测并在运行时失败后无缝回退 `libx264`，绝不能让转码失败。
- 当视频存在裁剪区间或 SponsorBlock 多段剔除时，`media_metadata.py` 必须重映射章节起止时间戳并丢弃已剪除章节，且封面嵌入失败不能阻断 MP4 主流导出。
- 双语字幕合并面对不同帧率/错位时间戳、空文本、HTML 标签与 BOM 时必须生成合法单调递增 SRT，且不可丢失主语种内容；B 站弹幕 XML 包含非法控制字符或重叠弹幕洪流时必须防轨道穿透并输出合法 ASS。
- NAS 落盘遇到路径穿越模板（如 `../../etc/passwd`）、并发同名文件、符号链接目录或取消中任务时，必须严格落在安全目录内、自动编号去重、清理 `.part` 且不产生坏文件。
- 浏览器扩展被动嗅探遇到跨域 iframe、4xx/5xx、`.ts`/`.m4s` 分片或标签页切页时，必须准确过滤分片、不泄露页面 query 参数并及时清理旧标签缓存，且不破坏现有 `test_extension_popup.py` 全部用例。

---

### Task 1: 硬件编码自动探测与全链路多 CDN 容灾

**Files:**
- Create: `backend/app/hwaccel.py`
- Modify: `backend/app/proxy.py`, `backend/app/accelerator.py`, `backend/app/diagnostics.py`, `backend/app/main.py`
- Test: `backend/tests/test_hwaccel_and_failover.py`

**Interfaces:**
- Produces (`hwaccel.py`):
  - `detect_best_h264_encoder(ffmpeg_bin: str | None = None, *, force_refresh: bool = False) -> dict[str, Any]`
  - `h264_encode_args(encoder: str, *, crf: int = 22, stream_spec: str = "v") -> list[str]`
  - `reset_hwaccel_cache_for_tests() -> None`
- Produces (`proxy.py`):
  - `_resolve_reachable_url(entry: ProxyEntry, candidates: list[str] | None = None) -> str`（支持严格 CDN 拒绝 Range 时降级无 Range 探测）
  - `_prefetch_with_fallback(entry: ProxyEntry, tmp_dir: str, filename: str, *, candidates: list[str] | None = None, use_aria2: bool = True, is_hls: bool = False, on_segment_progress=None) -> tuple[str, str]`（探测通过但全量预拉失败时自动切备用 CDN）
  - `_mux_or_transcode_mp4`：在 `aac_adtstoasc` 不适用时优先保留 `attached_pic` 去除 `aac_adtstoasc` 重试

- [x] **Step 1: Write failing tests in `backend/tests/test_hwaccel_and_failover.py`**
- [x] **Step 2: Run test to verify it fails**
- [x] **Step 3: Implement & harden `hwaccel.py`, `proxy.py`, `accelerator.py`, `diagnostics.py`, `main.py`**
- [x] **Step 4: Run tests to verify pass**

---

### Task 2: 电影级 MP4 元数据、内嵌封面、语言码标准与章节写入

**Files:**
- Create: `backend/app/media_metadata.py`
- Modify: `backend/app/proxy.py`, `backend/app/extractors/universal_ytdlp.py`, `backend/app/extractors/weixin.py`, `backend/app/extractors/douyin.py`, `backend/app/extractors/xiaohongshu.py`, `backend/app/extractors/twitter_x.py`, `backend/app/extractors/weibo.py`, `backend/app/extractors/kuaishou.py`
- Test: `backend/tests/test_media_metadata.py`

**Interfaces:**
- Produces (`media_metadata.py`):
  - `normalize_iso639_2(lang: str | None) -> str`
  - `remap_chapters(chapters: list[dict[str, Any]], intervals: list[tuple[float, float | None]]) -> list[dict[str, Any]]`
  - `build_ffmetadata_text(...) -> str`
  - `write_ffmetadata_file(dest_dir: str, **kwargs) -> str`
  - `remux_mp4_with_metadata(ffmpeg_bin: str, input_path: str, output_path: str, meta_file: str, *, cover_path: str | None = None) -> bool`
- Updates (`proxy.py`):
  - `ProxyEntry` 新增 `chapters`、`meta_description`、`danmaku_cid`；MP4 内封字幕使用 `normalize_iso639_2` 并设置轨道 `handler_name`/`title`。
- Updates (6 个专用提取器):
  - 统一向 `register_proxy_token` 透传 `meta_description`。

- [x] **Step 1: Write failing tests in `backend/tests/test_media_metadata.py`**
- [x] **Step 2: Run test to verify it fails**
- [x] **Step 3: Implement & harden `media_metadata.py`, `proxy.py`, and all 6 dedicated extractors**
- [x] **Step 4: Run tests to verify pass**

---

### Task 3: 双语合并字幕（SRT/VTT）、带时间戳逐字稿与 B 站原生弹幕 ASS 引擎

**Files:**
- Create: `backend/app/danmaku.py`
- Modify: `backend/app/subtitles.py`, `backend/app/models.py`, `backend/app/proxy.py`, `backend/app/extractors/universal_ytdlp.py`
- Test: `backend/tests/test_subtitles_and_danmaku.py`

**Interfaces:**
- Produces (`subtitles.py`):
  - `SubtitleCue`, `parse_subtitles`, `cues_to_srt`, `cues_to_vtt`, `merge_bilingual_srt`, `cues_to_markdown`, `cues_to_text`
- Produces (`danmaku.py`):
  - `DanmakuItem`, `parse_bilibili_danmaku_xml`, `danmaku_to_ass`（清洗标题/字体名换行符）, `fetch_bilibili_danmaku_xml`（校验有效 XML 并在风控 JSON 时切备用节点）
- Routes (`proxy.py`):
  - `GET /api/v1/subtitle`：`srt`/`vtt`/`md`/`txt` 全部支持规范转换与 `secondary_token` 双语合并
  - `GET /api/v1/danmaku?cid=...&format=ass|xml&title=...`
  - `universal_ytdlp.py` 注入 `danmaku_url` 与 `ProxyEntry.danmaku_cid`

- [x] **Step 1: Write failing tests in `backend/tests/test_subtitles_and_danmaku.py`**
- [x] **Step 2: Run test to verify it fails**
- [x] **Step 3: Implement & harden `subtitles.py`, `danmaku.py`, `proxy.py`, `universal_ytdlp.py`**
- [x] **Step 4: Run tests to verify pass**

---

### Task 4: 多通道完工推送通知 + SSE 实时事件总线 + Range 播放安全票据

**Files:**
- Create: `backend/app/notifications.py`, `backend/app/events.py`
- Modify: `backend/app/security.py`, `backend/app/main.py`
- Test: `backend/tests/test_notifications_and_events.py`, `backend/tests/test_delivery_security.py`

**Interfaces:**
- Produces (`notifications.py`):
  - `get_notification_settings`, `save_notification_settings`（支持 `clear_bark`/`clear_telegram`/`clear_webhook`）, `dispatch_notification`
- Produces (`events.py`):
  - `publish_event`, `GET /api/v1/events`, `POST /api/v1/queue/push`
- Updates (`security.py`):
  - 保留单次下载票据严格语义，同时为 `/api/v1/nas/files/{id}`（非 `download=true` 内联播放）与 `/cover` 签发严格单路径短周期可续传 Range 播放票据。

- [x] **Step 1: Write failing tests in `backend/tests/test_notifications_and_events.py` & `backend/tests/test_delivery_security.py`**
- [x] **Step 2: Run test to verify it fails**
- [x] **Step 3: Implement & harden `notifications.py`, `events.py`, `security.py`, `main.py`**
- [x] **Step 4: Run tests to verify pass**

---

### Task 5: NAS 服务端离线直存媒体库（校验/元数据/恢复/图集清理）+ 订阅自动归档 + 自动级联 UGE

**Files:**
- Create: `backend/app/nas_library.py`
- Modify: `backend/app/extractors/__init__.py`, `backend/app/models.py`, `backend/app/subscriptions.py`, `backend/app/main.py`, `docker-compose.yml`
- Test: `backend/tests/test_nas_library.py`, `backend/tests/test_auto_uge_and_sub_nas.py`

**Interfaces:**
- Hardens (`nas_library.py`):
  - `_assert_inside_root` 在 `.resolve()` 之前先逐段拦截未解析路径的符号链接；
  - `direct` 模式接入 `_prefetch_with_fallback` + `verify_media_output` 校验 + 渐进式 MP4 零重编码写入元数据与封面；
  - Token-only 任务读取 `ProxyEntry.danmaku_cid` 自动落盘 `.danmaku.ass`；
  - 图集目录真实去重（`dir`, `dir_2`…）并在 `delete_files=true` 时完整清理整个图集目录内所有图片、实况视频与 `.nfo`；
  - Router `lifespan` 启动自动回收孤儿 `queued`/`running` 任务、关闭优雅取消 worker。
- Hardens (`subscriptions.py`):
  - `fresh_urls` 保持与 `_fresh_links` 同等的域名与无片段安全校验。

- [x] **Step 1: Write failing tests in `backend/tests/test_nas_library.py` & `backend/tests/test_auto_uge_and_sub_nas.py`**
- [x] **Step 2: Run tests to verify failure**
- [x] **Step 3: Implement & harden `nas_library.py`, `subscriptions.py`, `extractors/__init__.py`, `main.py`**
- [x] **Step 4: Run tests to verify pass**

---

### Task 6: 浏览器扩展 MV3 持久化与角标 + Web 工作台与 Flutter 客户端深度闭环

**Files:**
- Modify: `browser_extension/manifest.json`, `browser_extension/background.js`, `browser_extension/popup.html`, `browser_extension/popup.js`, `browser_extension/popup.css`
- Modify: `backend/web/index.html`, `backend/web/styles.css`, `backend/web/app.js`, `backend/web/nas.js`, `backend/web/subscriptions.js`, `backend/web/sw.js`
- Modify: `client_flutter/lib/models.dart`, `client_flutter/lib/api_service.dart`, `client_flutter/lib/main.dart`
- Test: `backend/tests/test_extension_passive_sniff.py`, `backend/tests/test_web_nas_ui.py`

**Interfaces:**
- Browser Extension:
  - `background.js`: 串行从 `chrome.storage.session` 水合/落盘防 MV3 休眠丢记录；处理刷新与 SPA 切页清理；新增 `OMNIDOWN_GET_CAPTURED_STREAMS` 与右键直存 NAS 状态角标；
  - `popup.js`: 启动自动显示当前页被动捕获数量，保留全部 `test_extension_popup.py` 安全不变量。
- Web (`backend/web/`):
  - 全部静态资源缓存版本升级至 `?v=3.6.1-r4` 与 SW `omnidown-shell-v3.6.1-r4`；
  - `app.js`: 健康检查后连 SSE + 指数退避自动重连 + 保存密钥重连 + 处理 `nas_deleted` + 关闭弹窗销毁 `nasController`；
  - `nas.js`: 通知面板支持各通道清除已存凭据。
- Flutter (`client_flutter/lib/`):
  - 顶栏 AppBar 直达 NAS 离线队列入口；
  - `_openNasTasksSheet()` 交互式面板支持链接直推 NAS、刷新、重试、取消与删文件；
  - `_openCreatorStudioSheet()` 补齐双语副字幕内封与「交由 NAS 离线处理」。

- [x] **Step 1: Write failing tests in `backend/tests/test_extension_passive_sniff.py` & `backend/tests/test_web_nas_ui.py`**
- [x] **Step 2: Run tests to verify failure**
- [x] **Step 3: Implement extension MV3 hydration + Web SSE/lifecycle/cache-busting + Flutter NAS/Studio upgrades**
- [x] **Step 4: Run Playwright extension/web tests + Node syntax checks**

---

### Task 7: 全量回归与真实 FFmpeg/FFprobe 端到端验收

- [x] 运行完整后端离线套件 `cd backend && uv run --with-requirements requirements.txt pytest -v -m "not live" --ignore=tests/test_live_api.py`（541 passed, 0 failed）；
- [x] 运行全部 Web/扩展 JS 语法检查与 `node --test backend/tests/extension.test.cjs`（3/3 passed + 0 语法错误）；
- [x] 运行隔离临时目录真实 FFmpeg/FFprobe 端到端验收（覆盖直存 MP4 元数据+封面、416/403 多 CDN 容灾、硬件编码、规范 ISO-639-2 双语字幕、双语 WebVTT/MD、弹幕 ASS、API Key Range 播放票据、图集去重与删盘、Emby/Jellyfin NFO）；
- [x] 更新所有计划勾选状态并核对 `git status`，汇报实测证据。
