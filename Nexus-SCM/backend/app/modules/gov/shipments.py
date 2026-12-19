"""物流运输 / 运单管理：运单、箱、采购行与运输段互查。"""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import UTC, datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from sqlalchemy import text

from app.core.deps import RequestContext, require_permission
from app.core.errors import DomainError

router = APIRouter(tags=["物流运输"])
DEFAULT_LIMIT = 30
MAX_LIMIT = 100


def _encode_offset(offset: int) -> str:
    return base64.urlsafe_b64encode(f"offset:{offset}".encode()).decode().rstrip("=")


def _decode_offset(cursor: str) -> int:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        raw = base64.urlsafe_b64decode(padded.encode()).decode()
        prefix, _, value = raw.partition(":")
        if prefix != "offset":
            raise ValueError
        return max(0, int(value))
    except (ValueError, UnicodeDecodeError) as exc:
        raise DomainError(400, "BAD_INPUT", "游标格式无效", field="cursor") from exc


def _fmt(value: Any) -> str:
    from decimal import Decimal

    return format(Decimal(str(value)).normalize(), "f")


def _digest(row: dict[str, Any]) -> str:
    payload = {
        "id": str(row["id"]),
        "row_ver": int(row["row_ver"]),
        "shipment_id": str(row["shipment_id"]),
        "ref_no": row["ref_no"],
        "carrier": row["carrier"],
        "mode": row["mode"],
        "box": row["box"],
        "qty": row["qty"],
        "uom": row["uom"],
        "line_id": str(row["line_id"]) if row.get("line_id") else None,
        "lotplan_id": str(row["lotplan_id"]) if row.get("lotplan_id") else None,
        "move_id": str(row["move_id"]) if row.get("move_id") else None,
    }
    return "sha256:" + hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


@router.get("/shipments")
def list_shipments(
    context: Annotated[RequestContext, Depends(require_permission("shipments.read"))],
    id: Annotated[UUID | None, Query()] = None,
    box: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    carrier: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    ref_no: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    from_at: Annotated[datetime | None, Query()] = None,
    to_at: Annotated[datetime | None, Query()] = None,
    cursor: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    snapshot_id: Annotated[UUID | None, Query()] = None,
    job_id: Annotated[UUID | None, Query()] = None,
) -> dict[str, Any]:
    """按箱、运单、运输段与采购行互查；同一运单多行共享 shipment_id。"""
    del job_id
    clauses = [
        "c.tenant_id = :tenant",
        "COALESCE(ps.org_id, po.org_id, orig.org_id) = :org",
    ]
    params: dict[str, Any] = {
        "tenant": str(context.tenant_id),
        "org": str(context.org_id),
    }
    if id is not None:
        clauses.append("c.id = :id")
        params["id"] = str(id)
    if box:
        clauses.append("c.box ILIKE :box")
        params["box"] = f"%{box}%"
    if carrier:
        clauses.append("s.carrier ILIKE :carrier")
        params["carrier"] = f"%{carrier}%"
    if ref_no:
        clauses.append("s.ref_no ILIKE :ref_no")
        params["ref_no"] = f"%{ref_no}%"
    if from_at is not None:
        clauses.append("s.created_at >= :from_at")
        params["from_at"] = from_at
    if to_at is not None:
        clauses.append("s.created_at <= :to_at")
        params["to_at"] = to_at
    sql = (
        """
        SELECT c.id, c.row_ver, c.shipment_id, c.line_id, c.lotplan_id, c.move_id,
               c.box, c.seq, c.qty, c.uom,
               s.ref_no, s.carrier, s.mode, s.created_at
        FROM logi.cargo c
        JOIN logi.shipment s ON s.tenant_id = c.tenant_id AND s.id = c.shipment_id
        LEFT JOIN plan.line pl ON pl.tenant_id = c.tenant_id AND pl.id = c.line_id
        LEFT JOIN plan.sales ps ON ps.tenant_id = pl.tenant_id AND ps.id = pl.sales_id
        LEFT JOIN buy.lotplan lp ON lp.tenant_id = c.tenant_id AND lp.id = c.lotplan_id
        LEFT JOIN buy.po po ON po.tenant_id = lp.tenant_id AND po.id = lp.po_id
        LEFT JOIN logi.move mv ON mv.tenant_id = c.tenant_id AND mv.id = c.move_id
        LEFT JOIN logi.site orig ON orig.tenant_id = mv.tenant_id AND orig.id = mv.origin_id
        WHERE """ + " AND ".join(clauses) + " ORDER BY s.created_at DESC, s.id DESC, c.seq ASC, c.id ASC"
    )
    rows = context.session.execute(text(sql), params).mappings().all()
    leg_cache: dict[str, list[dict[str, Any]]] = {}

    def legs_for(shipment_id: str, carrier: str) -> list[dict[str, Any]]:
        if shipment_id not in leg_cache:
            legs = (
                context.session.execute(
                    text(
                        """
                        SELECT id, seq, origin_id, target_id, planned_at, eta, actual_at
                        FROM logi.leg
                        WHERE tenant_id = :tenant AND shipment_id = :shipment
                        ORDER BY seq
                        """
                    ),
                    {"tenant": str(context.tenant_id), "shipment": shipment_id},
                )
                .mappings()
                .all()
            )
            leg_cache[shipment_id] = [
                {
                    "id": str(leg["id"]),
                    "seq": int(leg["seq"]),
                    "origin_id": str(leg["origin_id"]),
                    "target_id": str(leg["target_id"]),
                    "planned_at": leg["planned_at"].isoformat(),
                    "eta": leg["eta"].isoformat() if leg["eta"] else None,
                    "actual_at": leg["actual_at"].isoformat() if leg["actual_at"] else None,
                    "carrier": carrier,
                }
                for leg in legs
            ]
        return leg_cache[shipment_id]

    items: list[dict[str, Any]] = []
    for row in rows:
        data = {
            "id": row["id"],
            "row_ver": row["row_ver"],
            "shipment_id": row["shipment_id"],
            "ref_no": row["ref_no"],
            "carrier": row["carrier"],
            "mode": row["mode"],
            "box": row["box"],
            "qty": _fmt(row["qty"]),
            "uom": row["uom"],
            "line_id": row["line_id"],
            "lotplan_id": row["lotplan_id"],
            "move_id": row["move_id"],
        }
        item: dict[str, Any] = {
            "id": str(row["id"]),
            "row_ver": int(row["row_ver"]),
            "shipment_id": str(row["shipment_id"]),
            "ref_no": row["ref_no"],
            "carrier": row["carrier"],
            "mode": row["mode"],
            "box": row["box"],
            "qty": data["qty"],
            "uom": row["uom"],
            "legs": legs_for(str(row["shipment_id"]), row["carrier"]),
            "digest": _digest(data),
        }
        if row["line_id"] is not None:
            item["line_id"] = str(row["line_id"])
        if row["lotplan_id"] is not None:
            item["lotplan_id"] = str(row["lotplan_id"])
        if row["move_id"] is not None:
            item["move_id"] = str(row["move_id"])
        items.append(item)

    offset = _decode_offset(cursor) if cursor else 0
    page = items[offset : offset + limit]
    has_more = offset + limit < len(items)
    response: dict[str, Any] = {
        "items": page,
        "trace": context.trace,
        "as_of": datetime.now(UTC).isoformat(),
        "stale": False,
        "redacted": [],
    }
    if has_more:
        response["next_cursor"] = _encode_offset(offset + limit)
    if snapshot_id is not None:
        response["snapshot_id"] = str(snapshot_id)
    return response
