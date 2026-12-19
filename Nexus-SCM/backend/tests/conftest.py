"""集成测试夹具。

需要一个隔离的 PostgreSQL 17 实例。默认连接 docker compose 提供的本地实例，
库名以 nexus_scm_test_ 开头，测试结束后整体删除，绝不触碰业务库。

行策略对超级用户不生效，因此租户隔离用例必须以受限应用账号 nexus_app 连接。
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine, make_url

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PROJECT_ROOT = BACKEND_ROOT.parent
ADMIN_URL = os.environ.get(
    "NEXUS_TEST_ADMIN_URL",
    "postgresql+psycopg://nexus:nexus@127.0.0.1:55433/postgres",
)
TEST_DB_PREFIX = "nexus_scm_test_"
APP_ROLE = "nexus_app"
APP_ROLE_PASSWORD = "nexus_app_local_dev"


def _database_url(db_name: str, role: str | None = None) -> str:
    url = make_url(ADMIN_URL)
    if role:
        return url.set(username=role, password=APP_ROLE_PASSWORD, database=db_name).render_as_string(
            hide_password=False
        )
    return url.set(database=db_name).render_as_string(hide_password=False)


def _admin_engine() -> Engine:
    return create_engine(ADMIN_URL, isolation_level="AUTOCOMMIT", future=True)


def _bootstrap_roles() -> None:
    """角色是实例级对象，先在实例上建好，迁移再按库授权。"""
    script = BACKEND_ROOT / "scripts" / "bootstrap_roles.sql"
    with _admin_engine().connect() as conn:
        conn.exec_driver_sql(script.read_text(encoding="utf8"))


@pytest.fixture(scope="session")
def migrated_database() -> Iterator[Engine]:
    """在一次性空库上执行全部迁移，然后把库交给测试使用。"""
    db_name = f"{TEST_DB_PREFIX}{uuid.uuid4().hex[:12]}"
    admin = _admin_engine()
    _bootstrap_roles()
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{db_name}"'))

    engine = create_engine(_database_url(db_name), future=True)
    try:
        from alembic import command
        from alembic.config import Config

        config = Config(str(BACKEND_ROOT / "alembic.ini"))
        config.set_main_option("script_location", str(BACKEND_ROOT / "migrations"))
        config.set_main_option("sqlalchemy.url", _database_url(db_name))
        command.upgrade(config, "head")
        yield engine
    finally:
        engine.dispose()
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE)'))
        admin.dispose()


@pytest.fixture(scope="session")
def app_database(migrated_database: Engine) -> Iterator[Engine]:
    """以受限应用账号连接的引擎。行策略对其真实生效。"""
    db_name = migrated_database.url.database
    with migrated_database.connect() as conn:
        conn.exec_driver_sql(
            f"ALTER ROLE {APP_ROLE} WITH LOGIN PASSWORD '{APP_ROLE_PASSWORD}'"
        )
        conn.commit()
    engine = create_engine(_database_url(db_name, role=APP_ROLE), future=True)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture
def tenant(app_database: Engine) -> Iterator[uuid.UUID]:
    """在受限账号上开启一个租户上下文。"""
    tenant_id = uuid.uuid4()
    with app_database.connect() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :t, false)"),
            {"t": str(tenant_id)},
        )
        yield tenant_id


@pytest.fixture(scope="session")
def api_runtime(app_database: Engine) -> Iterator[None]:
    """把应用的运行配置指向隔离测试库，并启用本地模拟身份提供方。"""
    import tempfile

    from app.core.config import get_settings
    from app.core.identity import reset_identity_provider
    from app.core.tenant import reset_engine

    storage_dir = tempfile.mkdtemp(prefix="nexus-test-object-store-")
    previous = {
        "NEXUS_DATABASE_URL": os.environ.get("NEXUS_DATABASE_URL"),
        "NEXUS_OIDC_DEV_MODE": os.environ.get("NEXUS_OIDC_DEV_MODE"),
        "NEXUS_OBJECT_STORE_DIR": os.environ.get("NEXUS_OBJECT_STORE_DIR"),
        "NEXUS_FILE_SIGNING_SECRET": os.environ.get("NEXUS_FILE_SIGNING_SECRET"),
    }
    os.environ["NEXUS_DATABASE_URL"] = app_database.url.render_as_string(hide_password=False)
    os.environ["NEXUS_OIDC_DEV_MODE"] = "true"
    os.environ["NEXUS_OBJECT_STORE_DIR"] = storage_dir
    os.environ["NEXUS_FILE_SIGNING_SECRET"] = "test-file-signing-secret"
    get_settings.cache_clear()
    reset_identity_provider()
    reset_engine()
    try:
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        import shutil

        shutil.rmtree(storage_dir, ignore_errors=True)
        get_settings.cache_clear()
        reset_identity_provider()
        reset_engine()


def run_sql_file(engine: Engine, relative_path: str) -> None:
    """执行仓库中的 SQL 脚本（用于校验脚本）。

    脚本自带 BEGIN/ROLLBACK 事务包裹，因此用自动提交连接原样执行。
    """
    path = PROJECT_ROOT / relative_path
    sql = path.read_text(encoding="utf8")
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        conn.exec_driver_sql(sql)
