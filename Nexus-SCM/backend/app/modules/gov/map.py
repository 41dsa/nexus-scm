"""供应链控制塔 / 全球地图：授权节点、线路聚合、风险过滤、定位过期与节点导入。"""

from __future__ import annotations

import base64
import csv
import io
import math
import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Any
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, Header, Query
from pydantic import BaseModel, ConfigDict
from sqlalchemy import text

from app.core.canonical import digest
from app.core.deps import RequestContext, require_permission
from app.core.errors import DomainError
from app.core.idempotency import execute_idempotent, validate_key
from app.core.jobs import JobResult, create_job, finish_job, start_job
from app.core.storage import LocalObjectStore, compute_checksum

router = APIRouter(tags=["供应链控制塔"])
DEFAULT_LIMIT = 30
MAX_LIMIT = 100
STALE_MINUTES = 120
COORD_PATTERN = re.compile(r"^-?(0|[1-9][0-9]{0,15})(\.[0-9]{1,6})?$")
NODE_FIELDS: dict[str, tuple[str, ...]] = {
    "code": ("节点编码", "编码", "code"),
    "kind": ("节点类型", "类型", "kind"),
    "zone": ("时区", "zone"),
    "calendar": ("日历", "calendar"),
    "lat": ("纬度", "lat"),
    "lon": ("经度", "lon"),
}


class MapImportInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    file_id: UUID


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


def _num_text(value: Decimal | None) -> str | None:
    if value is None:
        return None
    if value == 0:
        return "0"
    result = format(value.normalize(), "f")
    if "." in result:
        result = result.rstrip("0").rstrip(".")
    return result


def _region_of(lat: Decimal | None, lon: Decimal | None) -> str | None:
    if lat is None or lon is None:
        return None
    lat_f, lon_f = float(lat), float(lon)
    if 73 <= lon_f <= 136 and 18 <= lat_f <= 54:
        if lat_f >= 40:
            return "华北" if lon_f >= 110 else "西北"
        if lat_f >= 28:
            if lon_f >= 118:
                return "华东"
            if lon_f >= 105:
                return "华中"
            return "西南"
        return "华南" if lon_f >= 100 else "西南"
    return "海外"


def _resolve_snapshot(context: RequestContext, snapshot_id: UUID | None) -> dict[str, Any] | None:
    if snapshot_id is not None:
        row = context.session.execute(
            text("SELECT id, org_id, cutoff, state FROM gov.snapshot WHERE tenant_id = :tenant AND id = :id"),
            {"tenant": str(context.tenant_id), "id": str(snapshot_id)},
        ).first()
        if row is None or row[1] != context.org_id:
            raise DomainError(404, "NOT_VISIBLE", "快照不存在或不可见", field="snapshot_id")
        if row[3] != "sealed":
            raise DomainError(422, "RULE_FAILED", "快照未封存，不能用于全球地图", field="snapshot_id")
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
    return {"id": row[0], "cutoff": row[1]} if row else None


def _audit_allow(
    context: RequestContext, *, operation: str, object_key: str, reason: str, digest_value: str
) -> None:
    context.session.execute(
        text(
            """
            INSERT INTO gov.audit
              (tenant_id, actor_id, object_key, operation, decision, reason, trace, digest)
            VALUES (:tenant, :actor, :object_key, :operation, 'allow', :reason, :trace, :digest)
            """
        ),
        {
            "tenant": str(context.tenant_id),
            "actor": str(context.principal.person_id),
            "object_key": object_key,
            "operation": operation,
            "reason": reason,
            "trace": context.trace,
            "digest": digest_value,
        },
    )


@router.get("/map")
def get_map(
    context: Annotated[RequestContext, Depends(require_permission("map.read"))],
    id: Annotated[UUID | None, Query()] = None,
    job_id: Annotated[UUID | None, Query()] = None,
    snapshot_id: Annotated[UUID | None, Query()] = None,
    cursor: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    from_at: Annotated[datetime | None, Query()] = None,
    to_at: Annotated[datetime | None, Query()] = None,
    level: Annotated[int | None, Query(ge=1)] = None,
    region: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    zoom: Annotated[int | None, Query(ge=0)] = None,
) -> dict[str, Any]:
    del job_id
    for name, moment in (("from_at", from_at), ("to_at", to_at)):
        if moment is not None and moment.tzinfo is None:
            raise DomainError(400, "BAD_INPUT", f"{name} 必须包含时区", field=name)
    if from_at is not None and to_at is not None and to_at <= from_at:
        raise DomainError(400, "BAD_INPUT", "时间上界必须晚于下界", field="to_at")
    snapshot = _resolve_snapshot(context, snapshot_id)
    as_of = snapshot["cutoff"] if snapshot else datetime.now(UTC)
    if as_of.tzinfo is None:
        as_of = as_of.replace(tzinfo=UTC)
    site_rows = (
        context.session.execute(
            text(
                """
            SELECT id, row_ver, code, kind, zone, calendar, lat, lon
            FROM logi.site WHERE tenant_id = :tenant AND org_id = :org
            ORDER BY code, id
            """
            ),
            {"tenant": str(context.tenant_id), "org": str(context.org_id)},
        )
        .mappings()
        .all()
    )
    if id is not None and all(row["id"] != id for row in site_rows):
        raise DomainError(404, "NOT_VISIBLE", "节点不存在或不可见", field="id")
    risk_rows = (
        context.session.execute(
            text(
                """
            SELECT id, fingerprint, level FROM risk.risk
            WHERE tenant_id = :tenant AND org_id = :org AND state <> 'closed'
            ORDER BY level DESC, id
            """
            ),
            {"tenant": str(context.tenant_id), "org": str(context.org_id)},
        )
        .mappings()
        .all()
    )
    node_risk: dict[UUID, list[dict[str, Any]]] = {}
    node_levels: dict[UUID, int] = {}
    for site in site_rows:
        code_upper = str(site["code"]).upper()
        matched = [
            {"fingerprint": r["fingerprint"], "level": int(r["level"])}
            for r in risk_rows
            if code_upper in str(r["fingerprint"]).upper()
        ]
        node_risk[site["id"]] = matched
        node_levels[site["id"]] = max((m["level"] for m in matched), default=1)
    leg_rows = (
        context.session.execute(
            text(
                """
            SELECT l.id AS leg_id, l.shipment_id, l.planned_at, l.eta, l.actual_at,
                   s.ref_no, s.carrier, s.mode,
                   os.id AS origin_id, os.code AS origin_code, os.kind AS origin_kind,
                   os.lat AS origin_lat, os.lon AS origin_lon,
                   ts.id AS target_id, ts.code AS target_code, ts.kind AS target_kind,
                   ts.lat AS target_lat, ts.lon AS target_lon
            FROM logi.leg l
            JOIN logi.shipment s ON s.tenant_id = l.tenant_id AND s.id = l.shipment_id
            JOIN logi.site os ON os.tenant_id = l.tenant_id AND os.id = l.origin_id
            JOIN logi.site ts ON ts.tenant_id = l.tenant_id AND ts.id = l.target_id
            WHERE l.tenant_id = :tenant AND os.org_id = :org AND ts.org_id = :org
            ORDER BY s.ref_no, l.seq, l.id
            """
            ),
            {"tenant": str(context.tenant_id), "org": str(context.org_id)},
        )
        .mappings()
        .all()
    )
    latest_milestones: dict[UUID, dict[str, Any]] = {}
    if leg_rows:
        m_rows = (
            context.session.execute(
                text(
                    """
                SELECT leg_id, seq, location, occurred_at FROM logi.milestone
                WHERE tenant_id = :tenant AND leg_id = ANY(CAST(:ids AS uuid[]))
                  AND occurred_at <= :as_of
                ORDER BY leg_id, occurred_at, seq
                """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "ids": [str(r["leg_id"]) for r in leg_rows],
                    "as_of": as_of,
                },
            )
            .mappings()
            .all()
        )
        for m in m_rows:
            latest_milestones[m["leg_id"]] = dict(m)
    route_map: dict[str, dict[str, Any]] = {}
    for leg in leg_rows:
        route_level = max(node_levels.get(leg["origin_id"], 1), node_levels.get(leg["target_id"], 1), 1)
        origin_region = _region_of(leg["origin_lat"], leg["origin_lon"])
        target_region = _region_of(leg["target_lat"], leg["target_lon"])
        if level is not None and route_level != level:
            continue
        if region and origin_region != region and target_region != region:
            continue
        latest = latest_milestones.get(leg["leg_id"])
        planned_at = leg["planned_at"].astimezone(UTC)
        eta = leg["eta"].astimezone(UTC) if leg["eta"] else None
        actual_at = leg["actual_at"].astimezone(UTC) if leg["actual_at"] else None
        arrived = actual_at is not None and actual_at <= as_of
        if latest is not None:
            last_location = latest["location"]
            last_collected_at = latest["occurred_at"].astimezone(UTC)
            source = "milestone"
            stale = False if arrived else (as_of - last_collected_at) > timedelta(minutes=STALE_MINUTES)
        elif actual_at is not None and actual_at <= as_of:
            last_location = leg["target_code"]
            last_collected_at = actual_at
            source = "actual_arrival"
            stale = False
        else:
            last_location = leg["origin_code"]
            last_collected_at = planned_at
            source = "plan"
            stale = (as_of - last_collected_at) > timedelta(minutes=STALE_MINUTES)
        if from_at is not None and last_collected_at < from_at:
            continue
        if to_at is not None and last_collected_at > to_at:
            continue
        rk = f"{leg['origin_id']}:{leg['target_id']}"
        bucket = route_map.setdefault(
            rk,
            {
                "route_key": rk,
                "origin_id": str(leg["origin_id"]),
                "origin_code": leg["origin_code"],
                "origin_kind": leg["origin_kind"],
                "origin_region": origin_region,
                "target_id": str(leg["target_id"]),
                "target_code": leg["target_code"],
                "target_kind": leg["target_kind"],
                "target_region": target_region,
                "level": route_level,
                "waybills": [],
            },
        )
        if leg["origin_lat"] is not None and leg["origin_lon"] is not None:
            bucket.setdefault("origin_lat", _num_text(leg["origin_lat"]))
            bucket.setdefault("origin_lon", _num_text(leg["origin_lon"]))
        if leg["target_lat"] is not None and leg["target_lon"] is not None:
            bucket.setdefault("target_lat", _num_text(leg["target_lat"]))
            bucket.setdefault("target_lon", _num_text(leg["target_lon"]))
        waybill: dict[str, Any] = {
            "shipment_id": str(leg["shipment_id"]),
            "ref_no": leg["ref_no"],
            "carrier": leg["carrier"],
            "mode": leg["mode"],
            "leg_id": str(leg["leg_id"]),
            "planned_at": planned_at.isoformat(),
            "status": "arrived" if arrived else "in_transit",
            "position_source": source,
            "last_location": last_location,
            "last_collected_at": last_collected_at.isoformat(),
            "stale": bool(stale),
        }
        if eta:
            waybill["eta"] = eta.isoformat()
        if actual_at:
            waybill["actual_at"] = actual_at.isoformat()
        bucket["waybills"].append(waybill)
    routes = []
    for bucket in sorted(route_map.values(), key=lambda x: x["route_key"]):
        wb = bucket["waybills"]
        bucket["waybill_count"] = len(wb)
        bucket["in_transit_count"] = sum(1 for w in wb if w["status"] == "in_transit")
        bucket["stale_count"] = sum(1 for w in wb if w["stale"])
        routes.append(bucket)
    node_stats: dict[UUID, dict[str, Any]] = {
        s["id"]: {"leg_count": 0, "active_leg_count": 0, "waybill_count": 0, "route_keys": set()}
        for s in site_rows
    }
    for route in routes:
        ids = (UUID(route["origin_id"]), UUID(route["target_id"]))
        for w in route["waybills"]:
            for nid in ids:
                st = node_stats[nid]
                st["leg_count"] += 1
                st["waybill_count"] += 1
                if w["status"] == "in_transit":
                    st["active_leg_count"] += 1
                st["route_keys"].add(route["route_key"])
    items: list[dict[str, Any]] = []
    unlocated: list[dict[str, Any]] = []
    all_regions: set[str] = set()
    for site in site_rows:
        lat, lon = site["lat"], site["lon"]
        located = lat is not None and lon is not None
        region_value = _region_of(lat, lon)
        if region_value:
            all_regions.add(region_value)
        nlevel = node_levels[site["id"]]
        if level is not None and nlevel != level:
            continue
        if region and located and region_value != region:
            continue
        if id is not None and site["id"] != id:
            continue
        st = node_stats[site["id"]]
        matched = node_risk[site["id"]]
        item: dict[str, Any] = {
            "id": str(site["id"]),
            "row_ver": int(site["row_ver"]),
            "site_id": str(site["id"]),
            "code": site["code"],
            "kind": site["kind"],
            "zone": site["zone"],
            "calendar": site["calendar"],
            "region": region_value,
            "level": nlevel,
            "located": located,
            "leg_count": st["leg_count"],
            "active_leg_count": st["active_leg_count"],
            "waybill_count": st["waybill_count"],
            "risk_count": len(matched),
            "risk_fingerprints": [m["fingerprint"] for m in matched[:20]],
            "route_count": len(st["route_keys"]),
            "digest": "",
        }
        if located:
            item["lat"] = _num_text(lat)
            item["lon"] = _num_text(lon)
        item["digest"] = digest("map-row/v1", {k: v for k, v in item.items() if k != "digest"})
        items.append(item)
        if not located:
            unlocated.append(
                {
                    "site_id": str(site["id"]),
                    "code": site["code"],
                    "kind": site["kind"],
                    "zone": site["zone"],
                    "level": nlevel,
                    "reason": "坐标缺失，转入未定位列表；仍计入授权范围汇总",
                    "risk_count": len(matched),
                }
            )
    zoom_value = 4 if zoom is None else zoom
    cell = max(0.01, 5.0 / (2 ** min(max(zoom_value, 0), 10)))
    cluster_map: dict[tuple[int, int], list[dict[str, Any]]] = {}
    for item in items:
        if not item["located"]:
            continue
        key = (math.floor(float(Decimal(item["lat"])) / cell), math.floor(float(Decimal(item["lon"])) / cell))
        cluster_map.setdefault(key, []).append(item)
    clusters = []
    for (lat_cell, lon_cell), members in sorted(cluster_map.items()):
        lat_avg = sum(Decimal(m["lat"]) for m in members) / Decimal(len(members))
        lon_avg = sum(Decimal(m["lon"]) for m in members) / Decimal(len(members))
        clusters.append(
            {
                "cluster_id": f"{lat_cell}:{lon_cell}",
                "lat": _num_text(lat_avg.quantize(Decimal("0.000001"))),
                "lon": _num_text(lon_avg.quantize(Decimal("0.000001"))),
                "node_count": len(members),
                "members": [
                    {
                        "site_id": m["site_id"],
                        "code": m["code"],
                        "kind": m["kind"],
                        "level": m["level"],
                        "leg_count": m["leg_count"],
                        "waybill_count": m["waybill_count"],
                        "risk_count": m["risk_count"],
                    }
                    for m in sorted(members, key=lambda x: x["code"])
                ],
            }
        )
    located_items = [i for i in items if i["located"]]
    region_counter: dict[str, int] = {}
    for item in located_items:
        if item["region"]:
            region_counter[item["region"]] = region_counter.get(item["region"], 0) + 1
    if unlocated:
        region_counter["未定位"] = len(unlocated)
    summary = {
        "node_count": len(items),
        "located_count": len(located_items),
        "unlocated_count": len(unlocated),
        "route_count": len(routes),
        "waybill_count": sum(r["waybill_count"] for r in routes),
        "in_transit_count": sum(r["in_transit_count"] for r in routes),
        "stale_count": sum(r["stale_count"] for r in routes),
        "region_counts": [
            {"region": name, "node_count": count} for name, count in sorted(region_counter.items())
        ],
        "note": "坐标缺失节点转入未定位列表，仍计入授权范围汇总；点位、线路与列表共用等级/地域/时间条件；低缩放聚合点展开列出各节点身份与独立计数；过期定位显示末次位置及采集时间，不虚构当前位置",
    }
    file_rows = (
        context.session.execute(
            text(
                """
            SELECT id, classification, digest, created_at FROM gov.file_ref
            WHERE tenant_id = :tenant AND org_id = :org
            ORDER BY created_at DESC, id DESC LIMIT 200
            """
            ),
            {"tenant": str(context.tenant_id), "org": str(context.org_id)},
        )
        .mappings()
        .all()
    )
    offset = _decode_offset(cursor) if cursor else 0
    page_items = items[offset : offset + limit]
    response: dict[str, Any] = {
        "items": page_items,
        "routes": routes,
        "clusters": clusters,
        "unlocated": unlocated,
        "summary": summary,
        "regions": sorted(all_regions),
        "files": [
            {
                "id": str(r["id"]),
                "classification": r["classification"],
                "digest": r["digest"],
                "created_at": r["created_at"].isoformat(),
            }
            for r in file_rows
        ],
        "trace": context.trace,
        "as_of": as_of.isoformat(),
        "stale": False,
        "redacted": [],
    }
    if snapshot:
        response["snapshot_id"] = str(snapshot["id"])
    if offset + limit < len(items):
        response["next_cursor"] = _encode_offset(offset + limit)
    return response


def _parse_node_file(data: bytes) -> list[dict[str, Any]]:
    try:
        text_value = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise DomainError(422, "RULE_FAILED", "节点文件必须为 UTF-8 编码 CSV", field="file_id") from exc
    rows = list(csv.reader(io.StringIO(text_value)))
    cleaned = [[c.strip() for c in row] for row in rows if any(c.strip() for c in row)]
    if len(cleaned) < 2:
        raise DomainError(422, "RULE_FAILED", "节点文件为空或缺少数据行", field="file_id")
    header = [re.sub(r"\s+", "", c).lower() for c in cleaned[0]]
    indexes: dict[str, int] = {}
    for field_name, aliases in NODE_FIELDS.items():
        for alias in aliases:
            if re.sub(r"\s+", "", alias).lower() in header:
                indexes[field_name] = header.index(re.sub(r"\s+", "", alias).lower())
                break
    missing = [n for n in ("code", "kind", "zone", "calendar") if n not in indexes]
    if missing:
        raise DomainError(422, "RULE_FAILED", f"节点模板缺少必填列：{'、'.join(missing)}", field="file_id")
    parsed: list[dict[str, Any]] = []
    errors: list[str] = []
    seen_codes: set[str] = set()
    for row_no, cells in enumerate(cleaned[1:], start=1):

        def cell(name: str, row_cells: list[str] = cells) -> str:
            idx = indexes.get(name)
            return row_cells[idx].strip() if idx is not None and idx < len(row_cells) else ""

        code, kind, zone, calendar = cell("code"), cell("kind"), cell("zone"), cell("calendar")
        lat_text, lon_text = cell("lat"), cell("lon")
        if not code:
            errors.append(f"第 {row_no} 行缺少节点编码")
        if not kind:
            errors.append(f"第 {row_no} 行缺少节点类型")
        if not zone:
            errors.append(f"第 {row_no} 行缺少时区")
        else:
            try:
                ZoneInfo(zone)
            except (ZoneInfoNotFoundError, ValueError):
                errors.append(f"第 {row_no} 行时区无效：{zone}")
        if not calendar:
            errors.append(f"第 {row_no} 行缺少日历")
        if code:
            if code in seen_codes:
                errors.append(f"第 {row_no} 行节点编码重复：{code}")
            seen_codes.add(code)
        lat = lon = None
        if bool(lat_text) != bool(lon_text):
            errors.append(f"第 {row_no} 行坐标必须成对提供（纬度与经度同时为空或同时填写）")
        if lat_text and lon_text:
            if not COORD_PATTERN.match(lat_text):
                errors.append(f"第 {row_no} 行纬度格式无效")
            else:
                lat = Decimal(lat_text)
                if not (Decimal(-90) <= lat <= Decimal(90)):
                    errors.append(f"第 {row_no} 行纬度超出范围 -90~90")
            if not COORD_PATTERN.match(lon_text):
                errors.append(f"第 {row_no} 行经度格式无效")
            else:
                lon = Decimal(lon_text)
                if not (Decimal(-180) <= lon <= Decimal(180)):
                    errors.append(f"第 {row_no} 行经度超出范围 -180~180")
        parsed.append(
            {
                "row_no": row_no,
                "code": code,
                "kind": kind,
                "zone": zone,
                "calendar": calendar,
                "lat": lat,
                "lon": lon,
            }
        )
    if errors:
        raise DomainError(422, "RULE_FAILED", f"节点导入校验失败：{'；'.join(errors[:5])}", field="file_id")
    return parsed


@router.post("/map/import-nodes", status_code=202)
def import_nodes(
    payload: MapImportInput,
    context: Annotated[RequestContext, Depends(require_permission("map.import-nodes"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        file_row = (
            context.session.execute(
                text("SELECT id, org_id, digest FROM gov.file_ref WHERE tenant_id = :tenant AND id = :id"),
                {"tenant": str(context.tenant_id), "id": str(payload.file_id)},
            )
            .mappings()
            .first()
        )
        if file_row is None or file_row["org_id"] != context.org_id:
            raise DomainError(404, "NOT_VISIBLE", "节点文件不存在或不可见", field="file_id")
        data = LocalObjectStore().get_bytes(payload.file_id)
        if data is None:
            raise DomainError(404, "NOT_VISIBLE", "节点文件内容不存在或不可见", field="file_id")
        if compute_checksum(data) != file_row["digest"]:
            raise DomainError(422, "RULE_FAILED", "节点文件摘要与登记不一致，拒绝导入", field="file_id")
        rows = _parse_node_file(data)
        ids: list[UUID] = []
        inserted = updated = 0
        for row in rows:
            existing = context.session.execute(
                text("SELECT id FROM logi.site WHERE tenant_id = :tenant AND org_id = :org AND code = :code"),
                {"tenant": str(context.tenant_id), "org": str(context.org_id), "code": row["code"]},
            ).first()
            if existing:
                context.session.execute(
                    text(
                        """
                        UPDATE logi.site SET kind = :kind, zone = :zone, calendar = :calendar,
                            lat = :lat, lon = :lon
                        WHERE tenant_id = :tenant AND id = :id
                        """
                    ),
                    {
                        "kind": row["kind"],
                        "zone": row["zone"],
                        "calendar": row["calendar"],
                        "lat": row["lat"],
                        "lon": row["lon"],
                        "tenant": str(context.tenant_id),
                        "id": str(existing[0]),
                    },
                )
                ids.append(existing[0])
                updated += 1
            else:
                new_id = uuid4()
                context.session.execute(
                    text(
                        """
                        INSERT INTO logi.site
                          (tenant_id, id, org_id, code, kind, zone, calendar, lat, lon)
                        VALUES (:tenant, :id, :org, :code, :kind, :zone, :calendar, :lat, :lon)
                        """
                    ),
                    {
                        "tenant": str(context.tenant_id),
                        "id": str(new_id),
                        "org": str(context.org_id),
                        "code": row["code"],
                        "kind": row["kind"],
                        "zone": row["zone"],
                        "calendar": row["calendar"],
                        "lat": row["lat"],
                        "lon": row["lon"],
                    },
                )
                ids.append(new_id)
                inserted += 1
        job_id, _ = create_job(
            context.session,
            tenant_id=context.tenant_id,
            org_id=context.org_id,
            actor_id=context.principal.person_id,
            job_key=f"map.import-nodes:{payload.file_id}:{uuid4()}",
            kind="map.import-nodes",
        )
        start_job(context.session, tenant_id=context.tenant_id, job_id=job_id)
        finish_job(
            context.session,
            tenant_id=context.tenant_id,
            job_id=job_id,
            state="succeeded",
            result=JobResult(result_ids=ids, progress=100),
        )
        _audit_allow(
            context,
            operation="map.import-nodes",
            object_key=f"file:{payload.file_id}",
            reason=f"导入节点清单：文件 {payload.file_id}，新增 {inserted}，更新 {updated}，未定位节点 {sum(1 for r in rows if r['lat'] is None)} 个仍计入授权范围汇总",
            digest_value=digest("map.import-nodes", payload.file_id, rows, inserted, updated),
        )
        return 202, {"job_id": str(job_id), "state": "queued", "trace": context.trace}

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="map.import-nodes",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body
