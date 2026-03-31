"""等待 PostgreSQL 就绪的 CLI。"""

from __future__ import annotations

import sys
import time

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.db import get_engine


def main() -> int:
    """轮询数据库直到成功连通或超时。"""

    deadline = time.time() + 60
    engine = get_engine()
    while time.time() < deadline:
        try:
            with engine.connect() as connection:
                connection.execute(text("SELECT 1"))
            print("数据库连接正常。")
            return 0
        except SQLAlchemyError as exc:
            print(f"等待数据库中: {exc}", file=sys.stderr)
            time.sleep(2)
    print("数据库在 60 秒内仍不可用，退出启动流程。", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
