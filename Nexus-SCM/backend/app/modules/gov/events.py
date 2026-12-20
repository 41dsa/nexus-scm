"""外部事件接入：承诺、库存、运段、生产、订单、签收与凭证。

统一处理链：连接器与批次归属核对 → 事件键与摘要去重 → 原始事件落库 →
业务修订与规则校验 → 有效数据更新。同一事件键重投返回 duplicate；
迟到修订只补历史（historic），不覆盖更新的修订。
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Annotated, Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Header
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text

from app.core.audit import digest_of
from app.core.deps import RequestContext, require_permission
from app.core.errors import DomainError
from app.core.idempotency import execute_idempotent, validate_key
from app.modules.gov.files import is_file_scanned

router = APIRouter(tags=["基础服务"])

DECIMAL_PATTERN = r"^(0|[1-9][0-9]{0,15})(\.[0-9]{1,6})?$"
POSITIVE_PATTERN = r"^(0|[1-9][0-9]{0,15})(\.[0-9]{1,6})?$"


class EventBase(BaseModel):
    model_config = ConfigDict(extra="forbid")

    connector_id: UUID
    batch_id: UUID
    event_key: str = Field(min_length=1, max_length=2000)
    external_key: str = Field(min_length=1, max_length=2000)
    rev: int = Field(ge=1)
    occurred_at: datetime


class EventsPromisesInput(EventBase):
    lotplan_id: UUID
    qty: str = Field(pattern=DECIMAL_PATTERN)
    due_at: datetime
    evidence_id: UUID


class EventsStockInput(EventBase):
    site_id: UUID
    material_id: UUID
    lot: str = Field(min_length=1, max_length=2000)
    bin_code: str = Field(min_length=1, max_length=2000)
    good: str = Field(pattern=DECIMAL_PATTERN)
    blocked: str = Field(pattern=DECIMAL_PATTERN)
    reserved: str = Field(pattern=DECIMAL_PATTERN)


class EventsMilestonesInput(EventBase):
    leg_id: UUID
    location: str = Field(min_length=1, max_length=2000)
    zone: str = Field(min_length=1, max_length=2000)
    eta: datetime | None = None
    actual_at: datetime | None = None


class EventsProductionInput(EventBase):
    work_id: UUID
    shift: str = Field(min_length=1, max_length=2000)
    completed: str = Field(pattern=DECIMAL_PATTERN)
    frozen: bool
    due_at: datetime


class EventsOrdersInput(EventBase):
    sales_id: UUID
    material_id: UUID
    seq: int = Field(ge=1)
    qty: str = Field(pattern=POSITIVE_PATTERN)
    open_qty: str = Field(pattern=DECIMAL_PATTERN)
    due_at: datetime
    price: str | None = Field(default=None, pattern=DECIMAL_PATTERN)
    currency: str | None = Field(default=None, pattern=r"^[A-Z]{3}$")


class EventsSignaturesInput(EventBase):
    line_id: UUID
    qty: str = Field(pattern=POSITIVE_PATTERN)
    signed_at: datetime


class EventsVouchersInput(EventBase):
    period: str = Field(min_length=1, max_length=20)
    ref_no: str = Field(min_length=1, max_length=2000)
    seq: int = Field(ge=1)
    item: str = Field(min_length=1, max_length=2000)
    amount: str = Field(pattern=POSITIVE_PATTERN)
    currency: str = Field(pattern=r"^[A-Z]{3}$")


def _dec(value: str, field: str, *, positive: bool = False) -> Decimal:
    try:
        number = Decimal(value)
    except InvalidOperation as exc:
        raise DomainError(422, "RULE_FAILED", f"字段 {field} 不是有效数字", field=field) from exc
    if not number.is_finite():
        raise DomainError(422, "RULE_FAILED", f"字段 {field} 不是有效数字", field=field)
    if number < 0 or (positive and number <= 0):
        raise DomainError(422, "RULE_FAILED", f"字段 {field} 取值无效", field=field)
    return number


def _aware(moment: datetime, field: str) -> datetime:
    if moment.tzinfo is None:
        raise DomainError(400, "BAD_INPUT", f"字段 {field} 必须包含时区", field=field)
    return moment


def _event_checksum(event_type: str, payload: BaseModel) -> str:
    canonical = json.dumps(
        payload.model_dump(mode="json"), sort_keys=True, ensure_ascii=False, separators=(",", ":")
    )
    return digest_of("event", event_type, canonical)


def _receipt(event_key: str, disposition: str, trace: str) -> dict[str, Any]:
    return {"event_key": event_key, "disposition": disposition, "trace": trace}


def _ingest_event(
    context: RequestContext,
    *,
    event_type: str,
    operation: str,
    request_key: str,
    payload: EventBase,
    apply_fn: Callable[[UUID], str],
) -> dict[str, Any]:
    key = validate_key(request_key)

    def handler() -> tuple[int, dict[str, Any]]:
        connector = context.session.execute(
            text(
                """
                SELECT id, org_id, state FROM gov.connector
                WHERE tenant_id = :tenant AND id = :id
                """
            ),
            {"tenant": str(context.tenant_id), "id": str(payload.connector_id)},
        ).first()
        if connector is None or connector[1] != context.org_id:
            raise DomainError(404, "NOT_VISIBLE", "连接器不存在或不可见")
        if connector[2] == "disabled":
            raise DomainError(409, "CONFLICT", "连接器已停用，不能继续写入事件")

        checksum = _event_checksum(event_type, payload)
        existing_by_key = context.session.execute(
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
        if existing_by_key is not None:
            if existing_by_key[1] == checksum:
                return 200, _receipt(payload.event_key, "duplicate", context.trace)
            raise DomainError(409, "CONFLICT", "同一事件键对应不同内容，请核对来源")

        batch = context.session.execute(
            text(
                """
                SELECT id, connector_id, state FROM gov.batch
                WHERE tenant_id = :tenant AND id = :id
                FOR SHARE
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
                SELECT id, event_key FROM gov.raw_event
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

        raw_event_id = context.session.execute(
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
                "occurred_at": _aware(payload.occurred_at, "occurred_at"),
                "object_key": _object_key_for(event_type, payload),
                "checksum": checksum,
            },
        ).scalar_one()

        disposition = apply_fn(raw_event_id)
        return 200, _receipt(payload.event_key, disposition, context.trace)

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


def _object_key_for(event_type: str, payload: EventBase) -> str:
    if isinstance(payload, EventsPromisesInput):
        return f"buy.lotplan:{payload.lotplan_id}"
    if isinstance(payload, EventsStockInput):
        return f"logi.stock:{payload.site_id}:{payload.material_id}:{payload.bin_code}:{payload.lot}"
    if isinstance(payload, EventsMilestonesInput):
        return f"logi.leg:{payload.leg_id}"
    if isinstance(payload, EventsProductionInput):
        return f"plan.work_order:{payload.work_id}"
    if isinstance(payload, EventsOrdersInput):
        return f"plan.line:{payload.sales_id}:{payload.seq}"
    if isinstance(payload, EventsSignaturesInput):
        return f"plan.line:{payload.line_id}"
    if isinstance(payload, EventsVouchersInput):
        return f"fin.voucher:{payload.period}:{payload.ref_no}:{payload.seq}"
    raise DomainError(400, "BAD_INPUT", f"未知事件类型 {event_type}")


def _require_site_visible(context: RequestContext, site_id: UUID) -> None:
    row = context.session.execute(
        text("SELECT org_id FROM logi.site WHERE tenant_id = :tenant AND id = :id"),
        {"tenant": str(context.tenant_id), "id": str(site_id)},
    ).first()
    if row is None or row[0] != context.org_id:
        raise DomainError(404, "NOT_VISIBLE", "履约节点不存在或不可见")


@router.post("/events/promises")
def ingest_promise(
    payload: EventsPromisesInput,
    context: Annotated[RequestContext, Depends(require_permission("events.promises"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    """采购承诺：迟到的旧修订只补历史，不覆盖最新承诺。"""

    def apply(raw_event_id: UUID) -> str:
        del raw_event_id
        qty = _dec(payload.qty, "qty", positive=True)
        due_at = _aware(payload.due_at, "due_at")
        row = context.session.execute(
            text(
                """
                SELECT p.org_id FROM buy.lotplan lp
                JOIN buy.po p ON p.tenant_id = lp.tenant_id AND p.id = lp.po_id
                WHERE lp.tenant_id = :tenant AND lp.id = :id
                """
            ),
            {"tenant": str(context.tenant_id), "id": str(payload.lotplan_id)},
        ).first()
        if row is None or row[0] != context.org_id:
            raise DomainError(404, "NOT_VISIBLE", "采购批次不存在或不可见")
        evidence = context.session.execute(
            text(
                """
                SELECT id, org_id FROM gov.file_ref
                WHERE tenant_id = :tenant AND id = :id
                """
            ),
            {"tenant": str(context.tenant_id), "id": str(payload.evidence_id)},
        ).first()
        if evidence is None or evidence[1] != context.org_id:
            raise DomainError(422, "RULE_FAILED", "证据文件不存在或无权限", field="evidence_id")
        if not is_file_scanned(context.session, tenant_id=context.tenant_id, file_id=payload.evidence_id):
            raise DomainError(422, "RULE_FAILED", "证据文件尚未通过扫描", field="evidence_id")

        existing_rev = context.session.execute(
            text(
                """
                SELECT qty, due_at, evidence FROM buy.promise
                WHERE tenant_id = :tenant AND lotplan_id = :lot AND rev = :rev
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "lot": str(payload.lotplan_id),
                "rev": payload.rev,
            },
        ).first()
        if existing_rev is not None:
            if (
                Decimal(existing_rev[0]) == qty
                and existing_rev[1] == due_at
                and str(existing_rev[2]) == str(payload.evidence_id)
            ):
                return "duplicate"
            raise DomainError(409, "CONFLICT", "同一采购承诺修订内容不一致")

        max_rev = context.session.execute(
            text(
                """
                SELECT max(rev) FROM buy.promise
                WHERE tenant_id = :tenant AND lotplan_id = :lot
                """
            ),
            {"tenant": str(context.tenant_id), "lot": str(payload.lotplan_id)},
        ).scalar_one()
        disposition = "historic" if max_rev is not None and payload.rev < int(max_rev) else "applied"
        context.session.execute(
            text(
                """
                INSERT INTO buy.promise
                  (tenant_id, lotplan_id, rev, qty, due_at, evidence, received_at, verified)
                VALUES (:tenant, :lot, :rev, :qty, :due_at, :evidence, :received_at, true)
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "lot": str(payload.lotplan_id),
                "rev": payload.rev,
                "qty": qty,
                "due_at": due_at,
                "evidence": str(payload.evidence_id),
                "received_at": datetime.now(UTC),
            },
        )
        return disposition

    return _ingest_event(
        context,
        event_type="promises",
        operation="events.promises",
        request_key=idempotency_key or "",
        payload=payload,
        apply_fn=apply,
    )


@router.post("/events/stock")
def ingest_stock(
    payload: EventsStockInput,
    context: Annotated[RequestContext, Depends(require_permission("events.stock"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    """库存批次：冻结与预留互斥，合计不超过良品；旧修订只补历史。"""

    def apply(raw_event_id: UUID) -> str:
        del raw_event_id
        good = _dec(payload.good, "good")
        blocked = _dec(payload.blocked, "blocked")
        reserved = _dec(payload.reserved, "reserved")
        if blocked + reserved > good:
            raise DomainError(
                422, "RULE_FAILED", "冻结与预留之和不能超过良品数量", field="reserved"
            )
        _require_site_visible(context, payload.site_id)
        material = context.session.execute(
            text(
                "SELECT valid_to FROM plan.material WHERE tenant_id = :tenant AND id = :id"
            ),
            {"tenant": str(context.tenant_id), "id": str(payload.material_id)},
        ).first()
        if material is None:
            raise DomainError(422, "RULE_FAILED", "物料不存在", field="material_id")
        if material[0] is not None and material[0] <= datetime.now(UTC):
            raise DomainError(422, "RULE_FAILED", "物料已停用，禁止新增使用", field="material_id")

        existing = (
            context.session.execute(
                text(
                    """
                    SELECT id, good, blocked, reserved, rev FROM logi.stock
                    WHERE tenant_id = :tenant AND site_id = :site AND material_id = :material
                      AND bin_code = :bin AND lot = :lot
                    FOR UPDATE
                    """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "site": str(payload.site_id),
                    "material": str(payload.material_id),
                    "bin": payload.bin_code,
                    "lot": payload.lot,
                },
            )
            .mappings()
            .first()
        )
        if existing is None:
            context.session.execute(
                text(
                    """
                    INSERT INTO logi.stock
                      (tenant_id, site_id, material_id, bin_code, lot, good, blocked, reserved, rev)
                    VALUES (:tenant, :site, :material, :bin, :lot, :good, :blocked, :reserved, :rev)
                    """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "site": str(payload.site_id),
                    "material": str(payload.material_id),
                    "bin": payload.bin_code,
                    "lot": payload.lot,
                    "good": good,
                    "blocked": blocked,
                    "reserved": reserved,
                    "rev": payload.rev,
                },
            )
            return "applied"

        current_rev = int(existing["rev"])
        if payload.rev < current_rev:
            return "historic"
        if payload.rev == current_rev:
            if (
                Decimal(existing["good"]) == good
                and Decimal(existing["blocked"]) == blocked
                and Decimal(existing["reserved"]) == reserved
            ):
                return "duplicate"
            raise DomainError(409, "CONFLICT", "同一库存批次修订内容不一致")
        context.session.execute(
            text(
                """
                UPDATE logi.stock
                SET good = :good, blocked = :blocked, reserved = :reserved, rev = :rev
                WHERE tenant_id = :tenant AND id = :id
                """
            ),
            {
                "good": good,
                "blocked": blocked,
                "reserved": reserved,
                "rev": payload.rev,
                "tenant": str(context.tenant_id),
                "id": str(existing["id"]),
            },
        )
        return "applied"

    return _ingest_event(
        context,
        event_type="stock",
        operation="events.stock",
        request_key=idempotency_key or "",
        payload=payload,
        apply_fn=apply,
    )


@router.post("/events/milestones")
def ingest_milestone(
    payload: EventsMilestonesInput,
    context: Annotated[RequestContext, Depends(require_permission("events.milestones"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    """运段轨迹：已经签收后，新定位只补证据，不回退签收状态。"""

    def apply(raw_event_id: UUID) -> str:
        del raw_event_id
        leg = (
            context.session.execute(
                text(
                    """
                    SELECT l.id, l.origin_id, l.target_id, l.eta, l.actual_at,
                           l.eta_history, l.seq AS leg_seq, s.ref_no AS shipment_ref_no,
                           s.carrier
                    FROM logi.leg l
                    JOIN logi.shipment s ON s.tenant_id = l.tenant_id AND s.id = l.shipment_id
                    WHERE l.tenant_id = :tenant AND l.id = :id
                    FOR UPDATE OF l
                    """
                ),
                {"tenant": str(context.tenant_id), "id": str(payload.leg_id)},
            )
            .mappings()
            .first()
        )
        if leg is None:
            raise DomainError(404, "NOT_VISIBLE", "运段不存在或不可见")
        visible_sites = context.session.execute(
            text(
                """
                SELECT count(*) FROM logi.site
                WHERE tenant_id = :tenant AND id IN (:origin, :target) AND org_id = :org
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "origin": str(leg["origin_id"]),
                "target": str(leg["target_id"]),
                "org": str(context.org_id),
            },
        ).scalar_one()
        if not visible_sites:
            raise DomainError(404, "NOT_VISIBLE", "运段不存在或不可见")

        seq = int(
            context.session.execute(
                text(
                    """
                    SELECT COALESCE(MAX(seq), -1) + 1 FROM logi.milestone
                    WHERE tenant_id = :tenant AND leg_id = :leg
                    """
                ),
                {"tenant": str(context.tenant_id), "leg": str(payload.leg_id)},
            ).scalar_one()
        )
        context.session.execute(
            text(
                """
                INSERT INTO logi.milestone
                  (tenant_id, leg_id, seq, location, occurred_at, received_at, zone)
                VALUES (:tenant, :leg, :seq, :location, :occurred_at, :received_at, :zone)
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "leg": str(payload.leg_id),
                "seq": seq,
                "location": payload.location,
                "occurred_at": _aware(payload.occurred_at, "occurred_at"),
                "received_at": datetime.now(UTC),
                "zone": payload.zone,
            },
        )
        if leg["actual_at"] is not None:
            # 已签收：迟到的新定位只留证据，不回退签收状态，也不刷新预测 ETA。
            return "applied"
        now = datetime.now(UTC)
        if payload.actual_at is not None:
            # 实际签收：停止预测刷新，记录到货对账状态并创建到货对账任务与通知记录。
            actual_at = _aware(payload.actual_at, "actual_at")
            context.session.execute(
                text(
                    """
                    UPDATE logi.leg
                    SET actual_at = :actual_at, reconcile_state = 'pending',
                        reconcile_requested_at = :now
                    WHERE tenant_id = :tenant AND id = :id
                    """
                ),
                {
                    "actual_at": actual_at,
                    "now": now,
                    "tenant": str(context.tenant_id),
                    "id": str(payload.leg_id),
                },
            )
            task_id = uuid4()
            task_reason = (
                f"journey:{leg['id']}:reconcile 到货对账：运单 {leg['shipment_ref_no']} "
                f"第{leg['leg_seq']}段已签收（{leg['carrier']}）"
            )
            context.session.execute(
                text(
                    """
                    INSERT INTO risk.task
                      (tenant_id, id, owner_id, due_at, state, reason)
                    VALUES (:tenant, :id, :owner, :due_at, 'open', :reason)
                    ON CONFLICT (tenant_id, id) DO NOTHING
                    """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "id": str(task_id),
                    "owner": str(context.principal.person_id),
                    "due_at": now + timedelta(days=1),
                    "reason": task_reason,
                },
            )
            context.session.execute(
                text(
                    """
                    INSERT INTO risk.notice
                      (tenant_id, id, task_id, recipient_id, channel, stage, dedup)
                    VALUES (:tenant, :id, :task, :recipient, 'in_app',
                            'arrival_reconciliation', :dedup)
                    ON CONFLICT (tenant_id, id) DO NOTHING
                    """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "id": str(uuid4()),
                    "task": str(task_id),
                    "recipient": str(context.principal.person_id),
                    "dedup": f"arrival-reconciliation:{task_id}",
                },
            )
            return "applied"
        eta = leg["eta"]
        history = list(leg["eta_history"] or [])
        if payload.eta is not None:
            new_eta = _aware(payload.eta, "eta")
            old_eta = leg["eta"]
            if old_eta is None or new_eta != old_eta:
                history.append(
                    {
                        "eta": new_eta.isoformat(),
                        "previous_eta": old_eta.isoformat() if old_eta is not None else None,
                        "recorded_at": now.isoformat(),
                        "source": f"event:{payload.event_key}#rev{payload.rev}",
                    }
                )
            eta = new_eta
        context.session.execute(
            text(
                """
                UPDATE logi.leg
                SET eta = :eta, actual_at = :actual_at, eta_history = CAST(:history AS jsonb)
                WHERE tenant_id = :tenant AND id = :id
                """
            ),
            {
                "eta": eta,
                "actual_at": leg["actual_at"],
                "history": json.dumps(history, ensure_ascii=False),
                "tenant": str(context.tenant_id),
                "id": str(payload.leg_id),
            },
        )
        return "applied"

    return _ingest_event(
        context,
        event_type="milestones",
        operation="events.milestones",
        request_key=idempotency_key or "",
        payload=payload,
        apply_fn=apply,
    )


@router.post("/events/production")
def ingest_production(
    payload: EventsProductionInput,
    context: Annotated[RequestContext, Depends(require_permission("events.production"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    """生产进度：按工单修订重算，冻结工序不可改排。"""

    def apply(raw_event_id: UUID) -> str:
        completed = _dec(payload.completed, "completed")
        due_at = _aware(payload.due_at, "due_at")
        work = (
            context.session.execute(
                text(
                    """
                    SELECT id, site_id, qty, shift, frozen, due_at FROM plan.work_order
                    WHERE tenant_id = :tenant AND id = :id
                    FOR UPDATE
                    """
                ),
                {"tenant": str(context.tenant_id), "id": str(payload.work_id)},
            )
            .mappings()
            .first()
        )
        if work is None:
            raise DomainError(404, "NOT_VISIBLE", "工单不存在或不可见")
        _require_site_visible(context, work["site_id"])
        if completed > Decimal(work["qty"]):
            raise DomainError(422, "RULE_FAILED", "完成量不能超过工单数量", field="completed")

        existing = context.session.execute(
            text(
                """
                SELECT completed FROM plan.progress
                WHERE tenant_id = :tenant AND work_id = :work AND rev = :rev
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "work": str(payload.work_id),
                "rev": payload.rev,
            },
        ).first()
        max_rev = context.session.execute(
            text(
                """
                SELECT max(rev) FROM plan.progress
                WHERE tenant_id = :tenant AND work_id = :work
                """
            ),
            {"tenant": str(context.tenant_id), "work": str(payload.work_id)},
        ).scalar_one()

        schedule_changed = payload.shift != work["shift"] or due_at != work["due_at"]
        if work["frozen"] and (schedule_changed or payload.frozen is False):
            raise DomainError(422, "RULE_FAILED", "冻结工序不可改排")

        if existing is not None:
            if Decimal(existing[0]) == completed:
                return "duplicate"
            raise DomainError(409, "CONFLICT", "同一工单修订的完成量不一致")

        if max_rev is not None and payload.rev < int(max_rev):
            context.session.execute(
                text(
                    """
                    INSERT INTO plan.progress
                      (tenant_id, work_id, event_id, rev, completed)
                    VALUES (:tenant, :work, :event, :rev, :completed)
                    """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "work": str(payload.work_id),
                    "event": str(raw_event_id),
                    "rev": payload.rev,
                    "completed": completed,
                },
            )
            return "historic"

        context.session.execute(
            text(
                """
                UPDATE plan.work_order
                SET shift = :shift, due_at = :due_at, frozen = :frozen
                WHERE tenant_id = :tenant AND id = :id
                """
            ),
            {
                "shift": payload.shift,
                "due_at": due_at,
                "frozen": payload.frozen,
                "tenant": str(context.tenant_id),
                "id": str(payload.work_id),
            },
        )
        context.session.execute(
            text(
                """
                INSERT INTO plan.progress
                  (tenant_id, work_id, event_id, rev, completed)
                VALUES (:tenant, :work, :event, :rev, :completed)
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "work": str(payload.work_id),
                "event": str(raw_event_id),
                "rev": payload.rev,
                "completed": completed,
            },
        )
        return "applied"

    return _ingest_event(
        context,
        event_type="production",
        operation="events.production",
        request_key=idempotency_key or "",
        payload=payload,
        apply_fn=apply,
    )


@router.post("/events/orders")
def ingest_order(
    payload: EventsOrdersInput,
    context: Annotated[RequestContext, Depends(require_permission("events.orders"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    """销售订单行：净价与币种同时存在或同时缺失。"""

    def apply(raw_event_id: UUID) -> str:
        if (payload.price is None) != (payload.currency is None):
            raise DomainError(
                422, "RULE_FAILED", "净价与币种必须同时存在或同时缺失", field="currency"
            )
        qty = _dec(payload.qty, "qty", positive=True)
        open_qty = _dec(payload.open_qty, "open_qty")
        if open_qty > qty:
            raise DomainError(422, "RULE_FAILED", "未交量不能大于订单数量", field="open_qty")
        price = _dec(payload.price, "price") if payload.price is not None else None
        due_at = _aware(payload.due_at, "due_at")
        sales = context.session.execute(
            text("SELECT org_id FROM plan.sales WHERE tenant_id = :tenant AND id = :id"),
            {"tenant": str(context.tenant_id), "id": str(payload.sales_id)},
        ).first()
        if sales is None or sales[0] != context.org_id:
            raise DomainError(404, "NOT_VISIBLE", "销售订单不存在或不可见")
        material = context.session.execute(
            text("SELECT valid_to FROM plan.material WHERE tenant_id = :tenant AND id = :id"),
            {"tenant": str(context.tenant_id), "id": str(payload.material_id)},
        ).first()
        if material is None:
            raise DomainError(422, "RULE_FAILED", "物料不存在", field="material_id")
        if material[0] is not None and material[0] <= datetime.now(UTC):
            raise DomainError(422, "RULE_FAILED", "物料已停用，禁止新增使用", field="material_id")

        object_key = _object_key_for("orders", payload)
        prev_rev = context.session.execute(
            text(
                """
                SELECT max(rev) FROM gov.raw_event
                WHERE tenant_id = :tenant AND object_key = :obj AND id <> :current
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "obj": object_key,
                "current": str(raw_event_id),
            },
        ).scalar_one()
        existing_line = (
            context.session.execute(
                text(
                    """
                    SELECT id, material_id, due_at, qty, open_qty, price, currency
                    FROM plan.line
                    WHERE tenant_id = :tenant AND sales_id = :sales AND seq = :seq
                    FOR UPDATE
                    """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "sales": str(payload.sales_id),
                    "seq": payload.seq,
                },
            )
            .mappings()
            .first()
        )
        if existing_line is not None and prev_rev is not None:
            if payload.rev < int(prev_rev):
                return "historic"
            if payload.rev == int(prev_rev):
                same = (
                    str(existing_line["material_id"]) == str(payload.material_id)
                    and existing_line["due_at"] == due_at
                    and Decimal(existing_line["qty"]) == qty
                    and Decimal(existing_line["open_qty"]) == open_qty
                    and (existing_line["price"] is None and price is None
                         or existing_line["price"] is not None and price is not None
                         and Decimal(existing_line["price"]) == price)
                    and existing_line["currency"] == payload.currency
                )
                if same:
                    return "duplicate"
                raise DomainError(409, "CONFLICT", "同一订单行修订内容不一致")

        context.session.execute(
            text(
                """
                INSERT INTO plan.line
                  (tenant_id, sales_id, material_id, seq, due_at, qty, open_qty, price, currency)
                VALUES (:tenant, :sales, :material, :seq, :due_at, :qty, :open_qty, :price, :currency)
                ON CONFLICT (tenant_id, sales_id, seq) DO UPDATE
                SET material_id = EXCLUDED.material_id,
                    due_at = EXCLUDED.due_at,
                    qty = EXCLUDED.qty,
                    open_qty = EXCLUDED.open_qty,
                    price = EXCLUDED.price,
                    currency = EXCLUDED.currency
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "sales": str(payload.sales_id),
                "material": str(payload.material_id),
                "seq": payload.seq,
                "due_at": due_at,
                "qty": qty,
                "open_qty": open_qty,
                "price": price,
                "currency": payload.currency,
            },
        )
        return "applied"

    return _ingest_event(
        context,
        event_type="orders",
        operation="events.orders",
        request_key=idempotency_key or "",
        payload=payload,
        apply_fn=apply,
    )


@router.post("/events/signatures")
def ingest_signature(
    payload: EventsSignaturesInput,
    context: Annotated[RequestContext, Depends(require_permission("events.signatures"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    """客户签收：签收量与订单行未交量对账。"""

    def apply(raw_event_id: UUID) -> str:
        del raw_event_id
        qty = _dec(payload.qty, "qty", positive=True)
        signed_at = _aware(payload.signed_at, "signed_at")
        line = (
            context.session.execute(
                text(
                    """
                    SELECT l.id, l.open_qty, s.org_id
                    FROM plan.line l
                    JOIN plan.sales s ON s.tenant_id = l.tenant_id AND s.id = l.sales_id
                    WHERE l.tenant_id = :tenant AND l.id = :id
                    FOR UPDATE OF l
                    """
                ),
                {"tenant": str(context.tenant_id), "id": str(payload.line_id)},
            )
            .mappings()
            .first()
        )
        if line is None or line["org_id"] != context.org_id:
            raise DomainError(404, "NOT_VISIBLE", "订单行不存在或不可见")
        existing = context.session.execute(
            text(
                """
                SELECT line_id, qty, signed_at FROM plan.pod
                WHERE tenant_id = :tenant AND external = :ext
                """
            ),
            {"tenant": str(context.tenant_id), "ext": payload.external_key},
        ).first()
        if existing is not None:
            if (
                str(existing[0]) == str(payload.line_id)
                and Decimal(existing[1]) == qty
                and existing[2] == signed_at
            ):
                return "duplicate"
            raise DomainError(409, "CONFLICT", "同一签收外部键对应不同内容")

        open_qty = Decimal(line["open_qty"])
        if qty > open_qty:
            raise DomainError(422, "RULE_FAILED", "签收量超过订单行未交量", field="qty")
        context.session.execute(
            text(
                """
                INSERT INTO plan.pod (tenant_id, line_id, external, qty, signed_at)
                VALUES (:tenant, :line, :ext, :qty, :signed_at)
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "line": str(payload.line_id),
                "ext": payload.external_key,
                "qty": qty,
                "signed_at": signed_at,
            },
        )
        updated = context.session.execute(
            text(
                """
                UPDATE plan.line SET open_qty = open_qty - :qty
                WHERE tenant_id = :tenant AND id = :id AND open_qty >= :qty
                RETURNING id
                """
            ),
            {
                "qty": qty,
                "tenant": str(context.tenant_id),
                "id": str(payload.line_id),
            },
        ).first()
        if updated is None:
            raise DomainError(422, "RULE_FAILED", "签收量超过订单行未交量", field="qty")
        return "applied"

    return _ingest_event(
        context,
        event_type="signatures",
        operation="events.signatures",
        request_key=idempotency_key or "",
        payload=payload,
        apply_fn=apply,
    )


@router.post("/events/vouchers")
def ingest_voucher(
    payload: EventsVouchersInput,
    context: Annotated[RequestContext, Depends(require_permission("events.vouchers"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    """财务凭证：按法人、会计期、凭证号与行号去重。"""

    def apply(raw_event_id: UUID) -> str:
        del raw_event_id
        amount = _dec(payload.amount, "amount", positive=True)
        try:
            period = date.fromisoformat(payload.period)
        except ValueError as exc:
            raise DomainError(400, "BAD_INPUT", "会计期格式错误", field="period") from exc

        existing = context.session.execute(
            text(
                """
                SELECT item, amount, currency FROM fin.voucher
                WHERE tenant_id = :tenant AND org_id = :org AND period = :period
                  AND ref_no = :ref AND seq = :seq
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "org": str(context.org_id),
                "period": period,
                "ref": payload.ref_no,
                "seq": payload.seq,
            },
        ).first()
        if existing is not None:
            if (
                existing[0] == payload.item
                and Decimal(existing[1]) == amount
                and existing[2] == payload.currency
            ):
                return "duplicate"
            raise DomainError(409, "CONFLICT", "同一凭证行内容不一致")

        context.session.execute(
            text(
                """
                INSERT INTO fin.voucher
                  (tenant_id, org_id, period, ref_no, seq, item, amount, currency, used)
                VALUES (:tenant, :org, :period, :ref, :seq, :item, :amount, :currency, 0)
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "org": str(context.org_id),
                "period": period,
                "ref": payload.ref_no,
                "seq": payload.seq,
                "item": payload.item,
                "amount": amount,
                "currency": payload.currency,
            },
        )
        return "applied"

    return _ingest_event(
        context,
        event_type="vouchers",
        operation="events.vouchers",
        request_key=idempotency_key or "",
        payload=payload,
        apply_fn=apply,
    )
