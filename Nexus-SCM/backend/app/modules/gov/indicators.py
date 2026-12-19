"""供应链控制塔 / 指标分析：OTIF 实时口径、跨期对比与分母明细。

OTIF（otif/v1）口径：
- 业务期按授权组织时区的自然月左闭右开；
- 分母：业务期内承诺交期已到期（due_at <= 计算截点）且属于当前组织的销售订单（按订单去重）；
- 分子：订单全部行均按各自承诺交期足量签收（按 plan.pod 有效签收行累计，分批签收取齐套时刻）；
- 未签收、部分签收、逾期签收订单均保留在分母，不因未签收、逾期后取消或改期直接剔除；
- 业务期内没有任何到期订单时分母为 0，OTIF 显示不适用，不输出 100% 或 0%。
"""

from __future__ import annotations

import base64
from datetime import UTC, date, datetime, time
from decimal import ROUND_HALF_UP, Decimal
from typing import Annotated, Any
from uuid import UUID, uuid5
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, Query
from sqlalchemy import text

from app.core.canonical import digest, normalize
from app.core.deps import RequestContext, require_permission
from app.core.errors import DomainError

router = APIRouter(tags=["供应链控制塔"])
DEFAULT_LIMIT = 30
MAX_LIMIT = 100
MAX_DETAILS = 100
MAX_HISTORY_MONTHS = 24

OTIF_CODE = "OTIF"
OTIF_DEFINITION_VERSION = "otif/v1"
OTIF_EFFECTIVE_FROM = date(2026, 1, 1)
OTIF_TARGET = Decimal("96.00")
OTIF_FORMULA = (
    "OTIF = 全部行在各自承诺交期前足量签收的到期有效订单数 ÷ "
    "业务期内承诺交期已到期的有效订单数 × 100%"
)
OTIF_ID_NAMESPACE = UUID("6f1e2f5a-3d7c-4f0d-9c8e-0b6f0f6c1a08")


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


def _month_floor(value: date) -> date:
    return value.replace(day=1)


def _next_month(value: date) -> date:
    if value.month == 12:
        return date(value.year + 1, 1, 1)
    return date(value.year, value.month + 1, 1)


def _shift_month(value: date, delta: int) -> date:
    month_index = value.year * 12 + (value.month - 1) + delta
    year, month = divmod(month_index, 12)
    return date(year, month + 1, 1)


def _fmt_count(value: Decimal | int) -> str:
    text = normalize(Decimal(value))
    if not isinstance(text, str):
        return "0"
    return text


def _fmt_2(value: Decimal) -> str:
    rounded = value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if rounded == 0:
        rounded = Decimal("0.00")
    return format(rounded, "f")


def _signed_2(value: Decimal) -> str:
    rounded = value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if rounded == 0:
        return "0.00"
    return format(rounded, "f")


def _org_zone(context: RequestContext) -> ZoneInfo:
    row = context.session.execute(
        text(
            "SELECT zone FROM gov.org WHERE tenant_id = :tenant AND id = :org"
        ),
        {"tenant": str(context.tenant_id), "org": str(context.org_id)},
    ).first()
    zone_name = row[0] if row and row[0] else "UTC"
    try:
        return ZoneInfo(zone_name)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


def _resolve_snapshot(
    context: RequestContext, snapshot_id: UUID | None
) -> dict[str, Any] | None:
    if snapshot_id is not None:
        row = context.session.execute(
            text(
                """
                SELECT id, org_id, cutoff, state
                FROM gov.snapshot
                WHERE tenant_id = :tenant AND id = :id
                """
            ),
            {"tenant": str(context.tenant_id), "id": str(snapshot_id)},
        ).first()
        if row is None or row[1] != context.org_id:
            raise DomainError(404, "NOT_VISIBLE", "快照不存在或不可见", field="snapshot_id")
        if row[3] != "sealed":
            raise DomainError(422, "RULE_FAILED", "快照未封存，不能用于指标口径", field="snapshot_id")
        return {"id": row[0], "cutoff": row[2]}
    row = context.session.execute(
        text(
            """
            SELECT id, cutoff
            FROM gov.snapshot
            WHERE tenant_id = :tenant AND org_id = :org AND state = 'sealed'
            ORDER BY cutoff DESC, id DESC
            LIMIT 1
            """
        ),
        {"tenant": str(context.tenant_id), "org": str(context.org_id)},
    ).first()
    if row is None:
        return None
    return {"id": row[0], "cutoff": row[1]}


def _otif_identifier(
    tenant_id: UUID, org_id: UUID, period: date, definition_version: str
) -> UUID:
    return uuid5(
        OTIF_ID_NAMESPACE,
        f"{tenant_id}:{org_id}:{OTIF_CODE}:{period.isoformat()}:{definition_version}",
    )


def _definition_meta(definition: str, period: date) -> dict[str, Any]:
    """从口径文本解析版本键与生效日：格式 `key@YYYY-MM-DD|说明`。"""
    head = definition.split("|", 1)[0].split("：", 1)[0].strip()
    key = head
    effective = period
    if "@" in head:
        key, _, date_text = head.partition("@")
        try:
            effective = date.fromisoformat(date_text.strip()[:10])
        except ValueError:
            effective = period
    return {"key": key.strip(), "effective_from": effective}


def _line_progress(
    line_qty: Decimal,
    due_at: datetime,
    pods: list[tuple[Decimal, datetime]],
) -> dict[str, Any]:
    signed_total = sum((qty for qty, _ in pods), Decimal(0))
    remaining = line_qty
    complete_at: datetime | None = None
    for qty, signed_at in sorted(pods, key=lambda item: (item[1], item[0])):
        if remaining <= 0:
            break
        remaining -= qty
        if remaining <= 0:
            complete_at = signed_at
            break
    complete = complete_at is not None and signed_total >= line_qty
    on_time = complete and complete_at is not None and complete_at <= due_at
    return {
        "signed_qty": signed_total,
        "complete": complete,
        "complete_at": complete_at,
        "on_time": on_time,
    }


def _compute_otif(
    context: RequestContext,
    *,
    zone: ZoneInfo,
    period: date,
    cutoff: datetime,
    include_details: bool,
) -> dict[str, Any]:
    month_start = _month_floor(period)
    month_end = _next_month(month_start)
    start_local = datetime.combine(month_start, time.min, tzinfo=zone)
    end_local = datetime.combine(month_end, time.min, tzinfo=zone)
    tenant = str(context.tenant_id)
    org = str(context.org_id)

    due_rows = context.session.execute(
        text(
            """
            SELECT s.id, s.order_no, s.customer, l.id, l.due_at, l.qty, l.seq
            FROM plan.line l
            JOIN plan.sales s ON s.tenant_id = l.tenant_id AND s.id = l.sales_id
            WHERE l.tenant_id = :tenant AND s.org_id = :org
              AND l.due_at >= :start_at AND l.due_at < :end_at AND l.due_at <= :cutoff
            ORDER BY s.order_no, l.seq, l.id
            """
        ),
        {
            "tenant": tenant,
            "org": org,
            "start_at": start_local,
            "end_at": end_local,
            "cutoff": cutoff,
        },
    ).all()
    order_ids = list(dict.fromkeys(row[0] for row in due_rows))
    if not order_ids:
        return {
            "period": month_start,
            "numerator": 0,
            "denominator": 0,
            "result": None,
            "applicable": False,
            "detail_ids": [],
            "details": [],
            "detail_total": 0,
            "detail_truncated": False,
            "cutoff": cutoff,
            "window_start": start_local,
            "window_end": end_local,
        }

    placeholders = [f":order_{index}" for index in range(len(order_ids))]
    order_params: dict[str, Any] = {"tenant": tenant}
    for index, order_id in enumerate(order_ids):
        order_params[f"order_{index}"] = str(order_id)
    all_lines = context.session.execute(
        text(
            f"""
            SELECT s.id, s.order_no, s.customer, l.id, l.due_at, l.qty, l.seq
            FROM plan.line l
            JOIN plan.sales s ON s.tenant_id = l.tenant_id AND s.id = l.sales_id
            WHERE l.tenant_id = :tenant AND s.id IN ({", ".join(placeholders)})
            ORDER BY s.order_no, l.seq, l.id
            """
        ),
        order_params,
    ).all()
    line_ids = [row[3] for row in all_lines]
    line_placeholders = [f":line_{index}" for index in range(len(line_ids))]
    pod_params: dict[str, Any] = {"tenant": tenant, "cutoff": cutoff}
    for index, line_id in enumerate(line_ids):
        pod_params[f"line_{index}"] = str(line_id)
    pod_rows = context.session.execute(
        text(
            f"""
            SELECT line_id, qty, signed_at
            FROM plan.pod
            WHERE tenant_id = :tenant AND line_id IN ({", ".join(line_placeholders)})
              AND signed_at <= :cutoff
            ORDER BY line_id, signed_at, id
            """
        ),
        pod_params,
    ).all()
    pods_by_line: dict[UUID, list[tuple[Decimal, datetime]]] = {}
    for line_id, qty, signed_at in pod_rows:
        pods_by_line.setdefault(line_id, []).append((Decimal(qty), signed_at))

    orders: dict[UUID, dict[str, Any]] = {}
    for sales_id, order_no, customer, line_id, due_at, qty, _seq in all_lines:
        order = orders.setdefault(
            sales_id,
            {
                "order_id": sales_id,
                "order_no": order_no,
                "customer": customer,
                "lines": [],
            },
        )
        line_qty = Decimal(qty)
        progress = _line_progress(line_qty, due_at, pods_by_line.get(line_id, []))
        order["lines"].append(
            {
                "line_id": line_id,
                "due_at": due_at,
                "qty": line_qty,
                "signed_qty": progress["signed_qty"],
                "complete_at": progress["complete_at"],
                "complete": progress["complete"],
                "on_time": progress["on_time"],
            }
        )

    due_order_ids = {row[0] for row in due_rows}
    denominator = len(due_order_ids)
    numerator = 0
    details: list[dict[str, Any]] = []
    for sales_id in order_ids:
        if sales_id not in due_order_ids:
            continue
        order = orders[sales_id]
        lines = order["lines"]
        all_complete = all(line["complete"] for line in lines)
        order_on_time = all(line["on_time"] for line in lines)
        if order_on_time:
            numerator += 1
        signed_total = sum((line["signed_qty"] for line in lines), Decimal(0))
        order_qty = sum((line["qty"] for line in lines), Decimal(0))
        missing_qty = sum(
            (max(Decimal(0), line["qty"] - line["signed_qty"]) for line in lines), Decimal(0)
        )
        if order_on_time:
            status = "on_time"
        elif all_complete:
            status = "late"
        elif signed_total > 0:
            status = "partial"
        else:
            status = "unsigned"
        due_in_period = [line["due_at"] for line in lines if line["due_at"] >= start_local and line["due_at"] < end_local]
        order_due = max(due_in_period) if due_in_period else max(line["due_at"] for line in lines)
        detail = {
            "order_id": str(order["order_id"]),
            "order_no": order["order_no"],
            "customer": order["customer"],
            "due_at": order_due.isoformat(),
            "status": status,
            "order_qty": _fmt_count(order_qty),
            "signed_qty": _fmt_count(signed_total),
            "missing_qty": _fmt_count(missing_qty),
            "lines": [
                {
                    "line_id": str(line["line_id"]),
                    "due_at": line["due_at"].isoformat(),
                    "qty": _fmt_count(line["qty"]),
                    "signed_qty": _fmt_count(line["signed_qty"]),
                    "complete_at": line["complete_at"].isoformat() if line["complete_at"] else None,
                    "on_time": line["on_time"],
                }
                for line in lines
            ],
        }
        details.append(detail)

    result: Decimal | None = None
    if denominator > 0:
        result = (Decimal(numerator) / Decimal(denominator) * Decimal(100)).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
    truncated = len(details) > MAX_DETAILS
    limited_details = details[:MAX_DETAILS] if include_details else []
    return {
        "period": month_start,
        "numerator": numerator,
        "denominator": denominator,
        "result": result,
        "applicable": denominator > 0,
        "detail_ids": [detail["order_id"] for detail in details[:MAX_DETAILS]],
        "details": limited_details,
        "detail_total": denominator,
        "detail_truncated": truncated,
        "cutoff": cutoff,
        "window_start": start_local,
        "window_end": end_local,
    }


def _digest_row(row: dict[str, Any]) -> str:
    payload = {key: value for key, value in row.items() if key != "digest"}
    return digest("indicator-row/v1", payload)


def _otif_row(
    context: RequestContext,
    *,
    zone: ZoneInfo,
    period: date,
    cutoff: datetime,
    include_details: bool,
) -> dict[str, Any]:
    computed = _compute_otif(
        context,
        zone=zone,
        period=period,
        cutoff=cutoff,
        include_details=include_details,
    )
    effective_period = computed["period"]
    row: dict[str, Any] = {
        "id": str(
            _otif_identifier(
                context.tenant_id,
                context.org_id,
                effective_period,
                OTIF_DEFINITION_VERSION,
            )
        ),
        "row_ver": 1,
        "metric_code": OTIF_CODE,
        "formula": OTIF_FORMULA,
        "unit": "%",
        "numerator": _fmt_count(computed["numerator"]),
        "denominator": _fmt_count(computed["denominator"]),
        "detail_ids": computed["detail_ids"],
        "period": effective_period.isoformat(),
        "target": _fmt_2(OTIF_TARGET),
        "applicable": computed["applicable"],
        "definition_version": OTIF_DEFINITION_VERSION,
        "definition_effective_from": OTIF_EFFECTIVE_FROM.isoformat(),
        "basis": {
            "definition_version": OTIF_DEFINITION_VERSION,
            "effective_from": OTIF_EFFECTIVE_FROM.isoformat(),
            "timezone": str(zone),
            "sign_source": "plan.pod 有效签收行（按 signed_at 累计签收量，分批签收取齐套时刻）",
            "due_scope": (
                f"plan.sales.org_id={context.org_id}，plan.line.due_at ∈ "
                f"[{computed['window_start'].isoformat()}, {computed['window_end'].isoformat()}) "
                f"且 due_at <= {cutoff.isoformat()}"
            ),
            "exclusions": [
                "排除非本组织销售订单",
                "排除承诺交期不在业务期内或尚未到期的订单",
                "未签收、部分签收与逾期签收订单保留在分母，不得按零剔除",
                "逾期后取消或改期不得直接移出分母；按当前承诺交期归期并保留未签收记录",
                "订单任意一行未按期足量签收，该订单不计入分子",
            ],
        },
        "detail_total": computed["detail_total"],
        "detail_truncated": computed["detail_truncated"],
    }
    if computed["applicable"] and computed["result"] is not None:
        result_decimal = Decimal(computed["result"])
        row["result"] = _fmt_2(result_decimal)
        row["deviation_pp"] = _signed_2(result_decimal - OTIF_TARGET)
        row["applicability_note"] = "按当前授权组织与实际到期订单计算"
    else:
        row["applicability_note"] = "不适用：所选业务期没有已到期的有效订单（分母为 0），不得显示为满分"
    if include_details:
        row["denominator_details"] = computed["details"]
    row["digest"] = _digest_row(row)
    return row


def _stored_row(row: Any) -> dict[str, Any]:
    (
        metric_id,
        row_ver,
        code,
        definition,
        period,
        dimensions,
        numerator,
        denominator,
        unit,
        snapshot_id,
    ) = row
    num = Decimal(numerator)
    den = Decimal(denominator) if denominator is not None else None
    period_date = period if isinstance(period, date) else date.fromisoformat(str(period))
    meta = _definition_meta(definition, period_date)
    mapped: dict[str, Any] = {
        "id": str(metric_id),
        "row_ver": int(row_ver),
        "metric_code": code,
        "formula": definition,
        "unit": unit,
        "numerator": _fmt_count(num),
        "detail_ids": [],
        "period": period_date.isoformat(),
        "definition_version": meta["key"] or definition[:200],
        "definition_effective_from": meta["effective_from"].isoformat(),
        "basis": {
            "source": "gov.metric",
            "snapshot_id": str(snapshot_id),
            "dimensions": dimensions,
            "definition": definition,
        },
    }
    if den is not None:
        mapped["denominator"] = _fmt_count(den)
    if den is not None and den == 0:
        mapped["applicable"] = False
        mapped["applicability_note"] = "不适用：分母为 0"
    elif den is not None:
        mapped["applicable"] = True
        value = num / den
        if unit.strip() in ("%", "percent", "percentage"):
            mapped["result"] = _fmt_2(value * Decimal(100))
        else:
            mapped["result"] = _fmt_count(value.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP))
    else:
        mapped["applicable"] = True
        mapped["result"] = _fmt_count(num)
    if code.upper() == OTIF_CODE:
        mapped["target"] = _fmt_2(OTIF_TARGET)
        if mapped.get("applicable") and "result" in mapped:
            mapped["deviation_pp"] = _signed_2(Decimal(mapped["result"]) - OTIF_TARGET)
    mapped["digest"] = _digest_row(mapped)
    return mapped


def _stored_row_by_id(
    context: RequestContext, metric_id: UUID
) -> dict[str, Any] | None:
    row = context.session.execute(
        text(
            """
            SELECT m.id, m.row_ver, m.code, m.definition, m.period, m.dimensions,
                   m.numerator, m.denominator, m.unit, m.snapshot_id
            FROM gov.metric m
            JOIN gov.snapshot gs ON gs.tenant_id = m.tenant_id AND gs.id = m.snapshot_id
            WHERE m.tenant_id = :tenant AND m.id = :id AND gs.org_id = :org
            """
        ),
        {
            "tenant": str(context.tenant_id),
            "org": str(context.org_id),
            "id": str(metric_id),
        },
    ).first()
    return _stored_row(row) if row is not None else None


def _candidate_periods(
    context: RequestContext,
    *,
    zone: ZoneInfo,
    around: date,
) -> list[date]:
    rows = context.session.execute(
        text(
            """
            SELECT DISTINCT l.due_at
            FROM plan.line l
            JOIN plan.sales s ON s.tenant_id = l.tenant_id AND s.id = l.sales_id
            WHERE l.tenant_id = :tenant AND s.org_id = :org
            """
        ),
        {"tenant": str(context.tenant_id), "org": str(context.org_id)},
    ).all()
    months: set[date] = {
        _shift_month(_month_floor(around), delta) for delta in range(-24, 25)
    }
    for (due_at,) in rows:
        if isinstance(due_at, datetime):
            months.add(_month_floor(due_at.astimezone(zone).date()))
    return sorted(months)


def _resolve_computed_period_by_id(
    context: RequestContext,
    *,
    zone: ZoneInfo,
    metric_id: UUID,
    around: date,
    cutoff: datetime,
) -> tuple[date, dict[str, Any]] | None:
    for candidate in _candidate_periods(context, zone=zone, around=around):
        candidate_id = _otif_identifier(
            context.tenant_id, context.org_id, candidate, OTIF_DEFINITION_VERSION
        )
        if candidate_id == metric_id:
            summary = _compute_otif(
                context,
                zone=zone,
                period=candidate,
                cutoff=cutoff,
                include_details=False,
            )
            return candidate, summary
    return None


def _comparison(
    *,
    current_row: dict[str, Any],
    base_row: dict[str, Any],
) -> dict[str, Any]:
    current_meta = _definition_meta(
        str(current_row.get("formula", "")),
        date.fromisoformat(str(current_row["period"])),
    )
    current_key = str(current_row.get("definition_version") or current_meta["key"])
    current_effective = date.fromisoformat(str(current_row.get("definition_effective_from")))
    base_key = str(base_row.get("definition_version") or base_row.get("formula"))
    base_period = str(base_row["period"])
    base_effective = date.fromisoformat(str(base_row.get("definition_effective_from") or base_period))
    comparable = current_key == base_key
    result: dict[str, Any] = {
        "base_id": str(base_row["id"]),
        "base_period": base_period,
        "base_metric_code": str(base_row["metric_code"]),
        "base_definition_version": base_key,
        "base_effective_from": base_effective.isoformat(),
        "base_applicable": bool(base_row.get("applicable", False)),
        "current_definition_version": current_key,
        "current_effective_from": current_effective.isoformat(),
        "comparable": comparable,
    }
    if base_row.get("result") is not None:
        result["base_result"] = str(base_row["result"])
    if not comparable:
        change_date = max(current_effective, base_effective)
        result["change_date"] = change_date.isoformat()
        result["reason"] = (
            f"口径版本不同（本期 {current_key}，基期 {base_key}），"
            f"自 {change_date.isoformat()} 起口径发生变化，跨期不可比"
        )
        return result
    if not current_row.get("applicable") or not base_row.get("applicable"):
        result["reason"] = "基期或本期不适用（无到期订单），无法计算百分点差"
        return result
    if current_row.get("result") is None or base_row.get("result") is None:
        result["reason"] = "缺少可比较的指标结果"
        return result
    difference = Decimal(str(current_row["result"])) - Decimal(str(base_row["result"]))
    result["difference_pp"] = _signed_2(difference)
    return result


@router.get("/indicators")
def list_indicators(
    context: Annotated[RequestContext, Depends(require_permission("indicators.read"))],
    id: Annotated[UUID | None, Query()] = None,
    job_id: Annotated[UUID | None, Query()] = None,
    snapshot_id: Annotated[UUID | None, Query()] = None,
    cursor: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    from_at: Annotated[datetime | None, Query()] = None,
    to_at: Annotated[datetime | None, Query()] = None,
    metric_code: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    period: Annotated[date | None, Query()] = None,
    compare_id: Annotated[UUID | None, Query()] = None,
    history_months: Annotated[int, Query(ge=0, le=MAX_HISTORY_MONTHS)] = 0,
) -> dict[str, Any]:
    del job_id
    if from_at is not None and from_at.tzinfo is None:
        raise DomainError(400, "BAD_INPUT", "from_at 必须包含时区", field="from_at")
    if to_at is not None and to_at.tzinfo is None:
        raise DomainError(400, "BAD_INPUT", "to_at 必须包含时区", field="to_at")
    if from_at is not None and to_at is not None and to_at <= from_at:
        raise DomainError(400, "BAD_INPUT", "时间上界必须晚于下界", field="to_at")
    zone = _org_zone(context)
    snapshot = _resolve_snapshot(context, snapshot_id)
    as_of = snapshot["cutoff"] if snapshot is not None else datetime.now(UTC)
    if as_of.tzinfo is None:
        as_of = as_of.replace(tzinfo=UTC)

    default_period = _month_floor(datetime.now(UTC).astimezone(zone).date())
    selected_period = _month_floor(period) if period is not None else default_period
    code_filter = metric_code.strip() if metric_code else None
    include_otif = code_filter is None or code_filter.upper() in (OTIF_CODE, "ALL")

    resolved_computed_period: date | None = None
    if id is not None:
        stored_probe = _stored_row_by_id(context, id)
        if stored_probe is not None:
            include_otif = False if code_filter is not None and code_filter.upper() not in (
                "ALL",
                str(stored_probe["metric_code"]).upper(),
            ) else include_otif
        else:
            resolved = _resolve_computed_period_by_id(
                context,
                zone=zone,
                metric_id=id,
                around=selected_period,
                cutoff=as_of,
            )
            if resolved is None:
                raise DomainError(404, "NOT_VISIBLE", "指标记录不存在或不可见", field="id")
            resolved_computed_period = resolved[0]
            selected_period = resolved_computed_period
            include_otif = True
            code_filter = OTIF_CODE

    items: list[dict[str, Any]] = []
    computed_row: dict[str, Any] | None = None
    if include_otif and (id is None or resolved_computed_period is not None):
        computed_row = _otif_row(
            context,
            zone=zone,
            period=selected_period,
            cutoff=as_of,
            include_details=True,
        )
        if id is not None and computed_row["id"] != str(id):
            computed_row = None
        if computed_row is not None:
            items.append(computed_row)

    stored_params: dict[str, Any] = {
        "tenant": str(context.tenant_id),
        "org": str(context.org_id),
    }
    stored_clauses = [
        "m.tenant_id = :tenant",
        "gs.org_id = :org",
    ]
    if id is not None:
        stored_clauses.append("m.id = :id")
        stored_params["id"] = str(id)
    if snapshot_id is not None:
        stored_clauses.append("m.snapshot_id = :snapshot")
        stored_params["snapshot"] = str(snapshot_id)
    if code_filter:
        upper_code = code_filter.upper()
        if upper_code == OTIF_CODE:
            stored_clauses.append("upper(m.code) = 'OTIF'")
        elif upper_code != "ALL":
            stored_clauses.append("m.code = :code")
            stored_params["code"] = code_filter
    if id is None:
        stored_clauses.append("m.period = :period")
        stored_params["period"] = selected_period
    if from_at is not None:
        stored_clauses.append("m.created_at >= :from_at")
        stored_params["from_at"] = from_at
    if to_at is not None:
        stored_clauses.append("m.created_at <= :to_at")
        stored_params["to_at"] = to_at
    stored_query = (
        """
        SELECT m.id, m.row_ver, m.code, m.definition, m.period, m.dimensions,
               m.numerator, m.denominator, m.unit, m.snapshot_id
        FROM gov.metric m
        JOIN gov.snapshot gs ON gs.tenant_id = m.tenant_id AND gs.id = m.snapshot_id
        WHERE """
        + " AND ".join(stored_clauses)
        + " ORDER BY m.code, m.definition, m.period, m.id"
    )
    stored_rows = context.session.execute(text(stored_query), stored_params).all()
    for stored in stored_rows:
        mapped = _stored_row(stored)
        if computed_row is not None and (
            mapped["metric_code"] == OTIF_CODE and mapped["period"] == computed_row["period"]
        ):
            continue
        if code_filter and code_filter.upper() not in ("ALL", str(mapped["metric_code"]).upper()):
            continue
        items.append(mapped)

    # compare_id 解析：优先 gov.metric 行，再按确定性编号在已到期月份中定位计算型 OTIF
    base_row: dict[str, Any] | None = None
    if compare_id is not None:
        base_row = _stored_row_by_id(context, compare_id)
        if base_row is None:
            resolved_base = _resolve_computed_period_by_id(
                context,
                zone=zone,
                metric_id=compare_id,
                around=selected_period,
                cutoff=as_of,
            )
            if resolved_base is None:
                raise DomainError(
                    404, "NOT_VISIBLE", "对比指标记录不存在或不可见", field="compare_id"
                )
            base_row = _otif_row(
                context,
                zone=zone,
                period=resolved_base[0],
                cutoff=as_of,
                include_details=False,
            )
        target_row = computed_row or (items[0] if items else None)
        if target_row is not None:
            target_row["comparison"] = _comparison(current_row=target_row, base_row=base_row)
            target_row["digest"] = _digest_row(target_row)

    offset = _decode_offset(cursor) if cursor else 0
    page_items = items[offset : offset + limit]
    response: dict[str, Any] = {
        "items": page_items,
        "trace": context.trace,
        "as_of": as_of.isoformat(),
        "stale": False,
        "redacted": [],
    }
    if snapshot is not None:
        response["snapshot_id"] = str(snapshot["id"])
    if offset + limit < len(items):
        response["next_cursor"] = _encode_offset(offset + limit)

    if history_months > 0 and include_otif and id is None:
        trend: list[dict[str, Any]] = []
        start_period = _shift_month(selected_period, -(history_months - 1))
        for index in range(history_months):
            trend_period = _shift_month(start_period, index)
            summary_period = trend_period
            summary = _compute_otif(
                context,
                zone=zone,
                period=summary_period,
                cutoff=as_of,
                include_details=False,
            )
            if summary["applicable"] and summary["result"] is not None:
                result_value = Decimal(summary["result"])
                piece: dict[str, Any] = {
                    "id": str(
                        _otif_identifier(
                            context.tenant_id,
                            context.org_id,
                            trend_period,
                            OTIF_DEFINITION_VERSION,
                        )
                    ),
                    "period": trend_period.isoformat(),
                    "metric_code": OTIF_CODE,
                    "numerator": _fmt_count(summary["numerator"]),
                    "denominator": _fmt_count(summary["denominator"]),
                    "result": _fmt_2(result_value),
                    "applicable": True,
                    "target": _fmt_2(OTIF_TARGET),
                    "deviation_pp": _signed_2(result_value - OTIF_TARGET),
                    "definition_version": OTIF_DEFINITION_VERSION,
                    "definition_effective_from": OTIF_EFFECTIVE_FROM.isoformat(),
                }
            else:
                piece = {
                    "id": str(
                        _otif_identifier(
                            context.tenant_id,
                            context.org_id,
                            trend_period,
                            OTIF_DEFINITION_VERSION,
                        )
                    ),
                    "period": trend_period.isoformat(),
                    "metric_code": OTIF_CODE,
                    "numerator": _fmt_count(summary["numerator"]),
                    "denominator": _fmt_count(summary["denominator"]),
                    "applicable": False,
                    "target": _fmt_2(OTIF_TARGET),
                    "applicability_note": "不适用：该业务期无到期订单",
                    "definition_version": OTIF_DEFINITION_VERSION,
                    "definition_effective_from": OTIF_EFFECTIVE_FROM.isoformat(),
                }
            trend.append(piece)
        response["trend"] = trend
    return response
