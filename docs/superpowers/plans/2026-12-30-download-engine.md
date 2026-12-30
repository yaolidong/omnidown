# OmniDown 3.4.1 与 3.5.0 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [x]`) syntax for tracking.

**Goal**　先修复误归档与错误输出，再提供可恢复的下载任务。
**Architecture**　沿用 FastAPI、SQLite、FFmpeg 及 Flutter 客户端。以交付确认、任务编号和源媒体标识衔接下载。
**Tech Stack**　Python 3.12、原生 JavaScript、Flutter、Kotlin、GitHub Actions。
**Spec**　[下载可靠性](../specs/2026-12-30-download-engine.md)

## Global Constraints

兼容旧记录，保持地址防护，凭据与签名材料不进版本库。检查点为 3.4.1 与 3.5.0，独立开发分支验证。

勾选项记录 3.4.1 与 3.5.0 的原始实施结果，分别对应开发构建 52711929296 与 52724905768。后续审查发现的边界问题在 [3.5.1 修复清单](2026-12-30-stability-351.md) 跟踪。

## Review Focus

- 403、Range 探测与不完整图集必须留在未完成列表。
- 同 BV 不同分集、相同标题不同格式不能共用记录或临时文件。
- 网页手动选择与批量下载必须一致，清空历史不能取消传输。
- 跨重启、过期地址及资源变化不能拼错文件。
- 后台通知、取消、鉴权及敏感日志不能影响其他任务。

### Task 1: 3.4.1 稳定性修复

- [x] 在 backend/tests/test_stability.py 覆盖归档、HLS、分 P、DASH、轮询，运行 python -m pytest tests/test_stability.py，确认旧逻辑失败。
- [x] 修改 backend/app/{proxy,storage,security,accelerator}.py、extractors/universal_ytdlp.py，使用 POST /api/v1/archive/mark 确认交付。验证错误或部分传输不改变账本。
- [x] 为 backend/web 和 client_flutter/lib 添加手动、批量及清理测试，修复选择与归档，运行浏览器和 Flutter 测试。
- [x] 接入 Compose 变量、正式签名、独立发布，更新文档与版本。执行 pytest、Web 测试并提交 3.4.1，验证云端测试和产物。

### Task 2: 3.5 下载引擎升级

- [x] 在 backend/tests/test_engine.py 与各客户端测试中复现中断、错误响应、认证、临时文件变化及丢失场景。确认失败。
- [x] 实现 SQLite 任务恢复、取消和完整性检查，完善分片处理与错误分类。验证 python -m pytest。
- [x] 实现 Web 与 Flutter 恢复、校验和重试，Android 后台生命周期与导出结果，补齐组件诊断和按站授权。验证浏览器与 Flutter 测试。
- [x] 提交 3.5.0，运行云端构建，复核固定签名、回归和发布边界。
