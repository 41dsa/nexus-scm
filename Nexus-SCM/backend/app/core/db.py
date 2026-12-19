"""Synchronous SQLAlchemy session helpers.

Each request gets its own transaction. Tenant identity is always set with
SET LOCAL inside that transaction so pooled connections never leak tenant scope.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from uuid import UUID

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import get_settings


def create_db_engine(database_url: str | None = None) -> Engine:
    url = database_url or get_settings().database_url
    return create_engine(url, pool_pre_ping=True, future=True)


_engine: Engine | None = None
_session_factory: sessionmaker[Session] | None = None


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


def set_tenant(session: Session, tenant_id: UUID | str) -> None:
    session.execute(text("SELECT set_config('app.tenant_id', :tenant_id, true)"), {"tenant_id": str(tenant_id)})


@contextmanager
def tenant_session(tenant_id: UUID | str) -> Iterator[Session]:
    """Open a transaction scoped to a tenant; rollback on any error."""
    with get_session_factory()() as session, session.begin():
        set_tenant(session, tenant_id)
        yield session
