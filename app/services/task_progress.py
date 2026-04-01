"""任务进度事件总线。

该模块为抓取与导出两类后台任务提供统一的事件发布与 SSE 订阅能力，
目标是让“创建任务”和“消费实时进度”解耦，避免每种任务都各自维护一套
队列、状态和 SSE 协议。
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

logger = logging.getLogger(__name__)

TASK_HISTORY_RETENTION_SECONDS = 300


@dataclass(slots=True)
class TaskEvent:
    """描述一条可发送给前端的任务事件。"""

    event_id: int
    event: str
    payload: dict[str, Any]
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))


@dataclass(slots=True)
class TaskState:
    """保存单个任务的当前状态、事件历史和活动订阅者。"""

    task_id: str
    task_type: str
    account_id: int
    title: str
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    completed_at: datetime | None = None
    event_counter: int = 0
    history: list[TaskEvent] = field(default_factory=list)
    subscribers: list[asyncio.Queue[TaskEvent | None]] = field(default_factory=list)

    @property
    def is_finished(self) -> bool:
        """返回任务是否已经进入终态。"""

        return self.completed_at is not None


class TaskProgressBus:
    """管理后台任务事件的创建、发布、缓存与订阅。

    这里采用“任务持有历史 + 订阅者各自有队列”的模型：
    1. 新连接先重放历史，避免前端稍晚连上时丢失 `started` 或 `completed`；
    2. 正在运行时通过队列向每个 SSE 连接推送增量事件；
    3. 完成后保留短时历史，便于刷新页面后快速拿到最终状态。
    """

    def __init__(self, retention_seconds: int = TASK_HISTORY_RETENTION_SECONDS) -> None:
        self._retention = timedelta(seconds=retention_seconds)
        self._tasks: dict[str, TaskState] = {}
        self._lock = asyncio.Lock()

    async def create_task(self, task_type: str, account_id: int, title: str) -> TaskState:
        """创建一个新的任务状态对象并注册到总线。"""

        async with self._lock:
            self._cleanup_expired_tasks_locked()
            task_id = uuid4().hex
            task = TaskState(task_id=task_id, task_type=task_type, account_id=account_id, title=title)
            self._tasks[task_id] = task
            logger.info("任务已创建。 task_id=%s task_type=%s account_id=%s", task_id, task_type, account_id)
            return task

    async def get_task(self, task_id: str) -> TaskState | None:
        """读取指定任务状态。"""

        async with self._lock:
            self._cleanup_expired_tasks_locked()
            return self._tasks.get(task_id)

    async def publish(self, task_id: str, event: str, payload: dict[str, Any]) -> None:
        """向任务写入一条事件并广播给当前订阅者。"""

        async with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                logger.warning("发布任务事件时未找到任务。 task_id=%s event=%s", task_id, event)
                return

            task.event_counter += 1
            event_payload = {
                "task_id": task.task_id,
                "task_type": task.task_type,
                "account_id": task.account_id,
                "title": task.title,
                **payload,
            }
            item = TaskEvent(event_id=task.event_counter, event=event, payload=event_payload)
            task.history.append(item)

            if event in {"completed", "failed"}:
                task.completed_at = item.created_at

            closed_subscribers: list[asyncio.Queue[TaskEvent | None]] = []
            for subscriber in task.subscribers:
                try:
                    subscriber.put_nowait(item)
                    if event in {"completed", "failed"}:
                        subscriber.put_nowait(None)
                except asyncio.QueueFull:
                    closed_subscribers.append(subscriber)

            if closed_subscribers:
                task.subscribers = [subscriber for subscriber in task.subscribers if subscriber not in closed_subscribers]

    async def subscribe(self, task_id: str) -> AsyncIterator[TaskEvent]:
        """订阅一个任务的事件流。

        订阅流程会先重放历史，再继续消费运行中的实时事件。若任务已结束，
        历史发完后立即结束，避免 SSE 连接无意义地常驻。
        """

        async with self._lock:
            self._cleanup_expired_tasks_locked()
            task = self._tasks.get(task_id)
            if task is None:
                raise KeyError(task_id)

            history = list(task.history)
            if task.is_finished:
                queue: asyncio.Queue[TaskEvent | None] | None = None
            else:
                queue = asyncio.Queue(maxsize=128)
                task.subscribers.append(queue)

        for item in history:
            yield item

        if queue is None:
            return

        try:
            while True:
                item = await queue.get()
                if item is None:
                    break
                yield item
        finally:
            async with self._lock:
                task = self._tasks.get(task_id)
                if task is not None:
                    task.subscribers = [subscriber for subscriber in task.subscribers if subscriber is not queue]

    def encode_sse(self, task_event: TaskEvent) -> str:
        """把任务事件编码成 SSE 文本帧。"""

        return (
            f"id: {task_event.event_id}\n"
            f"event: {task_event.event}\n"
            f"data: {json.dumps(task_event.payload, ensure_ascii=False, default=str)}\n\n"
        )

    def _cleanup_expired_tasks_locked(self) -> None:
        """清理已超过保留时间的终态任务。

        仅在持锁状态下调用，避免边遍历边删除时与并发订阅发生竞态。
        """

        now = datetime.now(UTC)
        expired_ids = [
            task_id
            for task_id, task in self._tasks.items()
            if task.completed_at is not None and now - task.completed_at > self._retention
        ]
        for task_id in expired_ids:
            del self._tasks[task_id]


class TaskProgressReporter:
    """面向任务执行代码的事件上报器。"""

    def __init__(self, bus: TaskProgressBus, task_id: str) -> None:
        self._bus = bus
        self.task_id = task_id

    async def started(self, message: str) -> None:
        """发送任务已创建事件。"""

        await self._bus.publish(self.task_id, "started", {"message": message})

    async def stage(self, stage: str, message: str, **extra: Any) -> None:
        """发送阶段切换事件。"""

        await self._bus.publish(self.task_id, "stage", {"stage": stage, "message": message, **extra})

    async def progress(self, current: int, total: int, unit: str, message: str, **extra: Any) -> None:
        """发送数值化进度事件。"""

        await self._bus.publish(
            self.task_id,
            "progress",
            {"current": current, "total": total, "unit": unit, "message": message, **extra},
        )

    async def item(self, item_type: str, status: str, message: str, **extra: Any) -> None:
        """发送单项处理结果事件。"""

        await self._bus.publish(
            self.task_id,
            "item",
            {"item_type": item_type, "status": status, "message": message, **extra},
        )

    async def completed(self, message: str, **extra: Any) -> None:
        """发送任务完成事件。"""

        await self._bus.publish(self.task_id, "completed", {"message": message, **extra})

    async def failed(self, message: str, **extra: Any) -> None:
        """发送任务失败事件。"""

        await self._bus.publish(self.task_id, "failed", {"message": message, **extra})
