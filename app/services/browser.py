"""Playwright 浏览器会话管理。

该模块把项目与 Instagram 共用的浏览器实例收敛到一个地方，负责三件事：
1. 启动一个可持久化登录态的 Playwright 浏览器；
2. 在项目启动后自动打开本地工作台页面；
3. 在用户触发抓取时检测 Instagram 是否已登录，必要时引导用户完成登录。

同时，模块会把浏览器原生下载统一收敛到仓库内固定目录，避免用户在 Playwright
启动的浏览器里手动下载文件后，不知道文件实际落在系统哪个目录。
"""

from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path
from typing import Any

from playwright.async_api import BrowserContext, Error, Page, Playwright, async_playwright

from app.config import Settings, get_settings

logger = logging.getLogger(__name__)


class BrowserSessionError(RuntimeError):
    """表示 Playwright 浏览器会话不可用。"""


class InstagramLoginTimeoutError(RuntimeError):
    """表示用户未在限定时间内完成 Instagram 登录。"""


class BrowserSessionService:
    """维护整个应用共享的 Playwright 持久化浏览器上下文。"""

    def __init__(self, settings: Settings | None = None) -> None:
        """初始化浏览器会话服务。

        Args:
            settings: 应用配置。未传入时自动读取全局配置。
        """

        self._settings = settings or get_settings()
        self._playwright: Playwright | None = None
        self._context: BrowserContext | None = None
        self._crawler_page: Page | None = None
        self._startup_error = ""
        self._lock = asyncio.Lock()

    async def start(self) -> None:
        """启动 Playwright 持久化浏览器，并在后台准备工作台页。"""

        async with self._lock:
            if self._context is not None:
                return

            self._startup_error = ""
            user_data_dir = Path(self._settings.playwright_user_data_dir)
            user_data_dir.mkdir(parents=True, exist_ok=True)

            try:
                self._playwright = await async_playwright().start()
                self._context = await self._launch_context(user_data_dir)
                self._context.set_default_timeout(self._settings.playwright_navigation_timeout_ms)
                await self._install_stealth_overrides()
                logger.info(
                    "Playwright 浏览器已启动。 headless=%s channel=%s user_data_dir=%s",
                    self._settings.playwright_headless,
                    self._settings.playwright_browser_channel,
                    user_data_dir,
                )
            except Exception as exc:  # noqa: BLE001
                self._startup_error = str(exc)
                logger.exception("Playwright 浏览器启动失败。 error=%s", exc)
                await self._shutdown_locked()
                raise BrowserSessionError(f"Playwright 浏览器启动失败：{exc}") from exc

        if self._settings.playwright_auto_open_workspace:
            asyncio.create_task(self._open_workspace_when_server_ready())

    async def shutdown(self) -> None:
        """关闭浏览器上下文与 Playwright 引擎。"""

        async with self._lock:
            await self._shutdown_locked()

    async def get_status(self) -> dict[str, Any]:
        """返回当前浏览器与 Instagram 登录态的状态快照。"""

        browser_ready = self._context is not None
        logged_in = await self._has_session_cookie() if browser_ready else False
        return {
            "browser_ready": browser_ready,
            "logged_in": logged_in,
            "startup_error": self._startup_error,
            "login_url": "https://www.instagram.com/accounts/login/",
            "workspace_url": self._settings.app_base_url,
        }

    async def get_instagram_cookies(self) -> dict[str, str]:
        """读取当前浏览器上下文里生效的 Instagram Cookie。

        Returns:
            以 cookie 名称为键、cookie 值为值的字典。未启动浏览器时返回空字典。
        """

        if self._context is None:
            return {}
        cookies = await self._context.cookies("https://www.instagram.com/")
        return {
            str(cookie.get("name", "")).strip(): str(cookie.get("value", "")).strip()
            for cookie in cookies
            if str(cookie.get("name", "")).strip() and str(cookie.get("value", "")).strip()
        }

    async def get_user_agent(self) -> str:
        """返回当前 Playwright 浏览器实际使用的 User-Agent。"""

        await self._ensure_context()
        try:
            page = await self.new_page()
            user_agent = await page.evaluate("() => navigator.userAgent")
        except Exception:  # noqa: BLE001
            logger.debug("读取浏览器 User-Agent 失败，后续将回退到默认值。")
            return ""
        return str(user_agent or "").strip()

    async def open_workspace_page(self, focus: bool = True) -> Page:
        """确保本地工作台页已在浏览器中打开。"""

        await self._ensure_context()
        return await self._ensure_page(
            url_prefix=self._settings.app_base_url,
            target_url=self._settings.app_base_url,
            focus=focus,
        )

    async def open_instagram_login(self, focus: bool = True) -> Page:
        """确保 Instagram 登录页已在浏览器中打开。"""

        await self._ensure_context()
        return await self._ensure_page(
            url_prefix="https://www.instagram.com/",
            target_url="https://www.instagram.com/accounts/login/",
            focus=focus,
        )

    async def ensure_logged_in(self, wait_for_user: bool = True) -> None:
        """确认当前浏览器里已经存在可用的 Instagram 登录态。

        Args:
            wait_for_user: 当未登录时，是否打开登录页并等待用户现场完成登录。

        Raises:
            BrowserSessionError: 浏览器尚未就绪，或 Playwright 启动失败。
            InstagramLoginTimeoutError: 用户在等待窗口内没有完成登录。
        """

        await self._ensure_context()
        if await self._has_session_cookie():
            return

        if not wait_for_user:
            raise InstagramLoginTimeoutError("当前浏览器还没有可用的 Instagram 登录态。")

        logger.info("检测到未登录 Instagram，准备打开登录页等待用户登录。")
        await self.open_instagram_login(focus=True)
        await self._wait_for_login()
        await self.open_workspace_page(focus=True)

    async def new_page(self) -> Page:
        """返回抓取专用标签页。

        当前不再为每次抓取临时创建并关闭页面，而是复用一个常驻标签页。
        这样做的原因有两点：
        1. 避免用户在前台看到“标签页一闪而过”的突兀体验；
        2. 减少频繁创建新页带来的额外设备指纹波动。
        """

        await self._ensure_context()
        assert self._context is not None
        if self._crawler_page is None or self._crawler_page.is_closed():
            self._crawler_page = await self._context.new_page()
            await self._crawler_page.goto("about:blank", wait_until="domcontentloaded")
            logger.info("已创建抓取专用标签页。")
        return self._crawler_page

    async def _wait_for_login(self) -> None:
        """等待用户在 Playwright 浏览器中完成 Instagram 登录。"""

        deadline = time.monotonic() + max(1, self._settings.playwright_login_wait_seconds)
        while time.monotonic() < deadline:
            if await self._has_session_cookie():
                logger.info("已检测到 Instagram 登录态。")
                return
            await asyncio.sleep(2)

        raise InstagramLoginTimeoutError(
            f"等待 Instagram 登录超时，请在 {self._settings.playwright_login_wait_seconds} 秒内完成登录后重试。"
        )

    async def _has_session_cookie(self) -> bool:
        """检查持久化浏览器上下文中是否存在 Instagram `sessionid`。"""

        if self._context is None:
            return False
        cookies = await self._context.cookies("https://www.instagram.com/")
        return any(cookie.get("name") == "sessionid" and str(cookie.get("value", "")).strip() for cookie in cookies)

    async def _ensure_context(self) -> None:
        """确认浏览器上下文已经可用。"""

        if self._context is None:
            await self.start()
        if self._context is None:
            raise BrowserSessionError(self._startup_error or "Playwright 浏览器尚未初始化。")

    async def _ensure_page(self, url_prefix: str, target_url: str, focus: bool) -> Page:
        """复用已有标签页，或按需新建并导航到目标地址。"""

        assert self._context is not None
        page = next((candidate for candidate in self._context.pages if candidate.url.startswith(url_prefix)), None)
        if page is None:
            page = await self._context.new_page()

        if not page.url.startswith(url_prefix):
            await page.goto(target_url, wait_until="domcontentloaded")
        if focus:
            await page.bring_to_front()
        return page

    async def _launch_context(self, user_data_dir: Path) -> BrowserContext:
        """优先使用系统 Chrome 通道启动，失败时再回退到 Playwright Chromium。

        之所以优先选 `chrome`，是因为 Instagram 对“全新 Chromium + 自动化痕迹”
        明显更敏感。真实 Chrome 的 UA、TLS 指纹和媒体能力更接近日常用户环境，
        通常比 Playwright 自带的 Chromium 更不容易直接返回 429。

        此外会显式开启下载接管，并把浏览器下载目录固定到项目配置指定的位置。
        这样无论是页面里的原生下载按钮，还是后续可能接入的 `page.expect_download()`
        流程，都会把文件保存到可预期、便于排查的位置。
        """

        assert self._playwright is not None
        downloads_dir = Path(self._settings.playwright_downloads_dir)
        downloads_dir.mkdir(parents=True, exist_ok=True)
        common_kwargs = {
            "user_data_dir": str(user_data_dir),
            "headless": self._settings.playwright_headless,
            "viewport": {"width": 1440, "height": 960},
            "slow_mo": max(0, self._settings.playwright_slow_mo_ms),
            "locale": self._settings.playwright_locale,
            "accept_downloads": True,
            "downloads_path": str(downloads_dir),
            "args": [
                "--disable-blink-features=AutomationControlled",
                "--disable-features=IsolateOrigins,site-per-process",
            ],
            "ignore_default_args": ["--enable-automation"],
        }

        preferred_channel = self._settings.playwright_browser_channel.strip()
        if preferred_channel:
            try:
                logger.info("准备使用首选浏览器通道启动。 channel=%s", preferred_channel)
                context = await self._playwright.chromium.launch_persistent_context(
                    channel=preferred_channel,
                    **common_kwargs,
                )
                logger.info("Playwright 浏览器下载目录已固定。 downloads_dir=%s", downloads_dir.resolve())
                return context
            except Exception as exc:  # noqa: BLE001
                logger.warning("首选浏览器通道启动失败，回退到默认 Chromium。 channel=%s error=%s", preferred_channel, exc)

        context = await self._playwright.chromium.launch_persistent_context(**common_kwargs)
        logger.info("Playwright 浏览器下载目录已固定。 downloads_dir=%s", downloads_dir.resolve())
        return context

    async def _install_stealth_overrides(self) -> None:
        """注入少量浏览器端补丁，降低显性的自动化特征。

        这里不追求“彻底伪装”，而是优先消除最容易被前端脚本直接命中的几个信号，
        例如 `navigator.webdriver`、空插件列表以及过于单薄的语言信息。
        """

        assert self._context is not None
        await self._context.add_init_script(
            """
            Object.defineProperty(navigator, "webdriver", {
              get: () => undefined,
            });

            Object.defineProperty(navigator, "languages", {
              get: () => ["zh-CN", "zh", "en-US", "en"],
            });

            Object.defineProperty(navigator, "plugins", {
              get: () => [1, 2, 3, 4, 5],
            });
            """
        )

    async def _open_workspace_when_server_ready(self) -> None:
        """在服务启动完成后延迟打开工作台页，避免与 FastAPI 启动竞争。"""

        await asyncio.sleep(1.0)
        try:
            await self.open_workspace_page(focus=True)
        except Exception as exc:  # noqa: BLE001
            logger.warning("自动打开工作台页失败。 error=%s", exc)

    async def _shutdown_locked(self) -> None:
        """在已持有锁的前提下关闭内部资源。"""

        context = self._context
        playwright = self._playwright
        self._crawler_page = None
        self._context = None
        self._playwright = None

        if context is not None:
            try:
                await context.close()
            except Error:
                logger.debug("关闭浏览器上下文时收到 Playwright Error，已忽略。")
        if playwright is not None:
            try:
                await playwright.stop()
            except Error:
                logger.debug("停止 Playwright 引擎时收到 Playwright Error，已忽略。")


_browser_session_service: BrowserSessionService | None = None


def get_browser_session_service() -> BrowserSessionService:
    """返回进程级共享的浏览器会话服务。"""

    global _browser_session_service
    if _browser_session_service is None:
        _browser_session_service = BrowserSessionService()
    return _browser_session_service
