#!/usr/bin/env bash
# 初始化一个全新的 Nexus SCM 数据库。
#
# 只允许在隔离的空库上执行；脚本会拒绝已存在的非测试库。
set -euo pipefail

DB_HOST="${NEXUS_DB_HOST:-127.0.0.1}"
DB_PORT="${NEXUS_DB_PORT:-55433}"
DB_USER="${NEXUS_DB_USER:-nexus}"
DB_NAME="${NEXUS_DB_NAME:-nexus_scm}"

BACKEND_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

echo "==> 检查实例角色"
psql "postgresql://${DB_USER}@${DB_HOST}:${DB_PORT}/postgres" \
  -v ON_ERROR_STOP=1 \
  -f "${BACKEND_DIR}/scripts/bootstrap_roles.sql"

echo "==> 创建数据库 ${DB_NAME}"
psql "postgresql://${DB_USER}@${DB_HOST}:${DB_PORT}/postgres" \
  -v ON_ERROR_STOP=1 \
  -c "CREATE DATABASE \"${DB_NAME}\""

echo "==> 执行迁移"
DATABASE_URL="postgresql+psycopg://${DB_USER}@${DB_HOST}:${DB_PORT}/${DB_NAME}" \
  uv run --project "${BACKEND_DIR}" alembic -c "${BACKEND_DIR}/alembic.ini" upgrade head

echo "==> 完成：${DB_NAME} 已就绪"
