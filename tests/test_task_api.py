"""任务 API 与 SSE 接口测试。"""

from __future__ import annotations

import asyncio

import httpx
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

import app.main as main_module
from app.db import Base
from app.models import Account
from app.services.task_progress import TaskProgressBus, TaskProgressReporter


def test_trigger_crawl_api_returns_task_descriptor(monkeypatch) -> None:
    """抓取任务创建接口应返回任务 ID 和任务类型。"""

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False, class_=Session)

    with session_factory() as session:
        session.add(Account(username="demo_user", mode="session", status="idle"))
        session.commit()

    async def override_session():
        """为 FastAPI 依赖提供独立会话。"""

        session = session_factory()
        try:
            yield session
        finally:
            session.close()

    async def fake_start() -> None:
        """测试期间跳过浏览器启动。"""

    async def fake_shutdown() -> None:
        """测试期间跳过浏览器关闭。"""

    monkeypatch.setattr(main_module.browser_session_service, "start", fake_start)
    monkeypatch.setattr(main_module.browser_session_service, "shutdown", fake_shutdown)
    monkeypatch.setattr(main_module, "task_progress_bus", TaskProgressBus())
    monkeypatch.setattr(main_module.sync_manager, "trigger", lambda account_id, reporter=None: True)
    main_module.app.dependency_overrides[main_module.get_db_session] = override_session

    async def scenario() -> httpx.Response:
        """通过 ASGI transport 调用抓取接口。"""

        transport = httpx.ASGITransport(app=main_module.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            return await client.post("/api/accounts/1/crawl")

    try:
        response = asyncio.run(scenario())
    finally:
        main_module.app.dependency_overrides.clear()

    payload = response.json()
    assert response.status_code == 200
    assert payload["accepted"] is True
    assert payload["account_id"] == 1
    assert payload["task_type"] == "crawl"
    assert payload["task_id"]


def test_task_events_endpoint_streams_sse(monkeypatch) -> None:
    """SSE 接口应输出标准事件帧。"""

    async def fake_start() -> None:
        """测试期间跳过浏览器启动。"""

    async def fake_shutdown() -> None:
        """测试期间跳过浏览器关闭。"""

    bus = TaskProgressBus()
    monkeypatch.setattr(main_module.browser_session_service, "start", fake_start)
    monkeypatch.setattr(main_module.browser_session_service, "shutdown", fake_shutdown)
    monkeypatch.setattr(main_module, "task_progress_bus", bus)

    task = asyncio.run(bus.create_task("export", 9, "导出 @demo"))
    reporter = TaskProgressReporter(bus, task.task_id)
    asyncio.run(reporter.started("导出已开始。"))
    asyncio.run(reporter.completed("导出已完成。", export_root="data/exports/demo"))

    async def scenario() -> tuple[httpx.Response, str]:
        """通过 ASGI transport 读取 SSE 响应体。"""

        transport = httpx.ASGITransport(app=main_module.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            async with client.stream("GET", f"/api/tasks/{task.task_id}/events") as response:
                body = await response.aread()
                return response, body.decode("utf-8")

    response, body = asyncio.run(scenario())

    assert response.status_code == 200
    assert "event: started" in body
    assert "event: completed" in body
    assert '"export_root": "data/exports/demo"' in body
