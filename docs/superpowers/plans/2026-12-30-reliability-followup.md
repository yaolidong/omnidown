# OmniDown 可靠性补强 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 让失败原因、脚本运行环境和同清晰度编码对用户可见，并能在下载列表里筛出失败、下载中和已暂停的任务。

**Architecture:** 自检接口增加一个布尔值。小红书和快手保留前几步失败再分类，失败卡片的正文和提示用同一次分类。通用规格按高度、编码和是否需要合并去重。客户端只改筛选，不改下载流程。

**Tech Stack:** Python、FastAPI、Flutter、现有 pytest 与 flutter test。

**Spec:** `docs/superpowers/specs/2026-12-30-reliability-followup-design.md`

## Global Constraints

- 版本号保持 3.5.1，不打标签，不创建正式 Release。
- 改动留在 `benchmark-video-downloader-improvements`，不再自动合进 `main`。
- 不新增依赖，不把 Node 或 Deno 打进桌面安装包。
- 自检响应不返回路径、链接或 Cookie。
- 脚本运行环境：PATH 上有 Deno，或 Node 主版本不低于 22，即为可用。
- 测试先失败再改代码。

## Review Focus

- 短链跳转后才带上 `xsec_token` 时，不能因为粘贴的短链没有这个参数就说分享不完整。对应 Task 2。
- 小红书失败同时像“链接失效”和“缺少参数”时，只显示链接失效。对应 Task 2。
- 同一高度的 H.264 已带声音，和同高度 HEVC 需要合并时，两条都要留下。对应 Task 3。
- 失败卡片的提示不能和正文矛盾。对应 Task 2。
- 筛选失败时，解析错误卡片和下载失败卡片都要出现。对应 Task 4。

---

### Task 1: 自检报告脚本运行环境

**Files:**
- Modify: `backend/app/diagnostics.py`
- Modify: `backend/tests/test_delivery_security.py`
- Modify: `client_flutter/lib/main.dart`
- Modify: `backend/web/app.js`
- Test: `backend/tests/test_delivery_security.py`

**Interfaces:**
- Produces: `diagnostics()` 返回值增加 `js_runtime_available: bool`
- Produces: `js_runtime_available() -> bool`

- [ ] **Step 1: Write the failing test**

```python
def test_diagnostics_reports_js_runtime_without_paths(monkeypatch):
    monkeypatch.setattr("app.diagnostics.js_runtime_available", lambda: False)
    result = client.get("/api/v1/system/diagnostics")
    assert result.status_code == 200
    assert result.json()["js_runtime_available"] is False
    assert "/" not in result.text
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd backend && uv run --with-requirements requirements.txt pytest tests/test_delivery_security.py::test_diagnostics_reports_js_runtime_without_paths -q`
Expected: FAIL，响应里没有 `js_runtime_available`

- [ ] **Step 3: Implement runtime detection and show it**

在 `backend/app/diagnostics.py` 增加 `js_runtime_available()`：`shutil.which("deno")` 有结果则可用；否则读取 `node --version`，主版本 `>= 22` 才可用。`diagnostics()` 增加 `js_runtime_available`。客户端自检和网页引擎状态显示对应中文。

- [ ] **Step 4: Run the diagnostics tests**

Run: `cd backend && uv run --with-requirements requirements.txt pytest tests/test_delivery_security.py -q`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add backend/app/diagnostics.py backend/tests/test_delivery_security.py client_flutter/lib/main.dart backend/web/app.js
git commit -m "feat: report whether a YouTube JavaScript runtime is available"
```

### Task 2: 失败原因按真实情况分类

**Files:**
- Create: `backend/app/extract_errors.py`
- Modify: `backend/app/extractors/xiaohongshu.py`
- Modify: `backend/app/extractors/kuaishou.py`
- Modify: `backend/app/extractors/universal_ytdlp.py`
- Modify: `backend/app/main.py`
- Test: `backend/tests/test_extract_errors.py`

**Interfaces:**
- Produces: `classify_extract_error(platform: str, message: str, resolved_url: str = "") -> tuple[str, str]`，返回用户可见的正文和提示
- Produces: `redact_error(message: str) -> str`，去掉网址查询参数

- [ ] **Step 1: Write the failing tests**

```python
def test_xiaohongshu_missing_note_beats_missing_token():
    error, hint = classify_extract_error(
        "xiaohongshu",
        "HTTP 404 not found",
        "https://www.xiaohongshu.com/explore/abc",
    )
    assert "失效" in error
    assert "Cookie" not in hint

def test_short_link_token_is_judged_after_redirect():
    error, _ = classify_extract_error(
        "xiaohongshu",
        "empty note",
        "https://www.xiaohongshu.com/explore/abc?xsec_token=abc",
    )
    assert "分享参数" not in error

def test_kuaishou_timeout_is_not_called_a_slider():
    error, hint = classify_extract_error("kuaishou", "ReadTimeout timed out")
    assert "超时" in error
    assert "滑块" not in error and "滑块" not in hint

def test_youtube_runtime_error_names_the_runtime():
    error, _ = classify_extract_error("universal", "No supported JavaScript runtime could be found")
    assert "Deno" in error or "Node" in error
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd backend && uv run --with-requirements requirements.txt pytest tests/test_extract_errors.py -q`
Expected: FAIL，`classify_extract_error` 还不存在

- [ ] **Step 3: Keep earlier failures and classify them**

小红书和快手记录最后一次有内容的失败，最终异常使用分类后的正文。`extract_links` 的 `hint` 使用同一次分类的提示。通用解析在捕获到脚本运行环境错误时换成明确说明。

- [ ] **Step 4: Run the new tests and the existing extractor tests**

Run: `cd backend && uv run --with-requirements requirements.txt pytest tests/test_extract_errors.py tests/test_extractors.py tests/test_v3_features.py -q`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add backend/app/extract_errors.py backend/app/extractors/xiaohongshu.py backend/app/extractors/kuaishou.py backend/app/extractors/universal_ytdlp.py backend/app/main.py backend/tests/test_extract_errors.py
git commit -m "fix: explain extract failures without a blanket cookie or slider hint"
```

### Task 3: 同高度不同编码都保留

**Files:**
- Modify: `backend/app/extractors/universal_ytdlp.py`
- Test: `backend/tests/test_engine.py`

**Interfaces:**
- Consumes: `_build_variants_from_info`
- Produces: 同一高度的不同编码家族各自成为一条规格；标签含家族名

- [ ] **Step 1: Write the failing test**

```python
def test_same_height_keeps_h264_and_hevc():
    info = {
        "formats": [
            {"url": "https://93.184.216.34/a.mp4", "height": 1080, "vcodec": "avc1", "acodec": "mp4a", "ext": "mp4", "tbr": 2000, "protocol": "https"},
            {"url": "https://93.184.216.34/b.mp4", "height": 1080, "vcodec": "hev1", "acodec": "none", "ext": "mp4", "tbr": 1800, "protocol": "https"},
            {"url": "https://93.184.216.34/audio.m4a", "height": None, "vcodec": "none", "acodec": "mp4a", "ext": "m4a", "abr": 128, "protocol": "https"},
        ]
    }
    variants, _ = _build_variants_from_info(info, safe_base="clip", default_headers={})
    labels = " ".join(v.label for v in variants if not v.is_audio_only)
    assert "H.264" in labels and "HEVC" in labels
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd backend && uv run --with-requirements requirements.txt pytest tests/test_engine.py::test_same_height_keeps_h264_and_hevc -q`
Expected: FAIL，1080p 只留下一条，或标签没有编码名

- [ ] **Step 3: Deduplicate by height, codec family, and delivery**

逐渐式流的去重键改为高度、编码家族、已带声音。合并流的去重键改为高度、编码家族、需要合并。逐渐式规格上限改为 16。标签附上家族名。

- [ ] **Step 4: Run engine tests**

Run: `cd backend && uv run --with-requirements requirements.txt pytest tests/test_engine.py -q`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add backend/app/extractors/universal_ytdlp.py backend/tests/test_engine.py
git commit -m "fix: keep same-height formats when the video codec differs"
```

### Task 4: 队列可筛失败、下载中和已暂停

**Files:**
- Modify: `client_flutter/lib/main.dart`
- Test: `client_flutter/test/queue_filter_test.dart`

**Interfaces:**
- Consumes: `_QueueEntry.error`、`ExtractedMedia.isFailed`、`isDownloading`、`isQueued`、`isPaused`
- Produces: 筛选值 `failed`、`downloading`、`paused`

- [ ] **Step 1: Write the failing widget test**

测试放入三条记录：一条解析失败，一条 `isDownloading = true`，一条 `isPaused = true`。点“失败”后只看到失败卡片；点“下载中”只看到下载中；点“已暂停”只看到已暂停。

- [ ] **Step 2: Run test to verify it fails**

Run: `cd client_flutter && flutter test test/queue_filter_test.dart`
Expected: FAIL，界面上没有这三个筛选

- [ ] **Step 3: Add the three filters**

在现有筛选条增加“失败”“下载中”“已暂停”，并在 `_filteredQueue` 按设计过滤。不删除任务。

- [ ] **Step 4: Run the new test and the existing Flutter tests**

Run: `cd client_flutter && flutter test`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add client_flutter/lib/main.dart client_flutter/test/queue_filter_test.dart
git commit -m "feat: filter the download queue by failure, progress, and pause"
```

### Task 5: 回归并推送开发分支

**Files:**
- 不新增产品文件

- [ ] **Step 1: Run the full local checks**

Run:

```bash
cd backend && uv run --with-requirements requirements.txt pytest -m "not live" -q
node --test backend/tests/*.test.cjs
cd client_flutter && flutter analyze && flutter test
```

Expected: 全部通过

- [ ] **Step 2: Push the development branch only**

```bash
git push origin benchmark-video-downloader-improvements
```

不要推 `main`，不要打标签。
