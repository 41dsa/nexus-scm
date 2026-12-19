"""业务价值 / 成本收益：费用基线冻结、凭证分摊独立复核与全额冲销。

口径与约束：
- 费用基线冻结在 fin.baseline（组织、快照、会计期、可比组、业务量、费率、币种），
  同一唯一键下不允许静默覆盖，重复提交同值返回原基线；
- 凭证分摊写入 fin.share，仅直接节省（fin.benefit.kind='direct'）可分摊，
  复核人不能是收益登记人，凭证币种须与价值事件一致；
- 分摊累计不得超过凭证可分摊额（凭证原币金额 - 累计已分），数据库触发器再次校验；
- 负差额来自价值事件净额（gross - cost - residual - overlap < 0），在明细与汇总中如实保留，
  不截断为零；
- 已确认分摊只能通过全额冲销更正：冲销单关联原分摊，保留原行与原复核人，凭证余额随同恢复；
- 金额字段权限不足时拒绝查看，避免通过合计或排序反推。
"""

from __future__ import annotations

import base64
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Annotated, Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Header, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError

from app.core.audit import audit_denied
from app.core.authorization import Scope
from app.core.canonical import digest
from app.core.deps import RequestContext, current_scope, require_permission
from app.core.errors import DomainError
from app.core.idempotency import execute_idempotent, validate_key

router = APIRouter(tags=["业务价值"])
DEFAULT_LIMIT = 30
MAX_LIMIT = 100
DECIMAL_PATTERN = r"^(0|[1-9][0-9]{0,15})(\.[0-9]{1,6})?$"
CURRENCY_PATTERN = r"^[A-Z]{3}$"


class SavingsBaselineInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    snapshot_id: UUID
    cohort: str = Field(min_length=1, max_length=2000)
    period: date
    volume: str = Field(pattern=DECIMAL_PATTERN, max_length=40)
    rate: str = Field(pattern=DECIMAL_PATTERN, max_length=40)
    currency: str = Field(pattern=CURRENCY_PATTERN)


class SavingsAllocateInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    voucher_id: UUID
    value_id: UUID
    amount: str = Field(pattern=DECIMAL_PATTERN, max_length=40)
    currency: str = Field(pattern=CURRENCY_PATTERN)


class SavingsReverseInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    share_id: UUID
    reason: str = Field(min_length=1, max_length=2000)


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


def _num_text(value: Decimal | int | str | None) -> str:
    if value is None:
        return "0"
    number = value if isinstance(value, Decimal) else Decimal(str(value))
    rounded = number.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
    if rounded == 0:
        return "0"
    text_value = format(rounded.normalize(), "f")
    if "." in text_value:
        text_value = text_value.rstrip("0").rstrip(".")
    return text_value


def _resolve_snapshot(context: RequestContext, snapshot_id: UUID | None) -> dict[str, Any] | None:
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
            raise DomainError(422, "RULE_FAILED", "快照未封存，不能冻结费用基线", field="snapshot_id")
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


def _benefit_for_org(
    context: RequestContext, benefit_id: UUID, *, lock: bool = False
) -> dict[str, Any]:
    suffix = " FOR UPDATE OF b" if lock else ""
    row = (
        context.session.execute(
            text(
                """
                SELECT b.id, b.kind, b.author_id, b.gross, b.cost, b.residual, b.overlap,
                       b.hours, b.currency, b.baseline_id, b.risk_id, b.plan_id, b.action_id,
                       b.conclusion, b.row_ver,
                       COALESCE(bl.org_id, r.org_id) AS org_id
                FROM fin.benefit b
                LEFT JOIN fin.baseline bl
                  ON bl.tenant_id = b.tenant_id AND bl.id = b.baseline_id
                LEFT JOIN risk.risk r
                  ON r.tenant_id = b.tenant_id AND r.id = b.risk_id
                WHERE b.tenant_id = :tenant AND b.id = :id
                """
                + suffix
            ),
            {"tenant": str(context.tenant_id), "id": str(benefit_id)},
        )
        .mappings()
        .first()
    )
    if row is None or row["org_id"] != context.org_id:
        raise DomainError(404, "NOT_VISIBLE", "价值事件不存在或不可见", field="value_id")
    return dict(row)


@router.post("/savings/baseline", status_code=201)
def create_savings_baseline(
    payload: SavingsBaselineInput,
    context: Annotated[RequestContext, Depends(require_permission("savings.baseline"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        cohort = payload.cohort.strip()
        if not cohort:
            raise DomainError(422, "RULE_FAILED", "可比组不能为空", field="cohort")
        volume = _decimal(payload.volume, "volume")
        rate = _decimal(payload.rate, "rate")
        if volume <= 0:
            raise DomainError(422, "RULE_FAILED", "业务量必须大于 0", field="volume")
        if rate < 0:
            raise DomainError(422, "RULE_FAILED", "费率不能为负数", field="rate")
        snapshot = _resolve_snapshot(context, payload.snapshot_id)
        assert snapshot is not None
        existing = (
            context.session.execute(
                text(
                    """
                    SELECT id, row_ver, volume, rate, currency
                    FROM fin.baseline
                    WHERE tenant_id = :tenant AND org_id = :org AND period = :period
                      AND cohort = :cohort AND snapshot_id = :snapshot AND currency = :currency
                    FOR UPDATE
                    """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "org": str(context.org_id),
                    "period": payload.period,
                    "cohort": cohort,
                    "snapshot": str(snapshot["id"]),
                    "currency": payload.currency,
                },
            )
            .mappings()
            .first()
        )
        if existing is not None:
            if (
                Decimal(str(existing["volume"])) == volume
                and Decimal(str(existing["rate"])) == rate
                and existing["currency"] == payload.currency
            ):
                return 201, {
                    "id": str(existing["id"]),
                    "row_ver": int(existing["row_ver"]),
                    "state": "frozen",
                    "trace": context.trace,
                }
            raise DomainError(
                409,
                "CONFLICT",
                "该期间、可比组与快照的费用基线已冻结，禁止静默覆盖",
            )
        row = (
            context.session.execute(
                text(
                    """
                    INSERT INTO fin.baseline
                      (tenant_id, org_id, period, cohort, volume, rate, currency, snapshot_id)
                    VALUES (:tenant, :org, :period, :cohort, :volume, :rate, :currency, :snapshot)
                    RETURNING id, row_ver
                    """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "org": str(context.org_id),
                    "period": payload.period,
                    "cohort": cohort,
                    "volume": volume,
                    "rate": rate,
                    "currency": payload.currency,
                    "snapshot": str(snapshot["id"]),
                },
            )
            .mappings()
            .one()
        )
        _audit(
            context,
            operation="savings.baseline",
            object_key=f"baseline:{row['id']}",
            reason=(
                f"冻结费用基线 {cohort} {payload.period.isoformat()}："
                f"业务量 {_num_text(volume)}，费率 {_num_text(rate)} {payload.currency}，"
                f"快照 {snapshot['id']}"
            ),
            digest_value=digest(
                "savings.baseline",
                row["id"],
                payload.model_dump(mode="json"),
                snapshot["id"],
            ),
        )
        return 201, {
            "id": str(row["id"]),
            "row_ver": int(row["row_ver"]),
            "state": "frozen",
            "trace": context.trace,
        }

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="savings.baseline",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body


@router.post("/savings/allocate", status_code=201)
def allocate_savings(
    payload: SavingsAllocateInput,
    context: Annotated[RequestContext, Depends(require_permission("savings.allocate"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        amount = _decimal(payload.amount, "amount")
        if amount <= 0:
            raise DomainError(422, "RULE_FAILED", "分摊金额必须大于 0", field="amount")
        voucher = (
            context.session.execute(
                text(
                    """
                    SELECT id, org_id, period, ref_no, seq, item, amount, used, currency, row_ver
                    FROM fin.voucher
                    WHERE tenant_id = :tenant AND id = :id
                    FOR UPDATE
                    """
                ),
                {"tenant": str(context.tenant_id), "id": str(payload.voucher_id)},
            )
            .mappings()
            .first()
        )
        if voucher is None or voucher["org_id"] != context.org_id:
            raise DomainError(404, "NOT_VISIBLE", "凭证行不存在或不可见", field="voucher_id")
        if voucher["currency"] != payload.currency:
            raise DomainError(422, "RULE_FAILED", "分摊币种与凭证行币种不一致", field="currency")
        voucher_amount = Decimal(str(voucher["amount"]))
        voucher_used = Decimal(str(voucher["used"]))
        balance = voucher_amount - voucher_used
        if amount > balance:
            raise DomainError(
                422,
                "RULE_FAILED",
                f"分摊超过凭证可分摊净额：可用余额 {_num_text(balance)} {voucher['currency']}",
                field="amount",
            )
        benefit = _benefit_for_org(context, payload.value_id, lock=True)
        if benefit["kind"] != "direct":
            raise DomainError(422, "RULE_FAILED", "仅直接节省价值事件可分摊凭证", field="value_id")
        if benefit["currency"] != payload.currency:
            raise DomainError(422, "RULE_FAILED", "价值事件币种与凭证币种不一致", field="currency")
        if benefit["author_id"] == context.principal.person_id:
            audit_denied(
                tenant_id=context.tenant_id,
                actor_id=context.principal.person_id,
                operation="savings.allocate",
                object_key=f"benefit:{payload.value_id}",
                reason="登记人不能同时复核本人收益",
                trace=context.trace,
                org=context.org_id,
            )
            raise DomainError(403, "DENIED", "登记人不能同时复核本人收益")
        try:
            share = (
                context.session.execute(
                    text(
                        """
                        INSERT INTO fin.share
                          (tenant_id, value_id, voucher_id, reviewer_id, amount, ref_no)
                        VALUES (:tenant, :value, :voucher, :reviewer, :amount, :ref_no)
                        RETURNING id, row_ver
                        """
                    ),
                    {
                        "tenant": str(context.tenant_id),
                        "value": str(payload.value_id),
                        "voucher": str(payload.voucher_id),
                        "reviewer": str(context.principal.person_id),
                        "amount": amount,
                        "ref_no": f"SHARE-{uuid4().hex}",
                    },
                )
                .mappings()
                .one()
            )
        except IntegrityError as exc:
            raise DomainError(409, "CONFLICT", "分摊记录冲突，请核对凭证与价值事件") from exc
        except DBAPIError as exc:
            raise DomainError(
                422, "RULE_FAILED", "分摊被凭证净额、币种或独立复核约束拒绝"
            ) from exc
        _audit(
            context,
            operation="savings.allocate",
            object_key=f"share:{share['id']}",
            reason=(
                f"复核分摊 {payload.value_id} -> 凭证 {voucher['ref_no']}#{voucher['seq']} "
                f"金额 {_num_text(amount)} {payload.currency}"
            ),
            digest_value=digest(
                "savings.allocate",
                share["id"],
                payload.model_dump(mode="json"),
                voucher["row_ver"],
            ),
        )
        return 201, {
            "id": str(share["id"]),
            "row_ver": int(share["row_ver"]),
            "state": "confirmed",
            "trace": context.trace,
        }

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="savings.allocate",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body


@router.post("/savings/reverse", status_code=201)
def reverse_savings(
    payload: SavingsReverseInput,
    context: Annotated[RequestContext, Depends(require_permission("savings.reverse"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        original = (
            context.session.execute(
                text(
                    """
                    SELECT s.id, s.value_id, s.voucher_id, s.reviewer_id, s.amount, s.ref_no,
                           s.reversal_id, s.row_ver, s.created_at
                    FROM fin.share s
                    JOIN fin.voucher v ON v.tenant_id = s.tenant_id AND v.id = s.voucher_id
                    WHERE s.tenant_id = :tenant AND s.id = :id AND v.org_id = :org
                    FOR UPDATE OF s
                    """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "id": str(payload.share_id),
                    "org": str(context.org_id),
                },
            )
            .mappings()
            .first()
        )
        if original is None:
            raise DomainError(404, "NOT_VISIBLE", "分摊记录不存在或不可见", field="share_id")
        if original["reversal_id"] is not None:
            raise DomainError(409, "CONFLICT", "冲销记录不能再次冲销", field="share_id")
        existing_reversal = context.session.execute(
            text(
                """
                SELECT id FROM fin.share
                WHERE tenant_id = :tenant AND reversal_id = :original LIMIT 1
                """
            ),
            {"tenant": str(context.tenant_id), "original": str(payload.share_id)},
        ).first()
        if existing_reversal is not None:
            raise DomainError(409, "CONFLICT", "该分摊已全额冲销，不能重复冲销", field="share_id")
        benefit = _benefit_for_org(context, original["value_id"], lock=True)
        if benefit["author_id"] == context.principal.person_id:
            audit_denied(
                tenant_id=context.tenant_id,
                actor_id=context.principal.person_id,
                operation="savings.reverse",
                object_key=f"share:{payload.share_id}",
                reason="登记人不能同时复核本人收益的冲销",
                trace=context.trace,
                org=context.org_id,
            )
            raise DomainError(403, "DENIED", "登记人不能同时复核本人收益的冲销")
        try:
            reversal = (
                context.session.execute(
                    text(
                        """
                        INSERT INTO fin.share
                          (tenant_id, value_id, voucher_id, reviewer_id, amount, ref_no, reversal_id)
                        VALUES (:tenant, :value, :voucher, :reviewer, :amount, :ref_no, :reversal)
                        RETURNING id, row_ver
                        """
                    ),
                    {
                        "tenant": str(context.tenant_id),
                        "value": str(original["value_id"]),
                        "voucher": str(original["voucher_id"]),
                        "reviewer": str(context.principal.person_id),
                        "amount": original["amount"],
                        "ref_no": f"REV-{uuid4().hex}",
                        "reversal": str(payload.share_id),
                    },
                )
                .mappings()
                .one()
            )
        except IntegrityError as exc:
            raise DomainError(409, "CONFLICT", "该分摊已冲销或冲销单已存在") from exc
        except DBAPIError as exc:
            raise DomainError(422, "RULE_FAILED", "冲销被原分摊或凭证余额约束拒绝") from exc
        _audit(
            context,
            operation="savings.reverse",
            object_key=f"share:{payload.share_id}",
            reason=f"全额冲销原分摊 {payload.share_id}：{payload.reason}；冲销单 {reversal['id']}",
            digest_value=digest(
                "savings.reverse",
                payload.share_id,
                reversal["id"],
                payload.reason,
                original["row_ver"],
            ),
        )
        return 201, {
            "id": str(reversal["id"]),
            "row_ver": int(reversal["row_ver"]),
            "state": "reversed",
            "trace": context.trace,
        }

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="savings.reverse",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body


@router.get("/savings")
def list_savings(
    context: Annotated[RequestContext, Depends(require_permission("savings.read"))],
    scope: Annotated[Scope, Depends(current_scope)],
    id: Annotated[UUID | None, Query()] = None,
    job_id: Annotated[UUID | None, Query()] = None,
    snapshot_id: Annotated[UUID | None, Query()] = None,
    cursor: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    from_at: Annotated[datetime | None, Query()] = None,
    to_at: Annotated[datetime | None, Query()] = None,
    period: Annotated[date | None, Query()] = None,
    voucher_id: Annotated[UUID | None, Query()] = None,
    value_id: Annotated[UUID | None, Query()] = None,
) -> dict[str, Any]:
    del job_id
    for name, moment in (("from_at", from_at), ("to_at", to_at)):
        if moment is not None and moment.tzinfo is None:
            raise DomainError(400, "BAD_INPUT", f"{name} 必须包含时区", field=name)
    if from_at is not None and to_at is not None and to_at <= from_at:
        raise DomainError(400, "BAD_INPUT", "时间上界必须晚于下界", field="to_at")
    if not (scope.allows_field("amount") and scope.allows_field("gross")):
        audit_denied(
            tenant_id=context.tenant_id,
            actor_id=context.principal.person_id,
            operation="savings.read",
            object_key=f"org:{context.org_id}",
            reason="无金额字段权限，禁止查看成本收益",
            trace=context.trace,
            org=context.org_id,
        )
        raise DomainError(403, "DENIED", "无金额字段权限，禁止查看成本收益")
    snapshot = _resolve_snapshot(context, snapshot_id)
    clauses = ["s.tenant_id = :tenant", "v.org_id = :org"]
    params: dict[str, Any] = {
        "tenant": str(context.tenant_id),
        "org": str(context.org_id),
    }
    if id is not None:
        clauses.append("s.id = :id")
        params["id"] = str(id)
    if period is not None:
        clauses.append("v.period = :period")
        params["period"] = period
    if voucher_id is not None:
        clauses.append("s.voucher_id = :voucher_id")
        params["voucher_id"] = str(voucher_id)
    if value_id is not None:
        clauses.append("s.value_id = :value_id")
        params["value_id"] = str(value_id)
    if from_at is not None:
        clauses.append("s.created_at >= :from_at")
        params["from_at"] = from_at
    if to_at is not None:
        clauses.append("s.created_at <= :to_at")
        params["to_at"] = to_at
    rows = (
        context.session.execute(
            text(
                """
                SELECT s.id, s.row_ver, s.value_id, s.voucher_id, s.reviewer_id, s.amount,
                       s.ref_no, s.reversal_id, s.created_at,
                       v.amount AS voucher_amount, v.used AS voucher_used,
                       v.currency AS voucher_currency, v.period AS voucher_period,
                       v.ref_no AS voucher_ref_no, v.seq AS voucher_seq, v.item AS voucher_item,
                       b.kind, b.author_id, b.gross, b.cost, b.residual, b.overlap,
                       b.hours, b.currency AS benefit_currency, b.baseline_id, b.conclusion,
                       bl.cohort, bl.snapshot_id,
                       EXISTS (
                         SELECT 1 FROM fin.share r2
                         WHERE r2.tenant_id = s.tenant_id AND r2.reversal_id = s.id
                       ) AS has_reversal
                FROM fin.share s
                JOIN fin.voucher v ON v.tenant_id = s.tenant_id AND v.id = s.voucher_id
                JOIN fin.benefit b ON b.tenant_id = s.tenant_id AND b.id = s.value_id
                LEFT JOIN fin.baseline bl
                  ON bl.tenant_id = b.tenant_id AND bl.id = b.baseline_id
                WHERE """
                + " AND ".join(clauses)
                + " ORDER BY s.created_at DESC, s.id DESC"
            ),
            params,
        )
        .mappings()
        .all()
    )
    if id is not None and not rows:
        raise DomainError(404, "NOT_VISIBLE", "分摊记录不存在或不可见", field="id")

    all_items: list[dict[str, Any]] = []
    for row in rows:
        voucher_amount = Decimal(str(row["voucher_amount"]))
        voucher_used = Decimal(str(row["voucher_used"]))
        gross = Decimal(str(row["gross"]))
        cost = Decimal(str(row["cost"]))
        residual = Decimal(str(row["residual"]))
        overlap = Decimal(str(row["overlap"]))
        net = gross - cost - residual - overlap
        if row["reversal_id"] is not None:
            state = "reversal"
        elif row["has_reversal"]:
            state = "reversed"
        else:
            state = "confirmed"
        item: dict[str, Any] = {
            "id": str(row["id"]),
            "row_ver": int(row["row_ver"]),
            "voucher_id": str(row["voucher_id"]),
            "amount": _num_text(voucher_amount),
            "used": _num_text(voucher_used),
            "balance": _num_text(voucher_amount - voucher_used),
            "currency": row["voucher_currency"],
            "net": _num_text(net),
            "value_id": str(row["value_id"]),
            "share_amount": _num_text(Decimal(str(row["amount"]))),
            "reviewer_id": str(row["reviewer_id"]),
            "ref_no": row["ref_no"],
            "state": state,
            "period": row["voucher_period"].isoformat(),
            "voucher_ref_no": row["voucher_ref_no"],
            "voucher_seq": int(row["voucher_seq"]),
            "voucher_item": row["voucher_item"],
            "kind": row["kind"],
            "gross": _num_text(gross),
            "cost": _num_text(cost),
            "residual": _num_text(residual),
            "overlap": _num_text(overlap),
            "conclusion": row["conclusion"],
            "author_id": str(row["author_id"]),
            "created_at": row["created_at"].isoformat(),
            "digest": "",
        }
        if row["reversal_id"] is not None:
            item["reversal_id"] = str(row["reversal_id"])
        if row["baseline_id"] is not None:
            item["baseline_id"] = str(row["baseline_id"])
        if row["cohort"] is not None:
            item["cohort"] = row["cohort"]
        if row["snapshot_id"] is not None:
            item["snapshot_id"] = str(row["snapshot_id"])
        item["digest"] = digest("savings-row/v1", item)
        all_items.append(item)

    summary = {
        "share_count": len(all_items),
        "confirmed_count": sum(1 for item in all_items if item["state"] == "confirmed"),
        "reversed_count": sum(1 for item in all_items if item["state"] == "reversed"),
        "reversal_count": sum(1 for item in all_items if item["state"] == "reversal"),
        "negative_net_count": sum(1 for item in all_items if Decimal(item["net"]) < 0),
        "note": "负差额保留实际负数，不截断为零；分摊累计不得超过凭证可分摊净额；已确认收益只能冲销更正。",
    }

    baselines = context.session.execute(
        text(
            """
            SELECT id, row_ver, period, cohort, volume, rate, currency, snapshot_id
            FROM fin.baseline
            WHERE tenant_id = :tenant AND org_id = :org
            ORDER BY period DESC, cohort, created_at DESC
            LIMIT 100
            """
        ),
        {"tenant": str(context.tenant_id), "org": str(context.org_id)},
    ).mappings().all()
    vouchers = context.session.execute(
        text(
            """
            SELECT id, row_ver, period, ref_no, seq, item, amount, used, currency
            FROM fin.voucher
            WHERE tenant_id = :tenant AND org_id = :org
            ORDER BY period DESC, ref_no, seq
            LIMIT 100
            """
        ),
        {"tenant": str(context.tenant_id), "org": str(context.org_id)},
    ).mappings().all()
    benefit_rows = context.session.execute(
        text(
            """
            SELECT b.id, b.kind, b.baseline_id, b.gross, b.cost, b.residual, b.overlap,
                   b.hours, b.currency, b.conclusion, b.author_id,
                   bl.cohort, bl.snapshot_id
            FROM fin.benefit b
            LEFT JOIN fin.baseline bl
              ON bl.tenant_id = b.tenant_id AND bl.id = b.baseline_id
            LEFT JOIN risk.risk r
              ON r.tenant_id = b.tenant_id AND r.id = b.risk_id
            WHERE b.tenant_id = :tenant AND b.kind = 'direct'
              AND COALESCE(bl.org_id, r.org_id) = :org
            ORDER BY b.created_at DESC, b.id DESC
            LIMIT 100
            """
        ),
        {"tenant": str(context.tenant_id), "org": str(context.org_id)},
    ).mappings().all()

    offset = _decode_offset(cursor) if cursor else 0
    page_items = all_items[offset : offset + limit]
    as_of = snapshot["cutoff"] if snapshot is not None else datetime.now(UTC)
    response: dict[str, Any] = {
        "items": page_items,
        "summary": summary,
        "baselines": [
            {
                "id": str(row["id"]),
                "row_ver": int(row["row_ver"]),
                "period": row["period"].isoformat(),
                "cohort": row["cohort"],
                "volume": _num_text(row["volume"]),
                "rate": _num_text(row["rate"]),
                "currency": row["currency"],
                "snapshot_id": str(row["snapshot_id"]),
            }
            for row in baselines
        ],
        "vouchers": [
            {
                "id": str(row["id"]),
                "row_ver": int(row["row_ver"]),
                "period": row["period"].isoformat(),
                "ref_no": row["ref_no"],
                "seq": int(row["seq"]),
                "item": row["item"],
                "amount": _num_text(row["amount"]),
                "used": _num_text(row["used"]),
                "balance": _num_text(Decimal(str(row["amount"])) - Decimal(str(row["used"]))),
                "currency": row["currency"],
            }
            for row in vouchers
        ],
        "value_events": [
            {
                "id": str(row["id"]),
                "kind": row["kind"],
                "baseline_id": str(row["baseline_id"]) if row["baseline_id"] else None,
                "cohort": row["cohort"],
                "snapshot_id": str(row["snapshot_id"]) if row["snapshot_id"] else None,
                "gross": _num_text(row["gross"]),
                "cost": _num_text(row["cost"]),
                "residual": _num_text(row["residual"]),
                "overlap": _num_text(row["overlap"]),
                "net": _num_text(
                    Decimal(str(row["gross"]))
                    - Decimal(str(row["cost"]))
                    - Decimal(str(row["residual"]))
                    - Decimal(str(row["overlap"]))
                ),
                "currency": row["currency"],
                "conclusion": row["conclusion"],
                "author_id": str(row["author_id"]),
            }
            for row in benefit_rows
        ],
        "trace": context.trace,
        "as_of": as_of.isoformat(),
        "stale": False,
        "redacted": [],
    }
    if snapshot is not None:
        response["snapshot_id"] = str(snapshot["id"])
    if offset + limit < len(all_items):
        response["next_cursor"] = _encode_offset(offset + limit)
    return response
