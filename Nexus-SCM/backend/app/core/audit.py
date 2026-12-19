"""审计留痕。

审计独立于业务事务：被拒绝的操作同样落库，且业务事务回滚不会带走审计行。
审计表只增不改，普通应用账号没有删除权。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.engine import Engine

from app.core.tenant import get_engine

ALLOW = "allow"
DENY = "deny"


@dataclass(frozen=True)
class AuditEntry:
    """一条审计记录。

    object_key 用 "<类型>:<标识>" 形式，operation 用契约里的权限动作。
    digest 是输入摘要，避免把敏感原文写进日志。
    """

    tenant_id: UUID
    actor_id: UUID | None
    object_key: str
    operation: str
    decision: str
    reason: str
    trace: str
    digest: str

    @property
    def allowed(self) -> bool:
        return self.decision == ALLOW


def digest_of(*parts: object) -> str:
    """生成稳定的输入摘要。"""
    hasher = hashlib.sha256()
    for part in parts:
        hasher.update(str(part).encode("utf8"))
        hasher.update(b"\x1f")
    return "sha256:" + hasher.hexdigest()


def write_audit(engine: Engine, entry: AuditEntry) -> None:
    """写入一条审计。

    使用独立事务提交，不与业务事务绑定。
    """
    if entry.decision == DENY and not entry.reason:
        raise ValueError("拒绝记录必须带理由")
    with engine.begin() as conn:
        # 审计表同样受租户行策略保护，写入前先设置本地租户上下文。
        conn.execute(
            text("SELECT set_config('app.tenant_id', :tenant_id, true)"),
            {"tenant_id": str(entry.tenant_id)},
        )
        conn.execute(
            text(
                """
                INSERT INTO gov.audit
                  (tenant_id, actor_id, object_key, operation, decision, reason, trace, digest)
                VALUES (:tenant, :actor, :object_key, :operation, :decision, :reason, :trace, :digest)
                """
            ),
            {
                "tenant": str(entry.tenant_id),
                "actor": str(entry.actor_id) if entry.actor_id else None,
                "object_key": entry.object_key,
                "operation": entry.operation,
                "decision": entry.decision,
                "reason": entry.reason,
                "trace": entry.trace,
                "digest": entry.digest,
            },
        )


def write_audit_default(entry: AuditEntry) -> None:
    """用默认引擎写审计。"""
    write_audit(get_engine(), entry)


def audit_denied(
    *,
    tenant_id: UUID,
    actor_id: UUID | None,
    operation: str,
    object_key: str,
    reason: str,
    trace: str,
    **parts: object,
) -> None:
    """记录一次被拒绝的操作。"""
    write_audit_default(
        AuditEntry(
            tenant_id=tenant_id,
            actor_id=actor_id,
            object_key=object_key,
            operation=operation,
            decision=DENY,
            reason=reason,
            trace=trace,
            digest=digest_of(*parts),
        )
    )


def audit_allowed(
    *,
    tenant_id: UUID,
    actor_id: UUID | None,
    operation: str,
    object_key: str,
    trace: str,
    **parts: object,
) -> None:
    """记录一次成功操作。"""
    write_audit_default(
        AuditEntry(
            tenant_id=tenant_id,
            actor_id=actor_id,
            object_key=object_key,
            operation=operation,
            decision=ALLOW,
            reason="ok",
            trace=trace,
            digest=digest_of(*parts),
        )
    )


def now_utc() -> datetime:
    return datetime.now(UTC)
