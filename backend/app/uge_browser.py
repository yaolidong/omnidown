"""Isolated browser lifecycle shared by UGE and its availability probe."""
from contextlib import asynccontextmanager

from app import sanitizer


class BrowserUnavailable(RuntimeError):
    pass


async def _launch(chromium):
    proxy = sanitizer.playwright_proxy_config()
    # Full managed Chromium, managed headless shell, then official stable channels.
    # Let Playwright resolve installations and create a disposable profile.
    for channel in ('chromium', None, 'chrome', 'msedge'):
        try:
            return await chromium.launch(
                channel=channel, headless=True, chromium_sandbox=True, proxy=proxy,
            )
        except Exception as exc:
            if 'running as root without --no-sandbox' in str(exc).lower():
                raise BrowserUnavailable(
                    'Chromium 沙箱无法以 root 用户启动。请使用有数据目录读写权限的非 root 用户运行服务，'
                    '或在自己的浏览器中使用扩展选择视频。'
                ) from None
            first_line = str(exc).partition('\n')[0]
            if "Executable doesn't exist at" not in first_line and (
                f"Chromium distribution '{channel}' is not found" not in first_line
            ):
                raise
    raise BrowserUnavailable(
        '深度嗅探未找到可用浏览器。请在运行 OmniDown 后端的电脑上安装 Google Chrome 或 Microsoft Edge 稳定版，'
        '或由管理员安装 Playwright Chromium 后重试。'
    )


@asynccontextmanager
async def uge_browser():
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        raise BrowserUnavailable('深度嗅探缺少 Playwright 组件，请重新安装完整的 OmniDown 后端。') from None

    async with async_playwright() as playwright:
        browser = await _launch(playwright.chromium)
        try:
            yield browser
        finally:
            await browser.close()
