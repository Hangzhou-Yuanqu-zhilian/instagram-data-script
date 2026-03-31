"""Pytest 公共测试配置。

当前仓库没有打包为可安装模块，因此测试运行时需要显式把项目根目录加入
`sys.path`，确保 `app.*` 导入在本地开发环境和 CI 中都稳定可用。
"""

from __future__ import annotations

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]

if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
