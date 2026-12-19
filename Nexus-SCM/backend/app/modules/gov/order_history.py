"""采购与订单 / 订单详情（履历）：按订单行追踪承诺、里程碑、生产依赖与分批签收。

口径：
- 每行返回原承诺交期 due_at、原始交付量 qty 与取消量；取消不改变原承诺与原考核依据；
- 有效签收量仅统计快照截点前已签收批次，按交付数量（qty - cancelled）封顶累计，
  超出部分单独标记待复核，累计有效签收量不超过交付数量；
- 部分签收仅减少未交量：未签收余量 open_qty = 交付量 - 有效签收量，仍计入履约风险，
  未签收余量大于 0 时 kit_complete 恒为 false（100 件签收 65 件 → 余 35 件，不标记齐套）；
- 生产依赖按当前快照的 plan.peg 关联工单、物料与需求时间；无工序/工单信息时不编造。
"""

from __future__ import annotations

import base64
from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from sqlalchemy import text

from app.core.canonical import digest
from app.core.deps import RequestContext, require_permission
from app.core.errors import DomainError

router = APIRouter(tags=["采购与订单"])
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


def _decimal(value: Any) -> Decimal:
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def _num_text(value: Decimal | int | str | None) -> str:
    if value is None:
        return "0"
    number = value if isinstance(value, Decimal) else Decimal(str(value))
    if number == 0:
        return "0"
    result = format(number.normalize(), "f")
    if "." in result:
        result = result.rstrip("0").rstrip(".")
    return result


def _resolve_snapshot(
    context: RequestContext, snapshot_id: UUID | None
) -> dict[str, Any] | None:
    if snapshot_id is not None:
        row = context.session.execute(
            text(
                """
                SELECT id, org_id, cutoff, state FROM gov.snapshot
                WHERE tenant_id = :tenant AND id = :id
                """
            ),
            {"tenant": str(context.tenant_id), "id": str(snapshot_id)},
        ).first()
        if row is None or row[1] != context.org_id:
            raise DomainError(404, "NOT_VISIBLE", "快照不存在或不可见", field="snapshot_id")
        if row[3] != "sealed":
            raise DomainError(
                422, "RULE_FAILED", "快照未封存，不能用于订单履历口径", field="snapshot_id"
            )
        return {"id": row[0], "cutoff": row[2]}
    row = context.session.execute(
        text(
            """
            SELECT id, cutoff FROM gov.snapshot
            WHERE tenant_id = :tenant AND org_id = :org AND state = 'sealed'
            ORDER BY cutoff DESC, id DESC LIMIT 1
            """
        ),
        {"tenant": str(context.tenant_id), "org": str(context.org_id)},
    ).first()
    if row is None:
        return None
    return {"id": row[0], "cutoff": row[1]}


@router.get("/order-history")
def list_order_history(
    context: Annotated[RequestContext, Depends(require_permission("order-history.read"))],
    id: Annotated[UUID | None, Query()] = None,
    job_id: Annotated[UUID | None, Query()] = None,
    snapshot_id: Annotated[UUID | None, Query()] = None,
    cursor: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    from_at: Annotated[datetime | None, Query()] = None,
    to_at: Annotated[datetime | None, Query()] = None,
    line_id: Annotated[UUID | None, Query()] = None,
    order_no: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
) -> dict[str, Any]:
    del job_id
    for name, moment in (("from_at", from_at), ("to_at", to_at)):
        if moment is not None and moment.tzinfo is None:
            raise DomainError(400, "BAD_INPUT", f"{name} 必须包含时区", field=name)
    if from_at is not None and to_at is not None and to_at <= from_at:
        raise DomainError(400, "BAD_INPUT", "时间上界必须晚于下界", field="to_at")
    snapshot = _resolve_snapshot(context, snapshot_id)
    as_of = snapshot["cutoff"] if snapshot is not None else datetime.now(UTC)
    if as_of.tzinfo is None:
        as_of = as_of.replace(tzinfo=UTC)

    clauses = ["l.tenant_id = :tenant", "s.org_id = :org"]
    params: dict[str, Any] = {"tenant": str(context.tenant_id), "org": str(context.org_id)}
    if id is not None:
        clauses.append("(l.id = :id OR s.id = :id)")
        params["id"] = str(id)
    if line_id is not None:
        clauses.append("l.id = :line_id")
        params["line_id"] = str(line_id)
    if order_no:
        clauses.append("s.order_no = :order_no")
        params["order_no"] = order_no
    if from_at is not None:
        clauses.append("l.due_at >= :from_at")
        params["from_at"] = from_at
    if to_at is not None:
        clauses.append("l.due_at <= :to_at")
        params["to_at"] = to_at

    rows = (
        context.session.execute(
            text(
                """
                SELECT s.id AS order_id, s.order_no, s.customer, s.created_at AS order_created_at,
                       s.period AS order_period,
                       l.id AS line_id, l.row_ver, l.seq, l.material_id, l.due_at,
                       l.qty, l.open_qty AS line_open_qty, l.created_at AS line_created_at,
                       m.code AS material_code, m.family AS material_family, m.uom AS material_uom
                FROM plan.line l
                JOIN plan.sales s ON s.tenant_id = l.tenant_id AND s.id = l.sales_id
                LEFT JOIN plan.material m ON m.tenant_id = l.tenant_id AND m.id = l.material_id
                WHERE """
                + " AND ".join(clauses)
                + " ORDER BY s.order_no, l.seq, l.id"
            ),
            params,
        )
        .mappings()
        .all()
    )
    if id is not None and not rows:
        raise DomainError(404, "NOT_VISIBLE", "订单行不存在或不可见", field="id")

    line_ids = [str(row["line_id"]) for row in rows]
    pods_by_line: dict[UUID, list[dict[str, Any]]] = {}
    pegs_by_line: dict[UUID, list[dict[str, Any]]] = {}
    if line_ids:
        pod_rows = (
            context.session.execute(
                text(
                    """
                    SELECT id, line_id, external, qty, signed_at
                    FROM plan.pod
                    WHERE tenant_id = :tenant AND line_id = ANY(CAST(:lines AS uuid[]))
                    ORDER BY line_id, signed_at, id
                    """
                ),
                {"tenant": str(context.tenant_id), "lines": line_ids},
            )
            .mappings()
            .all()
        )
        for pod in pod_rows:
            pods_by_line.setdefault(pod["line_id"], []).append(dict(pod))
        peg_sql = """
            SELECT p.id AS peg_id, p.line_id, p.work_id, p.qty AS peg_qty, p.need_at,
                   p.snapshot_id, p.seq AS peg_seq,
                   w.work_no, w.material_id AS work_material_id, w.site_id,
                   w.qty AS work_qty, w.shift, w.priority, w.frozen, w.due_at AS work_due_at,
                   wm.code AS work_material_code, wm.family AS work_material_family,
                   wm.uom AS work_material_uom,
                   st.code AS site_code, st.kind AS site_kind, st.zone AS site_zone
            FROM plan.peg p
            JOIN plan.work_order w ON w.tenant_id = p.tenant_id AND w.id = p.work_id
            LEFT JOIN plan.material wm
              ON wm.tenant_id = w.tenant_id AND wm.id = w.material_id
            JOIN logi.site st ON st.tenant_id = w.tenant_id AND st.id = w.site_id
            WHERE p.tenant_id = :tenant AND p.line_id = ANY(CAST(:lines AS uuid[]))
        """
        peg_params: dict[str, Any] = {"tenant": str(context.tenant_id), "lines": line_ids}
        if snapshot is not None:
            peg_sql += " AND p.snapshot_id = :snapshot"
            peg_params["snapshot"] = str(snapshot["id"])
        peg_sql += " ORDER BY p.line_id, p.need_at, p.seq, p.id"
        for peg in context.session.execute(text(peg_sql), peg_params).mappings().all():
            pegs_by_line.setdefault(peg["line_id"], []).append(dict(peg))

    computed: list[dict[str, Any]] = []
    for row in rows:
        line_id = row["line_id"]
        qty = _decimal(row["qty"])
        line_open_qty = _decimal(row["line_open_qty"])
        pods = pods_by_line.get(line_id, [])
        raw_signed = sum(
            (_decimal(pod["qty"]) for pod in pods if pod["signed_at"] <= as_of),
            Decimal(0),
        )
        cancelled = max(Decimal(0), qty - line_open_qty - raw_signed)
        deliverable = max(Decimal(0), qty - cancelled)
        effective_signed = Decimal(0)
        capacity = deliverable
        over_received = Decimal(0)
        latest_signed_at: datetime | None = None
        pod_batches: list[dict[str, Any]] = []
        for pod in pods:
            pod_qty = _decimal(pod["qty"])
            batch: dict[str, Any] = {
                "id": str(pod["id"]),
                "external": pod["external"],
                "qty": _num_text(pod_qty),
                "signed_at": pod["signed_at"].isoformat(),
            }
            if pod["signed_at"] > as_of:
                batch["effective"] = False
                batch["accepted_qty"] = "0"
                batch["cumulative_effective"] = _num_text(effective_signed)
                batch["note"] = "晚于快照截点，不计入有效签收量"
                pod_batches.append(batch)
                continue
            remaining_capacity = max(Decimal(0), capacity - effective_signed)
            accepted = min(pod_qty, remaining_capacity)
            excess = pod_qty - accepted
            if excess > 0:
                over_received += excess
            effective_signed += accepted
            if accepted > 0:
                latest_signed_at = pod["signed_at"]
            batch["effective"] = True
            batch["accepted_qty"] = _num_text(accepted)
            batch["cumulative_effective"] = _num_text(effective_signed)
            if excess > 0:
                batch["excess_qty"] = _num_text(excess)
                batch["note"] = "超过交付数量部分不计入累计有效签收量，待复核"
            else:
                batch["note"] = "有效签收"
            pod_batches.append(batch)

        open_qty = max(Decimal(0), deliverable - effective_signed)
        kit_complete = (
            open_qty == 0
            and effective_signed > 0
            and effective_signed >= deliverable
            and qty > cancelled
        )
        if kit_complete:
            fulfillment_state = "completed"
        elif cancelled >= qty and effective_signed == 0:
            fulfillment_state = "cancelled"
        elif effective_signed > 0:
            fulfillment_state = "partial"
        elif open_qty == 0 and cancelled >= qty:
            fulfillment_state = "cancelled"
        else:
            fulfillment_state = "open"

        pegs = pegs_by_line.get(line_id, [])
        work_orders: list[dict[str, Any]] = []
        for peg in pegs:
            work_orders.append(
                {
                    "peg_id": str(peg["peg_id"]),
                    "work_id": str(peg["work_id"]),
                    "work_no": peg["work_no"],
                    "peg_qty": _num_text(_decimal(peg["peg_qty"])),
                    "need_at": peg["need_at"].isoformat(),
                    "peg_seq": int(peg["peg_seq"]),
                    "snapshot_id": str(peg["snapshot_id"]),
                    "work_material_id": str(peg["work_material_id"]),
                    "work_material_code": peg["work_material_code"],
                    "work_material_family": peg["work_material_family"],
                    "work_material_uom": peg["work_material_uom"],
                    "site_id": str(peg["site_id"]),
                    "site_code": peg["site_code"],
                    "site_kind": peg["site_kind"],
                    "site_zone": peg["site_zone"],
                    "work_qty": _num_text(_decimal(peg["work_qty"])),
                    "shift": peg["shift"],
                    "priority": int(peg["priority"]),
                    "frozen": bool(peg["frozen"]),
                    "work_due_at": peg["work_due_at"].isoformat(),
                }
            )

        milestones: list[dict[str, Any]] = [
            {
                "key": "order_confirmed",
                "label": "订单确认",
                "at": row["order_created_at"].isoformat(),
                "state": "done",
                "detail": f"{row['order_no']} · {row['customer']}",
            }
        ]
        if work_orders:
            min_need = min(datetime.fromisoformat(item["need_at"]) for item in work_orders)
            max_due = max(datetime.fromisoformat(item["work_due_at"]) for item in work_orders)
            milestones.append(
                {
                    "key": "material_ready",
                    "label": "物料需求时间",
                    "at": min_need.isoformat(),
                    "state": "done" if as_of >= min_need else "pending",
                    "detail": f"{len(work_orders)} 个工单/生产依赖",
                }
            )
            milestones.append(
                {
                    "key": "production_due",
                    "label": "工单完工计划",
                    "at": max_due.isoformat(),
                    "state": "done" if as_of >= max_due else "pending",
                    "detail": "按最新工单计划完工时间",
                }
            )
        else:
            milestones.append(
                {
                    "key": "production",
                    "label": "生产依赖",
                    "at": None,
                    "state": "pending",
                    "detail": "当前快照内无工单分配，不编造排程承诺",
                }
            )
        if effective_signed > 0 and latest_signed_at is not None:
            if kit_complete:
                milestones.append(
                    {
                        "key": "signed",
                        "label": "签收完成",
                        "at": latest_signed_at.isoformat(),
                        "state": "done",
                        "detail": f"累计有效签收 {_num_text(effective_signed)}，交付 {_num_text(deliverable)}",
                    }
                )
            else:
                milestones.append(
                    {
                        "key": "partial_signed",
                        "label": "部分签收",
                        "at": latest_signed_at.isoformat(),
                        "state": "done",
                        "detail": (
                            f"累计有效签收 {_num_text(effective_signed)}，"
                            f"未签收余量 {_num_text(open_qty)} 仍计入履约风险，不标记齐套"
                        ),
                    }
                )
        else:
            milestones.append(
                {
                    "key": "signed",
                    "label": "客户签收",
                    "at": None,
                    "state": "pending",
                    "detail": "尚无有效签收批次",
                }
            )
        if cancelled > 0:
            milestones.append(
                {
                    "key": "cancelled",
                    "label": "取消（保留原承诺）",
                    "at": row["due_at"].isoformat(),
                    "state": "done",
                    "detail": (
                        f"已取消 {_num_text(cancelled)}，原承诺交期与原订购量保留，"
                        "原履约考核依据不移除"
                    ),
                }
            )

        item: dict[str, Any] = {
            "id": str(line_id),
            "row_ver": int(row["row_ver"]),
            "line_id": str(line_id),
            "order_id": str(row["order_id"]),
            "order_no": row["order_no"],
            "customer": row["customer"],
            "line_seq": int(row["seq"]),
            "material_id": str(row["material_id"]),
            "material_code": row["material_code"],
            "material_family": row["material_family"],
            "material_uom": row["material_uom"],
            "due_at": row["due_at"].isoformat(),
            "qty": _num_text(qty),
            "signed_qty": _num_text(effective_signed),
            "raw_signed_qty": _num_text(raw_signed),
            "open_qty": _num_text(open_qty),
            "cancelled": _num_text(cancelled),
            "deliverable_qty": _num_text(deliverable),
            "over_received_qty": _num_text(over_received),
            "fulfillment_state": fulfillment_state,
            "kit_complete": kit_complete,
            "risk_included": open_qty > 0,
            "risk_included_qty": _num_text(open_qty),
            "promise_preserved": True,
            "pod_batches": pod_batches,
            "work_orders": work_orders,
            "milestones": milestones,
        }
        if latest_signed_at is not None:
            item["signed_at"] = latest_signed_at.isoformat()
        if work_orders:
            item["work_id"] = work_orders[0]["work_id"]
        item["digest"] = ""
        digest_payload = {key: value for key, value in item.items() if key != "digest"}
        item["digest"] = digest("order-history-row/v1", digest_payload)
        computed.append(item)

    order_summary_map: dict[str, dict[str, Any]] = {}
    for item in computed:
        order_summary_map.setdefault(
            item["order_id"],
            {"order_no": item["order_no"], "customer": item["customer"]},
        )
    summary = {
        "line_count": len(computed),
        "order_count": len(order_summary_map),
        "partial_count": sum(1 for item in computed if item["fulfillment_state"] == "partial"),
        "completed_count": sum(1 for item in computed if item["fulfillment_state"] == "completed"),
        "cancelled_count": sum(1 for item in computed if item["cancelled"] != "0"),
        "kit_incomplete_count": sum(1 for item in computed if not item["kit_complete"]),
        "risk_included_line_count": sum(1 for item in computed if item["risk_included"]),
    }

    all_orders = (
        context.session.execute(
            text(
                """
                SELECT id, order_no, customer FROM plan.sales
                WHERE tenant_id = :tenant AND org_id = :org
                ORDER BY order_no, id
                LIMIT 500
                """
            ),
            {"tenant": str(context.tenant_id), "org": str(context.org_id)},
        )
        .mappings()
        .all()
    )
    orders_brief = [
        {"id": str(order["id"]), "order_no": order["order_no"], "customer": order["customer"]}
        for order in all_orders
    ]

    offset = _decode_offset(cursor) if cursor else 0
    page_items = computed[offset : offset + limit]
    response: dict[str, Any] = {
        "items": page_items,
        "orders": orders_brief,
        "summary": summary,
        "trace": context.trace,
        "as_of": as_of.isoformat(),
        "stale": False,
        "redacted": [],
    }
    if snapshot is not None:
        response["snapshot_id"] = str(snapshot["id"])
    if offset + limit < len(computed):
        response["next_cursor"] = _encode_offset(offset + limit)
    return response
