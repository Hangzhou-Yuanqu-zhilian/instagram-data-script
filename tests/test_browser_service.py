"""浏览器会话服务测试。

这些测试聚焦浏览器会话服务对 Playwright 启动参数的组装逻辑，确保下载目录、
浏览器 profile 和人工登录相关配置都能以稳定方式传递给底层浏览器。
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from app.config import Settings
from app.services.browser import BrowserSessionService


class _FakeChromiumLauncher:
    """模拟 Playwright Chromium 启动器，记录持久化上下文启动参数。"""

    def __init__(self) -> None:
        """初始化可复用的参数捕获容器。"""

        self.calls: list[dict[str, object]] = []

    async def launch_persistent_context(self, **kwargs: object) -> str:
        """记录调用参数，并返回一个稳定的假上下文标识。

        Args:
            **kwargs: 传给 Playwright 的持久化上下文启动参数。

        Returns:
            固定字符串，用作测试里的上下文占位值。
        """

        self.calls.append(kwargs)
        return "fake-context"


class _FakePlaywright:
    """提供最小 Playwright 接口，供浏览器服务单元测试使用。"""

    def __init__(self, chromium_launcher: _FakeChromiumLauncher) -> None:
        """把假 Chromium 启动器暴露给浏览器服务。

        Args:
            chromium_launcher: 负责捕获启动参数的测试替身。
        """

        self.chromium = chromium_launcher


def test_launch_context_enables_fixed_download_directory(tmp_path: Path) -> None:
    """应把浏览器原生下载固定到项目配置目录，并显式开启下载接管。"""

    downloads_dir = tmp_path / "downloads"
    user_data_dir = tmp_path / "profile"
    chromium_launcher = _FakeChromiumLauncher()
    service = BrowserSessionService(
        Settings(
            PLAYWRIGHT_BROWSER_CHANNEL="",
            PLAYWRIGHT_USER_DATA_DIR=str(user_data_dir),
            PLAYWRIGHT_DOWNLOADS_DIR=str(downloads_dir),
        )
    )
    service._playwright = _FakePlaywright(chromium_launcher)  # type: ignore[assignment]

    context = asyncio.run(service._launch_context(user_data_dir))

    assert context == "fake-context"
    assert downloads_dir.exists() is True
    assert len(chromium_launcher.calls) == 1
    assert chromium_launcher.calls[0]["accept_downloads"] is True
    assert chromium_launcher.calls[0]["downloads_path"] == str(downloads_dir)
    assert chromium_launcher.calls[0]["user_data_dir"] == str(user_data_dir)
