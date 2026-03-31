#!/usr/bin/env sh

set -eu

# 该脚本作为容器入口，负责校验环境变量、等待数据库就绪、
# 执行迁移并启动 FastAPI 服务。

if [ -x ".venv/bin/python" ]; then
  PYTHON_BIN=".venv/bin/python"
elif command -v python >/dev/null 2>&1; then
  PYTHON_BIN="python"
elif command -v python3 >/dev/null 2>&1; then
  PYTHON_BIN="python3"
else
  echo "未找到 python 或 python3，可执行环境不完整。" >&2
  exit 1
fi

if [ -f ".env" ]; then
  set -a
  . ./.env
  set +a
fi

required_vars="DATABASE_URL MINIO_ENDPOINT MINIO_ACCESS_KEY MINIO_SECRET_KEY MINIO_BUCKET APP_HOST APP_PORT APP_BASE_URL"

for name in $required_vars; do
  value=$(printenv "$name" || true)
  if [ -z "$value" ]; then
    echo "缺少必填环境变量: $name" >&2
    exit 1
  fi
done

"${PYTHON_BIN}" -m app.cli.wait_for_db
"${PYTHON_BIN}" -m alembic upgrade head
exec "${PYTHON_BIN}" -m uvicorn app.main:app --host "${APP_HOST}" --port "${APP_PORT}"
