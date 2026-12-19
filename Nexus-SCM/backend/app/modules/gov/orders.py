"""采购与订单 / 订单履约：订单组去重、行级风险敞口、报告币种换算与部分取消核对。

口径：
- 订单笔数按订单头 plan.sales 去重，行明细保留订单行；
- 风险数量按订单行聚合：同一风险多条路径取最大影响量（路径是证据不是数量），
  多风险合计后与未交量 open_qty 取较小值，风险数量不超过未履约数量；
- 敞口 = 风险数量 × 净单价；报告币种敞口 = 逐行按指定汇率日 fin.fx 锁定汇率折算，
  缺少当日授权汇率时保留原币、标记 missing_rate 且不给出不完整合计，禁止按 1:1 折算；
- 已批准取消量 = 原始订购量 − 未交量 − 累计有效签收量，不参与风险敞口；
- 金额/价格字段需字段权限，无权时脱敏且不返回合计。
"""

from __future__ import annotations

import base64
import re
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Annotated, Any
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, Query
from sqlalchemy import text

from app.core.authorization import Scope
from app.core.canonical import digest
from app.core.deps import RequestContext, current_scope, require_permission
from app.core.errors import DomainError

router = APIRouter(tags=["采购与订单"])
DEFAULT_LIMIT = 30
MAX_LIMIT = 100
CURRENCY_PATTERN = re.compile(r"^[A-Z]{3}$")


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


def _num_text(value: Decimal | int | str | None) -> str:
    if value is None:
        return "0"
    number = value if isinstance(value, Decimal) else Decimal(str(value))
    if number == 0:
        return "0"
    text = format(number.normalize(), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def _decimal(value: Any) -> Decimal:
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def _org_zone(context: RequestContext) -> ZoneInfo:
    row = context.session.execute(
        text("SELECT zone FROM gov.org WHERE tenant_id = :tenant AND id = :org"),
        {"tenant": str(context.tenant_id), "org": str(context.org_id)},
    ).first()
    name = row[0] if row and row[0] else "UTC"
    try:
        return ZoneInfo(name)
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
            raise DomainError(422, "RULE_FAILED", "快照未封存，不能用于订单履约口径", field="snapshot_id")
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


def _money_redaction(scope: Scope) -> bool:
    return not (scope.allows_field("price") and scope.allows_field("amount"))


@router.get("/orders")
def list_orders(
    context: Annotated[RequestContext, Depends(require_permission("orders.read"))],
    scope: Annotated[Scope, Depends(current_scope)],
    id: Annotated[UUID | None, Query()] = None,
    job_id: Annotated[UUID | None, Query()] = None,
    snapshot_id: Annotated[UUID | None, Query()] = None,
    cursor: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    from_at: Annotated[datetime | None, Query()] = None,
    to_at: Annotated[datetime | None, Query()] = None,
    customer: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    order_no: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    currency: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    report_currency: Annotated[str | None, Query(min_length=3, max_length=3)] = None,
    rate_day: Annotated[date | None, Query()] = None,
) -> dict[str, Any]:
    del job_id
    report_cur = (report_currency or "CNY").strip()
    if not CURRENCY_PATTERN.match(report_cur):
        raise DomainError(400, "BAD_INPUT", "报告币种须为三位大写币种", field="report_currency")
    filter_currency = currency.strip() if currency else None
    if filter_currency is not None and not CURRENCY_PATTERN.match(filter_currency):
        raise DomainError(400, "BAD_INPUT", "原币种须为三位大写币种", field="currency")
    for name, moment in (("from_at", from_at), ("to_at", to_at)):
        if moment is not None and moment.tzinfo is None:
            raise DomainError(400, "BAD_INPUT", f"{name} 必须包含时区", field=name)
    if from_at is not None and to_at is not None and to_at <= from_at:
        raise DomainError(400, "BAD_INPUT", "时间上界必须晚于下界", field="to_at")

    zone = _org_zone(context)
    snapshot = _resolve_snapshot(context, snapshot_id)
    as_of = snapshot["cutoff"] if snapshot is not None else datetime.now(UTC)
    if as_of.tzinfo is None:
        as_of = as_of.replace(tzinfo=UTC)
    effective_rate_day = rate_day or as_of.astimezone(zone).date()
    price_allowed = not _money_redaction(scope)

    clauses = ["l.tenant_id = :tenant", "s.org_id = :org"]
    params: dict[str, Any] = {
        "tenant": str(context.tenant_id),
        "org": str(context.org_id),
        "as_of": as_of,
    }
    if id is not None:
        clauses.append("l.id = :id")
        params["id"] = str(id)
    if customer:
        clauses.append("s.customer = :customer")
        params["customer"] = customer
    if order_no:
        clauses.append("s.order_no = :order_no")
        params["order_no"] = order_no
    if filter_currency:
        clauses.append("l.currency = :currency")
        params["currency"] = filter_currency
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
                SELECT s.id AS order_id, s.order_no, s.customer, l.id AS line_id,
                       l.material_id, l.seq, l.due_at, l.qty, l.open_qty, l.price,
                       l.currency, l.row_ver
                FROM plan.line l
                JOIN plan.sales s ON s.tenant_id = l.tenant_id AND s.id = l.sales_id
                WHERE """
                + " AND ".join(clauses)
                + " ORDER BY l.due_at, s.order_no, l.seq, l.id"
            ),
            params,
        )
        .mappings()
        .all()
    )
    if id is not None and not rows:
        raise DomainError(404, "NOT_VISIBLE", "订单行不存在或不可见", field="id")

    line_ids = [str(row["line_id"]) for row in rows]
    signed_by_line: dict[UUID, Decimal] = {}
    impacts_by_line: dict[UUID, list[dict[str, Any]]] = {}
    if line_ids:
        pod_rows = context.session.execute(
            text(
                """
                SELECT line_id, COALESCE(SUM(qty), 0)
                FROM plan.pod
                WHERE tenant_id = :tenant AND line_id = ANY(CAST(:lines AS uuid[]))
                  AND signed_at <= :as_of
                GROUP BY line_id
                """
            ),
            {"tenant": str(context.tenant_id), "lines": line_ids, "as_of": as_of},
        ).all()
        signed_by_line = {line_id: _decimal(total) for line_id, total in pod_rows}
        impact_sql = """
            SELECT i.line_id, i.risk_id, i.qty, i.path_key, i.from_at, i.end_at, r.level
            FROM risk.impact i
            JOIN risk.risk r ON r.tenant_id = i.tenant_id AND r.id = i.risk_id
            WHERE i.tenant_id = :tenant AND r.org_id = :org
              AND i.line_id = ANY(CAST(:lines AS uuid[]))
            """
        impact_params: dict[str, Any] = {
            "tenant": str(context.tenant_id),
            "org": str(context.org_id),
            "lines": line_ids,
        }
        if snapshot is not None:
            impact_sql += " AND i.snapshot_id = :snapshot"
            impact_params["snapshot"] = str(snapshot["id"])
        impact_sql += " ORDER BY i.line_id, r.level DESC, i.risk_id, i.path_key, i.from_at"
        for impact in context.session.execute(text(impact_sql), impact_params).mappings().all():
            impacts_by_line.setdefault(impact["line_id"], []).append(
                {
                    "risk_id": str(impact["risk_id"]),
                    "level": int(impact["level"]),
                    "path_key": impact["path_key"],
                    "qty": _decimal(impact["qty"]),
                    "from_at": impact["from_at"],
                    "end_at": impact["end_at"],
                }
            )

    fx_rates: dict[str, Decimal] = {}
    if snapshot is not None:
        fx_rows = context.session.execute(
            text(
                """
                SELECT currency, rate
                FROM fin.fx
                WHERE tenant_id = :tenant AND snapshot_id = :snapshot
                  AND target = :target AND rate_day = :rate_day
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "snapshot": str(snapshot["id"]),
                "target": report_cur,
                "rate_day": effective_rate_day,
            },
        ).all()
        fx_rates = {currency: _decimal(rate) for currency, rate in fx_rows}

    computed: list[dict[str, Any]] = []
    redacted_fields: list[str] = []
    for row in rows:
        line_id = row["line_id"]
        qty = _decimal(row["qty"])
        open_qty = _decimal(row["open_qty"])
        signed_qty = signed_by_line.get(line_id, Decimal(0))
        cancelled_qty = max(Decimal(0), qty - open_qty - signed_qty)
        line_impacts = impacts_by_line.get(line_id, [])
        max_by_risk: dict[str, Decimal] = {}
        risk_level = 0
        for impact in line_impacts:
            risk_id = impact["risk_id"]
            max_by_risk[risk_id] = max(max_by_risk.get(risk_id, Decimal(0)), impact["qty"])
            risk_level = max(risk_level, int(impact["level"]))
        risk_qty = min(open_qty, sum(max_by_risk.values(), Decimal(0)))
        if open_qty == 0:
            fulfillment_state = (
                "cancelled" if signed_qty == 0 and cancelled_qty > 0 else "completed"
            )
        elif signed_qty > 0:
            fulfillment_state = "partial"
        else:
            fulfillment_state = "open"

        item: dict[str, Any] = {
            "id": str(line_id),
            "row_ver": int(row["row_ver"]),
            "order_id": str(row["order_id"]),
            "order_no": row["order_no"],
            "customer": row["customer"],
            "line_id": str(line_id),
            "line_seq": int(row["seq"]),
            "material_id": str(row["material_id"]),
            "qty": _num_text(qty),
            "open_qty": _num_text(open_qty),
            "signed_qty": _num_text(signed_qty),
            "cancelled_qty": _num_text(cancelled_qty),
            "due_at": row["due_at"].isoformat(),
            "risk_qty": _num_text(risk_qty),
            "risk_level": risk_level,
            "risk_count": len(max_by_risk),
            "fulfillment_state": fulfillment_state,
            "report_currency": report_cur,
            "rate_day": effective_rate_day.isoformat(),
            "impacts": [
                {
                    "risk_id": impact["risk_id"],
                    "level": impact["level"],
                    "path_key": impact["path_key"],
                    "qty": _num_text(impact["qty"]),
                    "from_at": impact["from_at"].isoformat(),
                    "end_at": impact["end_at"].isoformat(),
                }
                for impact in line_impacts[:100]
            ],
        }
        price_raw = row["price"]
        line_currency = row["currency"]
        if price_raw is None:
            item["pricing_state"] = "missing_price"
            item["exposure_missing_rate"] = False
        else:
            price = _decimal(price_raw)
            item["pricing_state"] = "priced"
            if price_allowed:
                item["price"] = _num_text(price)
                item["currency"] = line_currency
                exposure = risk_qty * price
                item["exposure"] = _num_text(exposure)
            if line_currency == report_cur:
                rate: Decimal | None = Decimal(1)
            else:
                rate = fx_rates.get(line_currency)
            missing_rate = line_currency != report_cur and rate is None
            item["exposure_missing_rate"] = missing_rate
            if not missing_rate and rate is not None and price_allowed:
                item["rate"] = _num_text(rate)
                item["exposure_report"] = _num_text((risk_qty * price) * rate)
            if rate is not None and not price_allowed:
                item["rate"] = _num_text(rate)
        item["digest"] = ""
        digest_payload = {k: v for k, v in item.items() if k != "digest"}
        item["digest"] = digest("order-row/v1", digest_payload)
        computed.append(
            {
                "item": item,
                "order_id": row["order_id"],
                "customer": row["customer"],
                "line_id": line_id,
                "open_qty": open_qty,
                "priced": price_raw is not None,
                "currency": line_currency,
                "risk_qty": risk_qty,
                "price": _decimal(price_raw) if price_raw is not None else None,
                "rate": (
                    Decimal(1)
                    if line_currency == report_cur
                    else fx_rates.get(line_currency)
                    if line_currency is not None
                    else None
                ),
                "missing_price": price_raw is None,
                "missing_rate": (
                    price_raw is not None
                    and line_currency is not None
                    and line_currency != report_cur
                    and fx_rates.get(line_currency) is None
                ),
            }
        )

    if not price_allowed and computed:
        redacted_fields = ["price", "exposure", "exposure_report"]

    # 过滤后的完整汇总（不受分页影响）
    def build_summary(entries: list[dict[str, Any]]) -> dict[str, Any]:
        currency_totals: dict[str, Decimal] = {}
        missing_rate_groups: dict[str, dict[str, Any]] = {}
        total_report = Decimal(0)
        missing_prices = 0
        order_ids: set[UUID] = set()
        groups_map: dict[str, dict[str, Any]] = {}
        for entry in entries:
            order_ids.add(entry["order_id"])
            customer_name = entry["customer"]
            group = groups_map.setdefault(
                customer_name,
                {
                    "customer": customer_name,
                    "order_ids": set(),
                    "line_count": 0,
                    "currency_totals": {},
                    "missing_rate_currencies": set(),
                    "missing_prices": 0,
                },
            )
            group["order_ids"].add(entry["order_id"])
            group["line_count"] += 1
            if entry["missing_price"]:
                missing_prices += 1
                group["missing_prices"] += 1
                continue
            price = entry["price"]
            exposure = entry["risk_qty"] * price
            currency = str(entry["currency"])
            currency_totals[currency] = currency_totals.get(currency, Decimal(0)) + exposure
            group["currency_totals"][currency] = (
                group["currency_totals"].get(currency, Decimal(0)) + exposure
            )
            if entry["missing_rate"]:
                group["missing_rate_currencies"].add(currency)
                bucket = missing_rate_groups.setdefault(
                    currency,
                    {
                        "currency": currency,
                        "target": report_cur,
                        "rate_day": effective_rate_day.isoformat(),
                        "exposure": Decimal(0),
                        "line_count": 0,
                    },
                )
                bucket["exposure"] += exposure
                bucket["line_count"] += 1
                continue
            rate = entry["rate"]
            if rate is not None:
                total_report += exposure * rate
        complete = missing_prices == 0 and not missing_rate_groups
        group_items: list[dict[str, Any]] = []
        for customer_name in sorted(groups_map):
            group = groups_map[customer_name]
            group_item: dict[str, Any] = {
                "customer": customer_name,
                "order_count": len(group["order_ids"]),
                "line_count": group["line_count"],
                "total_complete": group["missing_prices"] == 0
                and not group["missing_rate_currencies"],
                "missing_prices": group["missing_prices"],
                "missing_rate_currencies": sorted(group["missing_rate_currencies"]),
            }
            if price_allowed:
                group_total = Decimal(0)
                for entry in entries:
                    if entry["customer"] != customer_name:
                        continue
                    if entry["missing_price"] or entry["missing_rate"]:
                        continue
                    rate_value = entry["rate"]
                    if rate_value is not None:
                        group_total += entry["risk_qty"] * entry["price"] * rate_value
                group_item["currency_totals"] = [
                    {"currency": code, "amount": _num_text(amount)}
                    for code, amount in sorted(group["currency_totals"].items())
                ]
                if group_item["total_complete"]:
                    group_item["total_exposure_report"] = _num_text(group_total)
            group_items.append(group_item)
        summary: dict[str, Any] = {
            "report_currency": report_cur,
            "rate_day": effective_rate_day.isoformat(),
            "order_count": len(order_ids),
            "line_count": len(entries),
            "customer_count": len(groups_map),
            "total_complete": complete,
            "missing_prices": missing_prices,
            "missing_rates": [
                {
                    "currency": bucket["currency"],
                    "target": bucket["target"],
                    "rate_day": bucket["rate_day"],
                    "line_count": bucket["line_count"],
                    **(
                        {"exposure": _num_text(bucket["exposure"])}
                        if price_allowed
                        else {}
                    ),
                }
                for _, bucket in sorted(missing_rate_groups.items())
            ],
            "groups": group_items,
        }
        if price_allowed:
            summary["currency_totals"] = [
                {"currency": code, "amount": _num_text(amount)}
                for code, amount in sorted(currency_totals.items())
            ]
            if complete:
                summary["total_exposure_report"] = _num_text(total_report)
        return summary

    summary = build_summary(computed)

    offset = _decode_offset(cursor) if cursor else 0
    page_entries = computed[offset : offset + limit]
    items = [entry["item"] for entry in page_entries]
    response: dict[str, Any] = {
        "items": items,
        "trace": context.trace,
        "as_of": as_of.isoformat(),
        "stale": False,
        "redacted": redacted_fields,
        "summary": summary,
    }
    if snapshot is not None:
        response["snapshot_id"] = str(snapshot["id"])
    if offset + limit < len(computed):
        response["next_cursor"] = _encode_offset(offset + limit)
    return response
