"""物流运输 / 运输地图：实际轨迹、计划线路、定位断点与定位过期边界。

口径：
- 只返回起点与终点履约节点均属于当前授权组织的运段，防止跨组织节点泄露；
- 按快照截点 as_of 过滤里程碑：只使用 occurred_at <= as_of 的定位，不读取未来样本；
  最新定位按 occurred_at（其次 seq）倒序选取，迟到旧消息不回退当前位置与到达状态；
- 计划线路来自运段起点/终点节点坐标；实际轨迹来自里程碑位置解析到组织内节点坐标，
  未匹配到节点坐标的定位保留文本位置但不编造坐标；
- 定位断点（gap）：相邻有效定位序号跳号或时间间隔达到阈值（默认 4 小时）即形成
  无信号区间；截至数据时点的长时间无信号也单列；
- 定位过期（stale）：最新定位距 as_of 超过有效期（默认 2 小时）只返回最后定位及时间，
  stale=true 且不虚构当前位置；无任何有效定位时 position_state=no_position，仅显示计划线路；
- 已实际到达（actual_at <= as_of）的运段标记 arrived，不回退。
"""

from __future__ import annotations

import base64
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from sqlalchemy import text

from app.core.canonical import digest
from app.core.deps import RequestContext, require_permission
from app.core.errors import DomainError

router = APIRouter(tags=["物流运输"])
DEFAULT_LIMIT = 30
MAX_LIMIT = 100
STALE_MINUTES = 120
GAP_MINUTES = 240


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


def _coord(value: Decimal | None) -> float | None:
    return float(value) if value is not None else None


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
            raise DomainError(422, "RULE_FAILED", "快照未封存，不能用于运输地图", field="snapshot_id")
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


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


@router.get("/tracking")
def list_tracking(
    context: Annotated[RequestContext, Depends(require_permission("tracking.read"))],
    id: Annotated[UUID | None, Query()] = None,
    job_id: Annotated[UUID | None, Query()] = None,
    snapshot_id: Annotated[UUID | None, Query()] = None,
    cursor: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    from_at: Annotated[datetime | None, Query()] = None,
    to_at: Annotated[datetime | None, Query()] = None,
    carrier: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    route_id: Annotated[UUID | None, Query()] = None,
    shipment_id: Annotated[UUID | None, Query()] = None,
) -> dict[str, Any]:
    del job_id
    for name, moment in (("from_at", from_at), ("to_at", to_at)):
        if moment is not None and moment.tzinfo is None:
            raise DomainError(400, "BAD_INPUT", f"{name} 必须包含时区", field=name)
    if from_at is not None and to_at is not None and to_at <= from_at:
        raise DomainError(400, "BAD_INPUT", "时间上界必须晚于下界", field="to_at")
    snapshot = _resolve_snapshot(context, snapshot_id)
    as_of = _as_utc(snapshot["cutoff"]) if snapshot is not None else datetime.now(UTC)

    clauses = [
        "l.tenant_id = :tenant",
        "os.org_id = :org",
        "ts.org_id = :org",
    ]
    params: dict[str, Any] = {"tenant": str(context.tenant_id), "org": str(context.org_id)}
    if id is not None:
        clauses.append("(l.id = :id OR l.shipment_id = :id)")
        params["id"] = str(id)
    if shipment_id is not None:
        clauses.append("l.shipment_id = :shipment_id")
        params["shipment_id"] = str(shipment_id)
    if route_id is not None:
        clauses.append("(l.shipment_id = :route_id OR l.id = :route_id)")
        params["route_id"] = str(route_id)
    if carrier:
        clauses.append("s.carrier ILIKE :carrier")
        params["carrier"] = f"%{carrier}%"
    if from_at is not None:
        start = _as_utc(from_at)
        clauses.append("l.planned_at <= :window_end" if to_at is not None else "TRUE")
        if to_at is not None:
            params["window_end"] = _as_utc(to_at)
        clauses.append("(l.actual_at IS NULL OR l.actual_at >= :window_start)")
        clauses.append(
            "(l.actual_at IS NOT NULL OR l.planned_at >= :window_start "
            "OR l.eta IS NULL OR l.eta >= :window_start)"
        )
        params["window_start"] = start
    elif to_at is not None:
        clauses.append("l.planned_at <= :window_end")
        params["window_end"] = _as_utc(to_at)

    rows = (
        context.session.execute(
            text(
                """
                SELECT l.id AS leg_id, l.row_ver, l.shipment_id, l.seq AS leg_seq,
                       l.planned_at, l.eta, l.actual_at,
                       s.ref_no AS shipment_ref_no, s.mode, s.carrier,
                       os.id AS origin_id, os.code AS origin_code, os.kind AS origin_kind,
                       os.zone AS origin_zone, os.lat AS origin_lat, os.lon AS origin_lon,
                       ts.id AS target_id, ts.code AS target_code, ts.kind AS target_kind,
                       ts.zone AS target_zone, ts.lat AS target_lat, ts.lon AS target_lon
                FROM logi.leg l
                JOIN logi.shipment s ON s.tenant_id = l.tenant_id AND s.id = l.shipment_id
                JOIN logi.site os ON os.tenant_id = l.tenant_id AND os.id = l.origin_id
                JOIN logi.site ts ON ts.tenant_id = l.tenant_id AND ts.id = l.target_id
                WHERE """
                + " AND ".join(clauses)
                + " ORDER BY s.ref_no, l.seq, l.id"
            ),
            params,
        )
        .mappings()
        .all()
    )
    if id is not None and not rows:
        raise DomainError(404, "NOT_VISIBLE", "运输运段不存在或不可见", field="id")

    leg_ids = [row["leg_id"] for row in rows]
    shipment_counts: dict[UUID, int] = {}
    milestones_by_leg: dict[UUID, list[dict[str, Any]]] = {}
    if leg_ids:
        count_rows = context.session.execute(
            text(
                """
                SELECT l.shipment_id, count(*) AS leg_count
                FROM logi.leg l
                JOIN logi.site os ON os.tenant_id = l.tenant_id AND os.id = l.origin_id
                JOIN logi.site ts ON ts.tenant_id = l.tenant_id AND ts.id = l.target_id
                WHERE l.tenant_id = :tenant AND l.shipment_id = ANY(CAST(:ids AS uuid[]))
                  AND os.org_id = :org AND ts.org_id = :org
                GROUP BY l.shipment_id
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "org": str(context.org_id),
                "ids": [str(row["shipment_id"]) for row in rows],
            },
        ).all()
        shipment_counts = {shipment: int(count) for shipment, count in count_rows}
        milestone_rows = (
            context.session.execute(
                text(
                    """
                    SELECT id, leg_id, seq, location, occurred_at, received_at, zone
                    FROM logi.milestone
                    WHERE tenant_id = :tenant AND leg_id = ANY(CAST(:ids AS uuid[]))
                      AND occurred_at <= :as_of
                    ORDER BY leg_id, seq, occurred_at, id
                    """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "ids": [str(leg_id) for leg_id in leg_ids],
                    "as_of": as_of,
                },
            )
            .mappings()
            .all()
        )
        for milestone in milestone_rows:
            milestones_by_leg.setdefault(milestone["leg_id"], []).append(dict(milestone))

    site_rows = (
        context.session.execute(
            text(
                """
                SELECT id, code, kind, zone, lat, lon FROM logi.site
                WHERE tenant_id = :tenant AND org_id = :org
                ORDER BY code, id
                """
            ),
            {"tenant": str(context.tenant_id), "org": str(context.org_id)},
        )
        .mappings()
        .all()
    )
    site_by_code: dict[str, dict[str, Any]] = {}
    sites_brief: list[dict[str, Any]] = []
    for site in site_rows:
        entry: dict[str, Any] = {
            "id": str(site["id"]),
            "code": site["code"],
            "kind": site["kind"],
            "zone": site["zone"],
        }
        lat = _coord(site["lat"])
        lon = _coord(site["lon"])
        if lat is not None and lon is not None:
            entry["lat"] = lat
            entry["lon"] = lon
        sites_brief.append(entry)
        site_by_code[site["code"]] = entry

    computed: list[dict[str, Any]] = []
    for row in rows:
        leg_id = row["leg_id"]
        raw_milestones = milestones_by_leg.get(leg_id, [])
        # 事件时间排序；最新定位按 (occurred_at, seq) 取最大，迟到旧消息不回退
        ordered = sorted(
            raw_milestones,
            key=lambda item: (_as_utc(item["occurred_at"]), int(item["seq"]), str(item["id"])),
        )
        milestones: list[dict[str, Any]] = []
        for milestone in ordered:
            site = site_by_code.get(milestone["location"])
            entry: dict[str, Any] = {
                "id": str(milestone["id"]),
                "seq": int(milestone["seq"]),
                "location": milestone["location"],
                "occurred_at": _as_utc(milestone["occurred_at"]).isoformat(),
                "received_at": _as_utc(milestone["received_at"]).isoformat(),
                "zone": milestone["zone"],
            }
            if site is not None:
                entry["site_code"] = site["code"]
                if "lat" in site and "lon" in site:
                    entry["lat"] = site["lat"]
                    entry["lon"] = site["lon"]
            milestones.append(entry)

        gaps: list[dict[str, Any]] = []
        for previous, current in zip(milestones, milestones[1:], strict=False):
            prev_time = datetime.fromisoformat(previous["occurred_at"])
            cur_time = datetime.fromisoformat(current["occurred_at"])
            minute_gap = int((cur_time - prev_time).total_seconds() // 60)
            seq_jump = int(current["seq"]) > int(previous["seq"]) + 1
            time_gap = minute_gap >= GAP_MINUTES
            if not seq_jump and not time_gap:
                continue
            reasons: list[str] = []
            if seq_jump:
                missing = int(current["seq"]) - int(previous["seq"]) - 1
                reasons.append(f"序号断点：seq {previous['seq']}→{current['seq']}，缺失 {missing} 条")
            if time_gap:
                reasons.append(f"无信号间断 {minute_gap} 分钟")
            gap_entry: dict[str, Any] = {
                "from_at": previous["occurred_at"],
                "to_at": current["occurred_at"],
                "reason": "；".join(reasons),
            }
            if "lat" in previous and "lon" in previous:
                gap_entry["from_lat"] = previous["lat"]
                gap_entry["from_lon"] = previous["lon"]
            if "lat" in current and "lon" in current:
                gap_entry["to_lat"] = current["lat"]
                gap_entry["to_lon"] = current["lon"]
            gaps.append(gap_entry)

        latest = milestones[-1] if milestones else None
        planned_at = _as_utc(row["planned_at"])
        eta = _as_utc(row["eta"]) if row["eta"] is not None else None
        actual_at = _as_utc(row["actual_at"]) if row["actual_at"] is not None else None
        arrived = actual_at is not None and actual_at <= as_of

        location: str | None = None
        observed_at: datetime | None = None
        current_lat: float | None = None
        current_lon: float | None = None
        if arrived:
            position_state = "arrived"
            stale = False
            if latest is not None:
                location = latest["location"]
                observed_at = datetime.fromisoformat(latest["occurred_at"])
                current_lat = latest.get("lat")
                current_lon = latest.get("lon")
            else:
                location = row["target_code"]
                observed_at = actual_at
                if row["target_lat"] is not None and row["target_lon"] is not None:
                    current_lat = _coord(row["target_lat"])
                    current_lon = _coord(row["target_lon"])
            freshness_note = "已实际到达；到达状态不回退，保留实际到达时间与最后定位历史"
        elif latest is None:
            position_state = "no_position"
            stale = False
            freshness_note = "无任何有效定位：仅显示计划线路，不虚构当前位置"
        else:
            observed_at = datetime.fromisoformat(latest["occurred_at"])
            location = latest["location"]
            current_lat = latest.get("lat")
            current_lon = latest.get("lon")
            silence = as_of - observed_at
            if silence > timedelta(minutes=STALE_MINUTES):
                position_state = "stale"
                stale = True
                minutes = int(silence.total_seconds() // 60)
                freshness_note = (
                    f"定位源断开超过有效期（{STALE_MINUTES} 分钟，已断开 {minutes} 分钟），"
                    f"仅显示最后定位 {location} 及时间 {observed_at.isoformat()}，不虚构当前位置"
                )
            else:
                position_state = "live"
                stale = False
                freshness_note = "定位有效（距数据时点在有效期内）"

        if latest is not None and position_state in ("live", "stale"):
            silent_minutes = int((as_of - datetime.fromisoformat(latest["occurred_at"])).total_seconds() // 60)
            if silent_minutes >= GAP_MINUTES:
                gaps.append(
                    {
                        "from_at": latest["occurred_at"],
                        "to_at": as_of.isoformat(),
                        "reason": f"截至数据时点已无信号间断 {silent_minutes} 分钟",
                        **(
                            {"from_lat": latest["lat"], "from_lon": latest["lon"]}
                            if "lat" in latest and "lon" in latest
                            else {}
                        ),
                    }
                )

        planned_trajectory: list[dict[str, Any]] = []
        origin_point: dict[str, Any] = {
            "label": row["origin_code"],
            "site_id": str(row["origin_id"]),
            "site_code": row["origin_code"],
            "at": planned_at.isoformat(),
        }
        if row["origin_lat"] is not None and row["origin_lon"] is not None:
            origin_point["lat"] = _coord(row["origin_lat"])
            origin_point["lon"] = _coord(row["origin_lon"])
        target_point: dict[str, Any] = {
            "label": row["target_code"],
            "site_id": str(row["target_id"]),
            "site_code": row["target_code"],
            "at": (eta or actual_at or planned_at).isoformat(),
        }
        if row["target_lat"] is not None and row["target_lon"] is not None:
            target_point["lat"] = _coord(row["target_lat"])
            target_point["lon"] = _coord(row["target_lon"])
        planned_trajectory.extend([origin_point, target_point])

        actual_trajectory: list[dict[str, Any]] = []
        for milestone in milestones:
            point: dict[str, Any] = {
                "label": milestone["location"],
                "at": milestone["occurred_at"],
                "seq": milestone["seq"],
            }
            if "site_code" in milestone:
                point["site_code"] = milestone["site_code"]
            if "lat" in milestone and "lon" in milestone:
                point["lat"] = milestone["lat"]
                point["lon"] = milestone["lon"]
            actual_trajectory.append(point)

        item: dict[str, Any] = {
            "id": str(leg_id),
            "row_ver": int(row["row_ver"]),
            "leg_id": str(leg_id),
            "shipment_id": str(row["shipment_id"]),
            "shipment_ref_no": row["shipment_ref_no"],
            "mode": row["mode"],
            "carrier": row["carrier"],
            "leg_seq": int(row["leg_seq"]),
            "shipment_leg_count": shipment_counts.get(row["shipment_id"], 1),
            "origin_id": str(row["origin_id"]),
            "origin_code": row["origin_code"],
            "origin_kind": row["origin_kind"],
            "origin_zone": row["origin_zone"],
            "target_id": str(row["target_id"]),
            "target_code": row["target_code"],
            "target_kind": row["target_kind"],
            "target_zone": row["target_zone"],
            "planned_at": planned_at.isoformat(),
            "position_state": position_state,
            "stale": stale,
            "gap": bool(gaps),
            "freshness_note": freshness_note,
            "milestones": milestones,
            "gaps": gaps,
            "planned_trajectory": planned_trajectory,
            "actual_trajectory": actual_trajectory,
            "digest": "",
        }
        if row["origin_lat"] is not None and row["origin_lon"] is not None:
            item["origin_lat"] = _coord(row["origin_lat"])
            item["origin_lon"] = _coord(row["origin_lon"])
        if row["target_lat"] is not None and row["target_lon"] is not None:
            item["target_lat"] = _coord(row["target_lat"])
            item["target_lon"] = _coord(row["target_lon"])
        if eta is not None:
            item["eta"] = eta.isoformat()
        if actual_at is not None:
            item["actual_at"] = actual_at.isoformat()
        if location is not None:
            item["location"] = location
        if observed_at is not None:
            item["observed_at"] = observed_at.isoformat()
        if current_lat is not None and current_lon is not None:
            item["current_lat"] = current_lat
            item["current_lon"] = current_lon
        digest_payload = {key: value for key, value in item.items() if key != "digest"}
        item["digest"] = digest("tracking-row/v1", digest_payload)
        computed.append(item)

    summary = {
        "leg_count": len(computed),
        "in_transit_count": sum(1 for item in computed if item["position_state"] != "arrived"),
        "arrived_count": sum(1 for item in computed if item["position_state"] == "arrived"),
        "live_count": sum(1 for item in computed if item["position_state"] == "live"),
        "stale_count": sum(1 for item in computed if item["stale"]),
        "no_position_count": sum(1 for item in computed if item["position_state"] == "no_position"),
        "gap_count": sum(1 for item in computed if item["gap"]),
    }

    visible_shipments: dict[str, dict[str, Any]] = {}
    for item in computed:
        visible_shipments.setdefault(
            item["shipment_id"],
            {
                "id": item["shipment_id"],
                "ref_no": item["shipment_ref_no"],
                "mode": item["mode"],
                "carrier": item["carrier"],
            },
        )
    shipments_brief = sorted(visible_shipments.values(), key=lambda entry: entry["ref_no"])

    offset = _decode_offset(cursor) if cursor else 0
    page_items = computed[offset : offset + limit]
    response: dict[str, Any] = {
        "items": page_items,
        "summary": summary,
        "shipments": shipments_brief,
        "sites": sites_brief,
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
