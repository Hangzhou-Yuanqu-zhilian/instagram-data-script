"""本地开发入口。

保留顶层 `main.py` 仅为了兼容直接执行习惯，
实际应用对象位于 `app.main:app`。
"""

from app.main import app

__all__ = ["app"]
