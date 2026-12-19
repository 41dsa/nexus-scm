"""来源批次登记与封存。"""

from __future__ import annotations

from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Header
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text

from app.core.deps import RequestContext, require_permission
from app.core.errors import DomainError
from app.core.idempotency import execute_idempotent, validate_key

router = APIRouter(tags=["基础服务"])


class BatchesOpenInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    connector_id: UUID
    checksum: str = Field(min_length=1, max_length=2000)
    from_seq: int = Field(ge=0)
    to_seq: int = Field(ge=0)
    expected: int = Field(ge=0)


class BatchesCloseInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    batch_id: UUID
    checksum: str = Field(min_length=1, max_length=2000)
    actual: int = Field(ge=0)


@router.post("/batches/open", status_code=201)
def open_batch(
    payload: BatchesOpenInput,
    context: Annotated[RequestContext, Depends(require_permission("batches.open"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> JSONResponse:
    """登记来源批次，返回 id 供事件引用。已登记同区间必须核对摘要。"""
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        if payload.from_seq > payload.to_seq:
            raise DomainError(422, "RULE_FAILED", "起始序号不能大于结束序号", field="from_seq")
        connector = context.session.execute(
            text(
                """
                SELECT id, org_id, state FROM gov.connector
                WHERE tenant_id = :tenant AND id = :id
                """
            ),
            {"tenant": str(context.tenant_id), "id": str(payload.connector_id)},
        ).first()
        if connector is None or connector[1] != context.org_id:
            raise DomainError(404, "NOT_VISIBLE", "连接器不存在或不可见")
        if connector[2] == "disabled":
            raise DomainError(409, "CONFLICT", "连接器已停用，禁止启动同步")

        existing = (
            context.session.execute(
                text(
                    """
                    SELECT id, checksum, state, row_ver FROM gov.batch
                    WHERE tenant_id = :tenant AND connector_id = :connector
                      AND from_seq = :from_seq AND to_seq = :to_seq
                    ORDER BY created_at DESC LIMIT 1
                    """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "connector": str(payload.connector_id),
                    "from_seq": payload.from_seq,
                    "to_seq": payload.to_seq,
                },
            )
            .mappings()
            .first()
        )
        if existing is not None:
            if existing["checksum"] != payload.checksum:
                raise DomainError(409, "CONFLICT", "同一区间的批次摘要不一致，请核对来源文件")
            return 201, {
                "id": str(existing["id"]),
                "row_ver": int(existing["row_ver"]),
                "state": existing["state"],
                "trace": context.trace,
            }

        row = (
            context.session.execute(
                text(
                    """
                    INSERT INTO gov.batch
                      (tenant_id, connector_id, checksum, from_seq, to_seq, expected, actual, state)
                    VALUES (:tenant, :connector, :checksum, :from_seq, :to_seq, :expected, 0, 'loading')
                    RETURNING id, row_ver, state
                    """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "connector": str(payload.connector_id),
                    "checksum": payload.checksum,
                    "from_seq": payload.from_seq,
                    "to_seq": payload.to_seq,
                    "expected": payload.expected,
                },
            )
            .mappings()
            .one()
        )
        return 201, {
            "id": str(row["id"]),
            "row_ver": int(row["row_ver"]),
            "state": row["state"],
            "trace": context.trace,
        }

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="batches.open",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return JSONResponse(status_code=outcome.status, content=outcome.body)


@router.post("/batches/close")
def close_batch(
    payload: BatchesCloseInput,
    context: Annotated[RequestContext, Depends(require_permission("batches.close"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    """核对实际数与连续区间：缺号或存在隔离问题时状态为 blocked，不推进游标。"""
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        batch = (
            context.session.execute(
                text(
                    """
                    SELECT b.id, b.connector_id, b.checksum, b.from_seq, b.to_seq,
                           b.expected, b.actual, b.state, b.row_ver, c.org_id
                    FROM gov.batch b
                    JOIN gov.connector c
                      ON c.tenant_id = b.tenant_id AND c.id = b.connector_id
                    WHERE b.tenant_id = :tenant AND b.id = :id
                    FOR UPDATE OF b
                    """
                ),
                {"tenant": str(context.tenant_id), "id": str(payload.batch_id)},
            )
            .mappings()
            .first()
        )
        if batch is None or batch["org_id"] != context.org_id:
            raise DomainError(404, "NOT_VISIBLE", "批次不存在或不可见")
        if batch["checksum"] != payload.checksum:
            raise DomainError(409, "CONFLICT", "批次摘要不一致，请核对来源文件")
        if batch["state"] == "ready":
            return 200, {
                "id": str(batch["id"]),
                "row_ver": int(batch["row_ver"]),
                "state": "ready",
                "trace": context.trace,
            }

        raw_count = int(
            context.session.execute(
                text(
                    "SELECT count(*) FROM gov.raw_event WHERE tenant_id = :tenant AND batch_id = :id"
                ),
                {"tenant": str(context.tenant_id), "id": str(payload.batch_id)},
            ).scalar_one()
        )
        quarantined = bool(
            context.session.execute(
                text(
                    """
                    SELECT EXISTS(
                      SELECT 1 FROM gov.problem
                      WHERE tenant_id = :tenant AND batch_id = :id AND result IS NULL
                    )
                    """
                ),
                {"tenant": str(context.tenant_id), "id": str(payload.batch_id)},
            ).scalar_one()
        )
        healthy = (
            payload.actual == int(batch["expected"])
            and raw_count == payload.actual
            and not quarantined
        )
        new_state = "ready" if healthy else "blocked"
        updated = (
            context.session.execute(
                text(
                    """
                    UPDATE gov.batch
                    SET actual = :actual, state = :state
                    WHERE tenant_id = :tenant AND id = :id
                    RETURNING id, row_ver, state
                    """
                ),
                {
                    "actual": payload.actual,
                    "state": new_state,
                    "tenant": str(context.tenant_id),
                    "id": str(payload.batch_id),
                },
            )
            .mappings()
            .one()
        )
        if new_state == "ready":
            # 只有封存且核对一致后才推进游标。
            context.session.execute(
                text(
                    """
                    UPDATE gov.connector
                    SET cursor_seq = GREATEST(cursor_seq, :to_seq)
                    WHERE tenant_id = :tenant AND id = :connector
                    """
                ),
                {
                    "to_seq": int(batch["to_seq"]),
                    "tenant": str(context.tenant_id),
                    "connector": str(batch["connector_id"]),
                },
            )
        return 200, {
            "id": str(updated["id"]),
            "row_ver": int(updated["row_ver"]),
            "state": updated["state"],
            "trace": context.trace,
        }

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="batches.close",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body
