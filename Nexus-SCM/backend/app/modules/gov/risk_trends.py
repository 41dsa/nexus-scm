"""风险监控 / 风险总览：按日新增/关闭/重开/期末活跃趋势、分级互斥与事件集下钻。"""

from __future__ import annotations

import base64
import json
from datetime import UTC, date, datetime, time, timedelta
from typing import Annotated, Any
from uuid import NAMESPACE_URL, UUID, uuid5

from fastapi import APIRouter, Depends, Query
from sqlalchemy import text

from app.core.canonical import digest
from app.core.deps import RequestContext, require_permission
from app.core.errors import DomainError

router = APIRouter(tags=["风险监控"])
DEFAULT_LIMIT = 30
MAX_LIMIT = 100
LEVELS = (1, 2, 3, 4)
DRILL_METRICS = ("opened", "closed", "reopened", "active")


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


def _resolve_snapshot(context: RequestContext, snapshot_id: UUID | None) -> dict[str, Any] | None:
    if snapshot_id is not None:
        row = context.session.execute(
            text("SELECT id, org_id, cutoff, state FROM gov.snapshot WHERE tenant_id = :tenant AND id = :id"),
            {"tenant": str(context.tenant_id), "id": str(snapshot_id)},
        ).first()
        if row is None or row[1] != context.org_id:
            raise DomainError(404, "NOT_VISIBLE", "快照不存在或不可见", field="snapshot_id")
        if row[3] != "sealed":
            raise DomainError(422, "RULE_FAILED", "快照未封存，不能用于风险总览", field="snapshot_id")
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


def _signal_kind(origin: str, evidence: str) -> str | None:
    origin_l = (origin or "").strip().lower()
    event_value = ""
    if evidence and evidence.lstrip().startswith("{"):
        try:
            parsed = json.loads(evidence)
            if isinstance(parsed, dict):
                event_value = (
                    str(parsed.get("event") or parsed.get("action") or parsed.get("status") or "")
                    .strip()
                    .lower()
                )
        except (ValueError, TypeError):
            event_value = ""
    if origin_l in {"reopen", "risk_reopen", "risk-reopen"} or event_value in {"reopen", "reopened"}:
        return "reopen"
    if origin_l in {"close", "risk_close", "risk-close"} or event_value in {"close", "closed"}:
        return "close"
    return None


@router.get("/risk-trends")
def get_risk_trends(
    context: Annotated[RequestContext, Depends(require_permission("risk-trends.read"))],
    id: Annotated[UUID | None, Query()] = None,
    job_id: Annotated[UUID | None, Query()] = None,
    snapshot_id: Annotated[UUID | None, Query()] = None,
    cursor: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    from_at: Annotated[datetime | None, Query()] = None,
    to_at: Annotated[datetime | None, Query()] = None,
    level: Annotated[int | None, Query(ge=1)] = None,
    period: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    drill_period: Annotated[str | None, Query(min_length=1, max_length=32)] = None,
    drill_metric: Annotated[str | None, Query(min_length=1, max_length=32)] = None,
) -> dict[str, Any]:
    del job_id
    if level is not None and level not in LEVELS:
        raise DomainError(400, "BAD_INPUT", "风险等级须为 1~4", field="level")
    if (drill_period is None) != (drill_metric is None):
        raise DomainError(400, "BAD_INPUT", "drill_period 与 drill_metric 需同时提供", field="drill_metric")
    if drill_metric is not None and drill_metric not in DRILL_METRICS:
        raise DomainError(400, "BAD_INPUT", "drill_metric 取值无效", field="drill_metric")
    for name, moment in (("from_at", from_at), ("to_at", to_at)):
        if moment is not None and moment.tzinfo is None:
            raise DomainError(400, "BAD_INPUT", f"{name} 必须包含时区", field=name)
    if from_at is not None and to_at is not None and to_at <= from_at:
        raise DomainError(400, "BAD_INPUT", "时间上界必须晚于下界", field="to_at")
    snapshot = _resolve_snapshot(context, snapshot_id)
    as_of = snapshot["cutoff"] if snapshot else datetime.now(UTC)
    if as_of.tzinfo is None:
        as_of = as_of.replace(tzinfo=UTC)

    # 查询时窗：period 支持 YYYY-MM 或 YYYY-MM-DD；否则 from_at/to_at（缺省近 7 天）
    if period is not None:
        try:
            if len(period) == 7 and period[4] == "-":
                start_day = date.fromisoformat(period + "-01")
                if start_day.month == 12:
                    next_month = date(start_day.year + 1, 1, 1)
                else:
                    next_month = date(start_day.year, start_day.month + 1, 1)
                end_day = next_month - timedelta(days=1)
            else:
                start_day = end_day = date.fromisoformat(period)
        except ValueError as exc:
            raise DomainError(400, "BAD_INPUT", "period 需为 YYYY-MM 或 YYYY-MM-DD", field="period") from exc
        window_start = datetime.combine(start_day, time.min, tzinfo=UTC)
        window_end = datetime.combine(end_day, time.max, tzinfo=UTC)
    else:
        effective_end = to_at.astimezone(UTC) if to_at is not None else as_of
        if from_at is not None:
            window_start = from_at.astimezone(UTC)
        elif to_at is not None:
            window_start = (to_at.astimezone(UTC) - timedelta(days=29)).replace(
                hour=0, minute=0, second=0, microsecond=0
            )
        else:
            window_start = (as_of - timedelta(days=6)).replace(hour=0, minute=0, second=0, microsecond=0)
        window_end = effective_end
    if window_end > as_of:
        window_end = as_of
    if window_start > window_end:
        raise DomainError(400, "BAD_INPUT", "查询时窗晚于数据时点或无有效日期", field="from_at")
    start_date = window_start.date()
    end_date = window_end.date()
    if end_date < start_date:
        raise DomainError(400, "BAD_INPUT", "查询时窗为空", field="to_at")

    risks = (
        context.session.execute(
            text(
                """
            SELECT id, owner_id, fingerprint, level, detected_at, closed_at, state, conclusion, row_ver
            FROM risk.risk
            WHERE tenant_id = :tenant AND org_id = :org
            ORDER BY detected_at, id
            """
            ),
            {"tenant": str(context.tenant_id), "org": str(context.org_id)},
        )
        .mappings()
        .all()
    )
    if id is not None:
        matched_risks = [dict(row) for row in risks if row["id"] == id]
        if not matched_risks:
            raise DomainError(404, "NOT_VISIBLE", "风险事件不存在或不可见", field="id")
        risk_list = matched_risks
    else:
        risk_list = [dict(row) for row in risks if row["detected_at"] <= as_of]

    risk_ids = [str(row["id"]) for row in risk_list]
    signals_by_risk: dict[UUID, dict[str, list[datetime]]] = {}
    if risk_ids:
        signal_rows = (
            context.session.execute(
                text(
                    """
                SELECT risk_id, origin, evidence, observed_at
                FROM risk.signal
                WHERE tenant_id = :tenant AND risk_id = ANY(CAST(:ids AS uuid[]))
                  AND observed_at <= :as_of
                ORDER BY observed_at, id
                """
                ),
                {"tenant": str(context.tenant_id), "ids": risk_ids, "as_of": as_of},
            )
            .mappings()
            .all()
        )
        for signal in signal_rows:
            kind = _signal_kind(signal["origin"], signal["evidence"])
            if kind is None or signal["risk_id"] is None:
                continue
            bucket = signals_by_risk.setdefault(signal["risk_id"], {"close": [], "reopen": []})
            bucket[kind].append(signal["observed_at"].astimezone(UTC))

    prepared: list[dict[str, Any]] = []
    for risk in risk_list:
        events: list[tuple[datetime, int, str]] = [(risk["detected_at"].astimezone(UTC), 0, "open")]
        close_times: set[datetime] = set()
        if (
            risk["state"] == "closed"
            and risk["closed_at"] is not None
            and risk["closed_at"].astimezone(UTC) <= as_of
        ):
            close_times.add(risk["closed_at"].astimezone(UTC))
        for ts in signals_by_risk.get(risk["id"], {}).get("close", []):
            close_times.add(ts)
        for ts in close_times:
            if ts >= risk["detected_at"].astimezone(UTC):
                events.append((ts, 1, "close"))
        reopen_times = [
            ts
            for ts in signals_by_risk.get(risk["id"], {}).get("reopen", [])
            if ts >= risk["detected_at"].astimezone(UTC)
        ]
        for ts in reopen_times:
            events.append((ts, 2, "reopen"))
        events.sort(key=lambda item: (item[0], item[1]))
        prepared.append(
            {
                "risk": risk,
                "events": events,
                "close_times": sorted(close_times),
                "reopen_times": sorted(reopen_times),
            }
        )

    levels = (
        [level]
        if level is not None
        else sorted(
            set(LEVELS)
            | {int(entry["risk"]["level"]) for entry in prepared if int(entry["risk"]["level"]) >= 1}
        )
    )
    days: list[date] = []
    cursor_day = start_date
    while cursor_day <= end_date:
        days.append(cursor_day)
        cursor_day += timedelta(days=1)

    def active_at(entry: dict[str, Any], moment: datetime) -> bool:
        active = False
        for ts, _, kind in entry["events"]:
            if ts > moment:
                break
            if kind == "open":
                active = True
            elif kind == "close":
                active = False
            elif kind == "reopen":
                active = True
        return active

    items: list[dict[str, Any]] = []
    daily_totals: list[dict[str, Any]] = []
    level_sums_match = True
    for day in days:
        day_end = datetime.combine(day, time.max, tzinfo=UTC)
        by_level = {lvl: {"opened": 0, "closed": 0, "reopened": 0, "active": 0} for lvl in levels}
        for entry in prepared:
            risk = entry["risk"]
            risk_level = int(risk["level"])
            if risk_level not in by_level:
                continue
            detected = risk["detected_at"].astimezone(UTC)
            if detected.date() == day and detected <= as_of:
                by_level[risk_level]["opened"] += 1
            by_level[risk_level]["closed"] += sum(
                1 for ts in entry["close_times"] if ts.date() == day and ts <= as_of
            )
            by_level[risk_level]["reopened"] += sum(
                1 for ts in entry["reopen_times"] if ts.date() == day and ts <= as_of
            )
            if active_at(entry, day_end):
                by_level[risk_level]["active"] += 1
        day_totals = {"opened": 0, "closed": 0, "reopened": 0, "active": 0}
        for lvl in levels:
            counts = by_level[lvl]
            row_id = uuid5(
                NAMESPACE_URL,
                f"nexus-risk-trend:{context.tenant_id}:{context.org_id}:{day.isoformat()}:{lvl}",
            )
            row: dict[str, Any] = {
                "id": str(row_id),
                "row_ver": 1,
                "period": day.isoformat(),
                "level": lvl,
                "opened": counts["opened"],
                "closed": counts["closed"],
                "reopened": counts["reopened"],
                "active": counts["active"],
            }
            row["digest"] = digest("risk-trend-row/v1", row)
            items.append(row)
            for key_name in day_totals:
                day_totals[key_name] += counts[key_name]
        if sum(by_level[lvl]["active"] for lvl in levels) != day_totals["active"]:
            level_sums_match = False
        daily_totals.append(
            {
                "period": day.isoformat(),
                "total_opened": day_totals["opened"],
                "total_closed": day_totals["closed"],
                "total_reopened": day_totals["reopened"],
                "total_active": day_totals["active"],
            }
        )

    summary = {
        "window_from": window_start.isoformat(),
        "window_to": window_end.isoformat(),
        "as_of": as_of.isoformat(),
        "days": len(days),
        "daily_totals": daily_totals,
        "total_opened": sum(entry["total_opened"] for entry in daily_totals),
        "total_closed": sum(entry["total_closed"] for entry in daily_totals),
        "total_reopened": sum(entry["total_reopened"] for entry in daily_totals),
        "latest_active": daily_totals[-1]["total_active"] if daily_totals else 0,
        "level_sums_match": level_sums_match,
        "note": "新增按首次触发时间计数；前期产生且未关闭的风险进入存量但不算本期新增；同日关闭再重开重开单列且期末只计一个活跃事件；各等级互斥且活跃之和等于期末活跃；下钻沿用同一时窗与等级条件",
    }

    response: dict[str, Any] = {
        "items": [],
        "trace": context.trace,
        "as_of": as_of.isoformat(),
        "stale": False,
        "redacted": [],
        "summary": summary,
    }
    if snapshot:
        response["snapshot_id"] = str(snapshot["id"])

    if drill_period is not None and drill_metric is not None:
        try:
            drill_date = date.fromisoformat(drill_period)
        except ValueError as exc:
            raise DomainError(400, "BAD_INPUT", "drill_period 须为 YYYY-MM-DD", field="drill_period") from exc
        if drill_date < start_date or drill_date > end_date:
            raise DomainError(400, "BAD_INPUT", "drill_period 必须位于查询时窗内", field="drill_period")
        drill_moment = datetime.combine(drill_date, time.max, tzinfo=UTC)
        events_out: list[dict[str, Any]] = []
        for entry in prepared:
            risk = entry["risk"]
            risk_level = int(risk["level"])
            if level is not None and risk_level != level:
                continue
            detected = risk["detected_at"].astimezone(UTC)
            matched = False
            extra: dict[str, Any] = {}
            if drill_metric == "opened":
                matched = detected.date() == drill_date and detected <= as_of
            elif drill_metric == "closed":
                times = [ts for ts in entry["close_times"] if ts.date() == drill_date and ts <= as_of]
                if times:
                    matched = True
                    extra["closed_at"] = times[0].isoformat()
            elif drill_metric == "reopened":
                times = [ts for ts in entry["reopen_times"] if ts.date() == drill_date and ts <= as_of]
                if times:
                    matched = True
                    extra["reopened_at"] = times[0].isoformat()
            elif drill_metric == "active":
                matched = active_at(entry, drill_moment) and detected <= drill_moment
            if not matched:
                continue
            if "closed_at" not in extra and risk["closed_at"] is not None:
                extra["closed_at"] = risk["closed_at"].astimezone(UTC).isoformat()
            if "reopened_at" not in extra and entry["reopen_times"]:
                extra["reopened_at"] = entry["reopen_times"][0].isoformat()
            event: dict[str, Any] = {
                "id": str(risk["id"]),
                "fingerprint": risk["fingerprint"],
                "level": risk_level,
                "state": risk["state"],
                "detected_at": detected.isoformat(),
                **extra,
            }
            if risk["owner_id"] is not None:
                event["owner_id"] = str(risk["owner_id"])
            if risk["conclusion"]:
                event["conclusion"] = risk["conclusion"]
            events_out.append(event)
        events_out.sort(key=lambda e: (-e["level"], e["detected_at"], e["id"]))
        drill: dict[str, Any] = {
            "period": drill_date.isoformat(),
            "metric": drill_metric,
            "window_from": window_start.isoformat(),
            "window_to": window_end.isoformat(),
            "event_count": len(events_out),
            "events": events_out[:500],
        }
        if level is not None:
            drill["level"] = level
        response["drill"] = drill

    offset = _decode_offset(cursor) if cursor else 0
    response["items"] = items[offset : offset + limit]
    if offset + limit < len(items):
        response["next_cursor"] = _encode_offset(offset + limit)
    return response
