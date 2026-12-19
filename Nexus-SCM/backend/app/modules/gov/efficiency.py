"""业务价值 / 效率分析：可比任务组工时对比与释放工时折算。

口径：
- 基线来自 fin.baseline（同组织、同快照、基准期、可比组）：volume 为基准任务量，
  rate 为该组基准单位人工分钟；
- 观察期实际人工分钟与等待分钟来自 gov.metric：
  code=efficiency_manual_minutes / efficiency_wait_minutes，
  dimensions=`cohort=<cohort>`，numerator 为期间总分钟，denominator 为完成量；
- 实际单位人工分钟 = 总人工分钟 / 完成量；等待分钟单列，不计入人工工时节省；
- 调整前单位改善 = 基准单位人工分钟 - 实际单位人工分钟；
- 调整后单位改善 = 调整前改善 - trend（对照组同期共同趋势改善）；
- 释放工时 = 调整后单位改善 × 观察期完成量 ÷ 60；调整前工时同口径展示；
- 单位耗时不变（即使任务量下降一半）时改善与释放工时均为 0；负改善如实保留不截断；
- 结果仅表示人工产能释放，不折算现金收益；非负释放工时同步登记 fin.benefit kind=hours
  价值台账（hours 列约束非负），负值只在结果与指标中保留并提示。
"""

from __future__ import annotations

import base64
import json
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Annotated, Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Header, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text

from app.core.canonical import digest
from app.core.deps import RequestContext, require_permission
from app.core.errors import DomainError
from app.core.idempotency import execute_idempotent, validate_key
from app.core.jobs import JobResult, create_job, finish_job, start_job

router = APIRouter(tags=["业务价值"])
DEFAULT_LIMIT = 30
MAX_LIMIT = 100
DECIMAL_PATTERN = r"^-?(0|[1-9][0-9]{0,15})(\.[0-9]{1,6})?$"
RESULT_CODE = "EFFICIENCY_COMPARE"
MANUAL_CODE = "efficiency_manual_minutes"
WAIT_CODE = "efficiency_wait_minutes"


class EfficiencyCompareInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    snapshot_id: UUID
    cohort: str = Field(min_length=1, max_length=2000)
    baseline_period: date
    period: date
    trend: str = Field(pattern=DECIMAL_PATTERN, max_length=40)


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


def _decimal(value: Any, field: str) -> Decimal:
    try:
        number = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise DomainError(422, "RULE_FAILED", f"字段 {field} 不是有效数值", field=field) from exc
    if not number.is_finite():
        raise DomainError(422, "RULE_FAILED", f"字段 {field} 不是有效数值", field=field)
    return number


def _q6(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)


def _num_text(value: Decimal | None) -> str:
    if value is None:
        return "0"
    rounded = _q6(value)
    if rounded == 0:
        return "0"
    text_value = format(rounded.normalize(), "f")
    if "." in text_value:
        text_value = text_value.rstrip("0").rstrip(".")
    return text_value


def _resolve_snapshot(
    context: RequestContext, snapshot_id: UUID | None, *, require: bool = False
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
            raise DomainError(422, "RULE_FAILED", "快照未封存，不能用于效率对比", field="snapshot_id")
        return {"id": row[0], "cutoff": row[2]}
    if require:
        raise DomainError(422, "RULE_FAILED", "缺少业务快照", field="snapshot_id")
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


def _metric_row(
    context: RequestContext,
    *,
    snapshot_id: UUID,
    code: str,
    period: date,
    dimensions: str,
) -> dict[str, Any] | None:
    row = (
        context.session.execute(
            text(
                """
                SELECT id, row_ver, numerator, denominator, unit, definition
                FROM gov.metric
                WHERE tenant_id = :tenant AND snapshot_id = :snapshot
                  AND code = :code AND period = :period AND dimensions = :dimensions
                ORDER BY created_at DESC, id DESC
                LIMIT 1
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "snapshot": str(snapshot_id),
                "code": code,
                "period": period,
                "dimensions": dimensions,
            },
        )
        .mappings()
        .first()
    )
    return dict(row) if row is not None else None


def _formula(
    baseline_minutes: Decimal,
    actual_minutes: Decimal,
    trend: Decimal,
    volume: Decimal,
    adjusted_hours: Decimal,
) -> str:
    return (
        f"[({_num_text(baseline_minutes)} - {_num_text(actual_minutes)}) - "
        f"{_num_text(trend)}] × {_num_text(volume)} ÷ 60 = {_num_text(adjusted_hours)} 小时"
    )


def _audit(
    context: RequestContext,
    *,
    operation: str,
    object_key: str,
    reason: str,
    digest_value: str,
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


@router.post("/efficiency/compare", status_code=202)
def compare_efficiency(
    payload: EfficiencyCompareInput,
    context: Annotated[RequestContext, Depends(require_permission("efficiency.compare"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        cohort = payload.cohort.strip()
        if not cohort:
            raise DomainError(422, "RULE_FAILED", "可比任务组不能为空", field="cohort")
        if payload.period <= payload.baseline_period:
            raise DomainError(422, "RULE_FAILED", "观察期必须晚于基准期", field="period")
        trend = _decimal(payload.trend, "trend")
        snapshot = _resolve_snapshot(context, payload.snapshot_id, require=True)
        assert snapshot is not None
        baseline = (
            context.session.execute(
                text(
                    """
                    SELECT id, row_ver, volume, rate, currency
                    FROM fin.baseline
                    WHERE tenant_id = :tenant AND org_id = :org
                      AND snapshot_id = :snapshot AND period = :period AND cohort = :cohort
                    ORDER BY created_at DESC, id DESC
                    LIMIT 1
                    """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "org": str(context.org_id),
                    "snapshot": str(snapshot["id"]),
                    "period": payload.baseline_period,
                    "cohort": cohort,
                },
            )
            .mappings()
            .first()
        )
        if baseline is None:
            raise DomainError(422, "RULE_FAILED", "缺少基准期同任务类型与难度的可比任务组基线")
        baseline_minutes = _decimal(baseline["rate"], "baseline_rate")
        baseline_volume = _decimal(baseline["volume"], "baseline_volume")
        if baseline_volume <= 0:
            raise DomainError(422, "RULE_FAILED", "基准期任务量必须大于 0")
        dimensions = f"cohort={cohort}"
        manual = _metric_row(
            context,
            snapshot_id=UUID(str(snapshot["id"])),
            code=MANUAL_CODE,
            period=payload.period,
            dimensions=dimensions,
        )
        if manual is None:
            raise DomainError(422, "RULE_FAILED", "缺少观察期人工工时指标")
        if manual["denominator"] is None:
            raise DomainError(422, "RULE_FAILED", "观察期完成量缺失，效率不适用（不得视为 0）")
        volume = _decimal(manual["denominator"], "volume")
        if volume <= 0:
            raise DomainError(422, "RULE_FAILED", "观察期完成量为 0，效率不适用（分母为零）")
        total_minutes = _decimal(manual["numerator"], "numerator")
        actual_minutes = _q6(total_minutes / volume)

        wait_base_row = _metric_row(
            context,
            snapshot_id=UUID(str(snapshot["id"])),
            code=WAIT_CODE,
            period=payload.baseline_period,
            dimensions=dimensions,
        )
        wait_actual_row = _metric_row(
            context,
            snapshot_id=UUID(str(snapshot["id"])),
            code=WAIT_CODE,
            period=payload.period,
            dimensions=dimensions,
        )
        baseline_wait: Decimal | None = None
        if wait_base_row is not None and wait_base_row["denominator"] is not None:
            wait_volume_base = _decimal(wait_base_row["denominator"], "wait_denominator")
            if wait_volume_base > 0:
                baseline_wait = _q6(
                    _decimal(wait_base_row["numerator"], "wait_numerator") / wait_volume_base
                )
        actual_wait: Decimal | None = None
        if wait_actual_row is not None and wait_actual_row["denominator"] is not None:
            wait_volume_actual = _decimal(wait_actual_row["denominator"], "wait_denominator")
            if wait_volume_actual > 0:
                actual_wait = _q6(
                    _decimal(wait_actual_row["numerator"], "wait_numerator") / wait_volume_actual
                )

        raw_minutes = _q6(baseline_minutes - actual_minutes)
        adjusted_minutes = _q6(raw_minutes - trend)
        unadjusted_hours = _q6(raw_minutes * volume / Decimal(60))
        adjusted_hours = _q6(adjusted_minutes * volume / Decimal(60))
        formula = _formula(baseline_minutes, actual_minutes, trend, volume, adjusted_hours)
        detail: dict[str, Any] = {
            "version": "efficiency/v1",
            "cohort": cohort,
            "baseline_period": payload.baseline_period.isoformat(),
            "period": payload.period.isoformat(),
            "trend": _num_text(trend),
            "baseline_id": str(baseline["id"]),
            "currency": baseline["currency"],
            "baseline_volume": _num_text(baseline_volume),
            "actual_volume": _num_text(volume),
            "baseline_minutes": _num_text(baseline_minutes),
            "actual_minutes": _num_text(actual_minutes),
            "manual_total_minutes": _num_text(total_minutes),
            "adjusted_minutes": _num_text(adjusted_minutes),
            "unadjusted_hours": _num_text(unadjusted_hours),
            "adjusted_hours": _num_text(adjusted_hours),
            "formula": formula,
            "wait_included": False,
            "cash_conversion": False,
        }
        if baseline_wait is not None:
            detail["baseline_wait_minutes"] = _num_text(baseline_wait)
        if actual_wait is not None:
            detail["actual_wait_minutes"] = _num_text(actual_wait)
        definition = json.dumps(detail, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        metric_row = (
            context.session.execute(
                text(
                    """
                    INSERT INTO gov.metric
                      (tenant_id, snapshot_id, code, definition, period, dimensions,
                       numerator, denominator, unit)
                    VALUES (:tenant, :snapshot, :code, :definition, :period, :dimensions,
                            :numerator, :denominator, 'hour')
                    ON CONFLICT (tenant_id, snapshot_id, code, definition, period, dimensions)
                    DO UPDATE SET numerator = EXCLUDED.numerator,
                                  denominator = EXCLUDED.denominator,
                                  unit = EXCLUDED.unit
                    RETURNING id, row_ver
                    """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "snapshot": str(snapshot["id"]),
                    "code": RESULT_CODE,
                    "definition": definition,
                    "period": payload.period,
                    "dimensions": dimensions,
                    "numerator": adjusted_hours,
                    "denominator": volume,
                },
            )
            .mappings()
            .one()
        )
        benefit_id: UUID | None = None
        if adjusted_hours > 0:
            conclusion = (
                f"效率释放工时 {cohort} {payload.baseline_period.isoformat()}->"
                f"{payload.period.isoformat()} 趋势修正{_num_text(trend)} 快照{snapshot['id']}"
            )
            existing_benefit = context.session.execute(
                text(
                    """
                    SELECT id FROM fin.benefit
                    WHERE tenant_id = :tenant AND baseline_id = :baseline
                      AND kind = 'hours' AND conclusion = :conclusion
                    ORDER BY created_at DESC LIMIT 1
                    """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "baseline": str(baseline["id"]),
                    "conclusion": conclusion,
                },
            ).first()
            if existing_benefit is not None:
                benefit_id = existing_benefit[0]
            else:
                benefit_id = context.session.execute(
                    text(
                        """
                        INSERT INTO fin.benefit
                          (tenant_id, baseline_id, author_id, kind, cost, residual, overlap,
                           gross, hours, currency, conclusion)
                        VALUES (:tenant, :baseline, :author, 'hours', 0, 0, 0, 0,
                                :hours, :currency, :conclusion)
                        RETURNING id
                        """
                    ),
                    {
                        "tenant": str(context.tenant_id),
                        "baseline": str(baseline["id"]),
                        "author": str(context.principal.person_id),
                        "hours": adjusted_hours,
                        "currency": baseline["currency"],
                        "conclusion": conclusion,
                    },
                ).scalar_one()
        job_id, _ = create_job(
            context.session,
            tenant_id=context.tenant_id,
            org_id=context.org_id,
            actor_id=context.principal.person_id,
            job_key=f"efficiency.compare:{uuid4()}",
            kind="efficiency.compare",
            snapshot_id=snapshot["id"],
        )
        start_job(context.session, tenant_id=context.tenant_id, job_id=job_id)
        result_ids = [metric_row["id"]] + ([benefit_id] if benefit_id is not None else [])
        finish_job(
            context.session,
            tenant_id=context.tenant_id,
            job_id=job_id,
            state="succeeded",
            result=JobResult(result_ids=result_ids, progress=100),
        )
        _audit(
            context,
            operation="efficiency.compare",
            object_key=f"efficiency:{metric_row['id']}",
            reason=(
                f"工时对比 {cohort} 基准期 {payload.baseline_period.isoformat()} -> "
                f"观察期 {payload.period.isoformat()}：调整前 {_num_text(unadjusted_hours)} 小时，"
                f"趋势修正 {_num_text(trend)} 分钟，调整后 {_num_text(adjusted_hours)} 小时"
            ),
            digest_value=digest(
                "efficiency.compare",
                payload.model_dump(mode="json"),
                metric_row["row_ver"],
                detail["adjusted_hours"],
                str(benefit_id) if benefit_id else None,
            ),
        )
        return 202, {"job_id": str(job_id), "state": "queued", "trace": context.trace}

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="efficiency.compare",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body


@router.get("/efficiency")
def list_efficiency(
    context: Annotated[RequestContext, Depends(require_permission("efficiency.read"))],
    id: Annotated[UUID | None, Query()] = None,
    job_id: Annotated[UUID | None, Query()] = None,
    snapshot_id: Annotated[UUID | None, Query()] = None,
    cursor: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    from_at: Annotated[datetime | None, Query()] = None,
    to_at: Annotated[datetime | None, Query()] = None,
    period: Annotated[date | None, Query()] = None,
    cohort: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
) -> dict[str, Any]:
    del job_id
    for name, moment in (("from_at", from_at), ("to_at", to_at)):
        if moment is not None and moment.tzinfo is None:
            raise DomainError(400, "BAD_INPUT", f"{name} 必须包含时区", field=name)
    if from_at is not None and to_at is not None and to_at <= from_at:
        raise DomainError(400, "BAD_INPUT", "时间上界必须晚于下界", field="to_at")
    snapshot = _resolve_snapshot(context, snapshot_id)
    clauses = [
        "m.tenant_id = :tenant",
        "gs.org_id = :org",
        "m.code = :code",
    ]
    params: dict[str, Any] = {
        "tenant": str(context.tenant_id),
        "org": str(context.org_id),
        "code": RESULT_CODE,
    }
    if id is not None:
        clauses.append("m.id = :id")
        params["id"] = str(id)
    if snapshot_id is not None:
        clauses.append("m.snapshot_id = :snapshot")
        params["snapshot"] = str(snapshot_id)
    if period is not None:
        clauses.append("m.period = :period")
        params["period"] = period
    if cohort:
        clauses.append("m.dimensions = :dimensions")
        params["dimensions"] = f"cohort={cohort.strip()}"
    if from_at is not None:
        clauses.append("m.created_at >= :from_at")
        params["from_at"] = from_at
    if to_at is not None:
        clauses.append("m.created_at <= :to_at")
        params["to_at"] = to_at
    rows = (
        context.session.execute(
            text(
                """
                SELECT m.id, m.row_ver, m.snapshot_id, m.definition, m.period, m.dimensions,
                       m.numerator, m.denominator, m.unit, m.created_at
                FROM gov.metric m
                JOIN gov.snapshot gs ON gs.tenant_id = m.tenant_id AND gs.id = m.snapshot_id
                WHERE """
                + " AND ".join(clauses)
                + " ORDER BY m.created_at DESC, m.id DESC"
            ),
            params,
        )
        .mappings()
        .all()
    )
    if id is not None and not rows:
        raise DomainError(404, "NOT_VISIBLE", "效率对比记录不存在或不可见", field="id")
    decoded: list[dict[str, Any]] = []
    for row in rows:
        try:
            detail = json.loads(row["definition"])
        except json.JSONDecodeError:
            continue
        if not isinstance(detail, dict):
            continue
        cohort_name = str(detail.get("cohort") or "")
        item: dict[str, Any] = {
            "id": str(row["id"]),
            "row_ver": int(row["row_ver"]),
            "cohort": cohort_name,
            "volume": str(detail.get("actual_volume", "0")),
            "baseline_minutes": str(detail.get("baseline_minutes", "0")),
            "actual_minutes": str(detail.get("actual_minutes", "0")),
            "adjusted_hours": str(detail.get("adjusted_hours", "0")),
            "baseline_period": detail.get("baseline_period"),
            "period": detail.get("period") or row["period"].isoformat(),
            "trend": str(detail.get("trend", "0")),
            "baseline_volume": str(detail.get("baseline_volume", "0")),
            "adjusted_minutes": str(detail.get("adjusted_minutes", "0")),
            "unadjusted_hours": str(detail.get("unadjusted_hours", "0")),
            "formula": detail.get("formula")
            or _formula(
                Decimal(str(detail.get("baseline_minutes", "0"))),
                Decimal(str(detail.get("actual_minutes", "0"))),
                Decimal(str(detail.get("trend", "0"))),
                Decimal(str(detail.get("actual_volume", "0"))),
                Decimal(str(detail.get("adjusted_hours", "0"))),
            ),
            "wait_included": False,
            "cash_conversion": False,
            "baseline_id": detail.get("baseline_id"),
            "currency": detail.get("currency"),
            "snapshot_id": str(row["snapshot_id"]),
            "created_at": row["created_at"].isoformat(),
            "digest": "",
        }
        if detail.get("baseline_wait_minutes") is not None:
            item["baseline_wait_minutes"] = str(detail["baseline_wait_minutes"])
        if detail.get("actual_wait_minutes") is not None:
            item["actual_wait_minutes"] = str(detail["actual_wait_minutes"])
        if detail.get("baseline_id"):
            benefit = context.session.execute(
                text(
                    """
                    SELECT id FROM fin.benefit
                    WHERE tenant_id = :tenant AND baseline_id = :baseline
                      AND kind = 'hours'
                    ORDER BY created_at DESC LIMIT 1
                    """
                ),
                {"tenant": str(context.tenant_id), "baseline": str(detail["baseline_id"])},
            ).first()
            if benefit is not None:
                item["benefit_id"] = str(benefit[0])
        item["digest"] = digest("efficiency-row/v1", item)
        decoded.append(item)

    total_adjusted = sum(
        (Decimal(item["adjusted_hours"]) for item in decoded), Decimal(0)
    )
    total_unadjusted = sum(
        (Decimal(item["unadjusted_hours"]) for item in decoded), Decimal(0)
    )
    total_volume = sum((Decimal(item["volume"]) for item in decoded), Decimal(0))
    summary = {
        "row_count": len(decoded),
        "total_volume": _num_text(total_volume),
        "total_unadjusted_hours": _num_text(total_unadjusted),
        "total_adjusted_hours": _num_text(total_adjusted),
        "negative_rows": sum(1 for item in decoded if Decimal(item["adjusted_hours"]) < 0),
        "cash_conversion": False,
        "note": "释放工时仅计入人工产能，不直接折算现金收益；负改善如实保留，不截断为零。",
    }

    offset = _decode_offset(cursor) if cursor else 0
    page_items = decoded[offset : offset + limit]
    as_of = snapshot["cutoff"] if snapshot is not None else datetime.now(UTC)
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
    if offset + limit < len(decoded):
        response["next_cursor"] = _encode_offset(offset + limit)
    return response
