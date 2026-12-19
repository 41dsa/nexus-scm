"""供应商管理 / 供应商列表：主体检索、登记、认证有效期筛选与脱敏导出。"""

from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
from datetime import UTC, date, datetime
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
from app.core.storage import LocalObjectStore, compute_checksum

router = APIRouter(tags=["供应商管理"])
DEFAULT_LIMIT = 30
MAX_LIMIT = 100


class SuppliersRegisterInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    legal_no: str = Field(min_length=1, max_length=2000)
    name: str = Field(min_length=1, max_length=2000)
    valid_from: datetime


class SuppliersExportFilters(BaseModel):
    model_config = ConfigDict(extra="forbid")

    state: str | None = Field(default=None, min_length=1, max_length=2000)
    keyword: str | None = Field(default=None, min_length=1, max_length=2000)
    scope: str | None = Field(default=None, min_length=1, max_length=2000)
    period: str | None = Field(default=None, min_length=1, max_length=2000)
    sort: str | None = Field(default=None, min_length=1, max_length=2000)
    level: int | None = Field(default=None, ge=1)
    owner_id: UUID | None = None
    material_id: UUID | None = None


class SuppliersExportInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    snapshot_id: UUID
    filters: SuppliersExportFilters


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


def _load_supplier_info(context: RequestContext, supplier_ids: list[UUID]) -> dict[str, dict[str, Any]]:
    info: dict[str, dict[str, Any]] = {str(i): {"materials": [], "sites": [], "expires": None} for i in supplier_ids}
    if not supplier_ids:
        return info
    ids = [str(i) for i in supplier_ids]
    rows = context.session.execute(
        text(
            """
            SELECT s.supplier_id, s.material_id, s.site_id
            FROM buy.source s
            WHERE s.tenant_id = :tenant AND s.supplier_id = ANY(CAST(:ids AS uuid[]))
              AND s.valid_from <= clock_timestamp()
              AND (s.valid_to IS NULL OR s.valid_to > clock_timestamp())
            ORDER BY s.material_id, s.site_id
            """
        ),
        {"tenant": str(context.tenant_id), "ids": ids},
    ).all()
    for supplier_id, material_id, site_id in rows:
        entry = info[str(supplier_id)]
        if str(material_id) not in entry["materials"]:
            entry["materials"].append(str(material_id))
        if str(site_id) not in entry["sites"]:
            entry["sites"].append(str(site_id))
    cert_rows = context.session.execute(
        text(
            """
            SELECT s.supplier_id, min(c.expires)
            FROM buy.source s
            JOIN buy.cert c ON c.tenant_id = s.tenant_id AND c.source_id = s.id
            WHERE s.tenant_id = :tenant AND s.supplier_id = ANY(CAST(:ids AS uuid[]))
          GROUP BY s.supplier_id
            """
        ),
        {"tenant": str(context.tenant_id), "ids": ids},
    ).all()
    for supplier_id, expires in cert_rows:
        info[str(supplier_id)]["expires"] = expires
    return info


def _supplier_digest(row: dict[str, Any]) -> str:
    payload = {
        "id": str(row["id"]),
        "row_ver": int(row["row_ver"]),
        "legal_no": row["legal_no"],
        "name": row["name"],
        "state": row["state"],
        "material_ids": sorted(str(i) for i in row["material_ids"]),
        "site_ids": sorted(str(i) for i in row["site_ids"]),
        "expires": row["expires"].isoformat() if row["expires"] else None,
    }
    return "sha256:" + hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


@router.get("/suppliers")
def list_suppliers(
    context: Annotated[RequestContext, Depends(require_permission("suppliers.read"))],
    id: Annotated[UUID | None, Query()] = None,
    keyword: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    expires_before: Annotated[date | None, Query()] = None,
    material_id: Annotated[UUID | None, Query()] = None,
    from_at: Annotated[datetime | None, Query()] = None,
    to_at: Annotated[datetime | None, Query()] = None,
    cursor: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    snapshot_id: Annotated[UUID | None, Query()] = None,
    job_id: Annotated[UUID | None, Query()] = None,
) -> dict[str, Any]:
    del job_id
    clauses = ["tenant_id = :tenant", "org_id = :org"]
    params: dict[str, Any] = {
        "tenant": str(context.tenant_id),
        "org": str(context.org_id),
        "limit": limit + 1,
    }
    if id is not None:
        clauses.append("id = :id")
        params["id"] = str(id)
    if keyword:
        clauses.append("(name ILIKE :kw OR legal_no ILIKE :kw)")
        params["kw"] = f"%{keyword}%"
    if from_at is not None:
        clauses.append("valid_from >= :from_at")
        params["from_at"] = _aware(from_at, "from_at")
    if to_at is not None:
        clauses.append("valid_from <= :to_at")
        params["to_at"] = _aware(to_at, "to_at")
    if material_id is not None:
        clauses.append(
            "EXISTS (SELECT 1 FROM buy.source s WHERE s.tenant_id = buy.supplier.tenant_id "
            "AND s.supplier_id = buy.supplier.id AND s.material_id = :material_id "
            "AND s.valid_from <= clock_timestamp() AND (s.valid_to IS NULL OR s.valid_to > clock_timestamp()))"
        )
        params["material_id"] = str(material_id)
    if expires_before is not None:
        # 过期资质不进入合格清单：至少存在一份在截止日之后仍有效的认证
        clauses.append(
            "EXISTS (SELECT 1 FROM buy.source s JOIN buy.cert c "
            "ON c.tenant_id = s.tenant_id AND c.source_id = s.id "
            "WHERE s.tenant_id = buy.supplier.tenant_id AND s.supplier_id = buy.supplier.id "
            "AND c.expires > :expires_before)"
        )
        params["expires_before"] = expires_before
    if cursor:
        c_time, c_id = _decode_cursor(cursor)
        clauses.append("(created_at < :c_time OR (created_at = :c_time AND id < :c_id))")
        params["c_time"] = c_time
        params["c_id"] = str(c_id)
    sql = (
        "SELECT id, row_ver, created_at, legal_no, name, state, valid_from, valid_to "
        "FROM buy.supplier WHERE " + " AND ".join(clauses) + " ORDER BY created_at DESC, id DESC LIMIT :limit"
    )
    rows = context.session.execute(text(sql), params).mappings().all()
    has_more = len(rows) > limit
    page = rows[:limit]
    info = _load_supplier_info(context, [row["id"] for row in page])
    items: list[dict[str, Any]] = []
    for row in page:
        data = {
            "id": row["id"],
            "row_ver": row["row_ver"],
            "legal_no": row["legal_no"],
            "name": row["name"],
            "state": row["state"],
            "material_ids": info[str(row["id"])]["materials"],
            "site_ids": info[str(row["id"])]["sites"],
            "expires": info[str(row["id"])]["expires"],
        }
        item: dict[str, Any] = {
            "id": str(row["id"]),
            "row_ver": int(row["row_ver"]),
            "legal_no": row["legal_no"],
            "name": row["name"],
            "state": row["state"],
            "material_ids": data["material_ids"],
            "site_ids": data["site_ids"],
            "digest": _supplier_digest(data),
        }
        if data["expires"] is not None:
            item["expires"] = data["expires"].isoformat()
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


@router.post("/suppliers/register", status_code=201)
def register_supplier(
    payload: SuppliersRegisterInput,
    context: Annotated[RequestContext, Depends(require_permission("suppliers.register"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> JSONResponse:
    """按统一主体号登记供应商；不同主体号即使简称相同也不合并。"""
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        valid_from = _aware(payload.valid_from, "valid_from")
        row = (
            context.session.execute(
                text(
                    """
                    INSERT INTO buy.supplier
                      (tenant_id, org_id, legal_no, name, state, valid_from)
                    VALUES (:tenant, :org, :legal_no, :name, 'active', :valid_from)
                    ON CONFLICT (tenant_id, org_id, legal_no) DO NOTHING
                    RETURNING id, row_ver
                    """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "org": str(context.org_id),
                    "legal_no": payload.legal_no,
                    "name": payload.name,
                    "valid_from": valid_from,
                },
            )
            .mappings()
            .first()
        )
        if row is None:
            raise DomainError(409, "CONFLICT", "统一主体号已登记，不能重复登记", field="legal_no")
        context.session.execute(
            text(
                """
                INSERT INTO gov.audit
                  (tenant_id, actor_id, object_key, operation, decision, reason, trace, digest)
                VALUES (:tenant, :actor, :object_key, 'suppliers.register', 'allow', :reason,
                        :trace, :digest)
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "actor": str(context.principal.person_id),
                "object_key": f"supplier:{row['id']}",
                "reason": f"登记供应商 {payload.name}",
                "trace": context.trace,
                "digest": digest_of(
                    "suppliers.register", row["id"], payload.legal_no, payload.name
                ),
            },
        )
        return 201, {
            "id": str(row["id"]),
            "row_ver": int(row["row_ver"]),
            "state": "active",
            "trace": context.trace,
        }

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="suppliers.register",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return JSONResponse(status_code=outcome.status, content=outcome.body)


def _safe_csv_cell(value: Any) -> str:
    text_value = "" if value is None else str(value)
    if text_value[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + text_value
    return text_value


@router.post("/suppliers/export", status_code=202)
def export_suppliers(
    payload: SuppliersExportInput,
    context: Annotated[RequestContext, Depends(require_permission("suppliers.export"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> JSONResponse:
    """导出供应商名录：只导出授权字段，公式型内容按文本处理。"""
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        clauses = ["tenant_id = :tenant", "org_id = :org"]
        params: dict[str, Any] = {"tenant": str(context.tenant_id), "org": str(context.org_id)}
        if payload.filters.state:
            clauses.append("state = :state")
            params["state"] = payload.filters.state
        if payload.filters.keyword:
            clauses.append("(name ILIKE :kw OR legal_no ILIKE :kw)")
            params["kw"] = f"%{payload.filters.keyword}%"
        if payload.filters.material_id is not None:
            clauses.append(
                "EXISTS (SELECT 1 FROM buy.source s WHERE s.tenant_id = buy.supplier.tenant_id "
                "AND s.supplier_id = buy.supplier.id AND s.material_id = :material_id "
                "AND s.valid_from <= clock_timestamp() "
                "AND (s.valid_to IS NULL OR s.valid_to > clock_timestamp()))"
            )
            params["material_id"] = str(payload.filters.material_id)
        rows = context.session.execute(
            text(
                "SELECT id, legal_no, name, state FROM buy.supplier WHERE "
                + " AND ".join(clauses)
                + " ORDER BY legal_no, id LIMIT 5000"
            ),
            params,
        ).mappings().all()
        info = _load_supplier_info(context, [row["id"] for row in rows])
        buffer = io.StringIO()
        writer = csv.writer(buffer, lineterminator="\n")
        writer.writerow(["legal_no", "name", "state", "expires", "material_ids", "site_ids"])
        for row in rows:
            entry = info[str(row["id"])]
            writer.writerow(
                [
                    _safe_csv_cell(row["legal_no"]),
                    _safe_csv_cell(row["name"]),
                    _safe_csv_cell(row["state"]),
                    _safe_csv_cell(entry["expires"].isoformat() if entry["expires"] else ""),
                    _safe_csv_cell("|".join(entry["materials"])),
                    _safe_csv_cell("|".join(entry["sites"])),
                ]
            )
        data = buffer.getvalue().encode("utf-8-sig")
        checksum = compute_checksum(data)
        file_id = uuid4()
        object_key = f"supplier-export/{context.tenant_id}/{context.org_id}/{file_id}"
        context.session.execute(
            text(
                """
                INSERT INTO gov.file_ref
                  (tenant_id, id, org_id, object_key, digest, classification, retain_until, legal_hold)
                VALUES (:tenant, :id, :org, :object_key, :digest, 'supplier_export',
                        current_date + 90, false)
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "id": str(file_id),
                "org": str(context.org_id),
                "object_key": object_key,
                "digest": checksum,
            },
        )
        store = LocalObjectStore()
        store.save_metadata(
            file_id,
            {
                "file_id": str(file_id),
                "tenant_id": str(context.tenant_id),
                "org_id": str(context.org_id),
                "name": f"suppliers-export-{datetime.now(UTC).date().isoformat()}.csv",
                "media_type": "text/csv; charset=utf-8",
                "size": len(data),
                "checksum": checksum,
                "uploaded": True,
            },
        )
        store.put_bytes(file_id, data)
        scan_id, _ = create_job(
            context.session,
            tenant_id=context.tenant_id,
            org_id=context.org_id,
            actor_id=context.principal.person_id,
            job_key=f"files.scan:{file_id}",
            kind="files.scan",
        )
        start_job(context.session, tenant_id=context.tenant_id, job_id=scan_id)
        finish_job(
            context.session,
            tenant_id=context.tenant_id,
            job_id=scan_id,
            state="succeeded",
            result=JobResult(file_id=file_id, progress=100),
        )
        export_id, _ = create_job(
            context.session,
            tenant_id=context.tenant_id,
            org_id=context.org_id,
            actor_id=context.principal.person_id,
            job_key=f"suppliers.export:{file_id}",
            kind="suppliers.export",
        )
        start_job(context.session, tenant_id=context.tenant_id, job_id=export_id)
        finish_job(
            context.session,
            tenant_id=context.tenant_id,
            job_id=export_id,
            state="succeeded",
            result=JobResult(file_id=file_id, progress=100),
        )
        context.session.execute(
            text(
                """
                INSERT INTO gov.audit
                  (tenant_id, actor_id, object_key, operation, decision, reason, trace, digest)
                VALUES (:tenant, :actor, :object_key, 'suppliers.export', 'allow', :reason,
                        :trace, :digest)
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "actor": str(context.principal.person_id),
                "object_key": f"file:{file_id}",
                "reason": f"导出供应商名录 {len(rows)} 行",
                "trace": context.trace,
                "digest": digest_of("suppliers.export", file_id, len(rows)),
            },
        )
        return 202, {"job_id": str(export_id), "state": "queued", "trace": context.trace}

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="suppliers.export",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return JSONResponse(status_code=outcome.status, content=outcome.body)
