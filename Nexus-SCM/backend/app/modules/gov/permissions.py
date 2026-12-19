"""系统管理 / 角色权限：授权、预览、撤权与查询。"""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import UTC, datetime
from typing import Annotated, Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Header, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text

from app.core.audit import digest_of
from app.core.authorization import Grant, combine_grants, load_scope
from app.core.deps import RequestContext, require_permission
from app.core.errors import DomainError
from app.core.idempotency import execute_idempotent, validate_key
from app.core.jobs import JobResult, create_job, finish_job, start_job

router = APIRouter(tags=["系统管理"])

DEFAULT_LIMIT = 30
MAX_LIMIT = 100


class PermissionsGrantInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    person_id: UUID
    org_id: UUID
    role_code: str = Field(min_length=1, max_length=2000)
    actions: list[str] = Field(min_length=1, max_length=100)
    fields: list[str] = Field(min_length=1, max_length=100)
    valid_from: datetime
    valid_to: datetime | None = None


class PermissionsPreviewInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    person_id: UUID
    org_id: UUID
    role_code: str = Field(min_length=1, max_length=2000)
    actions: list[str] = Field(min_length=1, max_length=100)
    fields: list[str] = Field(min_length=1, max_length=100)


class PermissionsRevokeInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    expected_version: int = Field(ge=1)
    reason: str = Field(min_length=1, max_length=2000)


def _encode_cursor(created_at: datetime, row_id: UUID) -> str:
    raw = json.dumps({"t": created_at.isoformat(), "i": str(row_id)})
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def _decode_cursor(cursor: str) -> tuple[datetime, UUID]:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded.encode()).decode())
        return datetime.fromisoformat(data["t"]), UUID(data["i"])
    except (ValueError, KeyError, TypeError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise DomainError(400, "BAD_INPUT", "游标格式无效", field="cursor") from exc


def _as_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return [value]
        value = parsed
    if isinstance(value, list):
        return [str(item) for item in value]
    return [str(value)]


def _digest_row(row: dict[str, Any]) -> str:
    payload = {
        "id": str(row["id"]),
        "row_ver": int(row["row_ver"]),
        "person_id": str(row["person_id"]),
        "org_id": str(row["org_id"]),
        "role_code": row["role_code"],
        "actions": _as_list(row["actions"]),
        "fields": _as_list(row["fields"]),
        "valid_from": row["valid_from"].isoformat(),
        "valid_to": row["valid_to"].isoformat() if row.get("valid_to") else None,
    }
    return "sha256:" + hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def _require_aware(moment: datetime, field: str) -> datetime:
    if moment.tzinfo is None:
        raise DomainError(400, "BAD_INPUT", f"字段 {field} 必须包含时区", field=field)
    return moment


def _ensure_person(context: RequestContext, person_id: UUID) -> None:
    exists = context.session.execute(
        text("SELECT 1 FROM gov.person WHERE tenant_id = :tenant AND id = :id"),
        {"tenant": str(context.tenant_id), "id": str(person_id)},
    ).first()
    if exists is None:
        raise DomainError(404, "NOT_VISIBLE", "人员不存在或不可见")


def _ensure_org_and_authority(context: RequestContext, org_id: UUID) -> None:
    """目标组织必须存在，且当前操作人在该组织拥有授权管理权限。"""
    org = context.session.execute(
        text(
            """
            SELECT 1 FROM gov.org
            WHERE tenant_id = :tenant AND id = :id
              AND valid_from <= clock_timestamp()
              AND (valid_to IS NULL OR valid_to > clock_timestamp())
            """
        ),
        {"tenant": str(context.tenant_id), "id": str(org_id)},
    ).first()
    if org is None:
        raise DomainError(422, "RULE_FAILED", "组织不存在或已失效", field="org_id")
    if org_id not in context.principal.org_ids:
        raise DomainError(403, "DENIED", "无权管理该组织的授权")
    if org_id != context.org_id:
        scope = load_scope(
            context.session,
            tenant_id=context.tenant_id,
            person_id=context.principal.person_id,
            org_id=org_id,
        )
        if not scope.allows("permissions.grant") and not scope.allows("permissions.preview"):
            raise DomainError(403, "DENIED", "无权管理该组织的授权")


def _audit_grant(
    context: RequestContext,
    *,
    operation: str,
    object_key: str,
    reason: str,
    digest: str,
) -> None:
    context.session.execute(
        text(
            """
            INSERT INTO gov.audit
              (tenant_id, actor_id, object_key, operation, decision, reason, trace, digest)
            VALUES (:tenant, :actor, :object_key, :operation, 'allow', :reason, :trace, :digest)
            """
        ),
        {
            "tenant": str(context.tenant_id),
            "actor": str(context.principal.person_id),
            "object_key": object_key,
            "operation": operation,
            "reason": reason,
            "trace": context.trace,
            "digest": digest,
        },
    )


@router.get("/permissions")
def list_permissions(
    context: Annotated[RequestContext, Depends(require_permission("permissions.read"))],
    id: Annotated[UUID | None, Query()] = None,
    person_id: Annotated[UUID | None, Query()] = None,
    role_code: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    from_at: Annotated[datetime | None, Query()] = None,
    to_at: Annotated[datetime | None, Query()] = None,
    cursor: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    snapshot_id: Annotated[UUID | None, Query()] = None,
    job_id: Annotated[UUID | None, Query()] = None,
) -> dict[str, Any]:
    """查询岗位授权记录。"""
    del job_id
    clauses = ["tenant_id = :tenant"]
    params: dict[str, Any] = {"tenant": str(context.tenant_id), "limit": limit + 1}
    if id is not None:
        clauses.append("id = :id")
        params["id"] = str(id)
    if person_id is not None:
        clauses.append("person_id = :person_id")
        params["person_id"] = str(person_id)
    if role_code:
        clauses.append("role_code ILIKE :role_code")
        params["role_code"] = f"%{role_code}%"
    if from_at is not None:
        clauses.append("valid_from >= :from_at")
        params["from_at"] = _require_aware(from_at, "from_at")
    if to_at is not None:
        clauses.append("valid_from <= :to_at")
        params["to_at"] = _require_aware(to_at, "to_at")
    if cursor:
        c_time, c_id = _decode_cursor(cursor)
        clauses.append("(created_at < :c_time OR (created_at = :c_time AND id < :c_id))")
        params["c_time"] = c_time
        params["c_id"] = str(c_id)
    sql = (
        "SELECT id, row_ver, created_at, person_id, org_id, role_code, actions, fields, "
        "valid_from, valid_to FROM gov.role_grant WHERE "
        + " AND ".join(clauses)
        + " ORDER BY created_at DESC, id DESC LIMIT :limit"
    )
    rows = context.session.execute(text(sql), params).mappings().all()
    has_more = len(rows) > limit
    page = rows[:limit]
    items: list[dict[str, Any]] = []
    for row in page:
        item: dict[str, Any] = {
            "id": str(row["id"]),
            "row_ver": int(row["row_ver"]),
            "person_id": str(row["person_id"]),
            "org_id": str(row["org_id"]),
            "role_code": row["role_code"],
            "actions": _as_list(row["actions"]),
            "fields": _as_list(row["fields"]),
            "valid_from": row["valid_from"].isoformat(),
            "digest": _digest_row(dict(row)),
        }
        if row["valid_to"] is not None:
            item["valid_to"] = row["valid_to"].isoformat()
        items.append(item)
    response: dict[str, Any] = {
        "items": items,
        "trace": context.trace,
        "as_of": datetime.now(UTC).isoformat(),
        "stale": False,
        "redacted": [],
    }
    if has_more and page:
        response["next_cursor"] = _encode_cursor(page[-1]["created_at"], page[-1]["id"])
    if snapshot_id is not None:
        response["snapshot_id"] = str(snapshot_id)
    return response


@router.post("/permissions/grant", status_code=201)
def grant_permission(
    payload: PermissionsGrantInput,
    context: Annotated[RequestContext, Depends(require_permission("permissions.grant"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> JSONResponse:
    """授予岗位授权：绑定人员、组织、动作、字段与有效期。"""
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        valid_from = _require_aware(payload.valid_from, "valid_from")
        valid_to = (
            _require_aware(payload.valid_to, "valid_to") if payload.valid_to is not None else None
        )
        if valid_to is not None and valid_to <= valid_from:
            raise DomainError(422, "RULE_FAILED", "截止时间必须晚于生效时间", field="valid_to")
        _ensure_person(context, payload.person_id)
        _ensure_org_and_authority(context, payload.org_id)
        actions = list(dict.fromkeys(item for item in payload.actions if item))
        fields = list(dict.fromkeys(item for item in payload.fields if item))
        if not actions or not fields:
            raise DomainError(422, "RULE_FAILED", "动作与字段列表不能为空")

        row = (
            context.session.execute(
                text(
                    """
                    INSERT INTO gov.role_grant
                      (tenant_id, person_id, org_id, role_code, actions, fields, valid_from, valid_to)
                    VALUES (:tenant, :person, :org, :role, CAST(:actions AS jsonb),
                            CAST(:fields AS jsonb), :valid_from, :valid_to)
                    ON CONFLICT (tenant_id, person_id, org_id, role_code, valid_from) DO NOTHING
                    RETURNING id, row_ver, valid_from, valid_to
                    """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "person": str(payload.person_id),
                    "org": str(payload.org_id),
                    "role": payload.role_code,
                    "actions": json.dumps(actions),
                    "fields": json.dumps(fields),
                    "valid_from": valid_from,
                    "valid_to": valid_to,
                },
            )
            .mappings()
            .first()
        )
        if row is None:
            raise DomainError(409, "CONFLICT", "该人员在同一组织下的相同岗位与生效时间已存在")
        now = datetime.now(UTC)
        if valid_from <= now and (valid_to is None or valid_to > now):
            state = "active"
        elif valid_from > now:
            state = "scheduled"
        else:
            state = "expired"
        _audit_grant(
            context,
            operation="permissions.grant",
            object_key=f"role_grant:{row['id']}",
            reason=f"授予岗位 {payload.role_code}",
            digest=digest_of(
                "permissions.grant", row["id"], payload.person_id, payload.org_id, actions, fields
            ),
        )
        return 201, {
            "id": str(row["id"]),
            "row_ver": int(row["row_ver"]),
            "state": state,
            "trace": context.trace,
        }

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="permissions.grant",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return JSONResponse(status_code=outcome.status, content=outcome.body)


@router.post("/permissions/preview", status_code=202)
def preview_permission(
    payload: PermissionsPreviewInput,
    context: Annotated[RequestContext, Depends(require_permission("permissions.preview"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> JSONResponse:
    """预览权限调整：列出新增与撤销的动作、字段范围，并提示兼岗风险。"""
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        _ensure_person(context, payload.person_id)
        _ensure_org_and_authority(context, payload.org_id)
        actions = list(dict.fromkeys(item for item in payload.actions if item))
        fields = list(dict.fromkeys(item for item in payload.fields if item))
        if not actions or not fields:
            raise DomainError(422, "RULE_FAILED", "动作与字段列表不能为空")
        now = datetime.now(UTC)
        old_scope = load_scope(
            context.session,
            tenant_id=context.tenant_id,
            person_id=payload.person_id,
            org_id=payload.org_id,
            moment=now,
        )
        proposed = Grant(
            grant_id=uuid4(),
            person_id=payload.person_id,
            org_id=payload.org_id,
            role_code=payload.role_code,
            actions=tuple(actions),
            fields=tuple(fields),
            valid_from=now,
            valid_to=None,
        )
        new_scope = combine_grants(payload.org_id, [*old_scope.grants, proposed])
        added_actions = sorted(
            (new_scope.allowed_actions - old_scope.allowed_actions) - new_scope.denied_actions
        )
        removed_actions = sorted(
            (old_scope.allowed_actions - new_scope.allowed_actions)
            | (new_scope.denied_actions - old_scope.denied_actions)
        )
        added_fields = sorted(
            (new_scope.allowed_fields - old_scope.allowed_fields) - new_scope.denied_fields
        )
        removed_fields = sorted(
            (old_scope.allowed_fields - new_scope.allowed_fields)
            | (new_scope.denied_fields - old_scope.denied_fields)
        )
        all_actions: set[str] = set()
        for grant in [*old_scope.grants, proposed]:
            all_actions.update(item.lstrip("!") for item in grant.actions)
        warning = ""
        if "approvals.submit" in all_actions and "approvals.vote" in all_actions:
            warning = "该人员同时具备提交与审批动作；系统仍按自然人阻止审批本人请求"
        preview = {
            "person_id": str(payload.person_id),
            "org_id": str(payload.org_id),
            "role_code": payload.role_code,
            "added_actions": added_actions,
            "removed_actions": removed_actions,
            "added_fields": added_fields,
            "removed_fields": removed_fields,
            "effective_actions": new_scope.action_codes(),
        }
        if warning:
            preview["separation_of_duty_warning"] = warning

        job_id, _ = create_job(
            context.session,
            tenant_id=context.tenant_id,
            org_id=context.org_id,
            actor_id=context.principal.person_id,
            job_key=f"permissions.preview:{uuid4()}",
            kind="permissions.preview",
        )
        start_job(context.session, tenant_id=context.tenant_id, job_id=job_id)
        finish_job(
            context.session,
            tenant_id=context.tenant_id,
            job_id=job_id,
            state="succeeded",
            result=JobResult(progress=100),
        )
        return 202, {
            "job_id": str(job_id),
            "state": "queued",
            "trace": context.trace,
            "preview": preview,
        }

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="permissions.preview",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return JSONResponse(status_code=outcome.status, content=outcome.body)


@router.post("/permissions/revoke")
def revoke_permission(
    payload: PermissionsRevokeInput,
    context: Annotated[RequestContext, Depends(require_permission("permissions.revoke"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    """撤回岗位授权：立即截止授权，下一次查询与下载均重新鉴权。"""
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        grant = (
            context.session.execute(
                text(
                    """
                    SELECT id, org_id, row_ver, valid_from, valid_to
                    FROM gov.role_grant
                    WHERE tenant_id = :tenant AND id = :id
                    FOR UPDATE
                    """
                ),
                {"tenant": str(context.tenant_id), "id": str(payload.id)},
            )
            .mappings()
            .first()
        )
        if grant is None:
            raise DomainError(404, "NOT_VISIBLE", "授权不存在或不可见")
        _ensure_org_and_authority(context, grant["org_id"])
        if int(grant["row_ver"]) != payload.expected_version:
            raise DomainError(
                409,
                "CONFLICT",
                "授权版本已变化，请刷新后重试",
                current_version=int(grant["row_ver"]),
            )
        updated = (
            context.session.execute(
                text(
                    """
                    UPDATE gov.role_grant
                    SET valid_to = GREATEST(clock_timestamp(), valid_from + interval '1 microsecond')
                    WHERE tenant_id = :tenant AND id = :id
                    RETURNING row_ver, valid_to
                    """
                ),
                {"tenant": str(context.tenant_id), "id": str(payload.id)},
            )
            .mappings()
            .one()
        )
        _audit_grant(
            context,
            operation="permissions.revoke",
            object_key=f"role_grant:{payload.id}",
            reason=payload.reason,
            digest=digest_of("permissions.revoke", payload.id, payload.reason),
        )
        return 200, {
            "id": str(payload.id),
            "row_ver": int(updated["row_ver"]),
            "state": "revoked",
            "trace": context.trace,
        }

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="permissions.revoke",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body
