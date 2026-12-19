"""库存管理 / 库存总览：批次级库存视图、流水核对与待核实更正申请。"""

from __future__ import annotations

import base64
import hashlib
import json
import uuid as uuid_module
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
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
from app.modules.gov.files import is_file_scanned

router = APIRouter(tags=["库存管理"])

DEFAULT_LIMIT = 30
MAX_LIMIT = 100
DELTA_PATTERN = r"^-?(0|[1-9][0-9]{0,15})(\.[0-9]{1,6})?$"


class InventoryCorrectInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    expected_version: int = Field(ge=1)
    delta: str = Field(pattern=DELTA_PATTERN)
    reason: str = Field(min_length=1, max_length=2000)
    evidence_id: UUID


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


def _fmt(value: Decimal | int | str) -> str:
    number = Decimal(str(value))
    return format(number.normalize(), "f")


def _row_digest(row: dict[str, Any]) -> str:
    payload = {
        "id": str(row["id"]),
        "row_ver": int(row["row_ver"]),
        "site_id": str(row["site_id"]),
        "material_id": str(row["material_id"]),
        "lot": row["lot"],
        "good": _fmt(row["good"]),
        "blocked": _fmt(row["blocked"]),
        "reserved": _fmt(row["reserved"]),
        "free": _fmt(row["free"]),
        "transit": _fmt(row["transit"]),
    }
    return "sha256:" + hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


@router.get("/inventory")
def list_inventory(
    context: Annotated[RequestContext, Depends(require_permission("inventory.read"))],
    id: Annotated[UUID | None, Query()] = None,
    site_id: Annotated[UUID | None, Query()] = None,
    material_id: Annotated[UUID | None, Query()] = None,
    lot: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    from_at: Annotated[datetime | None, Query()] = None,
    to_at: Annotated[datetime | None, Query()] = None,
    cursor: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    snapshot_id: Annotated[UUID | None, Query()] = None,
    job_id: Annotated[UUID | None, Query()] = None,
) -> dict[str, Any]:
    """查询当前组织仓储节点的批次库存；调拨在途只计一次且不计入可用。"""
    del job_id
    clauses = ["s.tenant_id = :tenant", "site.org_id = :org"]
    params: dict[str, Any] = {
        "tenant": str(context.tenant_id),
        "org": str(context.org_id),
        "limit": limit + 1,
    }
    if id is not None:
        clauses.append("s.id = :id")
        params["id"] = str(id)
    if site_id is not None:
        clauses.append("s.site_id = :site_id")
        params["site_id"] = str(site_id)
    if material_id is not None:
        clauses.append("s.material_id = :material_id")
        params["material_id"] = str(material_id)
    if lot:
        clauses.append("s.lot = :lot")
        params["lot"] = lot
    if from_at is not None:
        clauses.append("s.created_at >= :from_at")
        params["from_at"] = from_at
    if to_at is not None:
        clauses.append("s.created_at <= :to_at")
        params["to_at"] = to_at
    if cursor:
        c_time, c_id = _decode_cursor(cursor)
        clauses.append("(s.created_at < :c_time OR (s.created_at = :c_time AND s.id < :c_id))")
        params["c_time"] = c_time
        params["c_id"] = str(c_id)

    sql = (
        """
        SELECT s.id, s.row_ver, s.created_at, s.site_id, s.material_id, s.bin_code, s.lot,
               s.good, s.blocked, s.reserved, s.rev,
               CASE
                 WHEN s.id = (
                   SELECT s2.id FROM logi.stock s2
                   WHERE s2.tenant_id = s.tenant_id AND s2.site_id = s.site_id
                     AND s2.material_id = s.material_id
                   ORDER BY s2.created_at ASC, s2.id ASC LIMIT 1
                 )
                 THEN COALESCE((
                   SELECT sum(m.shipped - m.received - m.lost - m.returned)
                   FROM logi.move m
                   WHERE m.tenant_id = s.tenant_id AND m.origin_id = s.site_id
                     AND m.material_id = s.material_id
                     AND m.shipped > m.received + m.lost + m.returned
                 ), 0)
                 ELSE 0
               END AS transit
        FROM logi.stock s
        JOIN logi.site site ON site.tenant_id = s.tenant_id AND site.id = s.site_id
        WHERE """ + " AND ".join(clauses) + " ORDER BY s.created_at DESC, s.id DESC LIMIT :limit"
    )
    rows = context.session.execute(text(sql), params).mappings().all()
    has_more = len(rows) > limit
    page = rows[:limit]
    items: list[dict[str, Any]] = []
    for row in page:
        free = Decimal(row["good"]) - Decimal(row["blocked"]) - Decimal(row["reserved"])
        data = {**dict(row), "free": free}
        journals = (
            context.session.execute(
                text(
                    """
                    SELECT id, external, delta, before_state, after_state, occurred_at
                    FROM logi.journal
                    WHERE tenant_id = :tenant AND stock_id = :stock
                    ORDER BY occurred_at DESC, id DESC LIMIT 20
                    """
                ),
                {"tenant": str(context.tenant_id), "stock": str(row["id"])},
            )
            .mappings()
            .all()
        )
        item: dict[str, Any] = {
            "id": str(row["id"]),
            "row_ver": int(row["row_ver"]),
            "site_id": str(row["site_id"]),
            "material_id": str(row["material_id"]),
            "lot": row["lot"],
            "good": _fmt(row["good"]),
            "blocked": _fmt(row["blocked"]),
            "reserved": _fmt(row["reserved"]),
            "free": _fmt(free),
            "transit": _fmt(row["transit"]),
            "digest": _row_digest(data),
            "journals": [
                {
                    "id": str(j["id"]),
                    "external": j["external"],
                    "delta": _fmt(j["delta"]),
                    "before_state": j["before_state"],
                    "after_state": j["after_state"],
                    "occurred_at": j["occurred_at"].isoformat(),
                }
                for j in journals
            ],
        }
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


@router.post("/inventory/correct", status_code=202)
def request_inventory_correction(
    payload: InventoryCorrectInput,
    context: Annotated[RequestContext, Depends(require_permission("inventory.correct"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> JSONResponse:
    """发起库存更正：只生成待核实调整流水，不直接改库存。"""
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        try:
            delta = Decimal(payload.delta)
        except InvalidOperation as exc:
            raise DomainError(422, "RULE_FAILED", "更正数量格式错误", field="delta") from exc
        if not delta.is_finite() or delta == 0:
            raise DomainError(422, "RULE_FAILED", "更正数量不能为 0", field="delta")

        stock = (
            context.session.execute(
                text(
                    """
                    SELECT s.id, s.row_ver, s.site_id, s.material_id, s.lot,
                           s.good, s.blocked, s.reserved, s.rev
                    FROM logi.stock s
                    JOIN logi.site site ON site.tenant_id = s.tenant_id AND site.id = s.site_id
                    WHERE s.tenant_id = :tenant AND s.id = :id AND site.org_id = :org
                    FOR UPDATE OF s
                    """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "id": str(payload.id),
                    "org": str(context.org_id),
                },
            )
            .mappings()
            .first()
        )
        if stock is None:
            raise DomainError(404, "NOT_VISIBLE", "库存批次不存在或不可见")
        if int(stock["row_ver"]) != payload.expected_version:
            raise DomainError(
                409,
                "CONFLICT",
                "库存版本已变化，请刷新后重试",
                current_version=int(stock["row_ver"]),
            )
        evidence = context.session.execute(
            text("SELECT id, org_id FROM gov.file_ref WHERE tenant_id = :tenant AND id = :id"),
            {"tenant": str(context.tenant_id), "id": str(payload.evidence_id)},
        ).first()
        if evidence is None or evidence[1] != context.org_id:
            raise DomainError(422, "RULE_FAILED", "证据文件不存在或无权限", field="evidence_id")
        if not is_file_scanned(
            context.session, tenant_id=context.tenant_id, file_id=payload.evidence_id
        ):
            raise DomainError(422, "RULE_FAILED", "证据文件尚未通过扫描", field="evidence_id")

        good = Decimal(stock["good"])
        blocked = Decimal(stock["blocked"])
        reserved = Decimal(stock["reserved"])
        new_good = good + delta
        if new_good < 0 or new_good < blocked + reserved:
            raise DomainError(
                422, "RULE_FAILED", "更正后可用量不能为负", field="delta"
            )
        before_state = json.dumps(
            {
                "good": _fmt(good),
                "blocked": _fmt(blocked),
                "reserved": _fmt(reserved),
                "free": _fmt(good - blocked - reserved),
                "rev": int(stock["rev"]),
            },
            ensure_ascii=False,
        )
        after_state = json.dumps(
            {
                "good": _fmt(new_good),
                "blocked": _fmt(blocked),
                "reserved": _fmt(reserved),
                "free": _fmt(new_good - blocked - reserved),
                "status": "pending_verification",
                "reason": payload.reason,
                "evidence_id": str(payload.evidence_id),
            },
            ensure_ascii=False,
        )
        journal_id = context.session.execute(
            text(
                """
                INSERT INTO logi.journal
                  (tenant_id, stock_id, external, delta, before_state, after_state, occurred_at)
                VALUES (:tenant, :stock, :external, :delta, :before_state, :after_state, :at)
                RETURNING id
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "stock": str(payload.id),
                "external": f"correction:{uuid_module.uuid4()}",
                "delta": delta,
                "before_state": before_state,
                "after_state": after_state,
                "at": datetime.now(UTC),
            },
        ).scalar_one()

        job_id, _ = create_job(
            context.session,
            tenant_id=context.tenant_id,
            org_id=context.org_id,
            actor_id=context.principal.person_id,
            job_key=f"inventory.correct:{uuid4()}",
            kind="inventory.correct",
        )
        start_job(context.session, tenant_id=context.tenant_id, job_id=job_id)
        finish_job(
            context.session,
            tenant_id=context.tenant_id,
            job_id=job_id,
            state="succeeded",
            result=JobResult(result_ids=[journal_id], progress=100),
        )
        context.session.execute(
            text(
                """
                INSERT INTO gov.audit
                  (tenant_id, actor_id, object_key, operation, decision, reason, trace, digest)
                VALUES (:tenant, :actor, :object_key, 'inventory.correct', 'allow', :reason,
                        :trace, :digest)
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "actor": str(context.principal.person_id),
                "object_key": f"stock:{payload.id}",
                "reason": payload.reason,
                "trace": context.trace,
                "digest": digest_of(
                    "inventory.correct",
                    payload.id,
                    _fmt(delta),
                    payload.reason,
                    payload.evidence_id,
                ),
            },
        )
        return 202, {"job_id": str(job_id), "state": "queued", "trace": context.trace}

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="inventory.correct",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return JSONResponse(status_code=outcome.status, content=outcome.body)
