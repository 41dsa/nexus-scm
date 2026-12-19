"""在隔离空库上初始化 Nexus SCM 数据库。

步骤：建实例级角色 → 按需建库 → 设置应用账号口令 → 执行 Alembic 迁移。
拒绝在已存在业务表的库上重复初始化，避免误覆盖存量数据。
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

BACKEND_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_DIR))

DEFAULT_ADMIN_URL = "postgresql+psycopg://nexus:nexus@127.0.0.1:55433/postgres"
DEFAULT_DB_NAME = "nexus_scm"
DEFAULT_APP_PASSWORD = "nexus_app_local_dev"


def _admin_url() -> str:
    return os.environ.get("NEXUS_ADMIN_DATABASE_URL", DEFAULT_ADMIN_URL)


def main() -> int:
    admin_url = _admin_url()
    target_name = os.environ.get("NEXUS_DB_NAME", DEFAULT_DB_NAME)
    app_password = os.environ.get("NEXUS_APP_PASSWORD", DEFAULT_APP_PASSWORD)

    admin_engine = create_engine(admin_url, isolation_level="AUTOCOMMIT", future=True)
    script = (BACKEND_DIR / "scripts" / "bootstrap_roles.sql").read_text(encoding="utf8")
    with admin_engine.connect() as conn:
        print("==> 检查实例角色")
        conn.exec_driver_sql(script)
        exists = conn.execute(
            text("SELECT count(*) FROM pg_database WHERE datname = :name"), {"name": target_name}
        ).scalar_one()
        if not exists:
            print(f"==> 创建数据库 {target_name}")
            conn.execute(text(f'CREATE DATABASE "{target_name}"'))
        else:
            print(f"==> 数据库 {target_name} 已存在，跳过创建")
        conn.exec_driver_sql(
            f"ALTER ROLE nexus_app WITH LOGIN PASSWORD '{app_password.replace(chr(39), chr(39) * 2)}'"
        )
    admin_engine.dispose()

    target_url = make_url(admin_url).set(database=target_name)
    target_dsn = target_url.render_as_string(hide_password=False)
    engine = create_engine(target_dsn, future=True)
    with engine.connect() as conn:
        existing = conn.execute(
            text(
                """
                SELECT count(*) FROM information_schema.tables
                WHERE table_schema = ANY(ARRAY['buy','plan','logi','risk','decide','fin','ai','gov'])
                """
            )
        ).scalar_one()
    engine.dispose()
    if existing:
        if os.environ.get("NEXUS_INIT_IDEMPOTENT") == "1":
            print(f"==> 数据库 {target_name} 已初始化（{existing} 张业务表），跳过")
            return 0
        raise SystemExit(
            f"数据库 {target_name} 已有 {existing} 张业务表。拒绝在存量库重跑初始化。"
        )

    print("==> 执行迁移")
    env = dict(os.environ)
    env["NEXUS_DATABASE_URL"] = target_dsn
    subprocess.run(
        [sys.executable, "-m", "alembic", "-c", str(BACKEND_DIR / "alembic.ini"), "upgrade", "head"],
        check=True,
        env=env,
        cwd=str(BACKEND_DIR),
    )
    print(f"==> 完成：{target_name} 已就绪")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
