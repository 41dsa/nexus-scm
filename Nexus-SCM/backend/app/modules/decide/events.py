"""智能决策 / 外部执行回执：动作回执、仓储实物流、收货与质量放行。

统一走事件接入链：连接器与批次校验 → 原始事件去重落库 → 业务校验与修订。
外部成功状态统一映射为 success；仅已完成动作可登记实物流。
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Header
from pydantic import Field
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError

from app.core.audit import digest_of
from app.core.deps import RequestContext, require_permission
from app.core.errors import DomainError
from app.modules.decide.common import (
    EventEnvelope,
    approval_org_id,
    fmt,
    ingest_event,
    parse_decimal,
    write_audit,
)
from app.modules.gov.files import is_file_scanned

router = APIRouter(tags=["智能决策"])

DECIMAL_PATTERN = r"^(0|[1-9][0-9]{0,15})(\.[0-9]{1,6})?$"
SUCCESS_STATES = {"success", "succeeded", "done", "completed", "confirmed", "ok", "applied"}
FAILED_STATES = {"failed", "failure", "error", "rejected", "exception"}


class ActionEventInput(EventEnvelope):
    request_key: str = Field(min_length=1, max_length=2000)
    external: str = Field(min_length=1, max_length=2000)
    state: str = Field(min_length=1, max_length=2000)
    evidence_id: UUID


class TransferEventInput(EventEnvelope):
    request_key: str = Field(min_length=1, max_length=2000)
    evidence_id: UUID
    move_id: UUID
    kind: str = Field(pattern=r"^(dispatch|loss|return|cancel)$")
    qty: str = Field(pattern=DECIMAL_PATTERN, max_length=32)


class ReceiptEventInput(EventEnvelope):
    move_id: UUID | None = None
    lotplan_id: UUID | None = None
    qty: str = Field(pattern=DECIMAL_PATTERN, max_length=32)
    released: str = Field(pattern=DECIMAL_PATTERN, max_length=32)
    rejected: str = Field(pattern=DECIMAL_PATTERN, max_length=32)
    received_at: datetime
    released_at: datetime | None = None


class InspectionEventInput(EventEnvelope):
    receipt_id: UUID
    released: str = Field(pattern=DECIMAL_PATTERN, max_length=32)
    rejected: str = Field(pattern=DECIMAL_PATTERN, max_length=32)
    released_at: datetime | None = None


def _aware(moment: datetime, field: str) -> datetime:
    if moment.tzinfo is None:
        raise DomainError(400, "BAD_INPUT", f"字段 {field} 必须包含时区", field=field)
    return moment


def _normalize_external_state(raw: str) -> str:
    value = raw.strip().lower()
    if value in SUCCESS_STATES:
        return "success"
    if value in FAILED_STATES:
        return "failed"
    return "unknown"


def _require_evidence(context: RequestContext, evidence_id: UUID) -> None:
    evidence = context.session.execute(
        text("SELECT id, org_id FROM gov.file_ref WHERE tenant_id = :tenant AND id = :id"),
        {"tenant": str(context.tenant_id), "id": str(evidence_id)},
    ).first()
    if evidence is None or evidence[1] != context.org_id:
        raise DomainError(422, "RULE_FAILED", "证据文件不存在或无权限", field="evidence_id")
    if not is_file_scanned(context.session, tenant_id=context.tenant_id, file_id=evidence_id):
        raise DomainError(422, "RULE_FAILED", "证据文件尚未通过扫描", field="evidence_id")


def _resolve_action_by_request_key(context: RequestContext, request_key: str) -> dict[str, Any]:
    action = (
        context.session.execute(
            text(
                """
                SELECT id, approval_id, request_key, target, seq, payload, state, row_ver
                FROM decide.action
                WHERE tenant_id = :tenant AND request_key = :key FOR UPDATE
                """
            ),
            {"tenant": str(context.tenant_id), "key": request_key},
        )
        .mappings()
        .first()
    )
    if action is None:
        raise DomainError(404, "NOT_VISIBLE", "动作不存在或不可见")
    approval, org_id = approval_org_id(context, action["approval_id"])
    if approval is None or org_id != context.org_id:
        raise DomainError(404, "NOT_VISIBLE", "动作不存在或不可见")
    return dict(action)


def _action_payload(action: dict[str, Any]) -> dict[str, Any]:
    value = action.get("payload")
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return {}
    return value if isinstance(value, dict) else {}


def _trigger_error_message(exc: DBAPIError, default: str) -> str:
    raw = str(getattr(exc, "orig", exc))
    if "receipt exceeds shipment" in raw:
        return "累计实收超过调拨发货数量"
    if "over action quantity" in raw:
        return "累计实物流数量超过动作授权数量"
    if "unverified transfer action" in raw:
        return "动作未完成或与调拨单不匹配，无法登记实物流"
    if "logi_move_check" in raw or "check constraint" in raw:
        return "累计数量违反调拨单数量约束"
    if "immutable receipt quantity" in raw:
        return "收货单实收数量不可修改"
    return default


@router.post("/events/actions")
def ingest_action_event(
    payload: ActionEventInput,
    context: Annotated[RequestContext, Depends(require_permission("events.actions"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    def apply(raw_event_id: UUID) -> str:
        _require_evidence(context, payload.evidence_id)
        action = _resolve_action_by_request_key(context, payload.request_key)
        if action["state"] not in ("sent", "unknown"):
            raise DomainError(409, "CONFLICT", "仅已发送或结果未知的动作可接受执行回执")
        normalized = _normalize_external_state(payload.state)
        try:
            with context.session.begin_nested():
                context.session.execute(
                    text(
                        """
                        INSERT INTO decide.ack
                          (tenant_id, action_id, external, state, rev, event_key, evidence)
                        VALUES (:tenant, :action, :external, :state, :rev, :event_key, :evidence)
                        """
                    ),
                    {
                        "tenant": str(context.tenant_id),
                        "action": str(action["id"]),
                        "external": payload.external,
                        "state": normalized,
                        "rev": payload.rev,
                        "event_key": payload.event_key,
                        "evidence": str(payload.evidence_id),
                    },
                )
        except IntegrityError as exc:
            raise DomainError(409, "CONFLICT", "回执键或外部修订号已登记") from exc
        next_state = {"success": "done", "failed": "failed", "unknown": "unknown"}[normalized]
        retry_at = datetime.now(UTC) if next_state == "unknown" else None
        try:
            with context.session.begin_nested():
                context.session.execute(
                    text(
                        """
                        UPDATE decide.action
                        SET state = :state, retry_at = :retry_at
                        WHERE tenant_id = :tenant AND id = :id
                        """
                    ),
                    {
                        "state": next_state,
                        "retry_at": retry_at,
                        "tenant": str(context.tenant_id),
                        "id": str(action["id"]),
                    },
                )
        except DBAPIError as exc:
            raise DomainError(
                422, "RULE_FAILED", _trigger_error_message(exc, "动作状态流转被拒绝")
            ) from exc
        write_audit(
            context,
            operation="events.actions",
            object_key=f"event:{raw_event_id}",
            reason=f"动作 {action['request_key']} 回执 {payload.external}#{payload.rev} -> {normalized}",
            digest=digest_of(
                "events.actions", raw_event_id, action["id"], payload.external, payload.rev, normalized
            ),
        )
        return "applied"

    return ingest_event(
        context,
        event_type="actions",
        operation="events.actions",
        request_key=idempotency_key or "",
        payload=payload,
        object_key=f"decide.action:{payload.request_key}",
        apply_fn=apply,
    )


@router.post("/events/transfers")
def ingest_transfer_event(
    payload: TransferEventInput,
    context: Annotated[RequestContext, Depends(require_permission("events.transfers"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    def apply(raw_event_id: UUID) -> str:
        _require_evidence(context, payload.evidence_id)
        qty = parse_decimal(payload.qty, "qty", positive=True)
        occurred_at = _aware(payload.occurred_at, "occurred_at")
        action = _resolve_action_by_request_key(context, payload.request_key)
        if action["state"] != "done":
            raise DomainError(422, "RULE_FAILED", "仅已确认成功的动作可登记仓储实物流")
        action_payload = _action_payload(action)
        if action_payload.get("kind") != payload.kind:
            raise DomainError(422, "RULE_FAILED", "实物流类型与动作参数不一致")
        if str(action_payload.get("move_id") or "") != str(payload.move_id):
            raise DomainError(422, "RULE_FAILED", "实物流调拨单与动作参数不一致")
        try:
            authorized = parse_decimal(str(action_payload.get("qty", "0")), "qty")
        except DomainError as exc:
            raise DomainError(422, "RULE_FAILED", "动作授权数量无效") from exc
        if qty > authorized:
            raise DomainError(422, "RULE_FAILED", "实物流数量超过动作授权数量")
        move = context.session.execute(
            text(
                """
                SELECT mv.id FROM logi.move mv
                JOIN logi.site s ON s.tenant_id = mv.tenant_id AND s.id = mv.origin_id
                WHERE mv.tenant_id = :tenant AND mv.id = :id AND s.org_id = :org
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "id": str(payload.move_id),
                "org": str(context.org_id),
            },
        ).first()
        if move is None:
            raise DomainError(404, "NOT_VISIBLE", "调拨单不存在或不可见")
        try:
            with context.session.begin_nested():
                context.session.execute(
                    text(
                        """
                        INSERT INTO logi.transfer_event
                          (tenant_id, move_id, action_id, external_key, kind, qty, occurred_at)
                        VALUES (:tenant, :move, :action, :external_key, :kind, :qty, :occurred_at)
                        """
                    ),
                    {
                        "tenant": str(context.tenant_id),
                        "move": str(payload.move_id),
                        "action": str(action["id"]),
                        "external_key": payload.external_key,
                        "kind": payload.kind,
                        "qty": qty,
                        "occurred_at": occurred_at,
                    },
                )
        except IntegrityError as exc:
            raw = str(getattr(exc, "orig", exc))
            if "logi_transfer_event_external_key_key" in raw or "duplicate key" in raw:
                raise DomainError(409, "CONFLICT", "external_key 已登记实物流") from exc
            raise DomainError(
                422, "RULE_FAILED", _trigger_error_message(exc, "实物流登记违反数量约束")
            ) from exc
        except DBAPIError as exc:
            raise DomainError(
                422, "RULE_FAILED", _trigger_error_message(exc, "实物流登记违反数量约束")
            ) from exc
        write_audit(
            context,
            operation="events.transfers",
            object_key=f"event:{raw_event_id}",
            reason=f"登记实物流 {payload.external_key} {payload.kind} {fmt(qty)}",
            digest=digest_of(
                "events.transfers",
                raw_event_id,
                payload.move_id,
                payload.kind,
                fmt(qty),
            ),
        )
        return "applied"

    return ingest_event(
        context,
        event_type="transfers",
        operation="events.transfers",
        request_key=idempotency_key or "",
        payload=payload,
        object_key=f"logi.move:{payload.move_id}",
        apply_fn=apply,
    )


@router.post("/events/receipts")
def ingest_receipt_event(
    payload: ReceiptEventInput,
    context: Annotated[RequestContext, Depends(require_permission("events.receipts"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    def apply(raw_event_id: UUID) -> str:
        del raw_event_id
        if (payload.move_id is None) == (payload.lotplan_id is None):
            raise DomainError(422, "RULE_FAILED", "move_id 与 lotplan_id 必须二选一")
        qty = parse_decimal(payload.qty, "qty", positive=True)
        released = parse_decimal(payload.released, "released")
        rejected = parse_decimal(payload.rejected, "rejected")
        if released + rejected > qty:
            raise DomainError(422, "RULE_FAILED", "放行量与拒收量之和不能超过实收量")
        if (released > 0) != (payload.released_at is not None):
            raise DomainError(
                422, "RULE_FAILED", "放行量大于 0 时必须提供放行时刻，否则不得提供"
            )
        received_at = _aware(payload.received_at, "received_at")
        released_at = (
            _aware(payload.released_at, "released_at")
            if payload.released_at is not None
            else None
        )
        if released_at is not None and released_at < received_at:
            raise DomainError(422, "RULE_FAILED", "放行时刻不得早于到货时刻")
        if payload.move_id is not None:
            move = context.session.execute(
                text(
                    """
                    SELECT mv.id FROM logi.move mv
                    JOIN logi.site s ON s.tenant_id = mv.tenant_id AND s.id = mv.origin_id
                    WHERE mv.tenant_id = :tenant AND mv.id = :id AND s.org_id = :org
                    """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "id": str(payload.move_id),
                    "org": str(context.org_id),
                },
            ).first()
            if move is None:
                raise DomainError(404, "NOT_VISIBLE", "调拨行不存在或不可见")
        else:
            lotplan = context.session.execute(
                text(
                    """
                    SELECT lp.id FROM buy.lotplan lp
                    JOIN buy.po p ON p.tenant_id = lp.tenant_id AND p.id = lp.po_id
                    WHERE lp.tenant_id = :tenant AND lp.id = :id AND p.org_id = :org
                    """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "id": str(payload.lotplan_id),
                    "org": str(context.org_id),
                },
            ).first()
            if lotplan is None:
                raise DomainError(404, "NOT_VISIBLE", "采购交付分段不存在或不可见")
        try:
            with context.session.begin_nested():
                context.session.execute(
                    text(
                        """
                        INSERT INTO logi.receipt
                          (tenant_id, move_id, lotplan_id, external, qty, released, rejected,
                           received_at, released_at)
                        VALUES (:tenant, :move_id, :lotplan_id, :external, :qty, :released,
                                :rejected, :received_at, :released_at)
                        """
                    ),
                    {
                        "tenant": str(context.tenant_id),
                        "move_id": str(payload.move_id) if payload.move_id else None,
                        "lotplan_id": str(payload.lotplan_id) if payload.lotplan_id else None,
                        "external": payload.external_key,
                        "qty": qty,
                        "released": released,
                        "rejected": rejected,
                        "received_at": received_at,
                        "released_at": released_at,
                    },
                )
        except IntegrityError as exc:
            raw = str(getattr(exc, "orig", exc))
            if "logi_receipt_external_key_key" in raw or "duplicate key" in raw:
                raise DomainError(409, "CONFLICT", "external_key 已登记收货行") from exc
            raise DomainError(
                422, "RULE_FAILED", _trigger_error_message(exc, "收货行违反数量或状态约束")
            ) from exc
        except DBAPIError as exc:
            raise DomainError(
                422, "RULE_FAILED", _trigger_error_message(exc, "收货行违反数量或状态约束")
            ) from exc
        write_audit(
            context,
            operation="events.receipts",
            object_key=f"events:receipts:{payload.external_key}",
            reason=f"接收收货事件 {payload.external_key} 实收 {fmt(qty)}",
            digest=digest_of("events.receipts", payload.external_key, fmt(qty)),
        )
        return "applied"

    return ingest_event(
        context,
        event_type="receipts",
        operation="events.receipts",
        request_key=idempotency_key or "",
        payload=payload,
        object_key=(
            f"logi.move:{payload.move_id}"
            if payload.move_id
            else f"buy.lotplan:{payload.lotplan_id}"
        ),
        apply_fn=apply,
    )


@router.post("/events/inspection")
def ingest_inspection_event(
    payload: InspectionEventInput,
    context: Annotated[RequestContext, Depends(require_permission("events.inspection"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    def apply(raw_event_id: UUID) -> str:
        del raw_event_id
        released = parse_decimal(payload.released, "released")
        rejected = parse_decimal(payload.rejected, "rejected")
        if released + rejected <= 0:
            raise DomainError(422, "RULE_FAILED", "放行量与拒收量之和必须大于 0")
        receipt = (
            context.session.execute(
                text(
                    """
                    SELECT r.id, r.qty, r.released, r.rejected, r.received_at, r.released_at,
                           COALESCE(ms.org_id, po.org_id) AS org_id
                    FROM logi.receipt r
                    LEFT JOIN logi.move mv ON mv.tenant_id = r.tenant_id AND mv.id = r.move_id
                    LEFT JOIN logi.site ms ON ms.tenant_id = mv.tenant_id AND ms.id = mv.origin_id
                    LEFT JOIN buy.lotplan lp ON lp.tenant_id = r.tenant_id AND lp.id = r.lotplan_id
                    LEFT JOIN buy.po po ON po.tenant_id = lp.tenant_id AND po.id = lp.po_id
                    WHERE r.tenant_id = :tenant AND r.id = :id
                    FOR UPDATE OF r
                    """
                ),
                {"tenant": str(context.tenant_id), "id": str(payload.receipt_id)},
            )
            .mappings()
            .first()
        )
        if receipt is None or receipt["org_id"] != context.org_id:
            raise DomainError(404, "NOT_VISIBLE", "收货行不存在或不可见")
        qty = Decimal(str(receipt["qty"]))
        current_released = Decimal(str(receipt["released"]))
        current_rejected = Decimal(str(receipt["rejected"]))
        if released < current_released or rejected < current_rejected:
            raise DomainError(422, "RULE_FAILED", "累计放行量与拒收量不得回退")
        if released + rejected > qty:
            raise DomainError(422, "RULE_FAILED", "累计放行与拒收数量不能超过实收量")
        if (released > 0) != (payload.released_at is not None):
            raise DomainError(422, "RULE_FAILED", "放行量大于 0 时必须提供放行时刻，否则不得提供")
        released_at = (
            _aware(payload.released_at, "released_at")
            if payload.released_at is not None
            else receipt["released_at"]
        )
        if released > 0 and released_at is not None and released_at < receipt["received_at"]:
            raise DomainError(422, "RULE_FAILED", "放行时刻不得早于到货时刻")
        try:
            with context.session.begin_nested():
                context.session.execute(
                    text(
                        """
                        UPDATE logi.receipt
                        SET released = :released, rejected = :rejected, released_at = :released_at
                        WHERE tenant_id = :tenant AND id = :id
                        """
                    ),
                    {
                        "released": released,
                        "rejected": rejected,
                        "released_at": released_at,
                        "tenant": str(context.tenant_id),
                        "id": str(payload.receipt_id),
                    },
                )
        except DBAPIError as exc:
            raise DomainError(
                422, "RULE_FAILED", _trigger_error_message(exc, "质量放行更新被拒绝")
            ) from exc
        write_audit(
            context,
            operation="events.inspection",
            object_key=f"logi.receipt:{payload.receipt_id}",
            reason=f"质量放行 合格 {fmt(released)} 拒收 {fmt(rejected)}",
            digest=digest_of(
                "events.inspection", payload.receipt_id, fmt(released), fmt(rejected)
            ),
        )
        return "applied"

    return ingest_event(
        context,
        event_type="inspection",
        operation="events.inspection",
        request_key=idempotency_key or "",
        payload=payload,
        object_key=f"logi.receipt:{payload.receipt_id}",
        apply_fn=apply,
    )
