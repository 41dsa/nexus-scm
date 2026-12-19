"""租户上下文与事务。

每个请求一个独立事务。租户上下文用 SET LOCAL 写入，
事务结束自动还原，连接归还池前不会残留上一个租户。
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.core.errors import DomainError


@dataclass(frozen=True)
class TenantContext:
    """一次请求的租户与组织边界。"""

    tenant_id: UUID
    org_id: UUID


_engine: Engine | None = None
_session_factory: sessionmaker[Session] | None = None


def create_db_engine(database_url: str | None = None) -> Engine:
    from app.core.config import get_settings

    url = database_url or get_settings().database_url
    return create_engine(url, pool_pre_ping=True, future=True)


def get_engine() -> Engine:
    global _engine
    if _engine is None:
        _engine = create_db_engine()
    return _engine


def get_session_factory() -> sessionmaker[Session]:
    global _session_factory
    if _session_factory is None:
        _session_factory = sessionmaker(bind=get_engine(), expire_on_commit=False, future=True)
    return _session_factory


def reset_engine() -> None:
    """丢弃缓存的引擎与会话工厂。配置变更与测试用。"""
    global _engine, _session_factory
    if _engine is not None:
        _engine.dispose()
    _engine = None
    _session_factory = None


def set_tenant(session: Session, tenant_id: UUID | str) -> None:
    """在当前事务内设置租户上下文。

    使用 SET LOCAL（is_local=true），事务结束自动失效，
    因此同一连接先后访问两个租户不会串行泄露。
    """
    session.execute(
        text("SELECT set_config('app.tenant_id', :tenant_id, true)"),
        {"tenant_id": str(tenant_id)},
    )


@contextmanager
def tenant_session(tenant_id: UUID | str) -> Iterator[Session]:
    """开启一个绑定租户的事务。异常时回滚。"""
    with get_session_factory()() as session, session.begin():
        set_tenant(session, tenant_id)
        yield session


@contextmanager
def request_session(tenant_id: UUID | str) -> Iterator[Session]:
    """请求级会话。

    与 tenant_session 相同，但会话在退出时关闭，供 FastAPI 依赖使用。
    """
    session = get_session_factory()()
    try:
        with session.begin():
            set_tenant(session, tenant_id)
            yield session
    finally:
        session.close()


def require_org(org_id: UUID | None) -> UUID:
    """校验请求头给出的当前组织。"""
    if org_id is None:
        raise DomainError(400, "BAD_INPUT", "缺少当前授权组织", field="X-Org-Id")
    return org_id
