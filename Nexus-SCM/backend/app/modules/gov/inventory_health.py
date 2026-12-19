"""库存管理 / 库存健康：覆盖天数、安全差额、效期与呆滞分类。"""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Annotated, Any
from uuid import NAMESPACE_URL, UUID, uuid5

from fastapi import APIRouter, Depends, Query
from sqlalchemy import text

from app.core.deps import RequestContext, require_permission
from app.core.errors import DomainError

router = APIRouter(tags=["库存管理"])
DEFAULT_LIMIT = 30
MAX_LIMIT = 100
HEALTH_VALUES = ("critical", "shortage", "overstock", "stagnant", "healthy")
HEALTH_ORDER = {value: index for index, value in enumerate(HEALTH_VALUES)}
CONSUMPTION_WINDOW_DAYS = 30
SAFETY_DAYS = Decimal("7")
STAGNANT_DAYS = 90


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


def _dec(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)


def _fmt(value: Decimal) -> str:
    return format(value.normalize(), "f")


def _row_digest(row: dict[str, Any]) -> str:
    payload = {
        "id": str(row["id"]),
        "row_ver": int(row["row_ver"]),
        "material_id": str(row["material_id"]),
        "site_id": str(row["site_id"]),
        "safety_qty": row["safety_qty"],
        "daily": row["daily"],
        "coverage": row.get("coverage"),
        "turnover_days": row.get("turnover_days"),
        "expires": row.get("expires"),
        "health": row["health"],
        "safety_gap": row["safety_gap"],
        "physical_gap": row["physical_gap"],
        "last_consumed_at": row.get("last_consumed_at"),
        "days_to_expiry": row.get("days_to_expiry"),
    }
    return "sha256:" + hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


@router.get("/inventory-health")
def list_inventory_health(
    context: Annotated[RequestContext, Depends(require_permission("inventory-health.read"))],
    id: Annotated[UUID | None, Query()] = None,
    material_id: Annotated[UUID | None, Query()] = None,
    site_id: Annotated[UUID | None, Query()] = None,
    health: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    from_at: Annotated[datetime | None, Query()] = None,
    to_at: Annotated[datetime | None, Query()] = None,
    cursor: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    snapshot_id: Annotated[UUID | None, Query()] = None,
    job_id: Annotated[UUID | None, Query()] = None,
) -> dict[str, Any]:
    """按仓库与物料汇总库存健康；日耗为零时不除零并进入呆滞/积压核查。"""
    del job_id
    if health is not None and health not in HEALTH_VALUES:
        raise DomainError(400, "BAD_INPUT", "health 取值为 critical/shortage/overstock/stagnant/healthy", field="health")
    now = datetime.now(UTC)
    today = now.date()
    clauses = ["s.tenant_id = :tenant", "site.org_id = :org"]
    params: dict[str, Any] = {"tenant": str(context.tenant_id), "org": str(context.org_id)}
    if material_id is not None:
        clauses.append("s.material_id = :material_id")
        params["material_id"] = str(material_id)
    if site_id is not None:
        clauses.append("s.site_id = :site_id")
        params["site_id"] = str(site_id)
    if from_at is not None:
        clauses.append("s.created_at >= :from_at")
        params["from_at"] = from_at
    if to_at is not None:
        clauses.append("s.created_at <= :to_at")
        params["to_at"] = to_at
    stock_rows = context.session.execute(
        text(
            """
            SELECT s.id, s.row_ver, s.site_id, s.material_id, s.good, s.blocked, s.reserved
            FROM logi.stock s
            JOIN logi.site site ON site.tenant_id = s.tenant_id AND site.id = s.site_id
            WHERE """ + " AND ".join(clauses)
        ),
        params,
    ).mappings().all()
    groups: dict[tuple[str, str], dict[str, Any]] = {}
    for row in stock_rows:
        key = (str(row["site_id"]), str(row["material_id"]))
        entry = groups.setdefault(
            key,
            {
                "stock_ids": [],
                "good": Decimal("0"),
                "blocked": Decimal("0"),
                "reserved": Decimal("0"),
                "row_ver": 1,
            },
        )
        entry["stock_ids"].append(str(row["id"]))
        entry["good"] += Decimal(row["good"])
        entry["blocked"] += Decimal(row["blocked"])
        entry["reserved"] += Decimal(row["reserved"])
        entry["row_ver"] = max(entry["row_ver"], int(row["row_ver"]))

    window_start = now - timedelta(days=CONSUMPTION_WINDOW_DAYS)
    items: list[dict[str, Any]] = []
    for (group_site, group_material), entry in groups.items():
        stock_ids = entry["stock_ids"]
        consumption = context.session.execute(
            text(
                """
                SELECT COALESCE(SUM(-delta), 0) FROM logi.journal
                WHERE tenant_id = :tenant AND stock_id = ANY(CAST(:ids AS uuid[]))
                  AND delta < 0 AND occurred_at >= :start AND occurred_at <= :now
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "ids": stock_ids,
                "start": window_start,
                "now": now,
            },
        ).scalar_one()
        total_consumed = Decimal(str(consumption))
        daily = _dec(total_consumed / Decimal(CONSUMPTION_WINDOW_DAYS))
        last_consumed = context.session.execute(
            text(
                """
                SELECT max(occurred_at) FROM logi.journal
                WHERE tenant_id = :tenant AND stock_id = ANY(CAST(:ids AS uuid[])) AND delta < 0
                """
            ),
            {"tenant": str(context.tenant_id), "ids": stock_ids},
        ).scalar_one_or_none()
        free = entry["good"] - entry["blocked"] - entry["reserved"]
        safety_qty = _dec(daily * SAFETY_DAYS)
        safety_gap = max(Decimal("0"), safety_qty - free)
        physical_gap = max(Decimal("0"), safety_qty - entry["good"])
        expires_row = context.session.execute(
            text(
                """
                SELECT min(c.expires)
                FROM buy.source s
                JOIN buy.cert c ON c.tenant_id = s.tenant_id AND c.source_id = s.id
                WHERE s.tenant_id = :tenant AND s.material_id = :material AND s.site_id = :site
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "material": group_material,
                "site": group_site,
            },
        ).scalar_one_or_none()
        expires: date | None = expires_row
        days_to_expiry = (expires - today).days if expires is not None else None

        coverage: Decimal | None = None
        turnover: Decimal | None = None
        if daily <= 0:
            if last_consumed is None or last_consumed < now - timedelta(days=STAGNANT_DAYS):
                health_value = "stagnant"
                basis = "近 30 天无出库且超过 90 天无消耗，日耗为零不执行除法，进入呆滞核查"
            else:
                health_value = "overstock"
                basis = "近期无出库流水，进入积压核查"
        else:
            coverage = _dec(free / daily)
            turnover = _dec(entry["good"] / daily)
            if coverage < Decimal("1"):
                health_value = "critical"
                basis = f"覆盖天数 {_fmt(coverage)} 天低于 1 天，存在断料风险"
            elif safety_gap > 0:
                health_value = "shortage"
                basis = f"可用 {_fmt(free)} 低于安全量 {_fmt(safety_qty)}，安全差额与物理缺口分开列示"
            elif coverage > Decimal("60"):
                health_value = "overstock"
                basis = f"覆盖天数 {_fmt(coverage)} 天超过 60 天，进入积压核查"
            else:
                health_value = "healthy"
                basis = "覆盖天数与安全量均在健康区间"
        if expires is not None:
            if days_to_expiry < 0:
                basis += f"；效期已过期 {abs(days_to_expiry)} 天"
            elif days_to_expiry <= 30:
                basis += f"；效期剩余 {days_to_expiry} 天，需效期预警"

        row_id = uuid5(NAMESPACE_URL, f"nexus-inventory-health:{group_site}:{group_material}")
        data: dict[str, Any] = {
            "id": row_id,
            "row_ver": entry["row_ver"],
            "material_id": group_material,
            "site_id": group_site,
            "safety_qty": _fmt(safety_qty),
            "daily": _fmt(daily),
            "coverage": _fmt(coverage) if coverage is not None else None,
            "turnover_days": _fmt(turnover) if turnover is not None else None,
            "expires": expires.isoformat() if expires is not None else None,
            "health": health_value,
            "safety_gap": _fmt(safety_gap),
            "physical_gap": _fmt(physical_gap),
            "last_consumed_at": last_consumed.isoformat() if last_consumed else None,
            "days_to_expiry": days_to_expiry,
            "basis": basis,
        }
        item: dict[str, Any] = {
            "id": str(row_id),
            "row_ver": entry["row_ver"],
            "material_id": group_material,
            "site_id": group_site,
            "safety_qty": data["safety_qty"],
            "daily": data["daily"],
            "health": health_value,
            "safety_gap": data["safety_gap"],
            "physical_gap": data["physical_gap"],
            "basis": basis,
            "digest": _row_digest(data),
        }
        if coverage is not None:
            item["coverage"] = data["coverage"]
        if turnover is not None:
            item["turnover_days"] = data["turnover_days"]
        if expires is not None:
            item["expires"] = data["expires"]
            item["days_to_expiry"] = days_to_expiry
        if last_consumed is not None:
            item["last_consumed_at"] = data["last_consumed_at"]
        items.append(item)

    if health is not None:
        items = [item for item in items if item["health"] == health]
    if id is not None:
        items = [item for item in items if item["id"] == str(id)]
    items.sort(key=lambda item: (HEALTH_ORDER.get(item["health"], 99), item["site_id"], item["material_id"]))
    offset = _decode_offset(cursor) if cursor else 0
    page = items[offset : offset + limit]
    has_more = offset + limit < len(items)
    response: dict[str, Any] = {
        "items": page,
        "trace": context.trace,
        "as_of": now.isoformat(),
        "stale": False,
        "redacted": [],
    }
    if has_more:
        response["next_cursor"] = _encode_offset(offset + limit)
    if snapshot_id is not None:
        response["snapshot_id"] = str(snapshot_id)
    return response
