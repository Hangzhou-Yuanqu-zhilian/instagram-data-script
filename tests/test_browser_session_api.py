"""浏览器会话接口测试。"""

from __future__ import annotations

import asyncio

import app.main as main_module


def test_get_browser_session_returns_backend_status(monkeypatch: object) -> None:
    """接口应把后端浏览器状态原样暴露给前端横幅使用。"""

    async def fake_start() -> None:
        """测试启动阶段不真正拉起 Playwright。"""

    async def fake_shutdown() -> None:
        """测试结束阶段不真正关闭浏览器。"""

    async def fake_get_status() -> dict[str, object]:
        """返回稳定的测试状态。"""

        return {
            "browser_ready": True,
            "logged_in": False,
            "startup_error": "",
            "login_url": "https://www.instagram.com/accounts/login/",
            "workspace_url": "http://127.0.0.1:8080",
        }

    monkeypatch.setattr(main_module.browser_session_service, "start", fake_start)
    monkeypatch.setattr(main_module.browser_session_service, "shutdown", fake_shutdown)
    monkeypatch.setattr(main_module.browser_session_service, "get_status", fake_get_status)

    payload = asyncio.run(main_module.get_browser_session())

    assert payload.browser_ready is True
    assert payload.logged_in is False
