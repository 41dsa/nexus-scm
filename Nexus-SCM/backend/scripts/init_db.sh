#!/usr/bin/env bash
# 初始化一个全新的 Nexus SCM 数据库。
#
# 只允许在隔离的空库上执行；脚本会拒绝已存在业务表的库。
set -euo pipefail

BACKEND_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${BACKEND_DIR}"

uv run python scripts/init_db.py
