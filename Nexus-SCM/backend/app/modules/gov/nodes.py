"""供应链控制塔 / 节点详情：本地日历与班次入库计划、短缺物料工单联动、入库批次检验放行。

口径：
- 节点时区取 logi.site.zone，里程碑同时保留源时区与节点当地日期，跨 UTC/源时区日界标记 cross_midnight；
- 班次按节点当地日历：DAY 08:00-20:00，NIGHT 20:00-次日 08:00；当班入库计划仅匹配与班次窗口
  重叠的 buy.lotplan 交付分段；跨午夜到货按工厂当地日期归日；
- 入库批次显示检验状态与放行时间：未放行（released_at 为空）批次不提前释放为可用库存；
- 短缺物料联动 plan.work_order，按工单承诺时间累计需求与现有自由库存计算缺口时点。
"""

from __future__ import annotations

import base64
from datetime import UTC, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Annotated, Any
from uuid import NAMESPACE_URL, UUID, uuid5
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, Query
from sqlalchemy import text

from app.core.canonical import digest
from app.core.deps import RequestContext, require_permission
from app.core.errors import DomainError

router = APIRouter(tags=["供应链控制塔"])
DEFAULT_LIMIT = 30
MAX_LIMIT = 100
QUANT = Decimal("0.000001")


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


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _dec(value: Any) -> Decimal:
    if value is None:
        return Decimal(0)
    return value if isinstance(value, Decimal) else Decimal(str(value))


def _dec_text(value: Any) -> str:
    number = _dec(value).quantize(QUANT, rounding=ROUND_HALF_UP)
    if number == 0:
        return "0"
    return format(number.normalize(), "f")


def _zone(name: str | None) -> ZoneInfo:
    try:
        return ZoneInfo(name or "UTC")
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


def _normalize_shift(raw: str | None, local_hour: int) -> str:
    if raw is None:
        return "DAY" if 8 <= local_hour < 20 else "NIGHT"
    value = raw.strip().upper()
    if value in {"DAY", "白班"}:
        return "DAY"
    if value in {"NIGHT", "夜班"}:
        return "NIGHT"
    raise DomainError(400, "BAD_INPUT", "shift 须为 DAY 或 NIGHT", field="shift")


def _shift_window(zone: ZoneInfo, as_of: datetime, shift: str) -> tuple[datetime, datetime]:
    local_now = as_of.astimezone(zone)
    local_day = local_now.date()
    if shift == "DAY":
        start_local = datetime.combine(local_day, time(8, 0), tzinfo=zone)
        end_local = datetime.combine(local_day, time(20, 0), tzinfo=zone)
    else:
        start_day = local_day - timedelta(days=1) if local_now.hour < 8 else local_day
        start_local = datetime.combine(start_day, time(20, 0), tzinfo=zone)
        end_local = datetime.combine(start_day + timedelta(days=1), time(8, 0), tzinfo=zone)
    return start_local.astimezone(UTC), end_local.astimezone(UTC)


def _resolve_as_of(context: RequestContext, snapshot_id: UUID | None) -> dict[str, Any] | None:
    if snapshot_id is None:
        row = context.session.execute(
            text(
                """
                SELECT id, cutoff FROM gov.snapshot
                WHERE tenant_id = :tenant AND org_id = :org AND state = 'sealed'
                ORDER BY cutoff DESC, id DESC LIMIT 1
                """
            ),
            {"tenant": str(context.tenant_id), "org": str(context.org_id)},
        ).mappings().first()
        if row is None:
            return None
        return {"id": row["id"], "cutoff": _as_utc(row["cutoff"])}
    row = (
        context.session.execute(
            text(
                """
            SELECT id, org_id, cutoff, state FROM gov.snapshot
            WHERE tenant_id = :tenant AND id = :id
            """
            ),
            {"tenant": str(context.tenant_id), "id": str(snapshot_id)},
        )
        .mappings()
        .first()
    )
    if row is None or row["org_id"] != context.org_id:
        raise DomainError(404, "NOT_VISIBLE", "快照不存在或不可见", field="snapshot_id")
    if row["state"] != "sealed":
        raise DomainError(422, "RULE_FAILED", "快照未封存，不能用于节点详情", field="snapshot_id")
    return {"id": row["id"], "cutoff": _as_utc(row["cutoff"])}


@router.get("/nodes")
def list_node_details(
    context: Annotated[RequestContext, Depends(require_permission("nodes.read"))],
    id: Annotated[UUID | None, Query()] = None,
    job_id: Annotated[UUID | None, Query()] = None,
    snapshot_id: Annotated[UUID | None, Query()] = None,
    cursor: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    from_at: Annotated[datetime | None, Query()] = None,
    to_at: Annotated[datetime | None, Query()] = None,
    site_id: Annotated[UUID | None, Query()] = None,
    shift: Annotated[str | None, Query(min_length=1, max_length=32)] = None,
    material_id: Annotated[UUID | None, Query()] = None,
) -> dict[str, Any]:
    del job_id
    for name, moment in (("from_at", from_at), ("to_at", to_at)):
        if moment is not None and moment.tzinfo is None:
            raise DomainError(400, "BAD_INPUT", f"{name} 必须包含时区", field=name)
    if from_at is not None and to_at is not None and to_at <= from_at:
        raise DomainError(400, "BAD_INPUT", "时间上界必须晚于下界", field="to_at")
    snapshot = _resolve_as_of(context, snapshot_id)
    as_of = snapshot["cutoff"] if snapshot else datetime.now(UTC)
    target_site_id = site_id or id
    if target_site_id is not None:
        site = (
            context.session.execute(
                text(
                    """
                SELECT s.id, s.row_ver, s.org_id, s.code, s.kind, s.zone, s.calendar, s.lat, s.lon
                FROM logi.site s
                WHERE s.tenant_id = :tenant AND s.id = :id AND s.org_id = :org
                """
                ),
                {"tenant": str(context.tenant_id), "id": str(target_site_id), "org": str(context.org_id)},
            )
            .mappings()
            .first()
        )
        if site is None:
            raise DomainError(404, "NOT_VISIBLE", "节点不存在或不可见", field="site_id")
    else:
        site = (
            context.session.execute(
                text(
                    """
                SELECT s.id, s.row_ver, s.org_id, s.code, s.kind, s.zone, s.calendar, s.lat, s.lon
                FROM logi.site s
                WHERE s.tenant_id = :tenant AND s.org_id = :org
                ORDER BY s.code, s.id LIMIT 1
                """
                ),
                {"tenant": str(context.tenant_id), "org": str(context.org_id)},
            )
            .mappings()
            .first()
        )
        if site is None:
            raise DomainError(404, "NOT_VISIBLE", "当前组织暂无可查看节点", field="site_id")
    site_dict = dict(site)
    site_id_str = str(site_dict["id"])
    zone = _zone(site_dict["zone"])
    local_now = as_of.astimezone(zone)
    shift_code = _normalize_shift(shift, local_now.hour)
    shift_start, shift_end = _shift_window(zone, as_of, shift_code)
    local_day = local_now.date()

    material_filter = str(material_id) if material_id is not None else None
    stock_rows = (
        context.session.execute(
            text(
                """
            SELECT material_id, lot, good, blocked, reserved
            FROM logi.stock
            WHERE tenant_id = :tenant AND site_id = :site
            ORDER BY material_id, lot
            """
            ),
            {"tenant": str(context.tenant_id), "site": site_id_str},
        )
        .mappings()
        .all()
    )
    stock_by_material: dict[str, list[dict[str, Any]]] = {}
    for row in stock_rows:
        key = str(row["material_id"])
        if material_filter and key != material_filter:
            continue
        stock_by_material.setdefault(key, []).append(dict(row))

    work_orders = (
        context.session.execute(
            text(
                """
            SELECT id, material_id, work_no, qty, due_at, frozen, shift, priority
            FROM plan.work_order
            WHERE tenant_id = :tenant AND site_id = :site
            ORDER BY due_at, id
            """
            ),
            {"tenant": str(context.tenant_id), "site": site_id_str},
        )
        .mappings()
        .all()
    )
    work_by_material: dict[str, list[dict[str, Any]]] = {}
    for row in work_orders:
        key = str(row["material_id"])
        if material_filter and key != material_filter:
            continue
        work_by_material.setdefault(key, []).append(dict(row))

    plan_rows = (
        context.session.execute(
            text(
                """
            SELECT lp.id, lp.po_id, po.doc_no, lp.seq AS lot_seq, src.material_id,
                   lp.from_at, lp.end_at, lp.qty
            FROM buy.lotplan lp
            JOIN buy.po po ON po.tenant_id = lp.tenant_id AND po.id = lp.po_id
            JOIN buy.source src ON src.tenant_id = po.tenant_id AND src.id = po.source_id
            WHERE lp.tenant_id = :tenant AND po.org_id = :org AND src.site_id = :site
              AND lp.from_at < :shift_end AND lp.end_at > :shift_start
            ORDER BY lp.from_at, lp.id
            """
            ),
            {
                "tenant": str(context.tenant_id),
                "org": str(context.org_id),
                "site": site_id_str,
                "shift_start": shift_start,
                "shift_end": shift_end,
            },
        )
        .mappings()
        .all()
    )
    inbound_plans: list[dict[str, Any]] = []
    inbound_by_material: dict[str, Decimal] = {}
    plan_material_by_id: dict[str, str] = {}
    for row in plan_rows:
        key = str(row["material_id"])
        if material_filter and key != material_filter:
            continue
        qty = _dec(row["qty"])
        inbound_by_material[key] = inbound_by_material.get(key, Decimal(0)) + qty
        plan_material_by_id[str(row["id"])] = key
        inbound_plans.append(
            {
                "id": str(row["id"]),
                "po_id": str(row["po_id"]),
                "doc_no": row["doc_no"],
                "seq": int(row["lot_seq"]),
                "material_id": key,
                "material_code": "",
                "qty": _dec_text(qty),
                "from_at": _as_utc(row["from_at"]).isoformat(),
                "end_at": _as_utc(row["end_at"]).isoformat(),
                "local_date": _as_utc(row["from_at"]).astimezone(zone).date().isoformat(),
                "shift": shift_code,
            }
        )

    receipt_params: dict[str, Any] = {
        "tenant": str(context.tenant_id),
        "site": site_id_str,
        "as_of": as_of,
        "from_at": _as_utc(from_at) if from_at else None,
        "to_at": _as_utc(to_at) if to_at else None,
    }
    receipt_rows = (
        context.session.execute(
            text(
                """
            SELECT r.id, r.external, r.lotplan_id, r.move_id, r.qty, r.released, r.rejected,
                   r.received_at, r.released_at,
                   CASE WHEN r.lotplan_id IS NOT NULL THEN src.material_id ELSE mv.material_id END AS material_id
            FROM logi.receipt r
            LEFT JOIN buy.lotplan lp ON lp.tenant_id = r.tenant_id AND lp.id = r.lotplan_id
            LEFT JOIN buy.po po ON po.tenant_id = lp.tenant_id AND po.id = lp.po_id
            LEFT JOIN buy.source src ON src.tenant_id = po.tenant_id AND src.id = po.source_id
            LEFT JOIN logi.move mv ON mv.tenant_id = r.tenant_id AND mv.id = r.move_id
            WHERE r.tenant_id = :tenant AND r.received_at <= :as_of
              AND (
                    (r.lotplan_id IS NOT NULL AND src.site_id = CAST(:site AS uuid))
                 OR (r.move_id IS NOT NULL AND mv.target_id = CAST(:site AS uuid))
              )
              AND (CAST(:from_at AS timestamptz) IS NULL OR r.received_at >= CAST(:from_at AS timestamptz))
              AND (CAST(:to_at AS timestamptz) IS NULL OR r.received_at <= CAST(:to_at AS timestamptz))
            ORDER BY r.received_at DESC, r.id
            LIMIT 300
            """
            ),
            receipt_params,
        )
        .mappings()
        .all()
    )
    batches: list[dict[str, Any]] = []
    received_by_material: dict[str, datetime] = {}
    receipt_material_by_id: dict[str, str] = {}
    for row in receipt_rows:
        material_key = str(row["material_id"]) if row["material_id"] is not None else None
        if material_filter and material_key != material_filter:
            continue
        if material_key:
            receipt_material_by_id[str(row["id"])] = material_key
            received = _as_utc(row["received_at"])
            previous = received_by_material.get(material_key)
            if previous is None or received > previous:
                received_by_material[material_key] = received
        received_at = _as_utc(row["received_at"])
        released_at = _as_utc(row["released_at"]) if row["released_at"] is not None else None
        released_qty = _dec(row["released"])
        rejected_qty = _dec(row["rejected"])
        qty = _dec(row["qty"])
        if released_at is not None:
            state = "released" if rejected_qty == 0 and released_qty >= qty else "partial_released"
        elif rejected_qty >= qty and qty > 0:
            state = "rejected"
        else:
            state = "pending"
        batch: dict[str, Any] = {
            "id": str(row["id"]),
            "external": row["external"],
            "source_kind": "lotplan" if row["lotplan_id"] is not None else "move",
            "qty": _dec_text(qty),
            "released": _dec_text(released_qty),
            "rejected": _dec_text(rejected_qty),
            "received_at": received_at.isoformat(),
            "local_date": received_at.astimezone(zone).date().isoformat(),
            "local_datetime": received_at.astimezone(zone).isoformat(),
            "source_zone": site_dict["zone"],
            "inspection_state": state,
            "inventory_released": released_at is not None,
            "note": (
                "已放行，可按放行时间计入可用库存"
                if released_at is not None
                else "未放行/待检，不提前释放库存"
            ),
        }
        if row["lotplan_id"] is not None:
            batch["lotplan_id"] = str(row["lotplan_id"])
        if row["move_id"] is not None:
            batch["move_id"] = str(row["move_id"])
        if material_key:
            batch["material_id"] = material_key
        if released_at is not None:
            batch["released_at"] = released_at.isoformat()
        batches.append(batch)

    # 里程碑：保留源时区，同时给出节点当地日期与当地时刻
    milestone_params: dict[str, Any] = {
        "tenant": str(context.tenant_id),
        "org": str(context.org_id),
        "site": site_id_str,
        "as_of": as_of,
        "from_at": _as_utc(from_at) if from_at else None,
        "to_at": _as_utc(to_at) if to_at else None,
    }
    milestone_rows = (
        context.session.execute(
            text(
                """
            SELECT m.id, m.leg_id, s.ref_no, m.location, m.occurred_at, m.received_at,
                   m.zone AS source_zone
            FROM logi.milestone m
            JOIN logi.leg l ON l.tenant_id = m.tenant_id AND l.id = m.leg_id
            JOIN logi.shipment s ON s.tenant_id = l.tenant_id AND s.id = l.shipment_id
            JOIN logi.site os ON os.tenant_id = l.tenant_id AND os.id = l.origin_id
            JOIN logi.site ts ON ts.tenant_id = l.tenant_id AND ts.id = l.target_id
            WHERE m.tenant_id = :tenant AND os.org_id = :org AND ts.org_id = :org
              AND (l.origin_id = CAST(:site AS uuid) OR l.target_id = CAST(:site AS uuid))
              AND m.occurred_at <= :as_of
              AND (CAST(:from_at AS timestamptz) IS NULL OR m.occurred_at >= CAST(:from_at AS timestamptz))
              AND (CAST(:to_at AS timestamptz) IS NULL OR m.occurred_at <= CAST(:to_at AS timestamptz))
            ORDER BY m.occurred_at DESC, m.id
            LIMIT 300
            """
            ),
            milestone_params,
        )
        .mappings()
        .all()
    )
    milestones: list[dict[str, Any]] = []
    for row in milestone_rows:
        occurred = _as_utc(row["occurred_at"])
        local = occurred.astimezone(zone)
        source_zone = _zone(row["source_zone"])
        source_local = occurred.astimezone(source_zone)
        milestones.append(
            {
                "id": str(row["id"]),
                "leg_id": str(row["leg_id"]),
                "shipment_ref": row["ref_no"],
                "location": row["location"],
                "occurred_at": occurred.isoformat(),
                "received_at": _as_utc(row["received_at"]).isoformat(),
                "source_zone": row["source_zone"],
                "source_local_date": source_local.date().isoformat(),
                "local_date": local.date().isoformat(),
                "local_datetime": local.isoformat(),
                "local_zone": site_dict["zone"],
                "cross_midnight": (local.date() != source_local.date() or local.date() != occurred.date()),
            }
        )

    material_ids = sorted(
        set(stock_by_material)
        | set(work_by_material)
        | set(inbound_by_material)
        | set(received_by_material)
        | ({material_filter} if material_filter else set())
    )
    material_info: dict[str, dict[str, Any]] = {}
    if material_ids:
        info_rows = (
            context.session.execute(
                text(
                    """
                SELECT id, code, uom FROM plan.material
                WHERE tenant_id = :tenant AND id = ANY(CAST(:ids AS uuid[]))
                """
                ),
                {"tenant": str(context.tenant_id), "ids": material_ids},
            )
            .mappings()
            .all()
        )
        material_info = {str(row["id"]): dict(row) for row in info_rows}
    for plan in inbound_plans:
        print_map = material_info.get(plan["material_id"])
        plan["material_code"] = print_map["code"] if print_map else ""

    items: list[dict[str, Any]] = []
    shortage_details: list[dict[str, Any]] = []
    for material_key in material_ids:
        info = material_info.get(material_key, {})
        stock_lots = stock_by_material.get(material_key, [])
        good_total = sum((_dec(row["good"]) for row in stock_lots), Decimal(0))
        blocked_total = sum((_dec(row["blocked"]) for row in stock_lots), Decimal(0))
        reserved_total = sum((_dec(row["reserved"]) for row in stock_lots), Decimal(0))
        free_total = sum(
            (
                max(Decimal(0), _dec(row["good"]) - _dec(row["blocked"]) - _dec(row["reserved"]))
                for row in stock_lots
            ),
            Decimal(0),
        )
        inbound_qty = inbound_by_material.get(material_key, Decimal(0))
        material_work = work_by_material.get(material_key, [])
        demand_qty = sum((_dec(row["qty"]) for row in material_work), Decimal(0))
        shortage_qty = max(Decimal(0), demand_qty - free_total)
        lots = [str(row["lot"]) for row in stock_lots]
        received_at = received_by_material.get(material_key)
        row_id = uuid5(
            NAMESPACE_URL,
            f"node-detail:{context.tenant_id}:{site_id_str}:{material_key}",
        )
        item: dict[str, Any] = {
            "id": str(row_id),
            "row_ver": 1,
            "zone": site_dict["zone"],
            "shift": shift_code,
            "material_id": material_key,
            "inbound": _dec_text(inbound_qty),
            "shortage": _dec_text(shortage_qty),
            "lot": lots[0] if lots else "-",
            "site_id": site_id_str,
            "site_code": site_dict["code"],
            "material_code": info.get("code") or material_key[:8],
            "material_uom": info.get("uom") or "",
            "stock_good": _dec_text(good_total),
            "stock_blocked": _dec_text(blocked_total),
            "stock_reserved": _dec_text(reserved_total),
            "free_qty": _dec_text(free_total),
            "demand_qty": _dec_text(demand_qty),
            "inbound_shift_qty": _dec_text(inbound_qty),
            "lot_count": len(lots),
            "lots": lots,
            "work_order_count": len(material_work),
            "batch_count": sum(
                1 for receipt_id, mat in receipt_material_by_id.items() if mat == material_key and receipt_id
            ),
            "local_date": local_day.isoformat(),
        }
        if received_at is not None:
            item["received_at"] = received_at.isoformat()
        item["digest"] = digest("node-detail-row/v1", item)
        items.append(item)
        if material_work or shortage_qty > 0:
            wo_list: list[dict[str, Any]] = []
            gap_points: list[dict[str, Any]] = []
            cumulative = Decimal(0)
            gap_at: str | None = None
            for work in material_work:
                due = _as_utc(work["due_at"])
                cumulative += _dec(work["qty"])
                gap = max(Decimal(0), cumulative - free_total)
                if gap > 0 and gap_at is None:
                    gap_at = due.isoformat()
                wo_list.append(
                    {
                        "id": str(work["id"]),
                        "work_no": work["work_no"],
                        "material_id": material_key,
                        "qty": _dec_text(work["qty"]),
                        "due_at": due.isoformat(),
                        "local_due_date": due.astimezone(zone).date().isoformat(),
                        "frozen": bool(work["frozen"]),
                    }
                )
                gap_points.append(
                    {
                        "at": due.isoformat(),
                        "work_order_id": str(work["id"]),
                        "work_no": work["work_no"],
                        "cum_demand": _dec_text(cumulative),
                        "supply": _dec_text(free_total),
                        "gap": _dec_text(gap),
                        "local_date": due.astimezone(zone).date().isoformat(),
                    }
                )
            detail: dict[str, Any] = {
                "material_id": material_key,
                "material_code": info.get("code") or material_key[:8],
                "demand_qty": _dec_text(demand_qty),
                "free_qty": _dec_text(free_total),
                "shortage_qty": _dec_text(shortage_qty),
                "work_orders": wo_list,
                "gap_points": gap_points,
            }
            if gap_at is not None:
                detail["gap_at"] = gap_at
            shortage_details.append(detail)

    pending_batches = sum(1 for batch in batches if not batch["inventory_released"])
    released_batches = sum(1 for batch in batches if batch["inventory_released"])
    summary = {
        "site_id": site_id_str,
        "site_code": site_dict["code"],
        "site_kind": site_dict["kind"],
        "zone": site_dict["zone"],
        "calendar": site_dict["calendar"],
        "shift": shift_code,
        "shift_start": shift_start.isoformat(),
        "shift_end": shift_end.isoformat(),
        "local_date": local_day.isoformat(),
        "local_time": local_now.isoformat(),
        "material_count": len(items),
        "shortage_material_count": sum(1 for item in items if _dec(item["shortage"]) > 0),
        "inbound_shift_qty": _dec_text(sum((_dec(item["inbound"]) for item in items), Decimal(0))),
        "shortage_total": _dec_text(sum((_dec(item["shortage"]) for item in items), Decimal(0))),
        "pending_inspection_batches": pending_batches,
        "released_batches": released_batches,
        "note": (
            "时区与班次按节点当地日历计算；里程碑保留源时区并同时给出节点当地日期；"
            "仅在班次窗口内有效的入库计划计入当班入库；未放行入库批次不提前释放库存；"
            "跨午夜到货按工厂当地日期归日"
        ),
    }
    items.sort(key=lambda item: (item["material_code"], item["material_id"]))
    shortage_details.sort(key=lambda detail: detail["material_code"])
    offset = _decode_offset(cursor) if cursor else 0
    site_rows = context.session.execute(
        text(
            """
            SELECT id, code, kind, zone, calendar FROM logi.site
            WHERE tenant_id = :tenant AND org_id = :org
            ORDER BY code, id
            """
        ),
        {"tenant": str(context.tenant_id), "org": str(context.org_id)},
    ).mappings().all()
    sites = [
        {
            "id": str(row["id"]),
            "code": row["code"],
            "kind": row["kind"],
            "zone": row["zone"],
            "calendar": row["calendar"],
        }
        for row in site_rows
    ]
    response: dict[str, Any] = {
        "items": items[offset : offset + limit],
        "summary": summary,
        "sites": sites,
        "inbound_plans": inbound_plans,
        "batches": batches,
        "milestones": milestones,
        "shortage_details": shortage_details,
        "trace": context.trace,
        "as_of": as_of.isoformat(),
        "stale": False,
        "redacted": [],
    }
    if snapshot is not None:
        response["snapshot_id"] = str(snapshot["id"])
    if offset + limit < len(items):
        response["next_cursor"] = _encode_offset(offset + limit)
    return response
