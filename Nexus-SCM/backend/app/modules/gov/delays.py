"""物流运输 / 异常分析：延误阈值筛选、线路与主因聚类、下游影响与晚到消息更正。

口径：
- 到达偏差 = 实际到达（或未到时 ETA，标预测）减锁定计划 planned_at，统一转 UTC 后比较；
- 偏离为负时延误时长按 0 展示；阈值比较使用严格大于（例如阈值 48 小时时恰好 48 小时不命中）；
- 每条延误运段按主因（关联风险中等级最高、检测最早者；无关联时标未归因）只统计一次；
- 受影响订单行来自该运单装载行与匹配路径/时间窗的风险影响明细，采购行按受影响物料关联；
- 更正晚到消息时保存里程碑旧值与运段旧实际到达时间，重算相关运段偏差并写审计。
"""

from __future__ import annotations

import base64
import re
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Annotated, Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Header, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text

from app.core.canonical import digest
from app.core.deps import RequestContext, require_permission
from app.core.errors import DomainError
from app.core.idempotency import execute_idempotent, validate_key
from app.modules.gov.files import is_file_scanned

router = APIRouter(tags=["物流运输"])
DEFAULT_LIMIT = 30
MAX_LIMIT = 100
DEFAULT_THRESHOLD = "48"
THRESHOLD_PATTERN = re.compile(r"^(0|[1-9][0-9]{0,15})(\.[0-9]{1,6})?$")
QUANT = Decimal("0.000001")


class DelayCorrectInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    leg_id: UUID
    seq: int = Field(ge=1)
    occurred_at: datetime
    location: str = Field(min_length=1, max_length=2000)
    evidence_id: UUID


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
    return Decimal(str(value))


def _dec_text(value: Decimal) -> str:
    value = value.quantize(QUANT, rounding=ROUND_HALF_UP)
    if value == 0:
        return "0"
    text_value = format(value.normalize(), "f")
    return text_value


def _hours(delta: timedelta) -> Decimal:
    total = (
        Decimal(delta.days * 86400 + delta.seconds) + Decimal(delta.microseconds) / Decimal(1_000_000)
    ) / Decimal(3600)
    return total.quantize(QUANT, rounding=ROUND_HALF_UP)


def _resolve_snapshot(context: RequestContext, snapshot_id: UUID | None) -> dict[str, Any] | None:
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
            raise DomainError(422, "RULE_FAILED", "快照未封存，不能用于异常分析", field="snapshot_id")
        return {"id": row[0], "cutoff": _as_utc(row[2])}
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
    return {"id": row[0], "cutoff": _as_utc(row[1])} if row else None


def _arrival_metrics(leg: dict[str, Any], as_of: datetime) -> dict[str, Any]:
    planned = _as_utc(leg["planned_at"])
    actual_raw = leg.get("actual_at")
    actual = _as_utc(actual_raw) if actual_raw is not None and _as_utc(actual_raw) <= as_of else None
    eta_raw = leg.get("eta")
    eta = _as_utc(eta_raw) if eta_raw is not None else None
    if actual is not None:
        arrival = actual
        basis = "actual"
        predicted = False
    elif eta is not None:
        arrival = eta
        basis = "eta_predicted"
        predicted = True
    else:
        arrival = None
        basis = "missing"
        predicted = True
    if arrival is None:
        deviation = Decimal(0)
        delay = Decimal(0)
    else:
        deviation = _hours(arrival - planned)
        delay = max(Decimal(0), deviation)
    return {
        "planned_at": planned,
        "eta": eta,
        "actual_at": actual,
        "arrival_at": arrival,
        "arrival_basis": basis,
        "predicted": predicted,
        "deviation_hours": deviation,
        "delay_hours": delay,
    }


@router.get("/delays")
def list_delays(
    context: Annotated[RequestContext, Depends(require_permission("delays.read"))],
    id: Annotated[UUID | None, Query()] = None,
    job_id: Annotated[UUID | None, Query()] = None,
    snapshot_id: Annotated[UUID | None, Query()] = None,
    cursor: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    from_at: Annotated[datetime | None, Query()] = None,
    to_at: Annotated[datetime | None, Query()] = None,
    threshold_hours: Annotated[str | None, Query(min_length=1, max_length=64)] = None,
    route_id: Annotated[UUID | None, Query()] = None,
) -> dict[str, Any]:
    del job_id
    for name, moment in (("from_at", from_at), ("to_at", to_at)):
        if moment is not None and moment.tzinfo is None:
            raise DomainError(400, "BAD_INPUT", f"{name} 必须包含时区", field=name)
    if from_at is not None and to_at is not None and to_at <= from_at:
        raise DomainError(400, "BAD_INPUT", "时间上界必须晚于下界", field="to_at")
    threshold_raw = threshold_hours if threshold_hours is not None else DEFAULT_THRESHOLD
    if not THRESHOLD_PATTERN.match(threshold_raw):
        raise DomainError(400, "BAD_INPUT", "延误阈值须为非负数，最多 6 位小数", field="threshold_hours")
    threshold = _dec(threshold_raw)
    snapshot = _resolve_snapshot(context, snapshot_id)
    as_of = snapshot["cutoff"] if snapshot else datetime.now(UTC)

    params: dict[str, Any] = {
        "tenant": str(context.tenant_id),
        "org": str(context.org_id),
        "from_at": _as_utc(from_at) if from_at else None,
        "to_at": _as_utc(to_at) if to_at else None,
        "route_id": str(route_id) if route_id else None,
    }
    where = [
        "l.tenant_id = :tenant",
        "os.org_id = :org",
        "ts.org_id = :org",
        "(CAST(:from_at AS timestamptz) IS NULL OR l.planned_at >= CAST(:from_at AS timestamptz))",
        "(CAST(:to_at AS timestamptz) IS NULL OR l.planned_at <= CAST(:to_at AS timestamptz))",
    ]
    if route_id is not None:
        where.append(
            "(l.id = CAST(:route_id AS uuid) OR l.shipment_id = CAST(:route_id AS uuid) "
            "OR l.origin_id = CAST(:route_id AS uuid) OR l.target_id = CAST(:route_id AS uuid))"
        )
    if id is not None:
        params["leg_id"] = str(id)
        where.append("l.id = CAST(:leg_id AS uuid)")
    legs = (
        context.session.execute(
            text(
                f"""
            SELECT l.id, l.row_ver, l.shipment_id, s.ref_no, s.carrier, s.mode,
                   l.origin_id, l.target_id, os.code AS origin_code, ts.code AS target_code,
                   l.seq, l.planned_at, l.eta, l.actual_at
            FROM logi.leg l
            JOIN logi.shipment s ON s.tenant_id = l.tenant_id AND s.id = l.shipment_id
            JOIN logi.site os ON os.tenant_id = l.tenant_id AND os.id = l.origin_id
            JOIN logi.site ts ON ts.tenant_id = l.tenant_id AND ts.id = l.target_id
            WHERE {" AND ".join(where)}
            ORDER BY l.planned_at DESC, l.id
            """
            ),
            params,
        )
        .mappings()
        .all()
    )
    if id is not None and not legs:
        raise DomainError(404, "NOT_VISIBLE", "运段不存在或不可见", field="id")

    shipment_ids = sorted({str(row["shipment_id"]) for row in legs})
    cargo_lines: dict[str, list[UUID]] = {}
    if shipment_ids:
        cargo_rows = context.session.execute(
            text(
                """
                SELECT shipment_id, line_id FROM logi.cargo
                WHERE tenant_id = :tenant AND shipment_id = ANY(CAST(:ids AS uuid[]))
                  AND line_id IS NOT NULL
                """
            ),
            {"tenant": str(context.tenant_id), "ids": shipment_ids},
        ).all()
        for shipment_id, line_id in cargo_rows:
            cargo_lines.setdefault(str(shipment_id), []).append(line_id)

    impact_params: dict[str, Any] = {"tenant": str(context.tenant_id), "org": str(context.org_id)}
    impact_where = ["i.tenant_id = :tenant", "r.org_id = :org"]
    if snapshot is not None:
        impact_params["snapshot_id"] = str(snapshot["id"])
        impact_where.append("i.snapshot_id = CAST(:snapshot_id AS uuid)")
    impacts = (
        context.session.execute(
            text(
                f"""
            SELECT i.id, i.risk_id, i.line_id, i.snapshot_id, i.path_key,
                   i.qty, i.from_at, i.end_at, r.fingerprint, r.level, r.detected_at
            FROM risk.impact i
            JOIN risk.risk r ON r.tenant_id = i.tenant_id AND r.id = i.risk_id
            WHERE {" AND ".join(impact_where)}
            """
            ),
            impact_params,
        )
        .mappings()
        .all()
    )

    computed: list[dict[str, Any]] = []
    for leg_row in legs:
        leg = dict(leg_row)
        metrics = _arrival_metrics(leg, as_of)
        if metrics["arrival_at"] is None or not (metrics["delay_hours"] > threshold):
            continue
        interval_start = metrics["planned_at"]
        interval_end = metrics["arrival_at"]
        leg_id_text = str(leg["id"])
        shipment_id_text = str(leg["shipment_id"])
        route_key = f"{leg['origin_id']}:{leg['target_id']}"
        matched_impacts: list[dict[str, Any]] = []
        for impact in impacts:
            key = (impact["path_key"] or "").strip()
            key_match = (
                key in (leg_id_text, shipment_id_text, route_key)
                or leg_id_text in key
                or shipment_id_text in key
                or key == f"{leg['origin_code']}:{leg['target_code']}"
            )
            if not key_match:
                continue
            if _as_utc(impact["from_at"]) > interval_end or _as_utc(impact["end_at"]) < interval_start:
                continue
            matched_impacts.append(dict(impact))
        line_ids: set[UUID] = set(cargo_lines.get(shipment_id_text, []))
        for impact in matched_impacts:
            line_ids.add(impact["line_id"])
        matched_risks = {str(impact["risk_id"]): impact for impact in matched_impacts}
        ordered_risks = sorted(
            matched_risks.values(),
            key=lambda item: (-int(item["level"]), _as_utc(item["detected_at"]), str(item["risk_id"])),
        )
        if ordered_risks:
            primary = ordered_risks[0]
            cause = str(primary["fingerprint"])
            primary_risk_id = str(primary["risk_id"])
        else:
            cause = "未关联风险主因"
            primary_risk_id = None
        computed.append(
            {
                "leg": leg,
                "metrics": metrics,
                "route_key": route_key,
                "cause": cause,
                "primary_risk_id": primary_risk_id,
                "line_ids": sorted(line_ids, key=str),
            }
        )

    all_line_ids = sorted({line_id for entry in computed for line_id in entry["line_ids"]}, key=str)
    line_details: dict[str, dict[str, Any]] = {}
    if all_line_ids:
        line_rows = (
            context.session.execute(
                text(
                    """
                SELECT l.id, l.sales_id, s.order_no, s.customer, l.material_id,
                       l.due_at, l.qty, l.open_qty
                FROM plan.line l
                JOIN plan.sales s ON s.tenant_id = l.tenant_id AND s.id = l.sales_id
                WHERE l.tenant_id = :tenant AND s.org_id = :org
                  AND l.id = ANY(CAST(:ids AS uuid[]))
                ORDER BY s.order_no, l.seq, l.id
                """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "org": str(context.org_id),
                    "ids": [str(i) for i in all_line_ids],
                },
            )
            .mappings()
            .all()
        )
        for row in line_rows:
            line_details[str(row["id"])] = {
                "line_id": str(row["id"]),
                "order_no": row["order_no"],
                "sales_id": str(row["sales_id"]),
                "customer": row["customer"],
                "material_id": str(row["material_id"]),
                "due_at": _as_utc(row["due_at"]).isoformat(),
                "qty": _dec_text(_dec(row["qty"])),
                "open_qty": _dec_text(_dec(row["open_qty"])),
            }

    material_ids = sorted({details["material_id"] for details in line_details.values()})
    purchase_by_material: dict[str, list[dict[str, Any]]] = {}
    if material_ids:
        po_rows = (
            context.session.execute(
                text(
                    """
                SELECT p.id, p.doc_no, p.seq, p.source_id, src.material_id, p.uom,
                       p.qty, p.cancelled, p.due_at
                FROM buy.po p
                JOIN buy.source src ON src.tenant_id = p.tenant_id AND src.id = p.source_id
                WHERE p.tenant_id = :tenant AND p.org_id = :org
                  AND src.material_id = ANY(CAST(:materials AS uuid[]))
                ORDER BY p.due_at, p.doc_no, p.seq, p.id
                """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "org": str(context.org_id),
                    "materials": material_ids,
                },
            )
            .mappings()
            .all()
        )
        for row in po_rows:
            purchase_by_material.setdefault(str(row["material_id"]), []).append(
                {
                    "po_id": str(row["id"]),
                    "doc_no": row["doc_no"],
                    "seq": int(row["seq"]),
                    "source_id": str(row["source_id"]),
                    "material_id": str(row["material_id"]),
                    "uom": row["uom"],
                    "qty": _dec_text(_dec(row["qty"])),
                    "cancelled": _dec_text(_dec(row["cancelled"])),
                    "due_at": _as_utc(row["due_at"]).isoformat(),
                }
            )

    items: list[dict[str, Any]] = []
    for entry in computed:
        leg = entry["leg"]
        metrics = entry["metrics"]
        affected: list[dict[str, Any]] = []
        for line_id in entry["line_ids"]:
            details = line_details.get(str(line_id))
            if details is not None:
                affected.append(details)
            else:
                affected.append({"line_id": str(line_id)})
        row_purchase: list[dict[str, Any]] = []
        seen_po: set[str] = set()
        for details in affected:
            material_id = details.get("material_id")
            if not material_id:
                continue
            for po in purchase_by_material.get(material_id, []):
                if po["po_id"] not in seen_po:
                    seen_po.add(po["po_id"])
                    row_purchase.append(po)
        item: dict[str, Any] = {
            "id": str(leg["id"]),
            "row_ver": int(leg["row_ver"]),
            "leg_id": str(leg["id"]),
            "shipment_id": str(leg["shipment_id"]),
            "ref_no": leg["ref_no"],
            "carrier": leg["carrier"],
            "mode": leg["mode"],
            "origin_id": str(leg["origin_id"]),
            "target_id": str(leg["target_id"]),
            "origin_code": leg["origin_code"],
            "target_code": leg["target_code"],
            "route_key": entry["route_key"],
            "planned_at": metrics["planned_at"].isoformat(),
            "arrival_at": metrics["arrival_at"].isoformat(),
            "arrival_basis": metrics["arrival_basis"],
            "predicted": metrics["predicted"],
            "delay_hours": _dec_text(metrics["delay_hours"]),
            "deviation_hours": _dec_text(metrics["deviation_hours"]),
            "cause": entry["cause"],
            "line_ids": [str(line_id) for line_id in entry["line_ids"]],
            "affected_lines": affected,
            "purchase_lines": row_purchase,
        }
        if metrics["eta"] is not None:
            item["eta"] = metrics["eta"].isoformat()
        if metrics["actual_at"] is not None:
            item["actual_at"] = metrics["actual_at"].isoformat()
        if entry["primary_risk_id"] is not None:
            item["risk_id"] = entry["primary_risk_id"]
        digest_payload = {key: value for key, value in item.items() if key != "digest"}
        item["digest"] = digest("delay-row/v1", digest_payload)
        items.append(item)

    items.sort(
        key=lambda item: (
            -Decimal(item["delay_hours"]),
            item["planned_at"],
            item["id"],
        )
    )

    route_groups: dict[str, dict[str, Any]] = {}
    cause_groups: dict[str, dict[str, Any]] = {}
    affected_ids: set[str] = set()
    purchase_seen: dict[str, dict[str, Any]] = {}
    total_delay = Decimal(0)
    for item in items:
        delay_value = Decimal(item["delay_hours"])
        total_delay += delay_value
        rkey = item["route_key"]
        group = route_groups.setdefault(
            rkey,
            {
                "route_key": rkey,
                "origin_id": item["origin_id"],
                "target_id": item["target_id"],
                "origin_code": item["origin_code"],
                "target_code": item["target_code"],
                "shipments": set(),
                "leg_count": 0,
                "total": Decimal(0),
            },
        )
        group["shipments"].add(item["shipment_id"])
        group["leg_count"] += 1
        group["total"] += delay_value
        cause_entry = cause_groups.setdefault(
            item["cause"],
            {"cause": item["cause"], "leg_count": 0, "total": Decimal(0), "lines": set()},
        )
        cause_entry["leg_count"] += 1
        cause_entry["total"] += delay_value
        cause_entry["lines"].update(item["line_ids"])
        affected_ids.update(item["line_ids"])
        for po in item["purchase_lines"]:
            purchase_seen[po["po_id"]] = po

    route_clusters = [
        {
            "route_key": group["route_key"],
            "origin_id": group["origin_id"],
            "target_id": group["target_id"],
            "origin_code": group["origin_code"],
            "target_code": group["target_code"],
            "leg_count": group["leg_count"],
            "waybill_count": len(group["shipments"]),
            "total_delay_hours": _dec_text(group["total"]),
            "avg_delay_hours": _dec_text(group["total"] / Decimal(group["leg_count"])),
        }
        for group in sorted(route_groups.values(), key=lambda g: (-g["total"], g["route_key"]))
    ]
    cause_clusters = [
        {
            "cause": group["cause"],
            "leg_count": group["leg_count"],
            "total_delay_hours": _dec_text(group["total"]),
            "line_count": len(group["lines"]),
        }
        for group in sorted(cause_groups.values(), key=lambda g: (-g["total"], g["cause"]))
    ]
    summary = {
        "threshold_hours": _dec_text(threshold),
        "comparator": ">",
        "total_delays": len(items),
        "total_delay_hours": _dec_text(total_delay),
        "route_clusters": route_clusters,
        "cause_clusters": cause_clusters,
        "affected_lines": [
            line_details[line_id] for line_id in sorted(affected_ids) if line_id in line_details
        ],
        "purchase_lines": sorted(purchase_seen.values(), key=lambda p: (p["due_at"], p["doc_no"], p["seq"])),
        "note": "到达偏差按同一时区（UTC）计算：已到达取实际到达减锁定计划，未到达取 ETA 并标预测；阈值使用严格大于比较，恰好等于阈值不命中；同一延误运段按主因只统计一次；受影响订单行与采购行按当前授权组织范围列示",
    }

    offset = _decode_offset(cursor) if cursor else 0
    page_items = items[offset : offset + limit]
    response: dict[str, Any] = {
        "items": page_items,
        "summary": summary,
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


@router.post("/delays/correct", status_code=201)
def correct_delay_message(
    payload: DelayCorrectInput,
    context: Annotated[RequestContext, Depends(require_permission("delays.correct"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    key = validate_key(idempotency_key)
    if payload.occurred_at.tzinfo is None:
        raise DomainError(422, "RULE_FAILED", "发生时间必须包含时区", field="occurred_at")
    occurred_at = payload.occurred_at.astimezone(UTC)
    location = payload.location.strip()
    if not location:
        raise DomainError(400, "BAD_INPUT", "位置不能为空", field="location")

    def handler() -> tuple[int, dict[str, Any]]:
        evidence = context.session.execute(
            text(
                """
                SELECT id, org_id FROM gov.file_ref
                WHERE tenant_id = :tenant AND id = :id
                """
            ),
            {"tenant": str(context.tenant_id), "id": str(payload.evidence_id)},
        ).first()
        if evidence is None or evidence[1] != context.org_id:
            raise DomainError(422, "RULE_FAILED", "证据文件不存在或无权限", field="evidence_id")
        if not is_file_scanned(context.session, tenant_id=context.tenant_id, file_id=payload.evidence_id):
            raise DomainError(422, "RULE_FAILED", "证据文件尚未通过扫描", field="evidence_id")

        leg = (
            context.session.execute(
                text(
                    """
                SELECT l.id, l.row_ver, l.shipment_id, l.planned_at, l.eta, l.actual_at,
                       l.origin_id, l.target_id, ts.code AS target_code
                FROM logi.leg l
                JOIN logi.site os ON os.tenant_id = l.tenant_id AND os.id = l.origin_id
                JOIN logi.site ts ON ts.tenant_id = l.tenant_id AND ts.id = l.target_id
                WHERE l.tenant_id = :tenant AND l.id = :id
                  AND os.org_id = :org AND ts.org_id = :org
                FOR UPDATE OF l
                """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "id": str(payload.leg_id),
                    "org": str(context.org_id),
                },
            )
            .mappings()
            .first()
        )
        if leg is None:
            raise DomainError(404, "NOT_VISIBLE", "运段不存在或不可见", field="leg_id")

        existing = (
            context.session.execute(
                text(
                    """
                SELECT id, row_ver, location, occurred_at, received_at, zone
                FROM logi.milestone
                WHERE tenant_id = :tenant AND leg_id = :leg AND seq = :seq
                FOR UPDATE
                """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "leg": str(payload.leg_id),
                    "seq": payload.seq,
                },
            )
            .mappings()
            .first()
        )
        now = datetime.now(UTC)
        if existing is not None:
            milestone_id = existing["id"]
            written = context.session.execute(
                text(
                    """
                    UPDATE logi.milestone
                    SET location = :location, occurred_at = :occurred_at, received_at = :now,
                        zone = 'UTC', corrected_at = :now,
                        prev_location = :prev_location,
                        prev_occurred_at = :prev_occurred_at,
                        prev_received_at = :prev_received_at,
                        evidence_id = :evidence
                    WHERE tenant_id = :tenant AND id = :id
                    RETURNING row_ver
                    """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "id": str(milestone_id),
                    "location": location,
                    "occurred_at": occurred_at,
                    "now": now,
                    "prev_location": existing["location"],
                    "prev_occurred_at": existing["occurred_at"],
                    "prev_received_at": existing["received_at"],
                    "evidence": str(payload.evidence_id),
                },
            ).scalar_one()
            old_location = existing["location"]
            old_occurred = _as_utc(existing["occurred_at"])
        else:
            milestone_id = uuid4()
            written = context.session.execute(
                text(
                    """
                    INSERT INTO logi.milestone
                      (tenant_id, id, leg_id, seq, location, occurred_at, received_at,
                       zone, corrected_at, evidence_id)
                    VALUES (:tenant, :id, :leg, :seq, :location, :occurred_at, :now,
                            'UTC', :now, :evidence)
                    RETURNING row_ver
                    """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "id": str(milestone_id),
                    "leg": str(payload.leg_id),
                    "seq": payload.seq,
                    "location": location,
                    "occurred_at": occurred_at,
                    "now": now,
                    "evidence": str(payload.evidence_id),
                },
            ).scalar_one()
            old_location = None
            old_occurred = None

        target_code = (leg["target_code"] or "").strip().casefold()
        milestone_rows = context.session.execute(
            text(
                """
                SELECT location, occurred_at FROM logi.milestone
                WHERE tenant_id = :tenant AND leg_id = :leg
                ORDER BY occurred_at, seq
                """
            ),
            {"tenant": str(context.tenant_id), "leg": str(payload.leg_id)},
        ).all()
        arrival_times = [
            _as_utc(at)
            for loc, at in milestone_rows
            if (loc or "").strip().casefold() == target_code and target_code
        ]
        old_actual = _as_utc(leg["actual_at"]) if leg["actual_at"] is not None else None
        if arrival_times:
            new_actual = max(arrival_times)
        elif (
            existing is not None
            and (old_location or "").strip().casefold() == target_code
            and old_actual is not None
            and old_occurred is not None
            and old_actual == old_occurred
        ):
            new_actual = None
        else:
            new_actual = old_actual
        context.session.execute(
            text(
                """
                UPDATE logi.leg
                SET actual_at = :new_actual, prev_actual_at = :old_actual,
                    delay_corrected_at = :now
                WHERE tenant_id = :tenant AND id = :id
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "id": str(payload.leg_id),
                "new_actual": new_actual,
                "old_actual": old_actual,
                "now": now,
            },
        )
        old_metrics = _arrival_metrics(
            {"planned_at": leg["planned_at"], "eta": leg["eta"], "actual_at": leg["actual_at"]},
            as_of=now,
        )
        new_metrics = _arrival_metrics(
            {"planned_at": leg["planned_at"], "eta": leg["eta"], "actual_at": new_actual},
            as_of=now,
        )
        reason = (
            f"纠正晚到消息：运段 {leg['id']} 第{payload.seq}条里程碑 "
            f"位置 {old_location or '（无）'} → {location}，"
            f"发生时间 {old_occurred.isoformat() if old_occurred else '（无）'} → {occurred_at.isoformat()}；"
            f"实际到达 {old_actual.isoformat() if old_actual else '（无）'} → "
            f"{new_actual.isoformat() if new_actual else '（无）'}；"
            f"偏差 {_dec_text(old_metrics['delay_hours'])}h → {_dec_text(new_metrics['delay_hours'])}h；"
            f"证据 {payload.evidence_id}"
        )
        context.session.execute(
            text(
                """
                INSERT INTO gov.audit
                  (tenant_id, actor_id, object_key, operation, decision, reason, trace, digest)
                VALUES (:tenant, :actor, :object_key, 'delays.correct', 'allow', :reason, :trace, :digest)
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "actor": str(context.principal.person_id),
                "object_key": f"leg:{leg['id']}",
                "reason": reason,
                "trace": context.trace,
                "digest": digest(
                    "delays.correct/v1",
                    leg["id"],
                    payload.seq,
                    occurred_at.isoformat(),
                    location,
                    payload.evidence_id,
                    old_actual,
                    new_actual,
                ),
            },
        )
        body = {
            "id": str(milestone_id),
            "row_ver": int(written),
            "state": "corrected",
            "trace": context.trace,
        }
        return 201, body

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="delays.correct",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body
