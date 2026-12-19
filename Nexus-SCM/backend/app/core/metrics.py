"""指标聚合与观察记录。

口径约定：
- 比例按分子合计除以分母合计，禁止对各工厂百分比直接平均；
- 缺失输入不补零：缺项样本排除并计数，写入观察时默认拒绝不完整结果；
- 分母为零或没有有效分母时结果为不适用（None），不产出满分或零值；
- 日/周/月统计窗口均为左闭右开区间；
- 所有比率以百分数展示，差值以百分点表达。
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.calc_errors import CalcInputError


def _decimal(value: Any, field_name: str) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise CalcInputError(f"字段 {field_name} 不是有效数值", field=field_name)
    try:
        number = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise CalcInputError(f"字段 {field_name} 不是有效数值", field=field_name) from exc
    if not number.is_finite():
        raise CalcInputError(f"字段 {field_name} 不是有效数值", field=field_name)
    return number


@dataclass(frozen=True)
class RatioResult:
    numerator: Decimal | None
    denominator: Decimal | None
    value: Decimal | None
    applicable: bool
    missing_count: int
    zero_denominator_count: int
    participating_count: int

    @property
    def excluded_count(self) -> int:
        return self.missing_count + self.zero_denominator_count

    @property
    def complete(self) -> bool:
        return self.missing_count == 0 and self.zero_denominator_count == 0 and self.applicable

    def percent(self, precision: int = 2) -> Decimal | None:
        if self.value is None:
            return None
        quantum = Decimal(1).scaleb(-precision)
        return (self.value * Decimal(100)).quantize(quantum, rounding=ROUND_HALF_UP)

    def format_percent(self, precision: int = 2) -> str | None:
        percent = self.percent(precision)
        if percent is None:
            return None
        return f"{percent}%"


def aggregate_ratio(samples: Iterable[tuple[Any, Any]]) -> RatioResult:
    """按分子合计/分母合计计算比率；缺项与零分母分别计数且不补零。"""
    total_numerator = Decimal(0)
    total_denominator = Decimal(0)
    missing_count = 0
    zero_denominator_count = 0
    participating = 0
    for numerator, denominator in samples:
        if numerator is None or denominator is None:
            missing_count += 1
            continue
        num = _decimal(numerator, "numerator")
        den = _decimal(denominator, "denominator")
        if den < 0:
            raise CalcInputError("分母不能为负数", field="denominator")
        if den == 0:
            zero_denominator_count += 1
            continue
        total_numerator += num
        total_denominator += den
        participating += 1
    if participating == 0 or total_denominator == 0:
        return RatioResult(
            numerator=total_numerator if participating > 0 else None,
            denominator=total_denominator if participating > 0 else None,
            value=None,
            applicable=False,
            missing_count=missing_count,
            zero_denominator_count=zero_denominator_count,
            participating_count=participating,
        )
    return RatioResult(
        numerator=total_numerator,
        denominator=total_denominator,
        value=total_numerator / total_denominator,
        applicable=True,
        missing_count=missing_count,
        zero_denominator_count=zero_denominator_count,
        participating_count=participating,
    )


@dataclass(frozen=True)
class SumResult:
    total: Decimal | None
    present_total: Decimal
    complete: bool
    missing_count: int


def aggregate_sum(values: Iterable[Any]) -> SumResult:
    """汇总必填数值；存在缺失时 total 为 None，避免把缺失静默当作 0。"""
    total = Decimal(0)
    missing = 0
    for value in values:
        if value is None:
            missing += 1
            continue
        total += _decimal(value, "value")
    return SumResult(
        total=total if missing == 0 else None,
        present_total=total,
        complete=missing == 0,
        missing_count=missing,
    )


def period_window(
    granularity: str,
    anchor: date | datetime,
    *,
    zone: str = "UTC",
) -> tuple[datetime, datetime]:
    """返回日/周/月统计期的左闭右开时间区间，时区为节点或组织时区。"""
    try:
        tz = ZoneInfo(zone)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise CalcInputError(f"时区无效：{zone}", field="zone") from exc
    if isinstance(anchor, datetime):
        if anchor.tzinfo is None:
            raise CalcInputError("统计锚点时间必须包含时区", field="anchor")
        day = anchor.astimezone(tz).date()
    else:
        day = anchor
    normalized = granularity.strip().lower()
    if normalized == "day":
        start_day = day
        end_day = day + timedelta(days=1)
    elif normalized == "week":
        start_day = day - timedelta(days=day.weekday())
        end_day = start_day + timedelta(days=7)
    elif normalized == "month":
        start_day = day.replace(day=1)
        if start_day.month == 12:
            end_day = date(start_day.year + 1, 1, 1)
        else:
            end_day = date(start_day.year, start_day.month + 1, 1)
    else:
        raise CalcInputError("granularity 仅支持 day/week/month", field="granularity")
    start = datetime.combine(start_day, time.min, tzinfo=tz)
    end = datetime.combine(end_day, time.min, tzinfo=tz)
    return start, end


def in_period(moment: datetime, start: datetime, end: datetime) -> bool:
    if moment.tzinfo is None or start.tzinfo is None or end.tzinfo is None:
        raise CalcInputError("期间比较的时间必须包含时区")
    if end <= start:
        raise CalcInputError("统计期间结束必须晚于开始")
    return start <= moment.astimezone(UTC) < end.astimezone(UTC)


def percentage_points(left: Decimal | None, right: Decimal | None, precision: int = 2) -> str | None:
    """两个比率之差以百分点展示，例如 80% 与 75% 差 +5.00pp。"""
    if left is None or right is None:
        return None
    quantum = Decimal(1).scaleb(-precision)
    points = ((left - right) * Decimal(100)).quantize(quantum, rounding=ROUND_HALF_UP)
    sign = "+" if points > 0 else ""
    return f"{sign}{points}pp"


def save_metric(
    session: Session,
    *,
    tenant_id: UUID,
    snapshot_id: UUID,
    code: str,
    definition: str,
    period: date,
    dimensions: str,
    numerator: Any,
    denominator: Any | None,
    unit: str,
) -> UUID:
    """写入或复算更新指标观察；同一快照+指标+口径+期+维度唯一。"""
    for name, value in (
        ("code", code),
        ("definition", definition),
        ("dimensions", dimensions),
        ("unit", unit),
    ):
        if not isinstance(value, str) or not value.strip():
            raise CalcInputError(f"字段 {name} 不能为空", field=name)
    num = _decimal(numerator, "numerator")
    den = _decimal(denominator, "denominator") if denominator is not None else None
    metric_id = session.execute(
        text(
            """
            INSERT INTO gov.metric
              (tenant_id, snapshot_id, code, definition, period, dimensions,
               numerator, denominator, unit)
            VALUES (:tenant, :snapshot, :code, :definition, :period, :dimensions,
                    :numerator, :denominator, :unit)
            ON CONFLICT (tenant_id, snapshot_id, code, definition, period, dimensions)
            DO UPDATE SET numerator = EXCLUDED.numerator,
                          denominator = EXCLUDED.denominator,
                          unit = EXCLUDED.unit
            RETURNING id
            """
        ),
        {
            "tenant": str(tenant_id),
            "snapshot": str(snapshot_id),
            "code": code,
            "definition": definition,
            "period": period,
            "dimensions": dimensions,
            "numerator": num,
            "denominator": den,
            "unit": unit,
        },
    ).scalar_one()
    return metric_id


def save_ratio_metric(
    session: Session,
    *,
    tenant_id: UUID,
    snapshot_id: UUID,
    code: str,
    definition: str,
    period: date,
    dimensions: str,
    ratio: RatioResult,
    unit: str = "%",
    allow_partial: bool = False,
) -> UUID:
    """保存比率指标观察；不适用或存在缺失参与行时默认拒绝，不写入零值。"""
    if not ratio.applicable or ratio.value is None:
        raise CalcInputError("指标不适用（分母为零或无有效样本），不写入观察")
    if ratio.missing_count > 0 and not allow_partial:
        raise CalcInputError("指标存在缺失参与行，禁止写入不完整观察")
    if ratio.numerator is None or ratio.denominator is None:
        raise CalcInputError("指标分子或分母缺失")
    return save_metric(
        session,
        tenant_id=tenant_id,
        snapshot_id=snapshot_id,
        code=code,
        definition=definition,
        period=period,
        dimensions=dimensions,
        numerator=ratio.numerator,
        denominator=ratio.denominator,
        unit=unit,
    )
