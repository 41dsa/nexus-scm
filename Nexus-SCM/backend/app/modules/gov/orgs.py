"""系统管理 / 组织架构：组织树查询、创建、迁移预览、迁移与撤销。"""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Header, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text

from app.core.audit import digest_of
from app.core.deps import RequestContext, require_permission
from app.core.errors import DomainError
from app.core.idempotency import execute_idempotent, validate_key
from app.core.jobs import JobResult, create_job, finish_job, start_job

router = APIRouter(tags=["系统管理"])

DEFAULT_LIMIT = 30
MAX_LIMIT = 100
PREVIEW_TTL = timedelta(minutes=30)


class OrganizationsCreateInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    parent_id: UUID
    legal_no: str = Field(min_length=1, max_length=2000)
    code: str = Field(min_length=1, max_length=2000)
    zone: str = Field(min_length=1, max_length=2000)
    valid_from: datetime


class OrganizationsPreviewInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    expected_version: int = Field(ge=1)
    parent_id: UUID
    valid_from: datetime


class OrganizationsMoveInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    expected_version: int = Field(ge=1)
    parent_id: UUID
    valid_from: datetime
    digest: str = Field(min_length=1, max_length=2000)


class OrganizationsCloseInput(BaseModel):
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


def _aware(moment: datetime, field: str) -> datetime:
    if moment.tzinfo is None:
        raise DomainError(400, "BAD_INPUT", f"字段 {field} 必须包含时区", field=field)
    return moment


def _subtree_ids(context: RequestContext, root_id: UUID) -> list[UUID]:
    rows = context.session.execute(
        text(
            """
            WITH RECURSIVE tree AS (
              SELECT id FROM gov.org WHERE tenant_id = :tenant AND id = :root
              UNION ALL
              SELECT o.id FROM gov.org o
              JOIN tree t ON o.parent_id = t.id
              WHERE o.tenant_id = :tenant
            )
            SELECT id FROM tree
            """
        ),
        {"tenant": str(context.tenant_id), "root": str(root_id)},
    ).scalars().all()
    return list(rows)


def _require_org_in_scope(context: RequestContext, org_id: UUID) -> dict[str, Any]:
    if org_id not in _subtree_ids(context, context.org_id):
        raise DomainError(404, "NOT_VISIBLE", "组织不存在或不可见")
    row = (
        context.session.execute(
            text(
                """
                SELECT id, parent_id, legal_no, code, zone, valid_from, valid_to, row_ver
                FROM gov.org WHERE tenant_id = :tenant AND id = :id
                """
            ),
            {"tenant": str(context.tenant_id), "id": str(org_id)},
        )
        .mappings()
        .first()
    )
    if row is None:
        raise DomainError(404, "NOT_VISIBLE", "组织不存在或不可见")
    return dict(row)


def _is_descendant(context: RequestContext, org_id: UUID, candidate_parent: UUID) -> bool:
    """candidate_parent 是否为 org_id 自身或后代。"""
    return candidate_parent in _subtree_ids(context, org_id)


def _validate_parent(
    context: RequestContext, *, parent_id: UUID, valid_from: datetime, moving_org: UUID | None = None
) -> dict[str, Any]:
    parent = _require_org_in_scope(context, parent_id)
    if moving_org is not None and _is_descendant(context, moving_org, parent_id):
        raise DomainError(422, "RULE_FAILED", "禁止挂接到自身或自身后代", field="parent_id")
    if parent["valid_from"] > valid_from or (
        parent["valid_to"] is not None and parent["valid_to"] <= valid_from
    ):
        raise DomainError(422, "RULE_FAILED", "父级组织在生效日期无效", field="parent_id")
    return parent


def _impact(context: RequestContext, org_id: UUID) -> dict[str, Any]:
    subtree = [str(i) for i in _subtree_ids(context, org_id)]
    members = context.session.execute(
        text(
            """
            SELECT DISTINCT p.id, p.identity_key
            FROM gov.person p
            JOIN gov.role_grant g ON g.tenant_id = p.tenant_id AND g.person_id = p.id
            WHERE g.tenant_id = :tenant AND g.org_id = ANY(CAST(:orgs AS uuid[]))
            ORDER BY p.identity_key, p.id
            """
        ),
        {"tenant": str(context.tenant_id), "orgs": subtree},
    ).all()
    open_tasks = int(
        context.session.execute(
            text(
                """
                SELECT count(*) FROM risk.task t
                JOIN risk.risk r ON r.tenant_id = t.tenant_id AND r.id = t.risk_id
                WHERE t.tenant_id = :tenant AND r.org_id = ANY(CAST(:orgs AS uuid[]))
                  AND t.state NOT IN ('closed', 'cancelled', 'done', 'completed')
                """
            ),
            {"tenant": str(context.tenant_id), "orgs": subtree},
        ).scalar_one()
    )
    open_orders = int(
        context.session.execute(
            text(
                """
                SELECT count(*) FROM buy.po
                WHERE tenant_id = :tenant AND org_id = ANY(CAST(:orgs AS uuid[]))
                  AND cancelled < qty
                """
            ),
            {"tenant": str(context.tenant_id), "orgs": subtree},
        ).scalar_one()
    )
    return {
        "member_count": len(members),
        "members": [
            {"person_id": str(row[0]), "identity_key": row[1]} for row in members
        ],
        "open_tasks": open_tasks,
        "open_orders": open_orders,
        "descendant_count": max(0, len(subtree) - 1),
    }


def _preview_digest(
    *, org_id: UUID, parent_id: UUID, valid_from: datetime, row_ver: int, impact: dict[str, Any]
) -> str:
    payload = {
        "org_id": str(org_id),
        "parent_id": str(parent_id),
        "valid_from": valid_from.isoformat(),
        "row_ver": row_ver,
        "impact": impact,
    }
    return "sha256:" + hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def _row_digest(row: dict[str, Any], member_count: int) -> str:
    payload = {
        "id": str(row["id"]),
        "parent_id": str(row["parent_id"]) if row["parent_id"] else None,
        "legal_no": row["legal_no"],
        "code": row["code"],
        "zone": row["zone"],
        "valid_from": row["valid_from"].isoformat(),
        "valid_to": row["valid_to"].isoformat() if row["valid_to"] else None,
        "row_ver": int(row["row_ver"]),
        "member_count": member_count,
    }
    return "sha256:" + hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


@router.get("/organizations")
def list_organizations(
    context: Annotated[RequestContext, Depends(require_permission("organizations.read"))],
    id: Annotated[UUID | None, Query()] = None,
    parent_id: Annotated[UUID | None, Query()] = None,
    code: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    from_at: Annotated[datetime | None, Query()] = None,
    to_at: Annotated[datetime | None, Query()] = None,
    cursor: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    snapshot_id: Annotated[UUID | None, Query()] = None,
    job_id: Annotated[UUID | None, Query()] = None,
) -> dict[str, Any]:
    """查询当前授权组织范围内的组织树。"""
    del job_id
    subtree = [str(i) for i in _subtree_ids(context, context.org_id)]
    clauses = ["tenant_id = :tenant", "id = ANY(CAST(:subtree AS uuid[]))"]
    params: dict[str, Any] = {
        "tenant": str(context.tenant_id),
        "subtree": subtree,
        "limit": limit + 1,
    }
    if id is not None:
        clauses.append("id = :id")
        params["id"] = str(id)
    if parent_id is not None:
        clauses.append("parent_id = :parent_id")
        params["parent_id"] = str(parent_id)
    if code:
        clauses.append("code ILIKE :code")
        params["code"] = f"%{code}%"
    if from_at is not None:
        clauses.append("valid_from >= :from_at")
        params["from_at"] = _aware(from_at, "from_at")
    if to_at is not None:
        clauses.append("valid_from <= :to_at")
        params["to_at"] = _aware(to_at, "to_at")
    if cursor:
        c_time, c_id = _decode_cursor(cursor)
        clauses.append("(created_at < :c_time OR (created_at = :c_time AND id < :c_id))")
        params["c_time"] = c_time
        params["c_id"] = str(c_id)
    sql = (
        "SELECT id, row_ver, created_at, parent_id, legal_no, code, zone, valid_from, valid_to "
        "FROM gov.org WHERE "
        + " AND ".join(clauses)
        + " ORDER BY created_at DESC, id DESC LIMIT :limit"
    )
    rows = context.session.execute(text(sql), params).mappings().all()
    has_more = len(rows) > limit
    page = rows[:limit]
    items: list[dict[str, Any]] = []
    now = datetime.now(UTC)
    for row in page:
        member_count = int(
            context.session.execute(
                text(
                    "SELECT count(DISTINCT person_id) FROM gov.role_grant "
                    "WHERE tenant_id = :tenant AND org_id = :org"
                ),
                {"tenant": str(context.tenant_id), "org": str(row["id"])},
            ).scalar_one()
        )
        preview = (
            context.session.execute(
                text(
                    """
                    SELECT id, digest FROM gov.org_preview
                    WHERE tenant_id = :tenant AND org_id = :org AND expires_at > :now
                    ORDER BY created_at DESC LIMIT 1
                    """
                ),
                {"tenant": str(context.tenant_id), "org": str(row["id"]), "now": now},
            )
            .mappings()
            .first()
        )
        item: dict[str, Any] = {
            "id": str(row["id"]),
            "row_ver": int(row["row_ver"]),
            "legal_no": row["legal_no"],
            "code": row["code"],
            "zone": row["zone"],
            "member_count": member_count,
            "digest": preview["digest"] if preview else _row_digest(dict(row), member_count),
        }
        if row["parent_id"] is not None:
            item["parent_id"] = str(row["parent_id"])
        if preview is not None:
            item["preview_id"] = str(preview["id"])
        items.append(item)
    response: dict[str, Any] = {
        "items": items,
        "trace": context.trace,
        "as_of": now.isoformat(),
        "stale": False,
        "redacted": [],
    }
    if has_more and page:
        response["next_cursor"] = _encode_cursor(page[-1]["created_at"], page[-1]["id"])
    if snapshot_id is not None:
        response["snapshot_id"] = str(snapshot_id)
    return response


@router.post("/organizations/create", status_code=201)
def create_organization(
    payload: OrganizationsCreateInput,
    context: Annotated[RequestContext, Depends(require_permission("organizations.create"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> JSONResponse:
    """创建下级组织：校验父级有效与租户一致。"""
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        valid_from = _aware(payload.valid_from, "valid_from")
        _validate_parent(context, parent_id=payload.parent_id, valid_from=valid_from)
        org_id = uuid4()
        inserted = context.session.execute(
            text(
                """
                INSERT INTO gov.org
                  (tenant_id, id, parent_id, legal_no, code, zone, valid_from)
                VALUES (:tenant, :id, :parent, :legal_no, :code, :zone, :valid_from)
                ON CONFLICT (tenant_id, code) DO NOTHING
                RETURNING id, row_ver
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "id": str(org_id),
                "parent": str(payload.parent_id),
                "legal_no": payload.legal_no,
                "code": payload.code,
                "zone": payload.zone,
                "valid_from": valid_from,
            },
        ).first()
        if inserted is None:
            raise DomainError(409, "CONFLICT", "组织编码已存在", field="code")
        context.session.execute(
            text(
                """
                INSERT INTO gov.audit
                  (tenant_id, actor_id, object_key, operation, decision, reason, trace, digest)
                VALUES (:tenant, :actor, :object_key, 'organizations.create', 'allow', :reason,
                        :trace, :digest)
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "actor": str(context.principal.person_id),
                "object_key": f"org:{org_id}",
                "reason": f"创建组织 {payload.code}",
                "trace": context.trace,
                "digest": digest_of("organizations.create", org_id, payload.code, payload.parent_id),
            },
        )
        now = datetime.now(UTC)
        return 201, {
            "id": str(org_id),
            "row_ver": int(inserted[1]),
            "state": "active" if valid_from <= now else "scheduled",
            "trace": context.trace,
        }

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="organizations.create",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return JSONResponse(status_code=outcome.status, content=outcome.body)


@router.post("/organizations/preview", status_code=202)
def preview_organization_move(
    payload: OrganizationsPreviewInput,
    context: Annotated[RequestContext, Depends(require_permission("organizations.preview"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> JSONResponse:
    """预览组织迁移：列出受影响成员、在途单据与下级节点，生成可复核摘要。"""
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        org = _require_org_in_scope(context, payload.id)
        if int(org["row_ver"]) != payload.expected_version:
            raise DomainError(
                409,
                "CONFLICT",
                "组织版本已变化，请刷新后重试",
                current_version=int(org["row_ver"]),
            )
        valid_from = _aware(payload.valid_from, "valid_from")
        _validate_parent(
            context, parent_id=payload.parent_id, valid_from=valid_from, moving_org=payload.id
        )
        impact = _impact(context, payload.id)
        digest = _preview_digest(
            org_id=payload.id,
            parent_id=payload.parent_id,
            valid_from=valid_from,
            row_ver=int(org["row_ver"]),
            impact=impact,
        )
        now = datetime.now(UTC)
        expires_at = now + PREVIEW_TTL
        preview_row = (
            context.session.execute(
                text(
                    """
                    INSERT INTO gov.org_preview
                      (tenant_id, org_id, parent_id, actor_id, digest, impact, valid_from, expires_at)
                    VALUES (:tenant, :org, :parent, :actor, :digest, CAST(:impact AS jsonb),
                            :valid_from, :expires_at)
                    ON CONFLICT (tenant_id, org_id, actor_id, digest) DO UPDATE
                    SET expires_at = EXCLUDED.expires_at, valid_from = EXCLUDED.valid_from
                    RETURNING id, expires_at
                    """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "org": str(payload.id),
                    "parent": str(payload.parent_id),
                    "actor": str(context.principal.person_id),
                    "digest": digest,
                    "impact": json.dumps(impact, ensure_ascii=False),
                    "valid_from": valid_from,
                    "expires_at": expires_at,
                },
            )
            .mappings()
            .one()
        )
        job_id, _ = create_job(
            context.session,
            tenant_id=context.tenant_id,
            org_id=context.org_id,
            actor_id=context.principal.person_id,
            job_key=f"orgs.preview:{uuid4()}",
            kind="organizations.preview",
        )
        start_job(context.session, tenant_id=context.tenant_id, job_id=job_id)
        finish_job(
            context.session,
            tenant_id=context.tenant_id,
            job_id=job_id,
            state="succeeded",
            result=JobResult(progress=100),
        )
        preview_body = {
            "preview_id": str(preview_row["id"]),
            "digest": digest,
            "org_id": str(payload.id),
            "parent_id": str(payload.parent_id),
            "valid_from": valid_from.isoformat(),
            "expires_at": preview_row["expires_at"].isoformat(),
            **impact,
        }
        return 202, {
            "job_id": str(job_id),
            "state": "queued",
            "trace": context.trace,
            "preview": preview_body,
        }

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="organizations.preview",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return JSONResponse(status_code=outcome.status, content=outcome.body)


@router.post("/organizations/move", status_code=202)
def move_organization(
    payload: OrganizationsMoveInput,
    context: Annotated[RequestContext, Depends(require_permission("organizations.move"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> JSONResponse:
    """按预览摘要执行组织迁移；原组织路径写入审计历史。"""
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        org = _require_org_in_scope(context, payload.id)
        if int(org["row_ver"]) != payload.expected_version:
            raise DomainError(
                409,
                "CONFLICT",
                "组织版本已变化，请刷新后重试",
                current_version=int(org["row_ver"]),
            )
        valid_from = _aware(payload.valid_from, "valid_from")
        _validate_parent(
            context, parent_id=payload.parent_id, valid_from=valid_from, moving_org=payload.id
        )
        now = datetime.now(UTC)
        preview_row = (
            context.session.execute(
                text(
                    """
                    SELECT id, digest, parent_id, valid_from, expires_at, impact
                    FROM gov.org_preview
                    WHERE tenant_id = :tenant AND org_id = :org AND digest = :digest
                      AND parent_id = :parent AND valid_from = :valid_from
                      AND expires_at > :now
                    ORDER BY created_at DESC LIMIT 1
                    """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "org": str(payload.id),
                    "digest": payload.digest,
                    "parent": str(payload.parent_id),
                    "valid_from": valid_from,
                    "now": now,
                },
            )
            .mappings()
            .first()
        )
        if preview_row is None:
            raise DomainError(409, "CONFLICT", "迁移预览不存在、已过期或与请求不一致，请重新预览")

        current_impact = _impact(context, payload.id)
        current_digest = _preview_digest(
            org_id=payload.id,
            parent_id=payload.parent_id,
            valid_from=valid_from,
            row_ver=int(org["row_ver"]),
            impact=current_impact,
        )
        if current_digest != payload.digest:
            raise DomainError(409, "CONFLICT", "预览后组织数据已变化，请重新预览")

        old_parent = org["parent_id"]
        updated = (
            context.session.execute(
                text(
                    """
                    UPDATE gov.org SET parent_id = :parent
                    WHERE tenant_id = :tenant AND id = :id
                    RETURNING row_ver
                    """
                ),
                {
                    "parent": str(payload.parent_id),
                    "tenant": str(context.tenant_id),
                    "id": str(payload.id),
                },
            )
            .mappings()
            .one()
        )
        job_id, _ = create_job(
            context.session,
            tenant_id=context.tenant_id,
            org_id=context.org_id,
            actor_id=context.principal.person_id,
            job_key=f"orgs.move:{uuid4()}",
            kind="organizations.move",
        )
        start_job(context.session, tenant_id=context.tenant_id, job_id=job_id)
        finish_job(
            context.session,
            tenant_id=context.tenant_id,
            job_id=job_id,
            state="succeeded",
            result=JobResult(progress=100),
        )
        # 保留原组织路径供历史追溯。
        context.session.execute(
            text(
                """
                INSERT INTO gov.audit
                  (tenant_id, actor_id, object_key, operation, decision, reason, trace, digest)
                VALUES (:tenant, :actor, :object_key, 'organizations.move', 'allow', :reason,
                        :trace, :digest)
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "actor": str(context.principal.person_id),
                "object_key": f"org:{payload.id}",
                "reason": (
                    f"组织 {org['code']} 迁移：原父级 {old_parent or '无'} → 新父级 "
                    f"{payload.parent_id}，生效 {valid_from.isoformat()}"
                ),
                "trace": context.trace,
                "digest": digest_of(
                    "organizations.move", payload.id, old_parent, payload.parent_id, valid_from
                ),
            },
        )
        del updated
        return 202, {"job_id": str(job_id), "state": "queued", "trace": context.trace}

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="organizations.move",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return JSONResponse(status_code=outcome.status, content=outcome.body)


@router.post("/organizations/close")
def close_organization(
    payload: OrganizationsCloseInput,
    context: Annotated[RequestContext, Depends(require_permission("organizations.close"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    """撤销组织：仍有成员、下级组织或在途任务时要求先完成交接。"""
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        org = _require_org_in_scope(context, payload.id)
        if int(org["row_ver"]) != payload.expected_version:
            raise DomainError(
                409,
                "CONFLICT",
                "组织版本已变化，请刷新后重试",
                current_version=int(org["row_ver"]),
            )
        now = datetime.now(UTC)
        member_count = int(
            context.session.execute(
                text(
                    "SELECT count(DISTINCT person_id) FROM gov.role_grant "
                    "WHERE tenant_id = :tenant AND org_id = :org"
                ),
                {"tenant": str(context.tenant_id), "org": str(payload.id)},
            ).scalar_one()
        )
        open_tasks = int(
            context.session.execute(
                text(
                    """
                    SELECT count(*) FROM risk.task t
                    JOIN risk.risk r ON r.tenant_id = t.tenant_id AND r.id = t.risk_id
                    WHERE t.tenant_id = :tenant AND r.org_id = :org
                      AND t.state NOT IN ('closed', 'cancelled', 'done', 'completed')
                    """
                ),
                {"tenant": str(context.tenant_id), "org": str(payload.id)},
            ).scalar_one()
        )
        children = int(
            context.session.execute(
                text(
                    """
                    SELECT count(*) FROM gov.org
                    WHERE tenant_id = :tenant AND parent_id = :org
                      AND (valid_to IS NULL OR valid_to > :now)
                    """
                ),
                {"tenant": str(context.tenant_id), "org": str(payload.id), "now": now},
            ).scalar_one()
        )
        if member_count or open_tasks or children:
            raise DomainError(
                422,
                "RULE_FAILED",
                "组织仍有成员、下级组织或在途任务，需先完成成员与任务交接",
            )
        if org["valid_to"] is not None and org["valid_to"] <= now:
            return 200, {
                "id": str(payload.id),
                "row_ver": int(org["row_ver"]),
                "state": "closed",
                "trace": context.trace,
            }
        updated = (
            context.session.execute(
                text(
                    """
                    UPDATE gov.org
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
        context.session.execute(
            text(
                """
                INSERT INTO gov.audit
                  (tenant_id, actor_id, object_key, operation, decision, reason, trace, digest)
                VALUES (:tenant, :actor, :object_key, 'organizations.close', 'allow', :reason,
                        :trace, :digest)
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "actor": str(context.principal.person_id),
                "object_key": f"org:{payload.id}",
                "reason": payload.reason,
                "trace": context.trace,
                "digest": digest_of("organizations.close", payload.id, payload.reason),
            },
        )
        return 200, {
            "id": str(payload.id),
            "row_ver": int(updated["row_ver"]),
            "state": "closed",
            "trace": context.trace,
        }

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="organizations.close",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body
