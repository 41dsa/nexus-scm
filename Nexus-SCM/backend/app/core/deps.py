"""请求依赖。

每个请求都重新校验身份、组织、动作与字段。
撤权后下一次请求立即失效，不依赖长时有效的登录声明。
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import Depends, Header, Request
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.audit import audit_denied
from app.core.authorization import Scope, load_scope
from app.core.errors import DomainError
from app.core.identity import Principal, bearer_token, get_identity_provider
from app.core.tenant import request_session


@dataclass
class RequestContext:
    """一次请求的完整上下文。"""

    principal: Principal
    org_id: UUID
    trace: str
    session: Session

    @property
    def tenant_id(self) -> UUID:
        return self.principal.tenant_id


def trace_of(request: Request) -> str:
    """取请求关联号。"""
    trace = getattr(request.state, "trace_id", None)
    return str(trace or "tr-unknown")


def current_principal(
    request: Request,
    authorization: Annotated[str | None, Header()] = None,
) -> Principal:
    """校验访问令牌并返回自然人身份。"""
    token = bearer_token(authorization)
    principal = get_identity_provider().verify(token)
    request.state.principal = principal
    return principal


def request_context(
    request: Request,
    principal: Annotated[Principal, Depends(current_principal)],
    x_org_id: Annotated[UUID | None, Header(alias="X-Org-Id")] = None,
) -> Iterator[RequestContext]:
    """组装请求上下文并校验组织边界与人员状态。

    组织必须在令牌授权范围内；越界的组织不可见，返回 403。
    人员状态与授权每次都现查，停用后下一次请求即被拒绝。
    """
    trace = trace_of(request)
    if x_org_id is None:
        raise DomainError(400, "BAD_INPUT", "缺少当前授权组织", field="X-Org-Id")
    if x_org_id not in principal.org_ids:
        audit_denied(
            tenant_id=principal.tenant_id,
            actor_id=principal.person_id,
            operation="session.read",
            object_key=f"org:{x_org_id}",
            reason="组织不在令牌授权范围内",
            trace=trace,
            org=x_org_id,
        )
        raise DomainError(403, "DENIED", "无权访问该组织")

    now = datetime.now(UTC)
    reason: str | None = None
    actor_for_audit: UUID | None = principal.person_id
    with request_session(principal.tenant_id) as session:
        person = session.execute(
            text(
                """
                SELECT state, identity_key, valid_from, valid_to
                FROM gov.person WHERE id = :id
                """
            ),
            {"id": str(principal.person_id)},
        ).first()
        if person is None:
            actor_for_audit = None
            reason = "身份不存在或不可见"
        else:
            state, identity_key, valid_from, valid_to = person
            if state != "active":
                reason = "身份已停用"
            elif valid_from > now or (valid_to is not None and valid_to <= now):
                reason = "身份不在有效期内"
            elif identity_key and principal.identity_key and identity_key != principal.identity_key:
                reason = "身份标识不匹配"

        if reason is None:
            org = session.execute(
                text(
                    """
                    SELECT 1 FROM gov.org
                    WHERE id = :id AND valid_from <= :now
                      AND (valid_to IS NULL OR valid_to > :now)
                    """
                ),
                {"id": str(x_org_id), "now": now},
            ).first()
            if org is None:
                reason = "组织不存在或不可见"

        if reason is None:
            yield RequestContext(
                principal=principal,
                org_id=x_org_id,
                trace=trace,
                session=session,
            )
            return

    # 已退出业务事务；拒绝审计用独立事务落库。
    audit_denied(
        tenant_id=principal.tenant_id,
        actor_id=actor_for_audit,
        operation="session.read",
        object_key=f"org:{x_org_id}",
        reason=reason,
        trace=trace,
        person=principal.person_id,
        org=x_org_id,
    )
    raise DomainError(403, "DENIED", reason)


def current_scope(context: Annotated[RequestContext, Depends(request_context)]) -> Scope:
    """读取当前组织下的有效授权。"""
    return load_scope(
        context.session,
        tenant_id=context.tenant_id,
        person_id=context.principal.person_id,
        org_id=context.org_id,
    )


def require_permission(action: str):
    """生成一个校验指定动作的依赖。"""

    def dependency(
        context: Annotated[RequestContext, Depends(request_context)],
        scope: Annotated[Scope, Depends(current_scope)],
    ) -> RequestContext:
        if not scope.allows(action):
            audit_denied(
                tenant_id=context.tenant_id,
                actor_id=context.principal.person_id,
                operation=action,
                object_key=f"org:{context.org_id}",
                reason="动作未授权",
                trace=context.trace,
                action=action,
            )
            raise DomainError(403, "DENIED", f"无权执行动作 {action}")
        return context

    return dependency


def require_scope(action: str):
    """生成一个同时返回请求上下文与授权范围的依赖。"""

    def dependency(
        context: Annotated[RequestContext, Depends(request_context)],
        scope: Annotated[Scope, Depends(current_scope)],
    ) -> tuple[RequestContext, Scope]:
        if not scope.allows(action):
            audit_denied(
                tenant_id=context.tenant_id,
                actor_id=context.principal.person_id,
                operation=action,
                object_key=f"org:{context.org_id}",
                reason="动作未授权",
                trace=context.trace,
                action=action,
            )
            raise DomainError(403, "DENIED", f"无权执行动作 {action}")
        return context, scope

    return dependency


__all__ = [
    "RequestContext",
    "Scope",
    "current_principal",
    "current_scope",
    "request_context",
    "require_permission",
    "require_scope",
    "trace_of",
]
