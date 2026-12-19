"""库存管理 / 需求预测：冻结训练截止日、标记异常订单、基准与情景双保留、
人工修订留痕、按后续实际量回测（WAPE）与新品无样本边界。

口径：
- 历史实际量按 plan.forecast method='actual' 存储，预测只读取训练截止日及窗口内数据，
  不读取晚于截止日的样本；显式异常订单（reason 含“异常”或已标记）及离群订单被
  标记 abnormal=true 并从基准移动平均训练样本中排除；
- predict 同时保留 method='baseline' 基准量与 method='scenario' 情景量
  （情景量 = 基准量 × (1 + growth/100)，growth 为百分比）；
- 新品无历史样本或窗口内全为异常订单时直接拒绝并提示类比/人工录入，不输出虚假精度；
- adjust 不覆盖基准/情景行，人工修订写入 method='manual' 行并持久化修改人、理由与时间；
  对人工行再次修订沿用同一行版本控制；
- backtest 只使用训练截止日早于等于回测截止日且预测期/实际期均不晚于回测截止日的
  样本，按 WAPE = Σ|预测−实际| ÷ Σ实际 计算；分母为零标为不适用，不输出虚假精度；
  每行按回测时点写入误差率 error_rate，聚合结果写入回测字段供页面回读。
"""

from __future__ import annotations

import base64
import statistics
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Annotated, Any
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, Header, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text

from app.core.audit import digest_of
from app.core.calc_workers import baseline_moving_average_forecast
from app.core.canonical import digest
from app.core.deps import RequestContext, require_permission
from app.core.errors import DomainError
from app.core.idempotency import execute_idempotent, validate_key
from app.core.jobs import JobResult, create_job, finish_job, start_job

router = APIRouter(tags=["库存管理"])
DEFAULT_LIMIT = 30
MAX_LIMIT = 100
HORIZON_DAYS = 7
SIX = Decimal("0.000001")
METHOD_ACTUAL = "actual"
METHOD_BASELINE = "baseline"
METHOD_SCENARIO = "scenario"
METHOD_MANUAL = "manual"


class ForecastPredictInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    snapshot_id: UUID
    material_id: UUID
    site_id: UUID
    history_days: int = Field(ge=1, le=366)
    growth: str = Field(pattern=r"^-?(0|[1-9][0-9]{0,15})(\.[0-9]{1,6})?$")


class ForecastAdjustInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    expected_version: int = Field(ge=1)
    qty: str = Field(pattern=r"^(0|[1-9][0-9]{0,15})(\.[0-9]{1,6})?$")
    reason: str = Field(min_length=1, max_length=2000)


class ForecastBacktestInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    snapshot_id: UUID
    model: str = Field(min_length=1, max_length=2000)
    cutoff: date


def _num_text(value: Decimal | int | str | None) -> str:
    if value is None:
        return "0"
    number = value if isinstance(value, Decimal) else Decimal(str(value))
    if number == 0:
        return "0"
    result = format(number.normalize(), "f")
    if "." in result:
        result = result.rstrip("0").rstrip(".")
    return result


def _round6(value: Decimal) -> Decimal:
    return value.quantize(SIX, rounding=ROUND_HALF_UP)


def _decimal(value: Any) -> Decimal:
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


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
    context: RequestContext, snapshot_id: UUID | None, *, require: bool = False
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
            raise DomainError(422, "RULE_FAILED", "快照未封存，不能用于需求预测", field="snapshot_id")
        return {"id": row[0], "cutoff": row[2]}
    if require:
        raise DomainError(422, "RULE_FAILED", "缺少业务快照", field="snapshot_id")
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


def _site_row(context: RequestContext, site_id: UUID) -> dict[str, Any]:
    row = (
        context.session.execute(
            text(
                """
                SELECT id, org_id, code, kind, zone FROM logi.site
                WHERE tenant_id = :tenant AND id = :id
                """
            ),
            {"tenant": str(context.tenant_id), "id": str(site_id)},
        )
        .mappings()
        .first()
    )
    if row is None or row["org_id"] != context.org_id:
        raise DomainError(404, "NOT_VISIBLE", "履约节点不存在或不可见", field="site_id")
    return dict(row)


def _material_row(context: RequestContext, material_id: UUID) -> dict[str, Any]:
    row = (
        context.session.execute(
            text(
                """
                SELECT id, code, uom, family FROM plan.material
                WHERE tenant_id = :tenant AND id = :id
                """
            ),
            {"tenant": str(context.tenant_id), "id": str(material_id)},
        )
        .mappings()
        .first()
    )
    if row is None:
        raise DomainError(404, "NOT_VISIBLE", "物料不存在或不可见", field="material_id")
    return dict(row)


def _zone_for(zone_name: str | None) -> ZoneInfo:
    try:
        return ZoneInfo(zone_name or "UTC")
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


def _upsert_forecast_row(
    context: RequestContext,
    *,
    material_id: UUID,
    site_id: UUID,
    snapshot_id: UUID,
    cutoff: date,
    period: date,
    qty: Decimal,
    method: str,
    reason: str,
) -> UUID:
    existing = (
        context.session.execute(
            text(
                """
                SELECT id, row_ver, qty, cutoff, reason, method FROM plan.forecast
                WHERE tenant_id = :tenant AND material_id = :material AND site_id = :site
                  AND snapshot_id = :snapshot AND period = :period AND method = :method
                FOR UPDATE
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "material": str(material_id),
                "site": str(site_id),
                "snapshot": str(snapshot_id),
                "period": period,
                "method": method,
            },
        )
        .mappings()
        .first()
    )
    if existing is not None:
        if (
            _decimal(existing["qty"]) == qty
            and existing["cutoff"] == cutoff
            and existing["reason"] == reason
        ):
            return existing["id"]
        context.session.execute(
            text(
                """
                UPDATE plan.forecast
                SET qty = :qty, cutoff = :cutoff, reason = :reason,
                    abnormal = false, adjusted_by = NULL, adjusted_at = NULL
                WHERE tenant_id = :tenant AND id = :id AND row_ver = :ver
                """
            ),
            {
                "qty": qty,
                "cutoff": cutoff,
                "reason": reason,
                "tenant": str(context.tenant_id),
                "id": str(existing["id"]),
                "ver": int(existing["row_ver"]),
            },
        )
        return existing["id"]
    new_id = uuid4()
    context.session.execute(
        text(
            """
            INSERT INTO plan.forecast
              (tenant_id, id, material_id, site_id, snapshot_id, cutoff, period, qty, method, reason)
            VALUES (:tenant, :id, :material, :site, :snapshot, :cutoff, :period, :qty, :method, :reason)
            """
        ),
        {
            "tenant": str(context.tenant_id),
            "id": str(new_id),
            "material": str(material_id),
            "site": str(site_id),
            "snapshot": str(snapshot_id),
            "cutoff": cutoff,
            "period": period,
            "qty": qty,
            "method": method,
            "reason": reason,
        },
    )
    return new_id


@router.post("/forecasts/predict", status_code=202)
def predict_forecast(
    payload: ForecastPredictInput,
    context: Annotated[RequestContext, Depends(require_permission("forecasts.predict"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        try:
            growth = Decimal(payload.growth)
        except InvalidOperation as exc:
            raise DomainError(400, "BAD_INPUT", "需求增幅格式无效", field="growth") from exc
        if growth < Decimal(-100) or growth > Decimal(1000):
            raise DomainError(
                422, "RULE_FAILED", "需求增幅须在 -100% 至 1000% 之间", field="growth"
            )
        snapshot = _resolve_snapshot(context, payload.snapshot_id, require=True)
        assert snapshot is not None
        site = _site_row(context, payload.site_id)
        _material_row(context, payload.material_id)
        zone = _zone_for(site["zone"])
        cutoff_date = snapshot["cutoff"].astimezone(zone).date()
        history_start = cutoff_date - timedelta(days=payload.history_days - 1)

        actual_rows = (
            context.session.execute(
                text(
                    """
                    SELECT id, period, qty, reason, abnormal
                    FROM plan.forecast
                    WHERE tenant_id = :tenant AND snapshot_id = :snapshot
                      AND material_id = :material AND site_id = :site
                      AND method = 'actual'
                      AND period BETWEEN :start AND :cutoff
                      AND period <= :cutoff
                    ORDER BY period, id
                    FOR UPDATE
                    """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "snapshot": str(snapshot["id"]),
                    "material": str(payload.material_id),
                    "site": str(payload.site_id),
                    "start": history_start,
                    "cutoff": cutoff_date,
                },
            )
            .mappings()
            .all()
        )
        if not actual_rows:
            raise DomainError(
                422,
                "RULE_FAILED",
                "新品无历史样本：请选择相似物料类比或人工录入预测，不输出虚假精度",
                field="history_days",
            )

        # 标记异常订单：已标记或理由含“异常”视为显式异常；正常样本中数量超过中位数两倍的离群样本自动标记
        explicit_abnormal: set[UUID] = set()
        for row in actual_rows:
            if row["abnormal"] or "异常" in (row["reason"] or ""):
                explicit_abnormal.add(row["id"])
        normal_values = [
            _decimal(row["qty"])
            for row in actual_rows
            if row["id"] not in explicit_abnormal
        ]
        auto_abnormal: set[UUID] = set()
        if len(normal_values) >= 3:
            median = Decimal(str(statistics.median(normal_values)))
            if median > 0:
                for row in actual_rows:
                    if row["id"] in explicit_abnormal:
                        continue
                    if _decimal(row["qty"]) > median * Decimal(2):
                        auto_abnormal.add(row["id"])
        for row in actual_rows:
            should_mark = row["id"] in explicit_abnormal or row["id"] in auto_abnormal
            if should_mark and not row["abnormal"]:
                context.session.execute(
                    text(
                        """
                        UPDATE plan.forecast SET abnormal = true
                        WHERE tenant_id = :tenant AND id = :id
                        """
                    ),
                    {"tenant": str(context.tenant_id), "id": str(row["id"])},
                )
        anomalies = [
            row
            for row in actual_rows
            if row["id"] in explicit_abnormal or row["id"] in auto_abnormal
        ]
        valid_rows = [
            row
            for row in actual_rows
            if row["id"] not in explicit_abnormal and row["id"] not in auto_abnormal
        ]
        if not valid_rows:
            raise DomainError(
                422,
                "RULE_FAILED",
                "历史需求窗口内样本均为异常订单，请调整历史窗口或人工录入预测，不输出虚假精度",
                field="history_days",
            )

        worker_result = baseline_moving_average_forecast(
            {
                "history": [
                    {"period": row["period"].isoformat(), "qty": _num_text(_decimal(row["qty"]))}
                    for row in valid_rows
                ],
                "window": len(valid_rows),
                "horizon": HORIZON_DAYS,
            }
        )
        if worker_result.get("status") != "ok":
            raise DomainError(
                422,
                "RULE_FAILED",
                "历史样本不足，无法生成基准预测，请调整窗口或人工录入",
                field="history_days",
            )
        baseline_qty = _round6(Decimal(str(worker_result["forecast"][0]["qty"])))
        scenario_qty = _round6(baseline_qty * (Decimal(1) + growth / Decimal(100)))
        if scenario_qty < 0:
            scenario_qty = Decimal(0)

        anomalies_text = "、".join(row["period"].isoformat() for row in anomalies) or "无"
        baseline_reason = (
            f"移动平均窗口 {len(valid_rows)}/{payload.history_days} 天（截止 {cutoff_date.isoformat()}），"
            f"异常订单已标记并排除：{anomalies_text}"
        )
        scenario_reason = (
            f"基准量×{_num_text(Decimal(1) + growth / Decimal(100))}"
            f"（需求增幅 {_num_text(growth)}%，同时保留基准量与情景量）"
        )
        result_ids: list[UUID] = []
        for day_offset in range(1, HORIZON_DAYS + 1):
            period = cutoff_date + timedelta(days=day_offset)
            baseline_id = _upsert_forecast_row(
                context,
                material_id=payload.material_id,
                site_id=payload.site_id,
                snapshot_id=snapshot["id"],
                cutoff=cutoff_date,
                period=period,
                qty=baseline_qty,
                method=METHOD_BASELINE,
                reason=baseline_reason,
            )
            scenario_id = _upsert_forecast_row(
                context,
                material_id=payload.material_id,
                site_id=payload.site_id,
                snapshot_id=snapshot["id"],
                cutoff=cutoff_date,
                period=period,
                qty=scenario_qty,
                method=METHOD_SCENARIO,
                reason=scenario_reason,
            )
            result_ids.extend([baseline_id, scenario_id])

        job_id, _ = create_job(
            context.session,
            tenant_id=context.tenant_id,
            org_id=context.org_id,
            actor_id=context.principal.person_id,
            job_key=f"forecasts.predict:{uuid4()}",
            kind="forecasts.predict",
            snapshot_id=snapshot["id"],
        )
        start_job(context.session, tenant_id=context.tenant_id, job_id=job_id)
        finish_job(
            context.session,
            tenant_id=context.tenant_id,
            job_id=job_id,
            state="succeeded",
            result=JobResult(result_ids=result_ids, progress=100),
        )
        _audit_allow(
            context,
            operation="forecasts.predict",
            object_key=f"forecast:{payload.material_id}:{payload.site_id}",
            reason=(
                f"{baseline_reason}；情景增幅 {_num_text(growth)}%；基准量 {_num_text(baseline_qty)}，"
                f"情景量 {_num_text(scenario_qty)}，预测期 {cutoff_date.isoformat()} 起 {HORIZON_DAYS} 天"
            ),
            digest_value=digest(
                "forecasts.predict",
                payload.material_id,
                payload.site_id,
                snapshot["id"],
                payload.history_days,
                growth,
                baseline_qty,
                scenario_qty,
                [str(row["id"]) for row in anomalies],
            ),
        )
        return 202, {"job_id": str(job_id), "state": "queued", "trace": context.trace}

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="forecasts.predict",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body


@router.post("/forecasts/adjust", status_code=200)
def adjust_forecast(
    payload: ForecastAdjustInput,
    context: Annotated[RequestContext, Depends(require_permission("forecasts.adjust"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        target = (
            context.session.execute(
                text(
                    """
                    SELECT f.id, f.row_ver, f.material_id, f.site_id, f.snapshot_id,
                           f.cutoff, f.period, f.qty, f.method, f.reason, f.abnormal,
                           s.org_id AS site_org_id
                    FROM plan.forecast f
                    JOIN logi.site s ON s.tenant_id = f.tenant_id AND s.id = f.site_id
                    WHERE f.tenant_id = :tenant AND f.id = :id
                    FOR UPDATE OF f
                    """
                ),
                {"tenant": str(context.tenant_id), "id": str(payload.id)},
            )
            .mappings()
            .first()
        )
        if target is None or target["site_org_id"] != context.org_id:
            raise DomainError(404, "NOT_VISIBLE", "预测行不存在或不可见", field="id")
        if target["method"] == METHOD_ACTUAL:
            raise DomainError(
                422, "RULE_FAILED", "实际值不可人工修订，请直接修订预测行", field="id"
            )
        if int(target["row_ver"]) != payload.expected_version:
            raise DomainError(
                409,
                "CONFLICT",
                f"预测行版本已变化（当前 v{int(target['row_ver'])}），不能静默覆盖",
                field="expected_version",
            )
        now = datetime.now(UTC)
        qty = _decimal(payload.qty)
        if target["method"] == METHOD_MANUAL:
            updated = (
                context.session.execute(
                    text(
                        """
                        UPDATE plan.forecast
                        SET qty = :qty, reason = :reason, adjusted_by = :actor,
                            adjusted_at = :now
                        WHERE tenant_id = :tenant AND id = :id AND row_ver = :expected
                        RETURNING id, row_ver
                        """
                    ),
                    {
                        "qty": qty,
                        "reason": payload.reason,
                        "actor": str(context.principal.person_id),
                        "now": now,
                        "tenant": str(context.tenant_id),
                        "id": str(target["id"]),
                        "expected": payload.expected_version,
                    },
                )
                .mappings()
                .first()
            )
            if updated is None:
                raise DomainError(409, "CONFLICT", "预测行版本已变化，不能静默覆盖")
            result_id = updated["id"]
            result_ver = int(updated["row_ver"])
        else:
            existing_manual = (
                context.session.execute(
                    text(
                        """
                        SELECT id, row_ver FROM plan.forecast
                        WHERE tenant_id = :tenant AND material_id = :material AND site_id = :site
                          AND snapshot_id = :snapshot AND cutoff = :cutoff
                          AND period = :period AND method = 'manual'
                        FOR UPDATE
                        """
                    ),
                    {
                        "tenant": str(context.tenant_id),
                        "material": str(target["material_id"]),
                        "site": str(target["site_id"]),
                        "snapshot": str(target["snapshot_id"]),
                        "cutoff": target["cutoff"],
                        "period": target["period"],
                    },
                )
                .mappings()
                .first()
            )
            if existing_manual is not None:
                updated = (
                    context.session.execute(
                        text(
                            """
                            UPDATE plan.forecast
                            SET qty = :qty, reason = :reason, adjusted_by = :actor,
                                adjusted_at = :now
                            WHERE tenant_id = :tenant AND id = :id
                            RETURNING id, row_ver
                            """
                        ),
                        {
                            "qty": qty,
                            "reason": payload.reason,
                            "actor": str(context.principal.person_id),
                            "now": now,
                            "tenant": str(context.tenant_id),
                            "id": str(existing_manual["id"]),
                        },
                    )
                    .mappings()
                    .one()
                )
                result_id = updated["id"]
                result_ver = int(updated["row_ver"])
            else:
                manual_id = uuid4()
                inserted = (
                    context.session.execute(
                        text(
                            """
                            INSERT INTO plan.forecast
                              (tenant_id, id, material_id, site_id, snapshot_id, cutoff, period,
                               qty, method, reason, abnormal, adjusted_by, adjusted_at)
                            VALUES (:tenant, :id, :material, :site, :snapshot, :cutoff, :period,
                                    :qty, 'manual', :reason, false, :actor, :now)
                            RETURNING id, row_ver
                            """
                        ),
                        {
                            "tenant": str(context.tenant_id),
                            "id": str(manual_id),
                            "material": str(target["material_id"]),
                            "site": str(target["site_id"]),
                            "snapshot": str(target["snapshot_id"]),
                            "cutoff": target["cutoff"],
                            "period": target["period"],
                            "qty": qty,
                            "reason": payload.reason,
                            "actor": str(context.principal.person_id),
                            "now": now,
                        },
                    )
                    .mappings()
                    .one()
                )
                result_id = inserted["id"]
                result_ver = int(inserted["row_ver"])
        _audit_allow(
            context,
            operation="forecasts.adjust",
            object_key=f"forecast:{result_id}",
            reason=(
                f"人工修订预测（原行 {target['id']} v{payload.expected_version}，"
                f"原方法 {target['method']}）：{payload.reason}"
            ),
            digest_value=digest(
                "forecasts.adjust",
                result_id,
                target["id"],
                payload.expected_version,
                qty,
                payload.reason,
                context.principal.person_id,
            ),
        )
        return 200, {
            "id": str(result_id),
            "row_ver": result_ver,
            "state": "updated",
            "trace": context.trace,
        }

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="forecasts.adjust",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body


@router.post("/forecasts/backtest", status_code=202)
def backtest_forecast(
    payload: ForecastBacktestInput,
    context: Annotated[RequestContext, Depends(require_permission("forecasts.backtest"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        model = payload.model.strip()
        if not model:
            raise DomainError(400, "BAD_INPUT", "回测模型不能为空", field="model")
        if model == METHOD_ACTUAL:
            raise DomainError(422, "RULE_FAILED", "实际值不可作为预测模型回测", field="model")
        snapshot = _resolve_snapshot(context, payload.snapshot_id, require=True)
        assert snapshot is not None
        cutoff = payload.cutoff
        samples = (
            context.session.execute(
                text(
                    """
                    SELECT f.id AS forecast_id, f.material_id, f.site_id, f.period,
                           f.cutoff AS train_cutoff, f.qty AS forecast_qty,
                           a.id AS actual_id, a.qty AS actual_qty
                    FROM plan.forecast f
                    JOIN logi.site s
                      ON s.tenant_id = f.tenant_id AND s.id = f.site_id AND s.org_id = :org
                    JOIN plan.forecast a
                      ON a.tenant_id = f.tenant_id AND a.snapshot_id = f.snapshot_id
                     AND a.material_id = f.material_id AND a.site_id = f.site_id
                     AND a.period = f.period AND a.method = 'actual'
                    JOIN logi.site s2
                      ON s2.tenant_id = a.tenant_id AND s2.id = a.site_id AND s2.org_id = :org
                    WHERE f.tenant_id = :tenant AND f.snapshot_id = :snapshot
                      AND f.method = :model
                      AND f.cutoff <= :cutoff
                      AND f.period <= :cutoff
                      AND a.period <= :cutoff
                      AND a.cutoff <= :cutoff
                    ORDER BY f.period, f.material_id, f.site_id, f.id
                    """
                ),
                {
                    "org": str(context.org_id),
                    "tenant": str(context.tenant_id),
                    "snapshot": str(snapshot["id"]),
                    "model": model,
                    "cutoff": cutoff,
                },
            )
            .mappings()
            .all()
        )
        now = datetime.now(UTC)
        job_id, _ = create_job(
            context.session,
            tenant_id=context.tenant_id,
            org_id=context.org_id,
            actor_id=context.principal.person_id,
            job_key=f"forecasts.backtest:{uuid4()}",
            kind="forecasts.backtest",
            snapshot_id=snapshot["id"],
        )
        start_job(context.session, tenant_id=context.tenant_id, job_id=job_id)
        if not samples:
            error = {
                "code": "NO_SAMPLES",
                "message": "回测截止日及之前无可回测的预测与实际样本（不使用未来样本）",
                "trace": context.trace,
                "retryable": False,
            }
            finish_job(
                context.session,
                tenant_id=context.tenant_id,
                job_id=job_id,
                state="failed",
                result=JobResult(progress=100, error=error),
            )
            _audit_allow(
                context,
                operation="forecasts.backtest",
                object_key=f"forecast-backtest:{model}:{cutoff.isoformat()}",
                reason=f"模型 {model} 截止 {cutoff.isoformat()} 无可回测样本，不使用未来样本",
                digest_value=digest_of("forecasts.backtest.none", model, cutoff, snapshot["id"]),
            )
            return 202, {"job_id": str(job_id), "state": "queued", "trace": context.trace}

        sum_abs = Decimal(0)
        sum_actual = Decimal(0)
        per_sample: list[tuple[UUID, Decimal, Decimal]] = []
        for sample in samples:
            forecast_qty = _decimal(sample["forecast_qty"])
            actual_qty = _decimal(sample["actual_qty"])
            abs_error = abs(forecast_qty - actual_qty)
            sum_abs += abs_error
            sum_actual += actual_qty
            per_sample.append((sample["forecast_id"], forecast_qty, actual_qty))
        if sum_actual > 0:
            wape: Decimal | None = _round6(sum_abs / sum_actual)
            note = "ok"
        else:
            wape = None
            note = "not_applicable"
        sample_count = len(per_sample)
        result_ids: list[UUID] = []
        for forecast_id, forecast_qty, actual_qty in per_sample:
            if actual_qty > 0:
                error_rate: Decimal | None = _round6(abs(forecast_qty - actual_qty) / actual_qty)
                error_note = "回测逐行误差率 = |预测−实际| ÷ 实际"
            else:
                error_rate = None
                error_note = "实际量为零，误差率不适用"
            context.session.execute(
                text(
                    """
                    UPDATE plan.forecast
                    SET error_rate = :error_rate,
                        error_note = :error_note,
                        backtest_model = :model,
                        backtest_cutoff = :cutoff,
                        backtest_wape = :wape,
                        backtest_abs_error = :abs_error,
                        backtest_actual_total = :actual_total,
                        backtest_samples = :samples,
                        backtest_note = :note,
                        backtested_at = :now
                    WHERE tenant_id = :tenant AND id = :id
                    """
                ),
                {
                    "error_rate": error_rate,
                    "error_note": error_note,
                    "model": model,
                    "cutoff": cutoff,
                    "wape": wape,
                    "abs_error": _round6(sum_abs),
                    "actual_total": _round6(sum_actual),
                    "samples": sample_count,
                    "note": note,
                    "now": now,
                    "tenant": str(context.tenant_id),
                    "id": str(forecast_id),
                },
            )
            result_ids.append(forecast_id)
        finish_job(
            context.session,
            tenant_id=context.tenant_id,
            job_id=job_id,
            state="succeeded",
            result=JobResult(result_ids=result_ids, progress=100),
        )
        wape_text = _num_text(wape) if wape is not None else "不适用（实际总量为零）"
        _audit_allow(
            context,
            operation="forecasts.backtest",
            object_key=f"forecast-backtest:{model}:{cutoff.isoformat()}",
            reason=(
                f"模型 {model} 截止 {cutoff.isoformat()} 回测 {sample_count} 个样本，"
                f"绝对误差和 {_num_text(sum_abs)}，实际量合计 {_num_text(sum_actual)}，WAPE {wape_text}"
            ),
            digest_value=digest(
                "forecasts.backtest",
                model,
                cutoff,
                snapshot["id"],
                sample_count,
                sum_abs,
                sum_actual,
                wape,
                note,
            ),
        )
        return 202, {"job_id": str(job_id), "state": "queued", "trace": context.trace}

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="forecasts.backtest",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body


@router.get("/forecasts")
def list_forecasts(
    context: Annotated[RequestContext, Depends(require_permission("forecasts.read"))],
    id: Annotated[UUID | None, Query()] = None,
    job_id: Annotated[UUID | None, Query()] = None,
    snapshot_id: Annotated[UUID | None, Query()] = None,
    cursor: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    from_at: Annotated[datetime | None, Query()] = None,
    to_at: Annotated[datetime | None, Query()] = None,
    site_id: Annotated[UUID | None, Query()] = None,
    material_id: Annotated[UUID | None, Query()] = None,
    period: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    method: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
) -> dict[str, Any]:
    del job_id
    for name, moment in (("from_at", from_at), ("to_at", to_at)):
        if moment is not None and moment.tzinfo is None:
            raise DomainError(400, "BAD_INPUT", f"{name} 必须包含时区", field=name)
    if from_at is not None and to_at is not None and to_at <= from_at:
        raise DomainError(400, "BAD_INPUT", "时间上界必须晚于下界", field="to_at")
    snapshot = _resolve_snapshot(context, snapshot_id)
    clauses = ["f.tenant_id = :tenant", "s.org_id = :org"]
    params: dict[str, Any] = {"tenant": str(context.tenant_id), "org": str(context.org_id)}
    if snapshot is not None:
        clauses.append("f.snapshot_id = :snapshot")
        params["snapshot"] = str(snapshot["id"])
    if id is not None:
        clauses.append("f.id = :id")
        params["id"] = str(id)
    if site_id is not None:
        clauses.append("f.site_id = :site_id")
        params["site_id"] = str(site_id)
    if material_id is not None:
        clauses.append("f.material_id = :material_id")
        params["material_id"] = str(material_id)
    if method:
        clauses.append("f.method = :method")
        params["method"] = method
    if from_at is not None:
        clauses.append("f.period >= :period_from")
        params["period_from"] = from_at.date()
    if to_at is not None:
        clauses.append("f.period <= :period_to")
        params["period_to"] = to_at.date()
    if period:
        try:
            if len(period) == 7 and period[4] == "-":
                start_day = date.fromisoformat(period + "-01")
                end_day = date(
                    start_day.year + (start_day.month // 12), start_day.month % 12 + 1, 1
                ) - timedelta(days=1)
                clauses.append("f.period BETWEEN :p_start AND :p_end")
                params["p_start"] = start_day
                params["p_end"] = end_day
            else:
                exact = date.fromisoformat(period)
                clauses.append("f.period = :p_exact")
                params["p_exact"] = exact
        except ValueError as exc:
            raise DomainError(
                400, "BAD_INPUT", "period 需为 YYYY-MM 或 YYYY-MM-DD", field="period"
            ) from exc

    rows = (
        context.session.execute(
            text(
                """
                SELECT f.id, f.row_ver, f.material_id, f.site_id, f.snapshot_id,
                       f.cutoff, f.period, f.qty, f.method, f.reason, f.abnormal,
                       f.adjusted_by, f.adjusted_at, f.error_rate, f.error_note,
                       m.code AS material_code, m.family AS material_family, m.uom AS material_uom,
                       s.code AS site_code, s.kind AS site_kind
                FROM plan.forecast f
                JOIN logi.site s ON s.tenant_id = f.tenant_id AND s.id = f.site_id
                JOIN plan.material m ON m.tenant_id = f.tenant_id AND m.id = f.material_id
                WHERE """
                + " AND ".join(clauses)
                + " ORDER BY f.period DESC, f.material_id, f.site_id, f.method, f.id"
            ),
            params,
        )
        .mappings()
        .all()
    )
    if id is not None and not rows:
        raise DomainError(404, "NOT_VISIBLE", "预测行不存在或不可见", field="id")

    items: list[dict[str, Any]] = []
    for row in rows:
        item: dict[str, Any] = {
            "id": str(row["id"]),
            "row_ver": int(row["row_ver"]),
            "material_id": str(row["material_id"]),
            "site_id": str(row["site_id"]),
            "snapshot_id": str(row["snapshot_id"]),
            "cutoff": row["cutoff"].isoformat(),
            "period": row["period"].isoformat(),
            "qty": _num_text(_decimal(row["qty"])),
            "method": row["method"],
            "abnormal": bool(row["abnormal"]),
            "material_code": row["material_code"],
            "material_family": row["material_family"],
            "material_uom": row["material_uom"],
            "site_code": row["site_code"],
            "site_kind": row["site_kind"],
            "digest": "",
        }
        if row["reason"]:
            item["reason"] = row["reason"]
        if row["adjusted_by"] is not None:
            item["adjusted_by"] = str(row["adjusted_by"])
        if row["adjusted_at"] is not None:
            item["adjusted_at"] = row["adjusted_at"].isoformat()
        if row["error_rate"] is not None:
            item["error_rate"] = _num_text(_decimal(row["error_rate"]))
        if row["error_note"]:
            item["error_note"] = row["error_note"]
        digest_payload = {key: value for key, value in item.items() if key != "digest"}
        item["digest"] = digest("forecast-row/v1", digest_payload)
        items.append(item)

    summary = {
        "row_count": len(items),
        "baseline_count": sum(1 for item in items if item["method"] == METHOD_BASELINE),
        "scenario_count": sum(1 for item in items if item["method"] == METHOD_SCENARIO),
        "manual_count": sum(1 for item in items if item["method"] == METHOD_MANUAL),
        "actual_count": sum(1 for item in items if item["method"] == METHOD_ACTUAL),
        "anomaly_count": sum(1 for item in items if item["abnormal"]),
    }

    backtest_where = ["f.tenant_id = :tenant", "s.org_id = :org", "f.backtest_model IS NOT NULL"]
    backtest_params: dict[str, Any] = {
        "tenant": str(context.tenant_id),
        "org": str(context.org_id),
    }
    if snapshot is not None:
        backtest_where.append("f.snapshot_id = :snapshot")
        backtest_params["snapshot"] = str(snapshot["id"])
    backtest_rows = (
        context.session.execute(
            text(
                """
                SELECT f.snapshot_id, f.backtest_model AS model, f.backtest_cutoff AS cutoff,
                       MAX(f.backtest_wape) AS wape,
                       MAX(f.backtest_abs_error) AS abs_error,
                       MAX(f.backtest_actual_total) AS actual_total,
                       MAX(f.backtest_samples) AS samples,
                       MAX(f.backtest_note) AS note,
                       MAX(f.backtested_at) AS backtested_at
                FROM plan.forecast f
                JOIN logi.site s ON s.tenant_id = f.tenant_id AND s.id = f.site_id
                WHERE """
                + " AND ".join(backtest_where)
                + """
                GROUP BY f.snapshot_id, f.backtest_model, f.backtest_cutoff
                ORDER BY MAX(f.backtested_at) DESC NULLS LAST
                LIMIT 20
                """
            ),
            backtest_params,
        )
        .mappings()
        .all()
    )
    backtests: list[dict[str, Any]] = []
    for row in backtest_rows:
        entry: dict[str, Any] = {
            "snapshot_id": str(row["snapshot_id"]),
            "model": row["model"],
            "cutoff": row["cutoff"].isoformat(),
            "abs_error_total": _num_text(_decimal(row["abs_error"] or 0)),
            "actual_total": _num_text(_decimal(row["actual_total"] or 0)),
            "sample_count": int(row["samples"] or 0),
            "note": row["note"] or "ok",
        }
        if row["wape"] is not None:
            entry["wape"] = _num_text(_decimal(row["wape"]))
        if row["backtested_at"] is not None:
            entry["backtested_at"] = row["backtested_at"].isoformat()
        backtests.append(entry)

    material_rows = (
        context.session.execute(
            text(
                """
                SELECT id, code, family, uom FROM plan.material
                WHERE tenant_id = :tenant ORDER BY code, id LIMIT 500
                """
            ),
            {"tenant": str(context.tenant_id)},
        )
        .mappings()
        .all()
    )
    site_rows = (
        context.session.execute(
            text(
                """
                SELECT id, code, kind, zone FROM logi.site
                WHERE tenant_id = :tenant AND org_id = :org ORDER BY code, id LIMIT 500
                """
            ),
            {"tenant": str(context.tenant_id), "org": str(context.org_id)},
        )
        .mappings()
        .all()
    )

    offset = _decode_offset(cursor) if cursor else 0
    page_items = items[offset : offset + limit]
    as_of = snapshot["cutoff"] if snapshot is not None else datetime.now(UTC)
    response: dict[str, Any] = {
        "items": page_items,
        "trace": context.trace,
        "as_of": as_of.isoformat(),
        "stale": False,
        "redacted": [],
        "summary": summary,
        "backtests": backtests,
        "materials": [
            {
                "id": str(row["id"]),
                "code": row["code"],
                "family": row["family"],
                "uom": row["uom"],
            }
            for row in material_rows
        ],
        "sites": [
            {
                "id": str(row["id"]),
                "code": row["code"],
                "kind": row["kind"],
                "zone": row["zone"],
            }
            for row in site_rows
        ],
    }
    if snapshot is not None:
        response["snapshot_id"] = str(snapshot["id"])
    if offset + limit < len(items):
        response["next_cursor"] = _encode_offset(offset + limit)
    return response
