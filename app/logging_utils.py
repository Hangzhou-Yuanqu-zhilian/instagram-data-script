"""应用日志配置工具。

该模块统一初始化标准库 `logging`，避免各模块各自配置导致输出格式不一致，
也方便后续把日志接入 Docker、ELK 或其他集中式采集系统。
"""

from __future__ import annotations

import logging

from app.config import Settings, get_settings


def configure_logging(settings: Settings | None = None) -> None:
    """初始化应用级日志配置。

    Args:
        settings: 应用配置；未传入时会读取全局配置。

    该函数是幂等的：重复调用时不会反复叠加 handler。
    这样无论是 Uvicorn 导入应用对象、测试直接导入模块，还是未来增加 CLI，
    都能安全地共享同一套日志初始化逻辑。
    """

    resolved_settings = settings or get_settings()
    root_logger = logging.getLogger()
    if root_logger.handlers:
        root_logger.setLevel(_normalize_log_level(resolved_settings.log_level))
        return

    logging.basicConfig(
        level=_normalize_log_level(resolved_settings.log_level),
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    )


def _normalize_log_level(log_level: str) -> int:
    """把环境变量中的日志级别文本转换为 `logging` 常量。"""

    normalized = log_level.strip().upper()
    return getattr(logging, normalized, logging.INFO)
