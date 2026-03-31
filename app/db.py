"""数据库连接与会话管理。

这里统一维护 SQLAlchemy engine 与 session factory，
并采用延迟初始化策略，避免在尚未安装数据库驱动或尚未加载 `.env`
时就在模块导入阶段触发连接构造。
"""

from __future__ import annotations

from collections.abc import Generator

from sqlalchemy import Engine, create_engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.config import get_settings


class Base(DeclarativeBase):
    """SQLAlchemy declarative 基类。"""


SessionLocal = sessionmaker(autoflush=False, autocommit=False, expire_on_commit=False, class_=Session)
_engine: Engine | None = None


def get_engine() -> Engine:
    """返回延迟创建的数据库 engine。"""

    global _engine
    if _engine is None:
        settings = get_settings()
        _engine = create_engine(settings.database_url, pool_pre_ping=True)
    return _engine


def get_session_factory() -> sessionmaker[Session]:
    """返回绑定到 engine 的 session factory。"""

    if SessionLocal.kw.get("bind") is None:
        SessionLocal.configure(bind=get_engine())
    return SessionLocal


def get_db_session() -> Generator[Session, None, None]:
    """为 FastAPI 依赖注入提供数据库会话。"""

    session = get_session_factory()()
    try:
        yield session
    finally:
        session.close()
