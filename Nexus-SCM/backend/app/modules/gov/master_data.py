"""数据中心 / 主数据：变更申请、审核生效、来源映射对齐与停用。"""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text

from app.core.audit import audit_denied, digest_of
from app.core.deps import RequestContext, require_permission
from app.core.errors import DomainError
from app.core.idempotency import execute_idempotent, validate_key

router = APIRouter(tags=["数据中心"])

DEFAULT_LIMIT = 30
MAX_LIMIT = 100
FACTOR_PATTERN = r"^(0|[1-9][0-9]{0,15})(\.[0-9]{1,6})?$"


class MasterDataProposeInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    material_id: UUID
    external: str = Field(min_length=1, max_length=2000)
    uom: str = Field(min_length=1, max_length=2000)
    factor: str = Field(pattern=FACTOR_PATTERN)
    valid_from: datetime


class MasterDataReviewInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    expected_version: int = Field(ge=1)
    verdict: str = Field(pattern=r"^(approve|reject)$")
    reason: str = Field(min_length=1, max_length=2000)


class MasterDataDisableInput(BaseModel):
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


def _factor(value: str) -> Decimal:
    try:
        number = Decimal(value)
    except InvalidOperation as exc:
        raise DomainError(422, "RULE_FAILED", "换算率格式错误", field="factor") from exc
    if not number.is_finite() or number <= 0:
        raise DomainError(422, "RULE_FAILED", "换算率必须大于 0", field="factor")
    return number


def _format_factor(value: Decimal | None) -> str:
    if value is None:
        return "1"
    normalized = format(value.normalize(), "f")
    return normalized


def _material_state(row: dict[str, Any], now: datetime) -> str:
    if row["valid_to"] is not None and row["valid_to"] <= now:
        return "disabled"
    if row["valid_from"] > now:
        return "scheduled"
    return "active"


def _row_digest(row: dict[str, Any], now: datetime) -> str:
    payload = {
        "id": str(row["id"]),
        "row_ver": int(row["row_ver"]),
        "code": row["code"],
        "uom": row["uom"],
        "factor": _format_factor(row["factor"]),
        "external": row["external"],
        "state": _material_state(row, now),
        "change_id": str(row["change_id"]) if row["change_id"] else None,
        "change_version": int(row["change_version"]) if row["change_version"] else None,
        "valid_from": row["valid_from"].isoformat(),
        "valid_to": row["valid_to"].isoformat() if row["valid_to"] else None,
    }
    return "sha256:" + hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def _audit(
    context: RequestContext, *, operation: str, object_key: str, reason: str, digest: str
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


@router.get("/master-data")
def list_master_data(
    context: Annotated[RequestContext, Depends(require_permission("master-data.read"))],
    id: Annotated[UUID | None, Query()] = None,
    code: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    state: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    from_at: Annotated[datetime | None, Query()] = None,
    to_at: Annotated[datetime | None, Query()] = None,
    cursor: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    snapshot_id: Annotated[UUID | None, Query()] = None,
    job_id: Annotated[UUID | None, Query()] = None,
) -> dict[str, Any]:
    """查询主数据物料、最新来源映射与待审核变更。"""
    del job_id
    now = datetime.now(UTC)
    clauses = ["m.tenant_id = :tenant"]
    params: dict[str, Any] = {"tenant": str(context.tenant_id), "limit": limit + 1}
    if id is not None:
        clauses.append("m.id = :id")
        params["id"] = str(id)
    if code:
        clauses.append("m.code ILIKE :code")
        params["code"] = f"%{code}%"
    if state:
        if state == "active":
            clauses.append("m.valid_from <= :now AND (m.valid_to IS NULL OR m.valid_to > :now)")
            params["now"] = now
        elif state == "disabled":
            clauses.append("m.valid_to IS NOT NULL AND m.valid_to <= :now")
            params["now"] = now
        elif state == "scheduled":
            clauses.append("m.valid_from > :now AND (m.valid_to IS NULL OR m.valid_to > :now)")
            params["now"] = now
        elif state == "pending_review":
            clauses.append(
                "EXISTS (SELECT 1 FROM plan.material_change c "
                "WHERE c.tenant_id = m.tenant_id AND c.material_id = m.id AND c.state = 'pending')"
            )
        else:
            raise DomainError(400, "BAD_INPUT", "状态筛选只能是 active/disabled/scheduled/pending_review", field="state")
    if from_at is not None:
        clauses.append("m.valid_from >= :from_at")
        params["from_at"] = _aware(from_at, "from_at")
    if to_at is not None:
        clauses.append("m.valid_from <= :to_at")
        params["to_at"] = _aware(to_at, "to_at")
    if cursor:
        c_time, c_id = _decode_cursor(cursor)
        clauses.append("(m.created_at < :c_time OR (m.created_at = :c_time AND m.id < :c_id))")
        params["c_time"] = c_time
        params["c_id"] = str(c_id)
    sql = (
        """
        SELECT m.id, m.row_ver, m.created_at, m.code, m.uom, m.valid_from, m.valid_to,
               (SELECT c.id FROM plan.material_change c
                 WHERE c.tenant_id = m.tenant_id AND c.material_id = m.id
                   AND c.state = 'pending'
                 ORDER BY c.created_at DESC LIMIT 1) AS change_id,
               (SELECT c.row_ver FROM plan.material_change c
                 WHERE c.tenant_id = m.tenant_id AND c.material_id = m.id
                   AND c.state = 'pending'
                 ORDER BY c.created_at DESC LIMIT 1) AS change_version,
               (SELECT c.external FROM plan.material_change c
                 WHERE c.tenant_id = m.tenant_id AND c.material_id = m.id
                   AND c.state IN ('pending', 'approve')
                 ORDER BY c.created_at DESC LIMIT 1) AS external,
               (SELECT c.factor FROM plan.conversion c
                 WHERE c.tenant_id = m.tenant_id AND c.material_id = m.id AND c.uom = m.uom
                   AND (c.valid_to IS NULL OR c.valid_to > :now)
                 ORDER BY c.valid_from DESC LIMIT 1) AS factor
        FROM plan.material m
        WHERE """ + " AND ".join(clauses) + " ORDER BY m.created_at DESC, m.id DESC LIMIT :limit"
    )
    params.setdefault("now", now)
    rows = context.session.execute(text(sql), params).mappings().all()
    has_more = len(rows) > limit
    page = rows[:limit]
    items: list[dict[str, Any]] = []
    for row in page:
        data = dict(row)
        data["external"] = row["external"] or row["code"]
        item: dict[str, Any] = {
            "id": str(row["id"]),
            "row_ver": int(row["row_ver"]),
            "code": row["code"],
            "uom": row["uom"],
            "factor": _format_factor(row["factor"]),
            "external": data["external"],
            "state": _material_state(data, now),
            "valid_from": row["valid_from"].isoformat(),
            "digest": _row_digest(data, now),
        }
        if row["valid_to"] is not None:
            item["valid_to"] = row["valid_to"].isoformat()
        if row["change_id"] is not None:
            item["change_id"] = str(row["change_id"])
            item["change_version"] = int(row["change_version"])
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


@router.post("/master-data/propose", status_code=201)
def propose_master_change(
    payload: MasterDataProposeInput,
    context: Annotated[RequestContext, Depends(require_permission("master-data.propose"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> JSONResponse:
    """提交主数据变更申请：对齐来源编码唯一映射并记录单位换算率。"""
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        factor = _factor(payload.factor)
        valid_from = _aware(payload.valid_from, "valid_from")
        now = datetime.now(UTC)
        material = (
            context.session.execute(
                text(
                    """
                    SELECT id, code, uom, valid_from, valid_to FROM plan.material
                    WHERE tenant_id = :tenant AND id = :id
                    FOR UPDATE
                    """
                ),
                {"tenant": str(context.tenant_id), "id": str(payload.material_id)},
            )
            .mappings()
            .first()
        )
        if material is None:
            raise DomainError(404, "NOT_VISIBLE", "物料不存在或不可见")
        if material["valid_to"] is not None and material["valid_to"] <= now:
            raise DomainError(422, "RULE_FAILED", "物料已停用，不能提交变更")

        pending = context.session.execute(
            text(
                """
                SELECT id FROM plan.material_change
                WHERE tenant_id = :tenant AND material_id = :material AND state = 'pending'
                """
            ),
            {"tenant": str(context.tenant_id), "material": str(payload.material_id)},
        ).first()
        if pending is not None:
            raise DomainError(409, "CONFLICT", "该物料已有待审核变更，请先完成审核")

        mapping_conflict = context.session.execute(
            text(
                """
                SELECT material_id FROM plan.material_change
                WHERE tenant_id = :tenant AND external = :external
                  AND material_id <> :material AND state IN ('pending', 'approve')
                LIMIT 1
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "external": payload.external,
                "material": str(payload.material_id),
            },
        ).first()
        if mapping_conflict is not None:
            raise DomainError(
                422, "RULE_FAILED", "同一来源编码已映射到其他有效物料", field="external"
            )

        row = (
            context.session.execute(
                text(
                    """
                    INSERT INTO plan.material_change
                      (tenant_id, material_id, author_id, external, uom, factor, valid_from, state)
                    VALUES (:tenant, :material, :author, :external, :uom, :factor, :valid_from, 'pending')
                    RETURNING id, row_ver
                    """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "material": str(payload.material_id),
                    "author": str(context.principal.person_id),
                    "external": payload.external,
                    "uom": payload.uom,
                    "factor": factor,
                    "valid_from": valid_from,
                },
            )
            .mappings()
            .one()
        )
        _audit(
            context,
            operation="master-data.propose",
            object_key=f"material_change:{row['id']}",
            reason=f"提交主数据变更：{payload.external} / {payload.uom} × {_format_factor(factor)}",
            digest=digest_of(
                "master-data.propose", row["id"], payload.material_id, payload.external,
                payload.uom, _format_factor(factor),
            ),
        )
        return 201, {
            "id": str(row["id"]),
            "row_ver": int(row["row_ver"]),
            "state": "pending",
            "trace": context.trace,
        }

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="master-data.propose",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return JSONResponse(status_code=outcome.status, content=outcome.body)


@router.post("/master-data/review")
def review_master_change(
    payload: MasterDataReviewInput,
    context: Annotated[RequestContext, Depends(require_permission("master-data.review"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    """审核主数据变更：记录新旧值与生效日，拒绝本人审核本人申请。"""
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        change = (
            context.session.execute(
                text(
                    """
                    SELECT id, material_id, author_id, external, uom, factor, valid_from,
                           state, row_ver
                    FROM plan.material_change
                    WHERE tenant_id = :tenant AND id = :id
                    FOR UPDATE
                    """
                ),
                {"tenant": str(context.tenant_id), "id": str(payload.id)},
            )
            .mappings()
            .first()
        )
        if change is None:
            raise DomainError(404, "NOT_VISIBLE", "主数据变更申请不存在或不可见")
        if change["state"] != "pending":
            raise DomainError(409, "CONFLICT", "变更申请已审核，不能重复审核")
        if int(change["row_ver"]) != payload.expected_version:
            raise DomainError(
                409,
                "CONFLICT",
                "变更申请版本已变化，请刷新后重试",
                current_version=int(change["row_ver"]),
            )
        if change["author_id"] == context.principal.person_id:
            audit_denied(
                tenant_id=context.tenant_id,
                actor_id=context.principal.person_id,
                operation="master-data.review",
                object_key=f"material_change:{payload.id}",
                reason="申请人不能审核本人提交的主数据变更",
                trace=context.trace,
            )
            raise DomainError(403, "DENIED", "申请人不能审核本人提交的主数据变更")

        material = (
            context.session.execute(
                text(
                    """
                    SELECT id, code, uom, family, valid_from, valid_to, row_ver
                    FROM plan.material
                    WHERE tenant_id = :tenant AND id = :id
                    FOR UPDATE
                    """
                ),
                {"tenant": str(context.tenant_id), "id": str(change["material_id"])},
            )
            .mappings()
            .first()
        )
        if material is None:
            raise DomainError(404, "NOT_VISIBLE", "物料不存在或不可见")

        updated_change = (
            context.session.execute(
                text(
                    """
                    UPDATE plan.material_change
                    SET state = :state, reviewer_id = :reviewer, reason = :reason
                    WHERE tenant_id = :tenant AND id = :id
                    RETURNING row_ver
                    """
                ),
                {
                    "state": payload.verdict,
                    "reviewer": str(context.principal.person_id),
                    "reason": payload.reason,
                    "tenant": str(context.tenant_id),
                    "id": str(payload.id),
                },
            )
            .scalars()
            .one()
        )
        if payload.verdict == "approve":
            old_uom = material["uom"]
            old_factor_row = context.session.execute(
                text(
                    """
                    SELECT factor FROM plan.conversion
                    WHERE tenant_id = :tenant AND material_id = :material AND uom = :uom
                      AND valid_to IS NULL
                    ORDER BY valid_from DESC LIMIT 1
                    """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "material": str(change["material_id"]),
                    "uom": old_uom,
                },
            ).first()
            old_factor = _format_factor(Decimal(old_factor_row[0])) if old_factor_row else "1"
            context.session.execute(
                text(
                    """
                    UPDATE plan.material
                    SET uom = :uom, valid_from = :valid_from
                    WHERE tenant_id = :tenant AND id = :id
                    """
                ),
                {
                    "uom": change["uom"],
                    "valid_from": change["valid_from"],
                    "tenant": str(context.tenant_id),
                    "id": str(change["material_id"]),
                },
            )
            # 结束同一换算单位的旧有效换算率，保留历史
            context.session.execute(
                text(
                    """
                    UPDATE plan.conversion
                    SET valid_to = :cut
                    WHERE tenant_id = :tenant AND material_id = :material AND uom = :uom
                      AND valid_from < :cut AND (valid_to IS NULL OR valid_to > :cut)
                    """
                ),
                {
                    "cut": change["valid_from"],
                    "tenant": str(context.tenant_id),
                    "material": str(change["material_id"]),
                    "uom": change["uom"],
                },
            )
            context.session.execute(
                text(
                    """
                    INSERT INTO plan.conversion
                      (tenant_id, material_id, uom, factor, valid_from, valid_to)
                    VALUES (:tenant, :material, :uom, :factor, :valid_from, NULL)
                    ON CONFLICT (tenant_id, material_id, uom, valid_from)
                    DO UPDATE SET factor = EXCLUDED.factor
                    """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "material": str(change["material_id"]),
                    "uom": change["uom"],
                    "factor": change["factor"],
                    "valid_from": change["valid_from"],
                },
            )
            audit_reason = (
                f"{payload.reason}（uom {old_uom}→{change['uom']}，"
                f"factor {old_factor}→{_format_factor(Decimal(change['factor']))}，"
                f"生效 {change['valid_from'].isoformat()}）"
            )
        else:
            audit_reason = payload.reason

        _audit(
            context,
            operation="master-data.review",
            object_key=f"material_change:{payload.id}",
            reason=audit_reason,
            digest=digest_of(
                "master-data.review", payload.id, payload.verdict, payload.reason
            ),
        )
        return 200, {
            "id": str(payload.id),
            "row_ver": int(updated_change),
            "state": payload.verdict,
            "trace": context.trace,
        }

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="master-data.review",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body


@router.post("/master-data/disable")
def disable_material(
    payload: MasterDataDisableInput,
    context: Annotated[RequestContext, Depends(require_permission("master-data.disable"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    """停用物料：保留历史记录，禁止新增使用。"""
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        material = (
            context.session.execute(
                text(
                    """
                    SELECT id, code, valid_from, valid_to, row_ver
                    FROM plan.material
                    WHERE tenant_id = :tenant AND id = :id
                    FOR UPDATE
                    """
                ),
                {"tenant": str(context.tenant_id), "id": str(payload.id)},
            )
            .mappings()
            .first()
        )
        if material is None:
            raise DomainError(404, "NOT_VISIBLE", "物料不存在或不可见")
        if int(material["row_ver"]) != payload.expected_version:
            raise DomainError(
                409,
                "CONFLICT",
                "物料版本已变化，请刷新后重试",
                current_version=int(material["row_ver"]),
            )
        now = datetime.now(UTC)
        if material["valid_to"] is not None and material["valid_to"] <= now:
            return 200, {
                "id": str(payload.id),
                "row_ver": int(material["row_ver"]),
                "state": "disabled",
                "trace": context.trace,
            }
        updated = (
            context.session.execute(
                text(
                    """
                    UPDATE plan.material
                    SET valid_to = GREATEST(clock_timestamp(), valid_from + interval '1 microsecond')
                    WHERE tenant_id = :tenant AND id = :id
                    RETURNING row_ver
                    """
                ),
                {"tenant": str(context.tenant_id), "id": str(payload.id)},
            )
            .scalars()
            .one()
        )
        _audit(
            context,
            operation="master-data.disable",
            object_key=f"material:{payload.id}",
            reason=payload.reason,
            digest=digest_of("master-data.disable", payload.id, payload.reason),
        )
        return 200, {
            "id": str(payload.id),
            "row_ver": int(updated),
            "state": "disabled",
            "trace": context.trace,
        }

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="master-data.disable",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body


@router.delete("/master-data/{material_id}", include_in_schema=False)
def delete_material_attempt(
    material_id: UUID,
    context: Annotated[RequestContext, Depends(require_permission("master-data.disable"))],
) -> None:
    """主数据禁止物理删除：任何删除尝试均拒绝并留痕。"""
    reason = "主数据物料禁止物理删除，请使用停用并保留历史"
    audit_denied(
        tenant_id=context.tenant_id,
        actor_id=context.principal.person_id,
        operation="master-data.delete",
        object_key=f"material:{material_id}",
        reason=reason,
        trace=context.trace,
    )
    raise DomainError(403, "DENIED", reason)
