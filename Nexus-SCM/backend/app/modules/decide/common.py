"""决策模块共享辅助：主体归属、事件接入与审计。"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text

from app.core.audit import digest_of
from app.core.deps import RequestContext
from app.core.errors import DomainError


class EventEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid")

    connector_id: UUID
    batch_id: UUID
    event_key: str = Field(min_length=1, max_length=2000)
    external_key: str = Field(min_length=1, max_length=2000)
    rev: int = Field(ge=1)
    occurred_at: datetime


def parse_decimal(value: str, field: str, *, positive: bool = False, non_negative: bool = True) -> Decimal:
    try:
        number = Decimal(value)
    except Exception as exc:  # noqa: BLE001
        raise DomainError(422, "RULE_FAILED", f"字段 {field} 不是有效数字", field=field) from exc
    if not number.is_finite():
        raise DomainError(422, "RULE_FAILED", f"字段 {field} 不是有效数字", field=field)
    if positive and number <= 0:
        raise DomainError(422, "RULE_FAILED", f"字段 {field} 必须大于 0", field=field)
    if non_negative and number < 0:
        raise DomainError(422, "RULE_FAILED", f"字段 {field} 不能为负数", field=field)
    return number


def fmt(value: Decimal | int | str | None) -> str:
    if value is None:
        return ""
    return format(Decimal(str(value)).normalize(), "f")


def subject_org_and_meta(context: RequestContext, subject_type: str, subject_id: UUID) -> dict[str, Any] | None:
    """解析审批对象的组织、风险等级、金额与币种。"""
    if subject_type == "plan":
        row = (
            context.session.execute(
                text(
                    """
                    SELECT p.row_ver, p.cost, p.currency, p.feasible, p.scene_id,
                           sc.snapshot_id, r.org_id, r.level
                    FROM decide.plan p
                    JOIN decide.scene sc ON sc.tenant_id = p.tenant_id AND sc.id = p.scene_id
                    JOIN risk.risk r ON r.tenant_id = sc.tenant_id AND r.id = sc.risk_id
                    WHERE p.tenant_id = :tenant AND p.id = :id
                    """
                ),
                {"tenant": str(context.tenant_id), "id": str(subject_id)},
            )
            .mappings()
            .first()
        )
        if row is None:
            return None
        return {
            "subject_type": "plan",
            "subject_id": subject_id,
            "row_ver": int(row["row_ver"]),
            "org_id": row["org_id"],
            "level": int(row["level"]),
            "amount": Decimal(row["cost"]),
            "currency": row["currency"],
            "feasible": bool(row["feasible"]),
            "snapshot_id": row["snapshot_id"],
        }
    if subject_type == "move":
        row = (
            context.session.execute(
                text(
                    """
                    SELECT m.row_ver, m.qty, m.material_id, m.origin_id, m.shipped, m.received,
                           m.lost, m.returned, m.cancelled, o.org_id
                    FROM logi.move m
                    JOIN logi.site o ON o.tenant_id = m.tenant_id AND o.id = m.origin_id
                    WHERE m.tenant_id = :tenant AND m.id = :id
                    """
                ),
                {"tenant": str(context.tenant_id), "id": str(subject_id)},
            )
            .mappings()
            .first()
        )
        if row is None:
            return None
        return {
            "subject_type": "move",
            "subject_id": subject_id,
            "row_ver": int(row["row_ver"]),
            "org_id": row["org_id"],
            "level": 1,
            "amount": Decimal("0"),
            "currency": "CNY",
            "feasible": True,
            "snapshot_id": None,
            "row": dict(row),
        }
    if subject_type == "replen":
        row = (
            context.session.execute(
                text(
                    """
                    SELECT rp.row_ver, rp.qty, rp.material_id, rp.site_id, s.org_id
                    FROM logi.replen rp
                    JOIN logi.site s ON s.tenant_id = rp.tenant_id AND s.id = rp.site_id
                    WHERE rp.tenant_id = :tenant AND rp.id = :id
                    """
                ),
                {"tenant": str(context.tenant_id), "id": str(subject_id)},
            )
            .mappings()
            .first()
        )
        if row is None:
            return None
        return {
            "subject_type": "replen",
            "subject_id": subject_id,
            "row_ver": int(row["row_ver"]),
            "org_id": row["org_id"],
            "level": 1,
            "amount": Decimal("0"),
            "currency": "CNY",
            "feasible": True,
            "snapshot_id": None,
            "row": dict(row),
        }
    raise DomainError(400, "BAD_INPUT", "不支持的主体类型", field="subject_type")


def approval_org_id(context: RequestContext, approval_id: UUID) -> tuple[dict[str, Any] | None, UUID | None]:
    """返回审批记录及所属组织。"""
    approval = (
        context.session.execute(
            text(
                """
                SELECT id, plan_id, move_id, replen_id, route_id, applicant_id, digest,
                       chain, state, expires_at, row_ver, created_at
                FROM decide.approval
                WHERE tenant_id = :tenant AND id = :id
                """
            ),
            {"tenant": str(context.tenant_id), "id": str(approval_id)},
        )
        .mappings()
        .first()
    )
    if approval is None:
        return None, None
    subject_type = "plan" if approval["plan_id"] else "move" if approval["move_id"] else "replen"
    subject_id = approval["plan_id"] or approval["move_id"] or approval["replen_id"]
    meta = subject_org_and_meta(context, subject_type, subject_id)
    return dict(approval), (meta["org_id"] if meta else None)


def chain_steps(chain: Any) -> list[int]:
    if isinstance(chain, str):
        try:
            chain = json.loads(chain)
        except json.JSONDecodeError:
            return []
    if not isinstance(chain, list):
        return []
    steps: list[int] = []
    for index, item in enumerate(chain):
        if isinstance(item, int):
            steps.append(item)
        elif isinstance(item, dict):
            try:
                steps.append(int(item.get("step", index + 1)))
            except (TypeError, ValueError):
                steps.append(index + 1)
        else:
            steps.append(index + 1)
    return sorted(set(steps))


def write_audit(
    context: RequestContext,
    *,
    operation: str,
    object_key: str,
    reason: str,
    digest: str,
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
            "digest": digest,
        },
    )


def ingest_event(
    context: RequestContext,
    *,
    event_type: str,
    operation: str,
    request_key: str,
    payload: EventEnvelope,
    object_key: str,
    apply_fn: Callable[[UUID], str],
) -> dict[str, Any]:
    """外部事件统一接入：连接器/批次校验、去重、原始事件落库与业务应用。"""
    from app.core.idempotency import execute_idempotent, validate_key

    key = validate_key(request_key)

    def handler() -> tuple[int, dict[str, Any]]:
        connector = context.session.execute(
            text("SELECT id, org_id, state FROM gov.connector WHERE tenant_id = :tenant AND id = :id"),
            {"tenant": str(context.tenant_id), "id": str(payload.connector_id)},
        ).first()
        if connector is None or connector[1] != context.org_id:
            raise DomainError(404, "NOT_VISIBLE", "连接器不存在或不可见")
        if connector[2] == "disabled":
            raise DomainError(409, "CONFLICT", "连接器已停用，不能继续写入事件")
        checksum = digest_of(
            "event",
            event_type,
            json.dumps(payload.model_dump(mode="json"), sort_keys=True, ensure_ascii=False, separators=(",", ":")),
        )
        existing = context.session.execute(
            text(
                """
                SELECT id, checksum FROM gov.raw_event
                WHERE tenant_id = :tenant AND connector_id = :connector AND event_key = :key
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "connector": str(payload.connector_id),
                "key": payload.event_key,
            },
        ).first()
        if existing is not None:
            if existing[1] == checksum:
                return 200, {"event_key": payload.event_key, "disposition": "duplicate", "trace": context.trace}
            raise DomainError(409, "CONFLICT", "同一事件键对应不同内容，请核对来源")
        batch = context.session.execute(
            text(
                """
                SELECT id, connector_id, state FROM gov.batch
                WHERE tenant_id = :tenant AND id = :id FOR SHARE
                """
            ),
            {"tenant": str(context.tenant_id), "id": str(payload.batch_id)},
        ).first()
        if batch is None or batch[1] != payload.connector_id:
            raise DomainError(404, "NOT_VISIBLE", "批次不存在或不可见")
        if batch[2] != "loading":
            raise DomainError(409, "CONFLICT", "批次已封存或已阻断，不能继续写入事件")
        duplicate_rev = context.session.execute(
            text(
                """
                SELECT id FROM gov.raw_event
                WHERE tenant_id = :tenant AND connector_id = :connector
                  AND external = :external AND rev = :rev
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "connector": str(payload.connector_id),
                "external": payload.external_key,
                "rev": payload.rev,
            },
        ).first()
        if duplicate_rev is not None:
            raise DomainError(409, "CONFLICT", "同一外部业务行的该修订已登记")
        raw_id = context.session.execute(
            text(
                """
                INSERT INTO gov.raw_event
                  (tenant_id, batch_id, connector_id, external, rev, event_key,
                   occurred_at, object_key, checksum)
                VALUES (:tenant, :batch, :connector, :external, :rev, :key,
                        :occurred_at, :object_key, :checksum)
                RETURNING id
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "batch": str(payload.batch_id),
                "connector": str(payload.connector_id),
                "external": payload.external_key,
                "rev": payload.rev,
                "key": payload.event_key,
                "occurred_at": payload.occurred_at,
                "object_key": object_key,
                "checksum": checksum,
            },
        ).scalar_one()
        disposition = apply_fn(raw_id)
        return 200, {"event_key": payload.event_key, "disposition": disposition, "trace": context.trace}

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation=operation,
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body
