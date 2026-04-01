"""任务进度事件总线测试。"""

from __future__ import annotations

import asyncio

from app.services.task_progress import TaskProgressBus, TaskProgressReporter


def test_task_progress_bus_replays_history_and_live_events() -> None:
    """订阅者应按顺序收到历史事件和后续实时事件。"""

    async def scenario() -> list[str]:
        """构造一个先重放历史再消费增量事件的订阅场景。"""

        bus = TaskProgressBus()
        task = await bus.create_task("crawl", 7, "抓取 @demo")
        reporter = TaskProgressReporter(bus, task.task_id)

        await reporter.started("任务已创建。")

        received: list[str] = []

        async def consume() -> None:
            """消费 SSE 事件并记录事件类型。"""

            async for event in bus.subscribe(task.task_id):
                received.append(event.event)

        consumer = asyncio.create_task(consume())
        await asyncio.sleep(0)
        await reporter.progress(1, 3, "post", "已处理 1 条帖子。")
        await reporter.completed("任务完成。")
        await consumer
        return received

    assert asyncio.run(scenario()) == ["started", "progress", "completed"]


def test_task_progress_bus_keeps_finished_task_history_for_late_subscriber() -> None:
    """任务结束后短时间内的新订阅者仍应拿到终态历史。"""

    async def scenario() -> list[str]:
        """先完成任务，再进行迟到订阅。"""

        bus = TaskProgressBus()
        task = await bus.create_task("export", 5, "导出 @demo")
        reporter = TaskProgressReporter(bus, task.task_id)
        await reporter.started("导出已开始。")
        await reporter.failed("导出失败。", reason="download_failed")

        return [event.event async for event in bus.subscribe(task.task_id)]

    assert asyncio.run(scenario()) == ["started", "failed"]
