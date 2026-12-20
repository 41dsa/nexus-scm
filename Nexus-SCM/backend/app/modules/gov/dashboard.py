"""智能工作台 / 管理驾驶舱：锁定快照下的 OTIF、活动/严重事件、集团敞口与趋势。

口径：
- 冻结快照发布到 gov.publication(area='dashboard')；各卡片与下钻共享同一快照号；
- 趋势按业务日分桶，期末存量取快照截点；切换 7/30 天不改变期末活跃存量；
- 严重风险卡片计数与下钻事件列表使用同一批未关闭风险事件，按事件去重数量一致；
- 集团敞口按订单行取风险数量并集（同订单行多风险取最大影响量），与未交量取较小值，
  乘净单价求和；同一未交订单行只计一次；
- OTIF 仅统计承诺交期已到期且全部行在交期前足量签收的订单。
"""

from __future__ import annotations

import base64
import re
from datetime import UTC, date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Annotated, Any
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from fastapi import APIRouter, Depends, Header, Query
from pydantic import BaseModel, ConfigDict
from sqlalchemy import text

from app.core.canonical import digest
from app.core.deps import RequestContext, require_permission
from app.core.errors import DomainError
from app.core.idempotency import execute_idempotent, validate_key
from app.core.jobs import JobResult, create_job, finish_job, start_job

router = APIRouter(tags=["智能工作台"])
DEFAULT_LIMIT = 30
MAX_LIMIT = 100
CURRENCY_PATTERN = re.compile(r"^[A-Z]{3}$")
QUANT = Decimal("0.000001")


class DashboardRefreshInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    snapshot_id: UUID
    period: date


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


def _ratio_text(numerator: Decimal, denominator: Decimal) -> str:
    if denominator == 0:
        return "0"
    value = (numerator / denominator).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
    if value == 0:
        return "0"
    return format(value.normalize(), "f")


def _resolve_snapshot(
    context: RequestContext,
    snapshot_id: UUID | None,
    business_day: date | None = None,
) -> dict[str, Any]:
    if snapshot_id is not None:
        row = (
            context.session.execute(
                text(
                    "SELECT id, org_id, cutoff, state FROM gov.snapshot WHERE tenant_id = :tenant AND id = :id"
                ),
                {"tenant": str(context.tenant_id), "id": str(snapshot_id)},
            )
            .mappings()
            .first()
        )
        if row is None or row["org_id"] != context.org_id:
            raise DomainError(404, "NOT_VISIBLE", "快照不存在或不可见", field="snapshot_id")
        if row["state"] != "sealed":
            raise DomainError(422, "RULE_FAILED", "快照未封存，不能用于管理驾驶舱", field="snapshot_id")
        return {"id": row["id"], "cutoff": _as_utc(row["cutoff"])}
    if business_day is not None:
        row = (
            context.session.execute(
                text(
                    """
                SELECT id, cutoff FROM gov.snapshot
                WHERE tenant_id = :tenant AND org_id = :org AND state = 'sealed'
                  AND (cutoff AT TIME ZONE 'UTC')::date = :day
                ORDER BY cutoff DESC, id DESC LIMIT 1
                """
                ),
                {"tenant": str(context.tenant_id), "org": str(context.org_id), "day": business_day},
            )
            .mappings()
            .first()
        )
        if row is None:
            raise DomainError(
                422, "RULE_FAILED", f"业务日 {business_day.isoformat()} 无封存快照", field="business_day"
            )
        return {"id": row["id"], "cutoff": _as_utc(row["cutoff"])}
    row = (
        context.session.execute(
            text(
                """
            SELECT s.id, s.cutoff
            FROM gov.publication p
            JOIN gov.snapshot s ON s.tenant_id = p.tenant_id AND s.id = p.snapshot_id
            WHERE p.tenant_id = :tenant AND p.org_id = :org AND p.area = 'dashboard'
              AND s.org_id = :org AND s.state = 'sealed'
            LIMIT 1
            """
            ),
            {"tenant": str(context.tenant_id), "org": str(context.org_id)},
        )
        .mappings()
        .first()
    )
    if row is None:
        row = (
            context.session.execute(
                text(
                    """
                SELECT id, cutoff FROM gov.snapshot
                WHERE tenant_id = :tenant AND org_id = :org AND state = 'sealed'
                ORDER BY cutoff DESC, id DESC LIMIT 1
                """
                ),
                {"tenant": str(context.tenant_id), "org": str(context.org_id)},
            )
            .mappings()
            .first()
        )
    if row is None:
        raise DomainError(422, "RULE_FAILED", "当前组织无封存快照，无法生成管理驾驶舱", field="snapshot_id")
    return {"id": row["id"], "cutoff": _as_utc(row["cutoff"])}


def _org_tree(context: RequestContext) -> list[dict[str, Any]]:
    rows = (
        context.session.execute(
            text(
                """
            WITH RECURSIVE tree AS (
              SELECT id, code, parent_id FROM gov.org
              WHERE tenant_id = :tenant AND id = :org
              UNION ALL
              SELECT c.id, c.code, c.parent_id FROM gov.org c
              JOIN tree t ON c.parent_id = t.id
              WHERE c.tenant_id = :tenant
            )
            SELECT id, code FROM tree ORDER BY code, id
            """
            ),
            {"tenant": str(context.tenant_id), "org": str(context.org_id)},
        )
        .mappings()
        .all()
    )
    return [{"id": row["id"], "code": row["code"]} for row in rows]


def _compute_dashboard(
    context: RequestContext,
    snapshot: dict[str, Any],
    *,
    days: list[date],
    currency: str,
) -> dict[str, Any]:
    as_of = snapshot["cutoff"]
    business_day = as_of.date()
    orgs = _org_tree(context)
    org_ids = [str(org["id"]) for org in orgs]

    risk_rows = (
        context.session.execute(
            text(
                """
            SELECT id, org_id, owner_id, fingerprint, level, detected_at, closed_at, state
            FROM risk.risk
            WHERE tenant_id = :tenant AND org_id = ANY(CAST(:orgs AS uuid[]))
            ORDER BY detected_at, id
            """
            ),
            {"tenant": str(context.tenant_id), "orgs": org_ids},
        )
        .mappings()
        .all()
    )
    risks: list[dict[str, Any]] = []
    for row in risk_rows:
        detected = _as_utc(row["detected_at"])
        if detected > as_of:
            continue
        closed = _as_utc(row["closed_at"]) if row["closed_at"] is not None else None
        active = closed is None or closed > as_of
        if str(row["state"]) == "closed" and closed is not None and closed <= as_of:
            active = False
        event: dict[str, Any] = {
            "id": str(row["id"]),
            "fingerprint": row["fingerprint"],
            "level": int(row["level"]),
            "state": row["state"],
            "org_id": str(row["org_id"]),
            "detected_at": detected.isoformat(),
        }
        if closed is not None:
            event["closed_at"] = closed.isoformat()
        if row["owner_id"] is not None:
            event["owner_id"] = str(row["owner_id"])
        risks.append({"event": event, "detected": detected, "closed": closed, "active": active})
    active_risks = [item for item in risks if item["active"]]
    active_risks.sort(
        key=lambda item: (-item["event"]["level"], item["event"]["detected_at"], item["event"]["id"])
    )
    active_events = [item["event"] for item in active_risks]
    severe_events = [item["event"] for item in active_risks if int(item["event"]["level"]) >= 4]

    trends: list[dict[str, Any]] = []
    for day in days:
        day_end = datetime.combine(day, time.max, tzinfo=UTC)
        cutoff_moment = min(day_end, as_of)
        active_count = sum(
            1
            for item in risks
            if item["detected"] <= cutoff_moment
            and (item["closed"] is None or item["closed"] > cutoff_moment)
        )
        opened_count = sum(
            1 for item in risks if item["detected"].date() == day and item["detected"] <= as_of
        )
        closed_count = sum(
            1
            for item in risks
            if item["closed"] is not None and item["closed"] <= as_of and item["closed"].date() == day
        )
        trends.append(
            {
                "period": day.isoformat(),
                "opened": opened_count,
                "closed": closed_count,
                "active": active_count,
            }
        )

    levels = sorted({1, 2, 3, 4} | {int(item["event"]["level"]) for item in active_risks})
    level_distribution = [
        {
            "level": level,
            "active_events": sum(1 for item in active_risks if int(item["event"]["level"]) == level),
        }
        for level in levels
    ]

    # 集团敞口：同一订单行跨风险取数量并集（最大值），与未交量较小者计价，仅计一次
    impact_rows = (
        context.session.execute(
            text(
                """
            SELECT i.line_id, i.risk_id, i.qty, l.sales_id, l.material_id,
                   l.open_qty, l.price, l.currency, s.order_no, s.org_id
            FROM risk.impact i
            JOIN risk.risk r ON r.tenant_id = i.tenant_id AND r.id = i.risk_id
            JOIN plan.line l ON l.tenant_id = i.tenant_id AND l.id = i.line_id
            JOIN plan.sales s ON s.tenant_id = l.tenant_id AND s.id = l.sales_id
            WHERE i.tenant_id = :tenant AND i.snapshot_id = :snap
              AND r.org_id = ANY(CAST(:orgs AS uuid[]))
              AND s.org_id = ANY(CAST(:orgs AS uuid[]))
            ORDER BY s.order_no, l.id, i.id
            """
            ),
            {"tenant": str(context.tenant_id), "snap": str(snapshot["id"]), "orgs": org_ids},
        )
        .mappings()
        .all()
    )
    grouped: dict[str, dict[str, Any]] = {}
    for row in impact_rows:
        line_key = str(row["line_id"])
        bucket = grouped.setdefault(
            line_key,
            {"line": dict(row), "risk_qty": Decimal(0), "risk_ids": set(), "impact_count": 0},
        )
        bucket["risk_qty"] = max(bucket["risk_qty"], _dec(row["qty"]))
        bucket["risk_ids"].add(str(row["risk_id"]))
        bucket["impact_count"] += 1
    exposure_lines: list[dict[str, Any]] = []
    total_exposure = Decimal(0)
    for line_key, bucket in grouped.items():
        line = bucket["line"]
        line_currency = str(line["currency"] or "")
        if line_currency != currency or line["price"] is None:
            continue
        open_qty = _dec(line["open_qty"])
        risk_qty = bucket["risk_qty"]
        covered_qty = min(open_qty, risk_qty)
        price = _dec(line["price"])
        exposure = (covered_qty * price).quantize(QUANT, rounding=ROUND_HALF_UP)
        total_exposure += exposure
        exposure_lines.append(
            {
                "line_id": line_key,
                "sales_id": str(line["sales_id"]),
                "order_no": line["order_no"],
                "org_id": str(line["org_id"]),
                "material_id": str(line["material_id"]),
                "open_qty": _dec_text(open_qty),
                "risk_qty": _dec_text(risk_qty),
                "covered_qty": _dec_text(covered_qty),
                "unit_price": _dec_text(price),
                "currency": line_currency,
                "exposure": _dec_text(exposure),
                "impact_count": bucket["impact_count"],
                "risk_ids": sorted(bucket["risk_ids"]),
            }
        )
    exposure_lines.sort(key=lambda item: (item["order_no"], item["line_id"]))

    # OTIF：订单全部行在承诺交期前足量签收；仅统计所有行均已到期的订单
    order_rows = (
        context.session.execute(
            text(
                """
            SELECT s.id AS sales_id, s.org_id, l.id AS line_id, l.due_at, l.qty,
                   COALESCE((
                     SELECT sum(p.qty) FROM plan.pod p
                     WHERE p.tenant_id = l.tenant_id AND p.line_id = l.id
                       AND p.signed_at <= l.due_at
                   ), 0) AS ontime_qty
            FROM plan.sales s
            JOIN plan.line l ON l.tenant_id = s.tenant_id AND l.sales_id = s.id
            WHERE s.tenant_id = :tenant AND s.org_id = ANY(CAST(:orgs AS uuid[]))
            ORDER BY s.order_no, l.id
            """
            ),
            {"tenant": str(context.tenant_id), "orgs": org_ids},
        )
        .mappings()
        .all()
    )
    orders: dict[str, list[dict[str, Any]]] = {}
    for row in order_rows:
        orders.setdefault(str(row["sales_id"]), []).append(
            {
                "due_at": _as_utc(row["due_at"]),
                "qty": _dec(row["qty"]),
                "ontime_qty": _dec(row["ontime_qty"]),
            }
        )
    due_orders = 0
    ontime_orders = 0
    for lines in orders.values():
        if not lines or any(line["due_at"] > as_of for line in lines):
            continue
        due_orders += 1
        if all(line["ontime_qty"] >= line["qty"] and line["qty"] > 0 for line in lines):
            ontime_orders += 1
    if due_orders == 0:
        otif_text = "不适用（到期订单分母为 0）"
    else:
        otif_text = f"{ontime_orders}/{due_orders}={_ratio_text(Decimal(ontime_orders), Decimal(due_orders))}"

    region_events: dict[str, dict[str, Any]] = {}
    for org in orgs:
        region_events[str(org["id"])] = {
            "region": org["code"],
            "org_id": str(org["id"]),
            "active_events": sum(1 for item in active_risks if item["event"]["org_id"] == str(org["id"])),
            "severe_events": sum(1 for item in severe_events if item["org_id"] == str(org["id"])),
            "exposure": Decimal(0),
            "currency": currency,
        }
    for line in exposure_lines:
        region_events[line["org_id"]]["exposure"] += _dec(line["exposure"])
    regions = [
        {
            "region": entry["region"],
            "org_id": entry["org_id"],
            "active_events": entry["active_events"],
            "severe_events": entry["severe_events"],
            "exposure": _dec_text(entry["exposure"]),
            "currency": currency,
        }
        for entry in sorted(region_events.values(), key=lambda item: (-item["active_events"], item["region"]))
    ]

    def card_row(
        code: str,
        numerator: str,
        *,
        denominator: str | None = None,
        exposure: str | None = None,
    ) -> dict[str, Any]:
        row_id = uuid5(
            NAMESPACE_URL,
            f"dashboard:{context.tenant_id}:{context.org_id}:{snapshot['id']}:{business_day.isoformat()}:{currency}:{code}",
        )
        item: dict[str, Any] = {
            "id": str(row_id),
            "row_ver": 1,
            "metric_code": code,
            "period": business_day.isoformat(),
            "numerator": numerator,
            "currency": currency,
        }
        if denominator is not None:
            item["denominator"] = denominator
        if exposure is not None:
            item["exposure"] = exposure
        item["digest"] = digest("dashboard-row/v1", {k: v for k, v in item.items() if k != "digest"})
        return item

    items = [
        card_row("OTIF", str(ontime_orders), denominator=str(due_orders)),
        card_row("ACTIVE_RISKS", str(len(active_events))),
        card_row("SEVERE_RISKS", str(len(severe_events))),
        card_row("GROUP_EXPOSURE", _dec_text(total_exposure), exposure=_dec_text(total_exposure)),
        card_row("IMPACTED_ORDER_LINES", str(len(exposure_lines)), exposure=_dec_text(total_exposure)),
    ]
    summary = {
        "business_day": business_day.isoformat(),
        "snapshot_id": str(snapshot["id"]),
        "period_days": len(days),
        "currency": currency,
        "otif": otif_text,
        "active_events": len(active_events),
        "severe_events": len(severe_events),
        "group_exposure": _dec_text(total_exposure),
        "exposure_line_count": len(exposure_lines),
        "note": (
            "各卡片共享同一锁定快照号；趋势按业务日分桶，期末存量取快照截点；"
            "严重风险下钻事件按事件去重且数量与卡片一致；"
            "同一未交订单行被多个风险引用时按风险数量并集计一次，最多计至未交量；"
            "OTIF 仅统计承诺交期已到期且全部行在交期前足量签收的订单"
        ),
    }
    return {
        "as_of": as_of,
        "business_day": business_day,
        "items": items,
        "summary": summary,
        "trends": trends,
        "level_distribution": level_distribution,
        "regions": regions,
        "risk_events": active_events,
        "severe_risk_events": severe_events,
        "exposure_lines": exposure_lines,
        "exposure_total": _dec_text(total_exposure),
    }


def _audit(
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


@router.post("/dashboard/refresh", status_code=202)
def refresh_dashboard(
    payload: DashboardRefreshInput,
    context: Annotated[RequestContext, Depends(require_permission("dashboard.refresh"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    key = validate_key(idempotency_key)
    body = payload

    def handler() -> tuple[int, dict[str, Any]]:
        currency = "CNY"
        snapshot = _resolve_snapshot(context, body.snapshot_id)
        if snapshot["cutoff"].date() != body.period:
            raise DomainError(
                422,
                "RULE_FAILED",
                f"业务日 {body.period.isoformat()} 与快照截断业务日 {snapshot['cutoff'].date().isoformat()} 不一致",
                field="period",
            )
        as_of = snapshot["cutoff"]
        days = [as_of.date() - timedelta(days=offset) for offset in range(6, -1, -1)]
        data = _compute_dashboard(context, snapshot, days=days, currency=currency)
        job_id, _ = create_job(
            context.session,
            tenant_id=context.tenant_id,
            org_id=context.org_id,
            actor_id=context.principal.person_id,
            job_key=f"dashboard.refresh:{snapshot['id']}:{uuid4()}",
            kind="dashboard.refresh",
            snapshot_id=snapshot["id"],
        )
        start_job(context.session, tenant_id=context.tenant_id, job_id=job_id)
        context.session.execute(
            text(
                """
                INSERT INTO gov.publication (tenant_id, org_id, area, snapshot_id)
                VALUES (:tenant, :org, 'dashboard', :snap)
                ON CONFLICT (tenant_id, org_id, area) DO UPDATE
                SET snapshot_id = EXCLUDED.snapshot_id
                """
            ),
            {"tenant": str(context.tenant_id), "org": str(context.org_id), "snap": str(snapshot["id"])},
        )
        unit_by_code = {
            "OTIF": "ratio",
            "ACTIVE_RISKS": "count",
            "SEVERE_RISKS": "count",
            "GROUP_EXPOSURE": currency,
            "IMPACTED_ORDER_LINES": "count",
        }
        dimensions = f"org:{context.org_id};currency:{currency}"
        for row in data["items"]:
            context.session.execute(
                text(
                    """
                    INSERT INTO gov.metric
                      (tenant_id, snapshot_id, code, definition, period, dimensions,
                       numerator, denominator, unit)
                    VALUES (:tenant, :snap, :code, 'dashboard/v1', :period, :dimensions,
                            CAST(:numerator AS numeric), CAST(:denominator AS numeric), :unit)
                    ON CONFLICT (tenant_id, snapshot_id, code, definition, period, dimensions)
                    DO UPDATE SET numerator = EXCLUDED.numerator,
                                  denominator = EXCLUDED.denominator, unit = EXCLUDED.unit
                    """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "snap": str(snapshot["id"]),
                    "code": row["metric_code"],
                    "period": data["business_day"],
                    "dimensions": dimensions,
                    "numerator": row["numerator"],
                    "denominator": row.get("denominator"),
                    "unit": unit_by_code[row["metric_code"]],
                },
            )
        finish_job(
            context.session,
            tenant_id=context.tenant_id,
            job_id=job_id,
            state="succeeded",
            result=JobResult(result_ids=[snapshot["id"]], progress=100),
        )
        _audit(
            context,
            operation="dashboard.refresh",
            object_key=f"snapshot:{snapshot['id']}",
            reason=(
                f"重算管理驾驶舱：业务日 {data['business_day'].isoformat()}，快照 {snapshot['id']}，"
                f"币种 {currency}；活动事件 {data['summary']['active_events']}，"
                f"严重事件 {data['summary']['severe_events']}，集团敞口 {data['summary']['group_exposure']} {currency}，"
                f"OTIF {data['summary']['otif']}；发布指针已更新"
            ),
            digest_value=digest(
                "dashboard.refresh/v1",
                snapshot["id"],
                context.org_id,
                data["business_day"].isoformat(),
                currency,
                data["summary"],
            ),
        )
        return 202, {"job_id": str(job_id), "state": "queued", "trace": context.trace}

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="dashboard.refresh",
        request_key=key,
        payload=body.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body


@router.get("/dashboard")
def get_dashboard(
    context: Annotated[RequestContext, Depends(require_permission("dashboard.read"))],
    id: Annotated[UUID | None, Query()] = None,
    job_id: Annotated[UUID | None, Query()] = None,
    snapshot_id: Annotated[UUID | None, Query()] = None,
    cursor: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    from_at: Annotated[datetime | None, Query()] = None,
    to_at: Annotated[datetime | None, Query()] = None,
    period: Annotated[str | None, Query(min_length=1, max_length=32)] = None,
    compare_id: Annotated[str | None, Query(min_length=1, max_length=64)] = None,
    currency: Annotated[str | None, Query(min_length=3, max_length=3)] = None,
) -> dict[str, Any]:
    del id, job_id
    for name, moment in (("from_at", from_at), ("to_at", to_at)):
        if moment is not None and moment.tzinfo is None:
            raise DomainError(400, "BAD_INPUT", f"{name} 必须包含时区", field=name)
    if from_at is not None and to_at is not None and to_at <= from_at:
        raise DomainError(400, "BAD_INPUT", "时间上界必须晚于下界", field="to_at")
    if compare_id is not None:
        try:
            UUID(compare_id)
        except ValueError as exc:
            raise DomainError(400, "BAD_INPUT", "compare_id 须为 UUID", field="compare_id") from exc
    currency_text = (currency or "CNY").upper()
    if not CURRENCY_PATTERN.match(currency_text):
        raise DomainError(400, "BAD_INPUT", "币种须为三位大写字母", field="currency")
    period_days: int | None = None
    if period is not None:
        mapping = {"7d": 7, "7": 7, "30d": 30, "30": 30}
        if period not in mapping:
            raise DomainError(400, "BAD_INPUT", "period 须为 7d 或 30d", field="period")
        period_days = mapping[period]
    snapshot = _resolve_snapshot(context, snapshot_id)
    as_of = snapshot["cutoff"]
    business_day = as_of.date()
    if from_at is not None or to_at is not None:
        start_date = from_at.date() if from_at is not None else business_day - timedelta(days=6)
        end_candidate = to_at.date() if to_at is not None else business_day
        end_date = min(end_candidate, business_day)
        if start_date > end_date:
            raise DomainError(400, "BAD_INPUT", "查询时窗晚于快照业务日", field="from_at")
        days = [start_date + timedelta(days=offset) for offset in range((end_date - start_date).days + 1)]
    else:
        window_days = period_days or 7
        days = [business_day - timedelta(days=offset) for offset in range(window_days - 1, -1, -1)]
    data = _compute_dashboard(context, snapshot, days=days, currency=currency_text)
    offset = _decode_offset(cursor) if cursor else 0
    items = data["items"]
    response: dict[str, Any] = {
        "items": items[offset : offset + limit],
        "summary": data["summary"],
        "trends": data["trends"],
        "level_distribution": data["level_distribution"],
        "regions": data["regions"],
        "risk_events": data["risk_events"],
        "severe_risk_events": data["severe_risk_events"],
        "exposure_lines": data["exposure_lines"],
        "trace": context.trace,
        "as_of": as_of.isoformat(),
        "stale": False,
        "redacted": [],
        "snapshot_id": str(snapshot["id"]),
    }
    if offset + limit < len(items):
        response["next_cursor"] = _encode_offset(offset + limit)
    return response
