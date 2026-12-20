"""业务价值 / ROI 分析：投入汇总、确认直接节省 ROI、兑现率与投入情景试算、回收期。

口径：
- 项目、一次性投入/持续成本与逐月净现金流来自冻结快照内 gov.metric（code 分别以
  ROI_INVESTMENT（definition=one_time/recurring）与 ROI_CASHFLOW（definition=net_cashflow）
  记录，dimensions JSON 含 org_id/project/project_id）；一次性与经常性成本分别汇总，
  每条记录只计一次，不重复；
- 确认直接节省只取 fin.benefit kind='direct' 且归属该组织快照/项目对应 cohort 的净额
  （gross - cost - residual - overlap，负值保留）；估算避免损失 kind='estimate' 独立展示，
  不进入确认 ROI；
- 多币种按快照 fin.fx 快照截止日（或之前最近一日）锁定汇率折算到报告币种；缺少汇率时
  标记 missing_rate 且不输出完整 ROI/回收期，不按 1:1 折算；
- ROI = (同期确认直接节省 - 项目总投入) ÷ 项目总投入 × 100%，保留一位小数；投入为零
  ROI 不适用，不输出虚假回报率；
- 回收期以实际逐月净现金流累计首次覆盖投入的月份计（初始投资记负），未覆盖或无现金流
  数据时不显示虚假回收期；回收期不能直接由确认收益推导；
- 兑现率（realization 0~1）与情景一次性/持续成本只用于隔离的 scenario 试算，不写库、
  不改变真实台账与实际字段。
"""

from __future__ import annotations

import base64
import json
import re
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Annotated, Any
from uuid import NAMESPACE_URL, UUID, uuid5

from fastapi import APIRouter, Depends, Query
from sqlalchemy import text

from app.core.audit import audit_denied
from app.core.authorization import Scope
from app.core.canonical import digest
from app.core.deps import RequestContext, current_scope, require_permission
from app.core.errors import DomainError

router = APIRouter(tags=["业务价值"])
DEFAULT_LIMIT = 30
MAX_LIMIT = 100
CURRENCY_PATTERN = re.compile(r"^[A-Z]{3}$")
NONNEG_PATTERN = re.compile(r"^(0|[1-9][0-9]{0,15})(\.[0-9]{1,6})?$")
REALIZATION_PATTERN = re.compile(r"^(0(\.[0-9]{1,9})?|1(\.0{1,9})?)$")
SIX = Decimal("0.000001")


def _num_text(value: Any) -> str:
    if value is None:
        return "0"
    number = value if isinstance(value, Decimal) else Decimal(str(value))
    if number == 0:
        return "0"
    result = format(number.normalize(), "f")
    if "." in result:
        result = result.rstrip("0").rstrip(".")
    return result


def _decimal(value: Any) -> Decimal:
    return value if isinstance(value, Decimal) else Decimal(str(value))


def _round6(value: Decimal) -> Decimal:
    return value.quantize(SIX, rounding=ROUND_HALF_UP)


def _pct(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)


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
            raise DomainError(422, "RULE_FAILED", "快照未封存，不能用于 ROI 分析", field="snapshot_id")
        return {"id": row[0], "cutoff": row[1]}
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


def _month_diff(later: date, earlier: date) -> int:
    return (later.year - earlier.year) * 12 + (later.month - earlier.month)


def _parse_optional_nonneg(value: str | None, field: str) -> Decimal | None:
    if value is None:
        return None
    if not NONNEG_PATTERN.match(value):
        raise DomainError(400, "BAD_INPUT", f"{field} 必须是非负十进制数", field=field)
    try:
        return Decimal(value)
    except InvalidOperation as exc:
        raise DomainError(400, "BAD_INPUT", f"{field} 格式无效", field=field) from exc


@router.get("/returns")
def list_returns(
    context: Annotated[RequestContext, Depends(require_permission("returns.read"))],
    scope: Annotated[Scope, Depends(current_scope)],
    id: Annotated[UUID | None, Query()] = None,
    job_id: Annotated[UUID | None, Query()] = None,
    snapshot_id: Annotated[UUID | None, Query()] = None,
    cursor: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    from_at: Annotated[datetime | None, Query()] = None,
    to_at: Annotated[datetime | None, Query()] = None,
    period: Annotated[date | None, Query()] = None,
    currency: Annotated[str | None, Query()] = None,
    realization: Annotated[str | None, Query()] = None,
    scenario_one_time: Annotated[str | None, Query()] = None,
    scenario_recurring: Annotated[str | None, Query()] = None,
) -> dict[str, Any]:
    del job_id
    if not (scope.allows_field("amount") and scope.allows_field("cost")):
        audit_denied(
            tenant_id=context.tenant_id,
            actor_id=context.principal.person_id,
            operation="returns.read",
            object_key="returns",
            reason="无金额字段权限，禁止查看 ROI 分析",
            trace=context.trace,
            org=context.org_id,
        )
        raise DomainError(403, "DENIED", "无金额字段权限，禁止查看 ROI 分析")
    for name, moment in (("from_at", from_at), ("to_at", to_at)):
        if moment is not None and moment.tzinfo is None:
            raise DomainError(400, "BAD_INPUT", f"{name} 必须包含时区", field=name)
    if from_at is not None and to_at is not None and to_at <= from_at:
        raise DomainError(400, "BAD_INPUT", "时间上界必须晚于下界", field="to_at")
    raw_currency = (currency or "CNY").strip()
    if not CURRENCY_PATTERN.match(raw_currency):
        raise DomainError(400, "BAD_INPUT", "报告币种须为三位大写币种", field="currency")
    report_currency = raw_currency
    if realization is not None and not REALIZATION_PATTERN.match(realization):
        raise DomainError(400, "BAD_INPUT", "兑现率须在 0 至 1 之间", field="realization")
    realization_value = Decimal(realization) if realization is not None else Decimal(1)
    scenario_one = _parse_optional_nonneg(scenario_one_time, "scenario_one_time")
    scenario_rec = _parse_optional_nonneg(scenario_recurring, "scenario_recurring")

    snapshot = _resolve_snapshot(context, snapshot_id)
    if snapshot is None:
        now = datetime.now(UTC)
        return {
            "items": [],
            "trace": context.trace,
            "as_of": now.isoformat(),
            "stale": False,
            "redacted": [],
            "summary": {
                "project_count": 0,
                "total_investment": "0",
                "total_realized": "0",
                "total_estimated_avoided_loss": "0",
                "total_complete": True,
                "roi_applicable": False,
                "roi_note": "投入为零，ROI 不适用",
                "currency": report_currency,
                "negative_roi_count": 0,
                "payback_applicable_count": 0,
                "zero_investment_count": 0,
                "missing_rate_count": 0,
                "note": "当前组织无封存快照",
            },
            "periods": [],
        }
    as_of = snapshot["cutoff"]
    if as_of.tzinfo is None:
        as_of = as_of.replace(tzinfo=UTC)
    as_of_day = as_of.astimezone(UTC).date()

    # 锁定快照内汇率：同币种对同目标币种取截止日或之前最近汇率日
    fx_map: dict[tuple[str, str], Decimal] = {}
    fx_day_map: dict[tuple[str, str], date] = {}
    fx_rows = (
        context.session.execute(
            text(
                """
                SELECT currency, target, rate, rate_day
                FROM fin.fx
                WHERE tenant_id = :tenant AND snapshot_id = :snapshot
                ORDER BY currency, target, rate_day DESC
                """
            ),
            {"tenant": str(context.tenant_id), "snapshot": str(snapshot["id"])},
        )
        .mappings()
        .all()
    )
    for row in fx_rows:
        key = (row["currency"], row["target"])
        if key in fx_map or row["rate_day"] > as_of_day:
            continue
        fx_map[key] = _decimal(row["rate"])
        fx_day_map[key] = row["rate_day"]

    def convert(amount: Decimal, source: str, missing: set[str]) -> Decimal | None:
        if source == report_currency:
            return amount
        rate = fx_map.get((source, report_currency))
        if rate is None:
            missing.add(source)
            return None
        return amount * rate

    metric_rows = (
        context.session.execute(
            text(
                """
                SELECT id, row_ver, code, definition, period, dimensions, numerator, unit
                FROM gov.metric
                WHERE tenant_id = :tenant AND snapshot_id = :snapshot
                  AND code IN ('ROI_INVESTMENT', 'ROI_CASHFLOW')
                ORDER BY period, code, definition, id
                """
            ),
            {"tenant": str(context.tenant_id), "snapshot": str(snapshot["id"])},
        )
        .mappings()
        .all()
    )
    projects: dict[UUID, dict[str, Any]] = {}
    all_periods: set[date] = set()
    for row in metric_rows:
        try:
            dimensions = json.loads(row["dimensions"]) if row["dimensions"] else {}
        except (TypeError, ValueError):
            continue
        if not isinstance(dimensions, dict):
            continue
        org_dim = dimensions.get("org_id")
        if org_dim is not None and str(org_dim) != str(context.org_id):
            continue
        project_name = str(
            dimensions.get("project") or dimensions.get("project_name") or "未命名项目"
        )
        raw_project_id = dimensions.get("project_id")
        try:
            project_id = UUID(str(raw_project_id)) if raw_project_id else None
        except ValueError:
            project_id = None
        if project_id is None:
            project_id = uuid5(NAMESPACE_URL, f"roi:{context.org_id}:{project_name}")
        unit = (row["unit"] or "CNY").strip().upper()
        source_currency = unit if CURRENCY_PATTERN.match(unit) else "CNY"
        bucket = projects.setdefault(
            project_id,
            {
                "id": project_id,
                "project": project_name,
                "investments": [],
                "cashflows": [],
                "row_ver": 1,
                "periods": set(),
            },
        )
        bucket["row_ver"] = max(bucket["row_ver"], int(row["row_ver"]))
        bucket["periods"].add(row["period"])
        all_periods.add(row["period"])
        amount = _decimal(row["numerator"])
        if row["code"] == "ROI_INVESTMENT" and row["definition"] in ("one_time", "recurring"):
            bucket["investments"].append(
                {
                    "period": row["period"],
                    "definition": row["definition"],
                    "amount": amount,
                    "currency": source_currency,
                }
            )
        elif row["code"] == "ROI_CASHFLOW" and row["definition"] == "net_cashflow":
            bucket["cashflows"].append(
                {
                    "period": row["period"],
                    "amount": amount,
                    "currency": source_currency,
                }
            )

    # 确认直接节省与估算避免损失（按 cohort 对应项目）
    benefit_sql = """
        SELECT b.kind, b.gross, b.cost, b.residual, b.overlap, b.currency AS benefit_currency,
               bl.cohort, bl.period, bl.currency AS baseline_currency
        FROM fin.benefit b
        JOIN fin.baseline bl ON bl.tenant_id = b.tenant_id AND bl.id = b.baseline_id
        WHERE b.tenant_id = :tenant AND bl.org_id = :org AND bl.snapshot_id = :snapshot
          AND b.kind IN ('direct','estimate')
    """
    benefit_params: dict[str, Any] = {
        "tenant": str(context.tenant_id),
        "org": str(context.org_id),
        "snapshot": str(snapshot["id"]),
    }
    if period is not None:
        benefit_sql += " AND bl.period = :period"
        benefit_params["period"] = period
    benefit_rows = (
        context.session.execute(text(benefit_sql), benefit_params).mappings().all()
    )
    benefits_by_cohort: dict[str, list[dict[str, Any]]] = {}
    for row in benefit_rows:
        benefits_by_cohort.setdefault(row["cohort"], []).append(dict(row))

    items: list[dict[str, Any]] = []
    for project_id, bucket in projects.items():
        if period is not None and not any(
            inv["period"] == period for inv in bucket["investments"]
        ):
            continue
        investments = (
            [inv for inv in bucket["investments"] if inv["period"] == period]
            if period is not None
            else bucket["investments"]
        )
        missing_currencies: set[str] = set()
        one_time = Decimal(0)
        recurring = Decimal(0)
        for inv in investments:
            converted = convert(inv["amount"], inv["currency"], missing_currencies)
            if converted is None:
                continue
            if inv["definition"] == "one_time":
                one_time += converted
            else:
                recurring += converted
        investment = one_time + recurring

        realized_actual = Decimal(0)
        estimated_avoided = Decimal(0)
        direct_count = 0
        estimate_count = 0
        for benefit in benefits_by_cohort.get(bucket["project"], []):
            net = (
                _decimal(benefit["gross"])
                - _decimal(benefit["cost"])
                - _decimal(benefit["residual"])
                - _decimal(benefit["overlap"])
            )
            source_currency = (
                (benefit["benefit_currency"] or benefit["baseline_currency"] or report_currency)
                .strip()
                .upper()
            )
            converted = convert(net, source_currency, missing_currencies)
            if benefit["kind"] == "direct":
                direct_count += 1
                if converted is not None:
                    realized_actual += converted
            else:
                estimate_count += 1
                if converted is not None:
                    estimated_avoided += converted
        realized_actual = _round6(realized_actual)
        estimated_avoided = _round6(estimated_avoided)
        one_time = _round6(one_time)
        recurring = _round6(recurring)
        investment = _round6(investment)
        missing_rate = bool(missing_currencies)

        cashflow_by_period: dict[date, Decimal] = {}
        for cash in bucket["cashflows"]:
            converted = convert(cash["amount"], cash["currency"], missing_currencies)
            if converted is None:
                continue
            cashflow_by_period[cash["period"]] = (
                cashflow_by_period.get(cash["period"], Decimal(0)) + converted
            )
        cashflow_by_period = {
            day: _round6(amount) for day, amount in cashflow_by_period.items()
        }
        missing_rate = bool(missing_currencies)

        investment_periods = sorted({inv["period"] for inv in investments})
        if not investment_periods and bucket["investments"]:
            investment_periods = sorted({inv["period"] for inv in bucket["investments"]})
        if not investment_periods and cashflow_by_period:
            investment_periods = [min(cashflow_by_period)]
        initial_month = investment_periods[0] if investment_periods else None

        def compute_payback(
            inv_amount: Decimal,
            cashflows: dict[date, Decimal],
            scale: Decimal,
            start_month: date | None,
        ) -> tuple[int | None, str | None]:
            if inv_amount <= 0:
                return None, "投入为零，不测算回收期"
            if not cashflows:
                return None, "无逐月净现金流数据，不测算回收期"
            cumulative = -inv_amount
            start_month = start_month or min(cashflows)
            ordered = sorted(cashflows.items())
            for day, amount in ordered:
                cumulative += _round6(amount * scale)
                if cumulative >= 0:
                    return max(0, _month_diff(day, start_month)), None
            return None, "累计净现金流未覆盖投入，不显示虚假回收期"

        # 实际指标
        roi_applicable = False
        roi_note = ""
        roi_value: Decimal | None = None
        if missing_rate:
            roi_note = "缺少授权汇率，未给出完整 ROI（不按 1:1 折算）"
        elif investment <= 0:
            roi_note = "投入为零，ROI 不适用（不输出虚假回报率）"
        else:
            roi_applicable = True
            roi_value = _pct((realized_actual - investment) / investment * Decimal(100))
        payback_months, payback_note = compute_payback(
            investment, cashflow_by_period, Decimal(1), initial_month
        )
        if missing_rate:
            payback_note = "缺少授权汇率，未给出完整回收期"
            payback_months = None

        monthly_cashflows: list[dict[str, Any]] = []
        running = -investment
        for day in sorted(cashflow_by_period):
            running += cashflow_by_period[day]
            monthly_cashflows.append(
                {
                    "period": day.isoformat(),
                    "net_cashflow": _num_text(cashflow_by_period[day]),
                    "cumulative": _num_text(running),
                }
            )

        # 隔离情景试算：不改变真实台账与实际字段
        scenario_one_value = scenario_one if scenario_one is not None else one_time
        scenario_rec_value = scenario_rec if scenario_rec is not None else recurring
        scenario_investment = _round6(scenario_one_value + scenario_rec_value)
        scenario_realized = _round6(realized_actual * realization_value)
        scenario_roi_applicable = False
        scenario_roi: Decimal | None = None
        if missing_rate:
            scenario_roi_note = "缺少授权汇率，情景 ROI 不适用"
        elif scenario_investment <= 0:
            scenario_roi_note = "情景投入为零，ROI 不适用"
        else:
            scenario_roi_applicable = True
            scenario_roi = _pct(
                (scenario_realized - scenario_investment)
                / scenario_investment
                * Decimal(100)
            )
            scenario_roi_note = "情景试算（未修改真实台账）"
        scenario_payback, scenario_payback_note = compute_payback(
            scenario_investment, cashflow_by_period, realization_value, initial_month
        )
        if missing_rate:
            scenario_payback = None
            scenario_payback_note = "缺少授权汇率，情景回收期不适用"

        scenario = {
            "realization": _num_text(realization_value),
            "one_time_cost": _num_text(_round6(scenario_one_value)),
            "recurring_cost": _num_text(_round6(scenario_rec_value)),
            "investment": _num_text(scenario_investment),
            "realized": _num_text(scenario_realized),
            "roi_applicable": scenario_roi_applicable,
            "roi_note": scenario_roi_note,
            "payback_applicable": scenario_payback is not None,
            "payback_note": scenario_payback_note
            or "累计净现金流首次覆盖情景投入",
            "note": "兑现率与情景投入仅用于假设试算，不改变真实收益台账与项目投入记录",
        }
        if scenario_roi is not None:
            scenario["roi"] = _num_text(scenario_roi)
        if scenario_payback is not None:
            scenario["payback_months"] = _num_text(Decimal(scenario_payback))

        net_income = _round6(realized_actual - investment)
        row: dict[str, Any] = {
            "id": str(project_id),
            "project_id": str(project_id),
            "row_ver": int(bucket["row_ver"]),
            "project": bucket["project"],
            "project_name": bucket["project"],
            "period": (period or initial_month).isoformat()
            if (period or initial_month)
            else as_of_day.isoformat(),
            "periods": [day.isoformat() for day in sorted(bucket["periods"])],
            "investment": _num_text(investment),
            "one_time_cost": _num_text(one_time),
            "recurring_cost": _num_text(recurring),
            "realized": _num_text(realized_actual),
            "realized_actual": _num_text(realized_actual),
            "estimated_avoided_loss": _num_text(estimated_avoided),
            "direct_benefit_count": direct_count,
            "estimated_benefit_count": estimate_count,
            "net_income": _num_text(net_income),
            "currency": report_currency,
            "roi_applicable": roi_applicable,
            "roi_note": roi_note
            or (
                "实际 ROI = (确认直接节省 − 项目总投入) ÷ 项目总投入"
                if roi_applicable
                else ""
            ),
            "payback_applicable": payback_months is not None,
            "payback_note": payback_note
            or "累计净现金流首次覆盖投入的月份（初始投资记负）",
            "realization": _num_text(realization_value),
            "scenario": scenario,
            "monthly_cashflows": monthly_cashflows,
            "missing_rate": missing_rate,
            "missing_rate_currencies": sorted(missing_currencies),
            "fx_rate_day": as_of_day.isoformat(),
            "digest": "",
        }
        if roi_value is not None:
            row["roi"] = _num_text(roi_value)
            row["roi_percent_text"] = f"{_num_text(roi_value)}%"
            row["roi_ratio"] = _num_text(_round6((realized_actual - investment) / investment))
        if payback_months is not None:
            row["payback_months"] = _num_text(Decimal(payback_months))
        digest_payload = {key: value for key, value in row.items() if key != "digest"}
        row["digest"] = digest("return-row/v1", digest_payload)
        items.append(row)

    items.sort(key=lambda entry: (entry["project"], entry["id"]))
    if id is not None:
        filtered = [entry for entry in items if entry["project_id"] == str(id)]
        if not filtered:
            raise DomainError(404, "NOT_VISIBLE", "ROI 项目不存在或不可见", field="id")
        items = filtered

    total_investment = _round6(sum((_decimal(row["investment"]) for row in items), Decimal(0)))
    total_realized = _round6(sum((_decimal(row["realized_actual"]) for row in items), Decimal(0)))
    total_estimated = _round6(
        sum((_decimal(row["estimated_avoided_loss"]) for row in items), Decimal(0))
    )
    total_complete = all(not row["missing_rate"] for row in items)
    total_roi_applicable = False
    total_roi: Decimal | None = None
    if not total_complete:
        total_roi_note = "部分项目缺少授权汇率，未给出不完整的组合 ROI"
    elif total_investment <= 0:
        total_roi_note = "投入为零，ROI 不适用（不输出虚假回报率）"
    else:
        total_roi_applicable = True
        total_roi = _pct(
            (total_realized - total_investment) / total_investment * Decimal(100)
        )
        total_roi_note = "组合 ROI = (确认直接节省合计 − 投入合计) ÷ 投入合计；估算避免损失不进入 ROI"
    summary: dict[str, Any] = {
        "project_count": len(items),
        "total_investment": _num_text(total_investment),
        "total_realized": _num_text(total_realized),
        "total_estimated_avoided_loss": _num_text(total_estimated),
        "total_complete": total_complete,
        "roi_applicable": total_roi_applicable,
        "roi_note": total_roi_note,
        "currency": report_currency,
        "negative_roi_count": sum(
            1 for row in items if row.get("roi") is not None and _decimal(row["roi"]) < 0
        ),
        "payback_applicable_count": sum(1 for row in items if row["payback_applicable"]),
        "zero_investment_count": sum(
            1 for row in items if _decimal(row["investment"]) == 0
        ),
        "missing_rate_count": sum(1 for row in items if row["missing_rate"]),
        "note": "确认直接节省进入 ROI；估算避免损失独立展示不进入 ROI；负收益与负 ROI 保留；投入为零 ROI 不适用；非正净流入不显示虚假回收期；情景试算不改变真实台账",
    }
    if total_roi is not None:
        summary["roi"] = _num_text(total_roi)

    offset = _decode_offset(cursor) if cursor else 0
    page_items = items[offset : offset + limit]
    response: dict[str, Any] = {
        "items": page_items,
        "trace": context.trace,
        "as_of": as_of.isoformat(),
        "stale": False,
        "redacted": [],
        "snapshot_id": str(snapshot["id"]),
        "summary": summary,
        "periods": [day.isoformat() for day in sorted(all_periods, reverse=True)],
    }
    if offset + limit < len(items):
        response["next_cursor"] = _encode_offset(offset + limit)
    return response
