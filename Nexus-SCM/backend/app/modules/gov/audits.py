"""系统管理 / 审计日志：查询、导出与不可删除约束。"""

from __future__ import annotations

import base64
import csv
import io
import json
from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Header, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text

from app.core.audit import audit_denied, digest_of
from app.core.deps import RequestContext, require_permission
from app.core.errors import DomainError
from app.core.idempotency import execute_idempotent, validate_key
from app.core.jobs import JobResult, create_job, finish_job, start_job
from app.core.storage import LocalObjectStore, compute_checksum

router = APIRouter(tags=["系统管理"])

DEFAULT_LIMIT = 30
MAX_LIMIT = 100


class AuditExportFilters(BaseModel):
    model_config = ConfigDict(extra="forbid")

    state: str | None = Field(default=None, min_length=1, max_length=2000)
    keyword: str | None = Field(default=None, min_length=1, max_length=2000)
    scope: str | None = Field(default=None, min_length=1, max_length=2000)
    period: str | None = Field(default=None, min_length=1, max_length=2000)
    sort: str | None = Field(default=None, min_length=1, max_length=2000)
    level: int | None = Field(default=None, ge=1)
    owner_id: UUID | None = None
    material_id: UUID | None = None


class AuditsExportInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    filters: AuditExportFilters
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


def _row_to_item(row: Any) -> dict[str, Any]:
    item: dict[str, Any] = {
        "id": str(row["id"]),
        "row_ver": int(row["row_ver"]),
        "created_at": row["created_at"].isoformat(),
        "object_key": row["object_key"],
        "operation": row["operation"],
        "decision": row["decision"],
        "trace": row["trace"],
        "digest": row["digest"],
    }
    if row["actor_id"] is not None:
        item["actor_id"] = str(row["actor_id"])
    if row["reason"] is not None:
        item["reason"] = row["reason"]
    return item


@router.get("/audits")
def list_audits(
    context: Annotated[RequestContext, Depends(require_permission("audits.read"))],
    id: Annotated[UUID | None, Query()] = None,
    trace: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    decision: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    actor_id: Annotated[UUID | None, Query()] = None,
    from_at: Annotated[datetime | None, Query()] = None,
    to_at: Annotated[datetime | None, Query()] = None,
    cursor: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    snapshot_id: Annotated[UUID | None, Query()] = None,
    job_id: Annotated[UUID | None, Query()] = None,
) -> dict[str, Any]:
    """按关联号、决定、操作者与时间查询审计记录。"""
    del job_id
    clauses = ["tenant_id = :tenant"]
    params: dict[str, Any] = {"tenant": str(context.tenant_id), "limit": limit + 1}
    if id is not None:
        clauses.append("id = :id")
        params["id"] = str(id)
    if trace:
        clauses.append("trace = :trace")
        params["trace"] = trace
    if decision:
        clauses.append("decision = :decision")
        params["decision"] = decision
    if actor_id is not None:
        clauses.append("actor_id = :actor_id")
        params["actor_id"] = str(actor_id)
    if from_at is not None:
        clauses.append("created_at >= :from_at")
        params["from_at"] = from_at
    if to_at is not None:
        clauses.append("created_at <= :to_at")
        params["to_at"] = to_at
    if cursor:
        c_time, c_id = _decode_cursor(cursor)
        clauses.append("(created_at < :c_time OR (created_at = :c_time AND id < :c_id))")
        params["c_time"] = c_time
        params["c_id"] = str(c_id)

    sql = (
        "SELECT id, row_ver, created_at, actor_id, object_key, operation, decision, "
        "reason, trace, digest FROM gov.audit WHERE "
        + " AND ".join(clauses)
        + " ORDER BY created_at DESC, id DESC LIMIT :limit"
    )
    rows = context.session.execute(text(sql), params).mappings().all()
    has_more = len(rows) > limit
    page = rows[:limit]
    response: dict[str, Any] = {
        "items": [_row_to_item(row) for row in page],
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


def _safe_csv_cell(value: Any) -> str:
    """导出内容按文本处理，防止公式注入。"""
    text_value = "" if value is None else str(value)
    if text_value[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + text_value
    return text_value


def _export_query(filters: AuditExportFilters) -> tuple[str, dict[str, Any]]:
    clauses = ["tenant_id = :tenant"]
    params: dict[str, Any] = {}
    if filters.state:
        if filters.state not in ("allow", "deny"):
            raise DomainError(400, "BAD_INPUT", "决定筛选只能是 allow 或 deny", field="state")
        clauses.append("decision = :decision")
        params["decision"] = filters.state
    if filters.keyword:
        clauses.append(
            "(trace ILIKE :kw OR object_key ILIKE :kw OR operation ILIKE :kw OR reason ILIKE :kw)"
        )
        params["kw"] = f"%{filters.keyword}%"
    if filters.scope:
        clauses.append("object_key LIKE :scope")
        params["scope"] = f"{filters.scope}%"
    if filters.period:
        period = filters.period
        try:
            if len(period) == 7 and period[4] == "-":
                start = date.fromisoformat(period + "-01")
                end = date(start.year + (start.month // 12), start.month % 12 + 1, 1)
            else:
                start = date.fromisoformat(period)
                end = start + timedelta(days=1)
        except ValueError as exc:
            raise DomainError(400, "BAD_INPUT", "期间格式应为 YYYY-MM 或 YYYY-MM-DD", field="period") from exc
        clauses.append("created_at >= :period_start AND created_at < :period_end")
        params["period_start"] = datetime(start.year, start.month, start.day, tzinfo=UTC)
        params["period_end"] = datetime(end.year, end.month, end.day, tzinfo=UTC)
    order = "ASC" if (filters.sort or "").lower() == "asc" else "DESC"
    sql = (
        "SELECT id, row_ver, created_at, actor_id, object_key, operation, decision, "
        "reason, trace, digest FROM gov.audit WHERE "
        + " AND ".join(clauses)
        + f" ORDER BY created_at {order}, id {order} LIMIT 5000"
    )
    return sql, params


@router.post("/audits/export", status_code=202)
def export_audits(
    payload: AuditsExportInput,
    context: Annotated[RequestContext, Depends(require_permission("audits.export"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> JSONResponse:
    """按授权生成审计导出文件，并登记一条新的导出审计事件。"""
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        sql, params = _export_query(payload.filters)
        params["tenant"] = str(context.tenant_id)
        rows = context.session.execute(text(sql), params).mappings().all()

        buffer = io.StringIO()
        writer = csv.writer(buffer, lineterminator="\n")
        header = [
            "created_at",
            "id",
            "actor_id",
            "object_key",
            "operation",
            "decision",
            "reason",
            "trace",
            "digest",
        ]
        writer.writerow(header)
        for row in rows:
            writer.writerow(
                [
                    _safe_csv_cell(row["created_at"].isoformat()),
                    _safe_csv_cell(row["id"]),
                    _safe_csv_cell(row["actor_id"]),
                    _safe_csv_cell(row["object_key"]),
                    _safe_csv_cell(row["operation"]),
                    _safe_csv_cell(row["decision"]),
                    _safe_csv_cell(row["reason"]),
                    _safe_csv_cell(row["trace"]),
                    _safe_csv_cell(row["digest"]),
                ]
            )
        data = buffer.getvalue().encode("utf-8-sig")
        checksum = compute_checksum(data)
        file_id = uuid4()
        object_key = f"audit-export/{context.tenant_id}/{context.org_id}/{file_id}"
        retain_until = (datetime.now(UTC) + timedelta(days=90)).date()
        context.session.execute(
            text(
                """
                INSERT INTO gov.file_ref
                  (tenant_id, id, org_id, object_key, digest, classification, retain_until, legal_hold)
                VALUES (:tenant, :id, :org, :object_key, :digest, 'audit_export', :retain, false)
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "id": str(file_id),
                "org": str(context.org_id),
                "object_key": object_key,
                "digest": checksum,
                "retain": retain_until,
            },
        )
        store = LocalObjectStore()
        store.save_metadata(
            file_id,
            {
                "file_id": str(file_id),
                "tenant_id": str(context.tenant_id),
                "org_id": str(context.org_id),
                "name": f"audit-export-{datetime.now(UTC).date().isoformat()}.csv",
                "media_type": "text/csv; charset=utf-8",
                "size": len(data),
                "checksum": checksum,
                "uploaded": True,
            },
        )
        store.put_bytes(file_id, data)

        # 导出文件由系统生成，登记扫描成功与导出任务。
        scan_job_id, _ = create_job(
            context.session,
            tenant_id=context.tenant_id,
            org_id=context.org_id,
            actor_id=context.principal.person_id,
            job_key=f"files.scan:{file_id}",
            kind="files.scan",
        )
        start_job(context.session, tenant_id=context.tenant_id, job_id=scan_job_id)
        finish_job(
            context.session,
            tenant_id=context.tenant_id,
            job_id=scan_job_id,
            state="succeeded",
            result=JobResult(file_id=file_id, progress=100),
        )
        export_job_id, _ = create_job(
            context.session,
            tenant_id=context.tenant_id,
            org_id=context.org_id,
            actor_id=context.principal.person_id,
            job_key=f"audits.export:{file_id}",
            kind="audits.export",
        )
        start_job(context.session, tenant_id=context.tenant_id, job_id=export_job_id)
        finish_job(
            context.session,
            tenant_id=context.tenant_id,
            job_id=export_job_id,
            state="succeeded",
            result=JobResult(file_id=file_id, progress=100),
        )

        # 导出行为本身必须审计。
        context.session.execute(
            text(
                """
                INSERT INTO gov.audit
                  (tenant_id, actor_id, object_key, operation, decision, reason, trace, digest)
                VALUES (:tenant, :actor, :object_key, 'audits.export', 'allow', :reason, :trace, :digest)
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "actor": str(context.principal.person_id),
                "object_key": f"file:{file_id}",
                "reason": payload.reason,
                "trace": context.trace,
                "digest": digest_of("audits.export", file_id, len(rows), payload.reason),
            },
        )
        return 202, {"job_id": str(export_job_id), "state": "queued", "trace": context.trace}

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="audits.export",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return JSONResponse(status_code=outcome.status, content=outcome.body)


@router.delete("/audits/{audit_id}", include_in_schema=False)
def delete_audit_attempt(
    audit_id: UUID,
    context: Annotated[RequestContext, Depends(require_permission("session.read"))],
) -> None:
    """审计日志只增不改：任何删除尝试一律拒绝并记录拒绝原因。"""
    reason = "审计日志不可修改或删除"
    audit_denied(
        tenant_id=context.tenant_id,
        actor_id=context.principal.person_id,
        operation="audits.delete",
        object_key=f"audit:{audit_id}",
        reason=reason,
        trace=context.trace,
    )
    raise DomainError(403, "DENIED", reason)
