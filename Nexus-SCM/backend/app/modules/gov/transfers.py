"""库存管理 / 库存调拨：跨仓建议校验、并发占用、出库放行、取消未发与差异报损。

口径：
- 调拨行 logi.move 是唯一事实来源：qty 申请量、shipped 已出库、received 已签收、
  released 检验放行、lost 已确认损耗、returned 直接退回来源、cancelled 取消未发；
  在途 = 出库 - 实收 - 损耗 - 退回（出库量 = 实收 + 在途 + 损耗 + 退回）；
- 建议校验（propose）核对来源可用安全余量（良品-冻结-占用）、批次效期与运输路线，
  并按组织金额区间匹配审批路由生成待审批实例；同仓申请一律拒绝；
- 占用（reserve）锁定来源库存行，保证并发占用总量不超过可用量；不足时拒绝占用；
- 出库（dispatch）释放对应占用并扣减来源良品，出库量记入在途；
- 放行（release）只把已签收且检验合格的数量计入目标仓可用；重复放行同一收货行被拒绝，
  重复签收行按来源唯一键只入账一次；
- 取消（cancel）只允许取消未发运数量并释放占用；报损（loss）需证据并保留异常原因，
  损耗计入守恒差额。
"""
from __future__ import annotations

import base64
import json
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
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
from app.modules.gov.files import is_file_scanned

router = APIRouter(tags=["库存管理"])
DEFAULT_LIMIT = 30
MAX_LIMIT = 100
QUANT = Decimal("0.000001")
MOVE_STATES = ("draft", "reserved", "in_transit", "partially_received", "completed", "cancelled")


class TransferProposeInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    snapshot_id: UUID
    origin_id: UUID
    target_id: UUID
    material_id: UUID
    qty: str = Field(pattern=r"^(0|[1-9][0-9]{0,15})(\.[0-9]{1,6})?$")


class TransferReserveInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    expected_version: int = Field(ge=1)
    approval_id: UUID
    stock_id: UUID
    qty: str = Field(pattern=r"^(0|[1-9][0-9]{0,15})(\.[0-9]{1,6})?$")
    seq: int = Field(ge=1)


class TransferDispatchInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    expected_version: int = Field(ge=1)
    approval_id: UUID
    qty: str = Field(pattern=r"^(0|[1-9][0-9]{0,15})(\.[0-9]{1,6})?$")
    seq: int = Field(ge=1)


class TransferReleaseInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    expected_version: int = Field(ge=1)
    receipt_id: UUID
    qty: str = Field(pattern=r"^(0|[1-9][0-9]{0,15})(\.[0-9]{1,6})?$")
    evidence_id: UUID
    approval_id: UUID
    seq: int = Field(ge=1)


class TransferCancelInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    expected_version: int = Field(ge=1)
    qty: str = Field(pattern=r"^(0|[1-9][0-9]{0,15})(\.[0-9]{1,6})?$")
    reason: str = Field(min_length=1, max_length=2000)
    approval_id: UUID
    seq: int = Field(ge=1)


class TransferLossInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    expected_version: int = Field(ge=1)
    qty: str = Field(pattern=r"^(0|[1-9][0-9]{0,15})(\.[0-9]{1,6})?$")
    evidence_id: UUID
    approval_id: UUID
    seq: int = Field(ge=1)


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


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _dec(value: Any) -> Decimal:
    if value is None:
        return Decimal(0)
    return value if isinstance(value, Decimal) else Decimal(str(value))


def _dec_text(value: Any) -> str:
    number = _dec(value).quantize(QUANT, rounding=ROUND_HALF_UP)
    if number == 0:
        return "0"
    return format(number.normalize(), "f")


def _resolve_snapshot(context: RequestContext, snapshot_id: UUID) -> dict[str, Any]:
    row = context.session.execute(
        text(
            """
            SELECT id, org_id, cutoff, state FROM gov.snapshot
            WHERE tenant_id = :tenant AND id = :id
            """
        ),
        {"tenant": str(context.tenant_id), "id": str(snapshot_id)},
    ).mappings().first()
    if row is None or row["org_id"] != context.org_id:
        raise DomainError(404, "NOT_VISIBLE", "快照不存在或不可见", field="snapshot_id")
    if row["state"] != "sealed":
        raise DomainError(422, "RULE_FAILED", "快照未封存，不能发起调拨建议", field="snapshot_id")
    return {"id": row["id"], "cutoff": _as_utc(row["cutoff"])}


def _site(context: RequestContext, site_id: UUID) -> dict[str, Any]:
    row = context.session.execute(
        text(
            """
            SELECT id, code, kind, org_id, zone FROM logi.site
            WHERE tenant_id = :tenant AND id = :id
            """
        ),
        {"tenant": str(context.tenant_id), "id": str(site_id)},
    ).mappings().first()
    if row is None or row["org_id"] != context.org_id:
        raise DomainError(404, "NOT_VISIBLE", "履约节点不存在或不可见", field="site_id")
    return dict(row)


def _material(context: RequestContext, material_id: UUID) -> dict[str, Any]:
    row = context.session.execute(
        text(
            """
            SELECT id, code, uom, valid_from, valid_to FROM plan.material
            WHERE tenant_id = :tenant AND id = :id
            """
        ),
        {"tenant": str(context.tenant_id), "id": str(material_id)},
    ).mappings().first()
    if row is None:
        raise DomainError(404, "NOT_VISIBLE", "物料不存在或不可见", field="material_id")
    return dict(row)


def _audit(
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


def _journal(
    context: RequestContext,
    *,
    stock_id: UUID,
    external: str,
    delta: Decimal,
    before_state: str,
    after_state: str,
    occurred_at: datetime,
    receipt_id: UUID | None = None,
) -> None:
    context.session.execute(
        text(
            """
            INSERT INTO logi.journal
              (tenant_id, id, stock_id, receipt_id, external, delta, before_state, after_state, occurred_at)
            VALUES (:tenant, :id, :stock, :receipt, :external, CAST(:delta AS numeric),
                    :before, :after, :occurred)
            """
        ),
        {
            "tenant": str(context.tenant_id),
            "id": str(uuid4()),
            "stock": str(stock_id),
            "receipt": str(receipt_id) if receipt_id is not None else None,
            "external": external,
            "delta": str(delta),
            "before": before_state,
            "after": after_state,
            "occurred": occurred_at,
        },
    )


def _load_move(context: RequestContext, move_id: UUID, *, lock: bool = False) -> dict[str, Any]:
    suffix = " FOR UPDATE" if lock else ""
    row = context.session.execute(
        text(
            """
            SELECT m.id, m.row_ver, m.origin_id, m.target_id, m.material_id, m.ref_no,
                   m.qty, m.shipped, m.received, m.released, m.lost, m.returned, m.cancelled,
                   m.created_at,
                   o.code AS origin_code, t.code AS target_code, mat.code AS material_code
            FROM logi.move m
            JOIN logi.site o ON o.tenant_id = m.tenant_id AND o.id = m.origin_id
            JOIN logi.site t ON t.tenant_id = m.tenant_id AND t.id = m.target_id
            JOIN plan.material mat ON mat.tenant_id = m.tenant_id AND mat.id = m.material_id
            WHERE m.tenant_id = :tenant AND m.id = :id AND o.org_id = :org AND t.org_id = :org
            """
            + suffix
        ),
        {"tenant": str(context.tenant_id), "id": str(move_id), "org": str(context.org_id)},
    ).mappings().first()
    if row is None:
        raise DomainError(404, "NOT_VISIBLE", "调拨行不存在或不可见", field="id")
    return dict(row)


def _check_approval(context: RequestContext, move: dict[str, Any], approval_id: UUID) -> dict[str, Any]:
    row = context.session.execute(
        text(
            """
            SELECT id, state, move_id, expires_at, applicant_id FROM decide.approval
            WHERE tenant_id = :tenant AND id = :id
            """
        ),
        {"tenant": str(context.tenant_id), "id": str(approval_id)},
    ).mappings().first()
    if row is None:
        raise DomainError(404, "NOT_VISIBLE", "审批实例不存在或不可见", field="approval_id")
    if row["move_id"] is None or str(row["move_id"]) != str(move["id"]):
        raise DomainError(
            422, "RULE_FAILED", "审批实例未绑定该调拨行，不能执行库存动作", field="approval_id"
        )
    if row["state"] != "approved":
        raise DomainError(
            422, "RULE_FAILED", f"审批实例当前状态为 {row['state']}，未批准不能执行库存动作", field="approval_id"
        )
    if row["expires_at"] is not None and _as_utc(row["expires_at"]) <= datetime.now(UTC):
        raise DomainError(422, "RULE_FAILED", "审批实例已过期，不能执行库存动作", field="approval_id")
    return dict(row)


def _record_action(
    context: RequestContext,
    *,
    move: dict[str, Any],
    approval_id: UUID,
    kind: str,
    qty: Decimal,
    seq: int,
    evidence: str,
) -> UUID:
    """登记执行动作与回执，并写入仓储确认流水（守恒由数据库触发器校验）。"""
    action_id = uuid4()
    request_key = f"transfer:{move['id']}:{kind}:{seq}"
    existing = context.session.execute(
        text("SELECT id FROM decide.action WHERE tenant_id = :tenant AND request_key = :key"),
        {"tenant": str(context.tenant_id), "key": request_key},
    ).first()
    if existing is not None:
        return existing[0]
    context.session.execute(
        text(
            """
            INSERT INTO decide.action
              (tenant_id, id, approval_id, request_key, target, seq, payload, state)
            VALUES (:tenant, :id, :approval, :key, 'wms', :seq, CAST(:payload AS jsonb), 'ready')
            """
        ),
        {
            "tenant": str(context.tenant_id),
            "id": str(action_id),
            "approval": str(approval_id),
            "key": request_key,
            "seq": seq,
            "payload": json.dumps(
                {"kind": kind, "qty": _dec_text(qty), "move_id": str(move["id"])},
                ensure_ascii=False,
            ),
        },
    )
    context.session.execute(
        text(
            """
            INSERT INTO decide.ack
              (tenant_id, id, action_id, external, state, rev, event_key, evidence)
            VALUES (:tenant, :id, :action, :external, 'success', 1, :event_key, :evidence)
            """
        ),
        {
            "tenant": str(context.tenant_id),
            "id": str(uuid4()),
            "action": str(action_id),
            "external": f"{request_key}:ack",
            "event_key": request_key,
            "evidence": evidence,
        },
    )
    # 动作在收到成功回执后置为 done，仓储确认流水据此过账
    context.session.execute(
        text(
            """
            UPDATE decide.action SET state = 'done'
            WHERE tenant_id = :tenant AND id = :id
            """
        ),
        {"tenant": str(context.tenant_id), "id": str(action_id)},
    )
    context.session.execute(
        text(
            """
            INSERT INTO logi.transfer_event
              (tenant_id, id, move_id, action_id, external_key, kind, qty, occurred_at)
            VALUES (:tenant, :id, :move, :action, :external, :kind, CAST(:qty AS numeric), :occurred)
            """
        ),
        {
            "tenant": str(context.tenant_id),
            "id": str(uuid4()),
            "move": str(move["id"]),
            "action": str(action_id),
            "external": request_key,
            "kind": kind,
            "qty": str(qty),
            "occurred": datetime.now(UTC),
        },
    )
    return action_id


def _move_state(move: dict[str, Any]) -> str:
    qty = _dec(move["qty"])
    shipped = _dec(move["shipped"])
    received = _dec(move["received"])
    released = _dec(move["released"])
    lost = _dec(move["lost"])
    returned = _dec(move["returned"])
    cancelled = _dec(move["cancelled"])
    if cancelled >= qty and shipped == 0:
        return "cancelled"
    if shipped == 0:
        return "draft"
    in_transit = shipped - received - lost - returned
    if in_transit <= 0 and received > 0 and released < received:
        return "partially_received"
    if in_transit <= 0 and released >= received and received > 0:
        return "completed"
    return "in_transit"


def _occupancy(context: RequestContext, move_id: UUID) -> Decimal:
    value = context.session.execute(
        text(
            """
            SELECT COALESCE(sum(qty - released), 0) FROM plan.pick
            WHERE tenant_id = :tenant AND move_id = :move
            """
        ),
        {"tenant": str(context.tenant_id), "move": str(move_id)},
    ).scalar_one()
    return _dec(value)


def _available_stock(context: RequestContext, site_id: UUID, material_id: UUID) -> Decimal:
    value = context.session.execute(
        text(
            """
            SELECT COALESCE(sum(good - blocked - reserved), 0) FROM logi.stock
            WHERE tenant_id = :tenant AND site_id = :site AND material_id = :material
            """
        ),
        {"tenant": str(context.tenant_id), "site": str(site_id), "material": str(material_id)},
    ).scalar_one()
    return _dec(value)


@router.post("/transfers/propose", status_code=201)
def propose_transfer(
    payload: TransferProposeInput,
    context: Annotated[RequestContext, Depends(require_permission("transfers.propose"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        snapshot = _resolve_snapshot(context, payload.snapshot_id)
        if payload.origin_id == payload.target_id:
            raise DomainError(
                422, "RULE_FAILED", "同仓调拨申请无效：来源仓与目标仓不能相同", field="origin_id"
            )
        origin = _site(context, payload.origin_id)
        target = _site(context, payload.target_id)
        material = _material(context, payload.material_id)
        qty = _dec(payload.qty)
        if qty <= 0:
            raise DomainError(422, "RULE_FAILED", "调拨数量必须大于 0", field="qty")
        valid_from = _as_utc(material["valid_from"])
        valid_to = _as_utc(material["valid_to"]) if material["valid_to"] is not None else None
        if valid_from > snapshot["cutoff"]:
            raise DomainError(
                422, "RULE_FAILED", "批次尚未生效，不能发起调拨建议", field="material_id"
            )
        if valid_to is not None and valid_to <= snapshot["cutoff"]:
            raise DomainError(
                422, "RULE_FAILED", "批次已过效期，不能发起调拨建议", field="material_id"
            )
        available = _available_stock(context, payload.origin_id, payload.material_id)
        if available < qty:
            raise DomainError(
                422,
                "RULE_FAILED",
                f"来源仓可用安全余量不足：可用 {_dec_text(available)}，申请 {_dec_text(qty)}",
                field="qty",
            )
        route_rows = context.session.execute(
            text(
                """
                SELECT id, min_amt, max_amt, currency, steps FROM gov.route
                WHERE tenant_id = :tenant AND org_id = :org AND currency = :currency
                  AND min_amt <= CAST(:qty AS numeric)
                  AND (max_amt IS NULL OR max_amt > CAST(:qty AS numeric))
                  AND valid_from <= :now AND (valid_to IS NULL OR valid_to > :now)
                ORDER BY min_amt DESC, id
                LIMIT 1
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "org": str(context.org_id),
                "currency": "CNY",
                "qty": str(qty),
                "now": datetime.now(UTC),
            },
        ).mappings().first()
        if route_rows is None:
            raise DomainError(
                422, "RULE_FAILED", "当前组织金额区间没有匹配的审批路由，请先配置审批路由", field="qty"
            )
        move_id = uuid4()
        ref_no = f"MV-{move_id.hex[:10].upper()}"
        context.session.execute(
            text(
                """
                INSERT INTO logi.move
                  (tenant_id, id, origin_id, target_id, material_id, ref_no, qty, shipped,
                   received, released, lost, returned, cancelled)
                VALUES (:tenant, :id, :origin, :target, :material, :ref, CAST(:qty AS numeric),
                        0, 0, 0, 0, 0, 0)
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "id": str(move_id),
                "origin": str(payload.origin_id),
                "target": str(payload.target_id),
                "material": str(payload.material_id),
                "ref": ref_no,
                "qty": str(qty),
            },
        )
        approval_id = uuid4()
        steps = route_rows["steps"]
        if isinstance(steps, str):
            try:
                steps = json.loads(steps)
            except json.JSONDecodeError:
                steps = []
        context.session.execute(
            text(
                """
                INSERT INTO decide.approval
                  (tenant_id, id, move_id, route_id, applicant_id, digest, chain, state, expires_at)
                VALUES (:tenant, :id, :move, :route, :applicant, :digest, CAST(:chain AS jsonb),
                        'pending', :expires)
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "id": str(approval_id),
                "move": str(move_id),
                "route": str(route_rows["id"]),
                "applicant": str(context.principal.person_id),
                "digest": digest(
                    "transfer-propose/v1",
                    move_id,
                    payload.origin_id,
                    payload.target_id,
                    payload.material_id,
                    _dec_text(qty),
                    snapshot["id"],
                ),
                "chain": json.dumps({"steps": steps}, ensure_ascii=False),
                "expires": datetime.now(UTC) + timedelta(days=7),
            },
        )
        job_id, _ = create_job(
            context.session,
            tenant_id=context.tenant_id,
            org_id=context.org_id,
            actor_id=context.principal.person_id,
            job_key=f"transfers.propose:{move_id}",
            kind="transfers.propose",
            snapshot_id=snapshot["id"],
        )
        start_job(context.session, tenant_id=context.tenant_id, job_id=job_id)
        finish_job(
            context.session,
            tenant_id=context.tenant_id,
            job_id=job_id,
            state="succeeded",
            result=JobResult(result_ids=[move_id], progress=100),
        )
        _audit(
            context,
            operation="transfers.propose",
            object_key=f"move:{move_id}",
            reason=(
                f"发起跨仓调拨建议 {ref_no}：{origin['code']} → {target['code']}，"
                f"物料 {material['code']} 数量 {_dec_text(qty)} {material['uom']}；"
                f"来源可用余量 {_dec_text(available)}，快照 {snapshot['id']}；"
                f"审批实例 {approval_id}（路由 {route_rows['id']}）待审批"
            ),
            digest_value=digest(
                "transfers.propose/v1",
                move_id,
                approval_id,
                payload.origin_id,
                payload.target_id,
                payload.material_id,
                _dec_text(qty),
            ),
        )
        return 201, {
            "id": str(move_id),
            "row_ver": 1,
            "state": "draft",
            "trace": context.trace,
        }

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="transfers.propose",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body


@router.post("/transfers/reserve", status_code=202)
def reserve_transfer(
    payload: TransferReserveInput,
    context: Annotated[RequestContext, Depends(require_permission("transfers.reserve"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        move = _load_move(context, payload.id, lock=True)
        if int(move["row_ver"]) != payload.expected_version:
            raise DomainError(
                409,
                "CONFLICT",
                "调拨行版本已变化，请刷新后重试",
                current_version=int(move["row_ver"]),
            )
        _check_approval(context, move, payload.approval_id)
        qty = _dec(payload.qty)
        if qty <= 0:
            raise DomainError(422, "RULE_FAILED", "占用数量必须大于 0", field="qty")
        stock = context.session.execute(
            text(
                """
                SELECT id, good, blocked, reserved FROM logi.stock
                WHERE tenant_id = :tenant AND id = :id AND site_id = :site
                  AND material_id = :material
                FOR UPDATE
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "id": str(payload.stock_id),
                "site": str(move["origin_id"]),
                "material": str(move["material_id"]),
            },
        ).mappings().first()
        if stock is None:
            raise DomainError(
                404, "NOT_VISIBLE", "来源仓库存批次不存在或不可见", field="stock_id"
            )
        available = _dec(stock["good"]) - _dec(stock["blocked"]) - _dec(stock["reserved"])
        if available < qty:
            raise DomainError(
                422,
                "RULE_FAILED",
                f"来源仓可用量不足：可用 {_dec_text(available)}，申请占用 {_dec_text(qty)}",
                field="qty",
            )
        occupied = _occupancy(context, move["id"])
        if occupied + qty > _dec(move["qty"]):
            raise DomainError(
                422,
                "RULE_FAILED",
                f"占用总量超过调拨申请量：已占用 {_dec_text(occupied)}，申请 {_dec_text(qty)}",
                field="qty",
            )
        now = datetime.now(UTC)
        context.session.execute(
            text(
                """
                INSERT INTO plan.pick
                  (tenant_id, id, stock_id, move_id, external, qty, released)
                VALUES (:tenant, :id, :stock, :move, :external, CAST(:qty AS numeric), 0)
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "id": str(uuid4()),
                "stock": str(payload.stock_id),
                "move": str(move["id"]),
                "external": f"transfer:{move['id']}:reserve:{payload.seq}:{payload.stock_id}",
                "qty": str(qty),
            },
        )
        context.session.execute(
            text(
                """
                UPDATE logi.stock SET reserved = reserved + CAST(:qty AS numeric)
                WHERE tenant_id = :tenant AND id = :id
                """
            ),
            {"tenant": str(context.tenant_id), "id": str(payload.stock_id), "qty": str(qty)},
        )
        _journal(
            context,
            stock_id=payload.stock_id,
            external=f"transfer:{move['id']}:reserve:{payload.seq}",
            delta=-qty,
            before_state=f"reserved:{_dec_text(_dec(stock['reserved']))}",
            after_state=f"reserved:{_dec_text(_dec(stock['reserved']) + qty)}",
            occurred_at=now,
        )
        context.session.execute(
            text(
                """
                UPDATE logi.move SET row_ver = row_ver + 1
                WHERE tenant_id = :tenant AND id = :id
                """
            ),
            {"tenant": str(context.tenant_id), "id": str(move["id"])},
        )
        job_id, _ = create_job(
            context.session,
            tenant_id=context.tenant_id,
            org_id=context.org_id,
            actor_id=context.principal.person_id,
            job_key=f"transfers.reserve:{move['id']}:{payload.seq}",
            kind="transfers.reserve",
        )
        start_job(context.session, tenant_id=context.tenant_id, job_id=job_id)
        finish_job(
            context.session,
            tenant_id=context.tenant_id,
            job_id=job_id,
            state="succeeded",
            result=JobResult(result_ids=[move["id"]], progress=100),
        )
        _audit(
            context,
            operation="transfers.reserve",
            object_key=f"move:{move['id']}",
            reason=(
                f"占用来源库存 {move['origin_code']} 批次 {payload.stock_id} 数量 {_dec_text(qty)}："
                f"占用前可用 {_dec_text(available)}，占用后可用 "
                f"{_dec_text(available - qty)}；调拨行 {move['ref_no']} 审批 {payload.approval_id}"
            ),
            digest_value=digest(
                "transfers.reserve/v1",
                move["id"],
                payload.stock_id,
                _dec_text(qty),
                payload.seq,
            ),
        )
        return 202, {"job_id": str(job_id), "state": "queued", "trace": context.trace}

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="transfers.reserve",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body


@router.post("/transfers/dispatch", status_code=202)
def dispatch_transfer(
    payload: TransferDispatchInput,
    context: Annotated[RequestContext, Depends(require_permission("transfers.dispatch"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        move = _load_move(context, payload.id, lock=True)
        if int(move["row_ver"]) != payload.expected_version:
            raise DomainError(
                409,
                "CONFLICT",
                "调拨行版本已变化，请刷新后重试",
                current_version=int(move["row_ver"]),
            )
        _check_approval(context, move, payload.approval_id)
        qty = _dec(payload.qty)
        if qty <= 0:
            raise DomainError(422, "RULE_FAILED", "出库数量必须大于 0", field="qty")
        occupied = _occupancy(context, move["id"])
        if occupied < qty:
            raise DomainError(
                422,
                "RULE_FAILED",
                f"未占用数量不足，无法出库：可出库 {_dec_text(occupied)}，申请 {_dec_text(qty)}",
                field="qty",
            )
        now = datetime.now(UTC)
        picks = context.session.execute(
            text(
                """
                SELECT id, stock_id, qty, released FROM plan.pick
                WHERE tenant_id = :tenant AND move_id = :move AND qty > released
                ORDER BY created_at, id
                FOR UPDATE
                """
            ),
            {"tenant": str(context.tenant_id), "move": str(move["id"])},
        ).mappings().all()
        remaining = qty
        for pick in picks:
            if remaining <= 0:
                break
            take = min(remaining, _dec(pick["qty"]) - _dec(pick["released"]))
            stock = context.session.execute(
                text(
                    """
                    SELECT id, good, blocked, reserved FROM logi.stock
                    WHERE tenant_id = :tenant AND id = :id FOR UPDATE
                    """
                ),
                {"tenant": str(context.tenant_id), "id": str(pick["stock_id"])},
            ).mappings().one()
            good = _dec(stock["good"])
            if good < take:
                raise DomainError(
                    422,
                    "RULE_FAILED",
                    f"来源批次良品不足：良品 {_dec_text(good)}，出库 {_dec_text(take)}",
                    field="qty",
                )
            context.session.execute(
                text(
                    """
                    UPDATE plan.pick SET released = released + CAST(:take AS numeric)
                    WHERE tenant_id = :tenant AND id = :id
                    """
                ),
                {"tenant": str(context.tenant_id), "id": str(pick["id"]), "take": str(take)},
            )
            context.session.execute(
                text(
                    """
                    UPDATE logi.stock
                    SET good = good - CAST(:take AS numeric),
                        reserved = reserved - CAST(:take AS numeric)
                    WHERE tenant_id = :tenant AND id = :id
                    """
                ),
                {"tenant": str(context.tenant_id), "id": str(pick["stock_id"]), "take": str(take)},
            )
            _journal(
                context,
                stock_id=pick["stock_id"],
                external=f"transfer:{move['id']}:dispatch:{payload.seq}:{pick['id']}",
                delta=-take,
                before_state=f"good:{_dec_text(good)}",
                after_state=f"good:{_dec_text(good - take)}",
                occurred_at=now,
            )
            remaining -= take
        _record_action(
            context,
            move=move,
            approval_id=payload.approval_id,
            kind="dispatch",
            qty=qty,
            seq=payload.seq,
            evidence=f"transfer:{move['ref_no']}:dispatch",
        )
        context.session.execute(
            text(
                """
                UPDATE logi.move SET row_ver = row_ver + 1
                WHERE tenant_id = :tenant AND id = :id
                """
            ),
            {"tenant": str(context.tenant_id), "id": str(move["id"])},
        )
        job_id, _ = create_job(
            context.session,
            tenant_id=context.tenant_id,
            org_id=context.org_id,
            actor_id=context.principal.person_id,
            job_key=f"transfers.dispatch:{move['id']}:{payload.seq}",
            kind="transfers.dispatch",
        )
        start_job(context.session, tenant_id=context.tenant_id, job_id=job_id)
        finish_job(
            context.session,
            tenant_id=context.tenant_id,
            job_id=job_id,
            state="succeeded",
            result=JobResult(result_ids=[move["id"]], progress=100),
        )
        after = _load_move(context, move["id"])
        _audit(
            context,
            operation="transfers.dispatch",
            object_key=f"move:{move['id']}",
            reason=(
                f"确认出库 {move['ref_no']} 数量 {_dec_text(qty)}：释放对应占用并扣减来源仓良品，"
                f"出库量 {_dec_text(_dec(after['shipped']))}，在途 "
                f"{_dec_text(_dec(after['shipped']) - _dec(after['received']) - _dec(after['lost']) - _dec(after['returned']))}；"
                f"审批 {payload.approval_id}"
            ),
            digest_value=digest(
                "transfers.dispatch/v1", move["id"], _dec_text(qty), payload.seq
            ),
        )
        return 202, {"job_id": str(job_id), "state": "queued", "trace": context.trace}

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="transfers.dispatch",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body


@router.post("/transfers/release", status_code=202)
def release_transfer(
    payload: TransferReleaseInput,
    context: Annotated[RequestContext, Depends(require_permission("transfers.release"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        move = _load_move(context, payload.id, lock=True)
        if int(move["row_ver"]) != payload.expected_version:
            raise DomainError(
                409,
                "CONFLICT",
                "调拨行版本已变化，请刷新后重试",
                current_version=int(move["row_ver"]),
            )
        _check_approval(context, move, payload.approval_id)
        qty = _dec(payload.qty)
        if qty <= 0:
            raise DomainError(422, "RULE_FAILED", "放行数量必须大于 0", field="qty")
        receipt = context.session.execute(
            text(
                """
                SELECT id, external, qty, released, rejected, lotplan_id, move_id, received_at
                FROM logi.receipt WHERE tenant_id = :tenant AND id = :id FOR UPDATE
                """
            ),
            {"tenant": str(context.tenant_id), "id": str(payload.receipt_id)},
        ).mappings().first()
        if receipt is None:
            raise DomainError(404, "NOT_VISIBLE", "收货行不存在或不可见", field="receipt_id")
        if receipt["move_id"] is None or str(receipt["move_id"]) != str(move["id"]):
            raise DomainError(
                422, "RULE_FAILED", "收货行未关联该调拨行，不能放行", field="receipt_id"
            )
        already = _dec(receipt["released"]) + _dec(receipt["rejected"])
        remaining = _dec(receipt["qty"]) - already
        if remaining <= 0:
            raise DomainError(
                422, "RULE_FAILED", "该收货行已全部处理，重复签收只入账一次", field="receipt_id"
            )
        if qty > remaining:
            raise DomainError(
                422,
                "RULE_FAILED",
                f"放行数量超过可放行数量：可放行 {_dec_text(remaining)}，申请 {_dec_text(qty)}",
                field="qty",
            )
        if not is_file_scanned(
            context.session, tenant_id=context.tenant_id, file_id=payload.evidence_id
        ):
            raise DomainError(
                422, "RULE_FAILED", "检验放行证据文件尚未通过扫描", field="evidence_id"
            )
        now = datetime.now(UTC)
        context.session.execute(
            text(
                """
                UPDATE logi.receipt
                SET released = released + CAST(:qty AS numeric), released_at = :now
                WHERE tenant_id = :tenant AND id = :id
                """
            ),
            {"tenant": str(context.tenant_id), "id": str(receipt["id"]), "qty": str(qty), "now": now},
        )
        target_stock = context.session.execute(
            text(
                """
                SELECT id, good, blocked, reserved FROM logi.stock
                WHERE tenant_id = :tenant AND site_id = :site AND material_id = :material
                  AND bin_code = 'TRANSFER'
                FOR UPDATE
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "site": str(move["target_id"]),
                "material": str(move["material_id"]),
            },
        ).mappings().first()
        if target_stock is None:
            target_stock_id = uuid4()
            context.session.execute(
                text(
                    """
                    INSERT INTO logi.stock
                      (tenant_id, id, site_id, material_id, bin_code, lot, good, blocked,
                       reserved, rev)
                    VALUES (:tenant, :id, :site, :material, 'TRANSFER', :lot, 0, 0, 0, 0)
                    """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "id": str(target_stock_id),
                    "site": str(move["target_id"]),
                    "material": str(move["material_id"]),
                    "lot": move["ref_no"],
                },
            )
            target_good = Decimal(0)
        else:
            target_stock_id = target_stock["id"]
            target_good = _dec(target_stock["good"])
        context.session.execute(
            text(
                """
                UPDATE logi.stock SET good = good + CAST(:qty AS numeric)
                WHERE tenant_id = :tenant AND id = :id
                """
            ),
            {"tenant": str(context.tenant_id), "id": str(target_stock_id), "qty": str(qty)},
        )
        _journal(
            context,
            stock_id=target_stock_id,
            external=f"transfer:{move['id']}:release:{payload.seq}:{receipt['id']}",
            delta=qty,
            before_state=f"good:{_dec_text(target_good)}",
            after_state=f"good:{_dec_text(target_good + qty)}",
            occurred_at=now,
            receipt_id=receipt["id"],
        )
        context.session.execute(
            text(
                """
                UPDATE logi.move SET row_ver = row_ver + 1, released = released + CAST(:qty AS numeric)
                WHERE tenant_id = :tenant AND id = :id
                RETURNING row_ver
                """
            ),
            {"tenant": str(context.tenant_id), "id": str(move["id"]), "qty": str(qty)},
        )
        job_id, _ = create_job(
            context.session,
            tenant_id=context.tenant_id,
            org_id=context.org_id,
            actor_id=context.principal.person_id,
            job_key=f"transfers.release:{move['id']}:{payload.seq}",
            kind="transfers.release",
        )
        start_job(context.session, tenant_id=context.tenant_id, job_id=job_id)
        finish_job(
            context.session,
            tenant_id=context.tenant_id,
            job_id=job_id,
            state="succeeded",
            result=JobResult(result_ids=[move["id"]], progress=100),
        )
        after = _load_move(context, move["id"])
        _audit(
            context,
            operation="transfers.release",
            object_key=f"move:{move['id']}",
            reason=(
                f"检验放行 {move['ref_no']} 收货行 {receipt['external']} 数量 {_dec_text(qty)}："
                f"目标仓 {move['target_code']} 可用增加 {_dec_text(qty)}；"
                f"累计放行 {_dec_text(_dec(after['released']))}，证据 {payload.evidence_id}"
            ),
            digest_value=digest(
                "transfers.release/v1",
                move["id"],
                str(receipt["id"]),
                _dec_text(qty),
                payload.seq,
            ),
        )
        return 202, {"job_id": str(job_id), "state": "queued", "trace": context.trace}

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="transfers.release",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body


@router.post("/transfers/cancel", status_code=202)
def cancel_transfer(
    payload: TransferCancelInput,
    context: Annotated[RequestContext, Depends(require_permission("transfers.cancel"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    key = validate_key(idempotency_key)
    reason = payload.reason.strip()
    if not reason:
        raise DomainError(400, "BAD_INPUT", "取消原因不能为空", field="reason")

    def handler() -> tuple[int, dict[str, Any]]:
        move = _load_move(context, payload.id, lock=True)
        if int(move["row_ver"]) != payload.expected_version:
            raise DomainError(
                409,
                "CONFLICT",
                "调拨行版本已变化，请刷新后重试",
                current_version=int(move["row_ver"]),
            )
        _check_approval(context, move, payload.approval_id)
        qty = _dec(payload.qty)
        if qty <= 0:
            raise DomainError(422, "RULE_FAILED", "取消数量必须大于 0", field="qty")
        shipped = _dec(move["shipped"])
        if shipped > 0:
            raise DomainError(
                422,
                "RULE_FAILED",
                "已发运数量不能取消，只能对差异报损或退回来源",
                field="qty",
            )
        occupied = _occupancy(context, move["id"])
        if qty > occupied:
            raise DomainError(
                422,
                "RULE_FAILED",
                f"取消数量超过未发运占用量：占用 {_dec_text(occupied)}，申请 {_dec_text(qty)}",
                field="qty",
            )
        now = datetime.now(UTC)
        picks = context.session.execute(
            text(
                """
                SELECT id, stock_id, qty, released FROM plan.pick
                WHERE tenant_id = :tenant AND move_id = :move AND qty > released
                ORDER BY created_at, id
                FOR UPDATE
                """
            ),
            {"tenant": str(context.tenant_id), "move": str(move["id"])},
        ).mappings().all()
        remaining = qty
        for pick in picks:
            if remaining <= 0:
                break
            take = min(remaining, _dec(pick["qty"]) - _dec(pick["released"]))
            stock = context.session.execute(
                text(
                    """
                    SELECT id, good, reserved FROM logi.stock
                    WHERE tenant_id = :tenant AND id = :id FOR UPDATE
                    """
                ),
                {"tenant": str(context.tenant_id), "id": str(pick["stock_id"])},
            ).mappings().one()
            context.session.execute(
                text(
                    """
                    UPDATE plan.pick SET released = released + CAST(:take AS numeric)
                    WHERE tenant_id = :tenant AND id = :id
                    """
                ),
                {"tenant": str(context.tenant_id), "id": str(pick["id"]), "take": str(take)},
            )
            context.session.execute(
                text(
                    """
                    UPDATE logi.stock SET reserved = reserved - CAST(:take AS numeric)
                    WHERE tenant_id = :tenant AND id = :id
                    """
                ),
                {"tenant": str(context.tenant_id), "id": str(pick["stock_id"]), "take": str(take)},
            )
            _journal(
                context,
                stock_id=pick["stock_id"],
                external=f"transfer:{move['id']}:cancel:{payload.seq}:{pick['id']}",
                delta=take,
                before_state=f"reserved:{_dec_text(_dec(stock['reserved']))}",
                after_state=f"reserved:{_dec_text(_dec(stock['reserved']) - take)}",
                occurred_at=now,
            )
            remaining -= take
        _record_action(
            context,
            move=move,
            approval_id=payload.approval_id,
            kind="cancel",
            qty=qty,
            seq=payload.seq,
            evidence=f"transfer:{move['ref_no']}:cancel:{reason}",
        )
        context.session.execute(
            text(
                """
                UPDATE logi.move SET row_ver = row_ver + 1
                WHERE tenant_id = :tenant AND id = :id
                RETURNING row_ver
                """
            ),
            {"tenant": str(context.tenant_id), "id": str(move["id"])},
        )
        job_id, _ = create_job(
            context.session,
            tenant_id=context.tenant_id,
            org_id=context.org_id,
            actor_id=context.principal.person_id,
            job_key=f"transfers.cancel:{move['id']}:{payload.seq}",
            kind="transfers.cancel",
        )
        start_job(context.session, tenant_id=context.tenant_id, job_id=job_id)
        finish_job(
            context.session,
            tenant_id=context.tenant_id,
            job_id=job_id,
            state="succeeded",
            result=JobResult(result_ids=[move["id"]], progress=100),
        )
        _audit(
            context,
            operation="transfers.cancel",
            object_key=f"move:{move['id']}",
            reason=(
                f"取消未发运数量 {move['ref_no']} {_dec_text(qty)}：释放来源占用 {reason}；"
                f"审批 {payload.approval_id}"
            ),
            digest_value=digest(
                "transfers.cancel/v1", move["id"], _dec_text(qty), payload.seq, reason
            ),
        )
        return 202, {"job_id": str(job_id), "state": "queued", "trace": context.trace}

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="transfers.cancel",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body


@router.post("/transfers/loss", status_code=202)
def report_transfer_loss(
    payload: TransferLossInput,
    context: Annotated[RequestContext, Depends(require_permission("transfers.loss"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        move = _load_move(context, payload.id, lock=True)
        if int(move["row_ver"]) != payload.expected_version:
            raise DomainError(
                409,
                "CONFLICT",
                "调拨行版本已变化，请刷新后重试",
                current_version=int(move["row_ver"]),
            )
        _check_approval(context, move, payload.approval_id)
        qty = _dec(payload.qty)
        if qty <= 0:
            raise DomainError(422, "RULE_FAILED", "报损数量必须大于 0", field="qty")
        in_transit = (
            _dec(move["shipped"]) - _dec(move["received"]) - _dec(move["lost"]) - _dec(move["returned"])
        )
        if qty > in_transit:
            raise DomainError(
                422,
                "RULE_FAILED",
                f"报损数量超过在途数量：在途 {_dec_text(in_transit)}，申请 {_dec_text(qty)}",
                field="qty",
            )
        if not is_file_scanned(
            context.session, tenant_id=context.tenant_id, file_id=payload.evidence_id
        ):
            raise DomainError(422, "RULE_FAILED", "报损凭证文件尚未通过扫描", field="evidence_id")
        _record_action(
            context,
            move=move,
            approval_id=payload.approval_id,
            kind="loss",
            qty=qty,
            seq=payload.seq,
            evidence=f"transfer:{move['ref_no']}:loss:{payload.evidence_id}",
        )
        context.session.execute(
            text(
                """
                UPDATE logi.move SET row_ver = row_ver + 1
                WHERE tenant_id = :tenant AND id = :id
                RETURNING row_ver
                """
            ),
            {"tenant": str(context.tenant_id), "id": str(move["id"])},
        )
        job_id, _ = create_job(
            context.session,
            tenant_id=context.tenant_id,
            org_id=context.org_id,
            actor_id=context.principal.person_id,
            job_key=f"transfers.loss:{move['id']}:{payload.seq}",
            kind="transfers.loss",
        )
        start_job(context.session, tenant_id=context.tenant_id, job_id=job_id)
        finish_job(
            context.session,
            tenant_id=context.tenant_id,
            job_id=job_id,
            state="succeeded",
            result=JobResult(result_ids=[move["id"]], progress=100),
        )
        after = _load_move(context, move["id"])
        _audit(
            context,
            operation="transfers.loss",
            object_key=f"move:{move['id']}",
            reason=(
                f"差异报损 {move['ref_no']} 数量 {_dec_text(qty)}：保留异常原因与授权凭证 "
                f"{payload.evidence_id}；累计损耗 {_dec_text(_dec(after['lost']))}，"
                f"在途 {_dec_text(_dec(after['shipped']) - _dec(after['received']) - _dec(after['lost']) - _dec(after['returned']))}；"
                f"审批 {payload.approval_id}"
            ),
            digest_value=digest(
                "transfers.loss/v1", move["id"], _dec_text(qty), payload.seq, str(payload.evidence_id)
            ),
        )
        return 202, {"job_id": str(job_id), "state": "queued", "trace": context.trace}

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="transfers.loss",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body


@router.get("/transfers")
def list_transfers(
    context: Annotated[RequestContext, Depends(require_permission("transfers.read"))],
    id: Annotated[UUID | None, Query()] = None,
    job_id: Annotated[UUID | None, Query()] = None,
    snapshot_id: Annotated[UUID | None, Query()] = None,
    cursor: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    from_at: Annotated[datetime | None, Query()] = None,
    to_at: Annotated[datetime | None, Query()] = None,
    ref_no: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    material_id: Annotated[UUID | None, Query()] = None,
    state: Annotated[str | None, Query(min_length=1, max_length=32)] = None,
) -> dict[str, Any]:
    del job_id, snapshot_id
    for name, moment in (("from_at", from_at), ("to_at", to_at)):
        if moment is not None and moment.tzinfo is None:
            raise DomainError(400, "BAD_INPUT", f"{name} 必须包含时区", field=name)
    if from_at is not None and to_at is not None and to_at <= from_at:
        raise DomainError(400, "BAD_INPUT", "时间上界必须晚于下界", field="to_at")
    if state is not None and state not in MOVE_STATES:
        raise DomainError(
            400,
            "BAD_INPUT",
            "state 须为 draft/reserved/in_transit/partially_received/completed/cancelled",
            field="state",
        )
    rows = context.session.execute(
        text(
            """
            SELECT m.id, m.row_ver, m.origin_id, m.target_id, m.material_id, m.ref_no,
                   m.qty, m.shipped, m.received, m.released, m.lost, m.returned, m.cancelled,
                   m.created_at,
                   o.code AS origin_code, t.code AS target_code, mat.code AS material_code
            FROM logi.move m
            JOIN logi.site o ON o.tenant_id = m.tenant_id AND o.id = m.origin_id
            JOIN logi.site t ON t.tenant_id = m.tenant_id AND t.id = m.target_id
            JOIN plan.material mat ON mat.tenant_id = m.tenant_id AND mat.id = m.material_id
            WHERE m.tenant_id = :tenant AND o.org_id = :org AND t.org_id = :org
              AND (CAST(:id AS uuid) IS NULL OR m.id = CAST(:id AS uuid))
              AND (CAST(:material AS uuid) IS NULL OR m.material_id = CAST(:material AS uuid))
              AND (CAST(:ref_no AS text) IS NULL OR m.ref_no ILIKE CAST(:ref_no AS text))
              AND (CAST(:from_at AS timestamptz) IS NULL OR m.created_at >= CAST(:from_at AS timestamptz))
              AND (CAST(:to_at AS timestamptz) IS NULL OR m.created_at <= CAST(:to_at AS timestamptz))
            ORDER BY m.created_at DESC, m.id
            """
        ),
        {
            "tenant": str(context.tenant_id),
            "org": str(context.org_id),
            "id": str(id) if id else None,
            "material": str(material_id) if material_id else None,
            "ref_no": f"%{ref_no.strip()}%" if ref_no else None,
            "from_at": _as_utc(from_at) if from_at else None,
            "to_at": _as_utc(to_at) if to_at else None,
        },
    ).mappings().all()
    if id is not None and not rows:
        raise DomainError(404, "NOT_VISIBLE", "调拨行不存在或不可见", field="id")
    now = datetime.now(UTC)
    items: list[dict[str, Any]] = []
    counts = {name: 0 for name in MOVE_STATES}
    for row in rows:
        move = dict(row)
        move_state = _move_state(move)
        if state is not None and move_state != state:
            continue
        shipped = _dec(move["shipped"])
        received = _dec(move["received"])
        lost = _dec(move["lost"])
        returned = _dec(move["returned"])
        cancelled = _dec(move["cancelled"])
        released = _dec(move["released"])
        in_transit = shipped - received - lost - returned
        occupied = _occupancy(context, move["id"])
        approval_row = context.session.execute(
            text(
                "SELECT id FROM decide.approval WHERE tenant_id = :tenant AND move_id = :move ORDER BY created_at DESC LIMIT 1"
            ),
            {"tenant": str(context.tenant_id), "move": str(move["id"])},
        ).first()
        counts[move_state] = counts.get(move_state, 0) + 1
        item: dict[str, Any] = {
            "id": str(move["id"]),
            "row_ver": int(move["row_ver"]),
            "ref_no": move["ref_no"],
            "origin_id": str(move["origin_id"]),
            "target_id": str(move["target_id"]),
            "origin_code": move["origin_code"],
            "target_code": move["target_code"],
            "material_id": str(move["material_id"]),
            "material_code": move["material_code"],
            "qty": _dec_text(move["qty"]),
            "shipped": _dec_text(shipped),
            "received": _dec_text(received),
            "released": _dec_text(released),
            "lost": _dec_text(lost),
            "returned": _dec_text(returned),
            "cancelled": _dec_text(cancelled),
            "in_transit": _dec_text(in_transit),
            "state": move_state,
            "created_at": _as_utc(move["created_at"]).isoformat(),
            "last_note": (
                f"占用 {_dec_text(occupied)}；守恒校验 出库 {shipped} = 实收 {received} + 在途 {in_transit}"
                f" + 损耗 {lost} + 退回 {returned}"
            ),
        }
        if approval_row is not None:
            item["approval_id"] = str(approval_row[0])
        item["digest"] = digest("transfer-row/v1", item)
        items.append(item)

    summary = {
        "total_moves": len(items),
        "draft": counts.get("draft", 0),
        "reserved": counts.get("reserved", 0),
        "in_transit": counts.get("in_transit", 0),
        "partially_received": counts.get("partially_received", 0),
        "completed": counts.get("completed", 0),
        "total_qty": _dec_text(sum((_dec(item["qty"]) for item in items), Decimal(0))),
        "total_in_transit": _dec_text(
            sum((_dec(item["in_transit"]) for item in items), Decimal(0))
        ),
        "total_received": _dec_text(
            sum((_dec(item["received"]) for item in items), Decimal(0))
        ),
        "total_released": _dec_text(
            sum((_dec(item["released"]) for item in items), Decimal(0))
        ),
        "total_lost": _dec_text(sum((_dec(item["lost"]) for item in items), Decimal(0))),
        "total_cancelled": _dec_text(
            sum((_dec(item["cancelled"]) for item in items), Decimal(0))
        ),
        "note": (
            "调拨守恒：出库量 = 目标实收 + 未签收在途 + 已确认运输损耗 + 直接退回来源；"
            "检验只改变可用状态，未放行数量不进入目标可用；同仓申请拒绝，来源不足阻止占用，"
            "重复签收只入账一次"
        ),
    }
    event_rows = context.session.execute(
        text(
            """
            SELECT e.id, e.move_id, e.kind, e.qty, e.external_key, e.occurred_at
            FROM logi.transfer_event e
            JOIN logi.move m ON m.tenant_id = e.tenant_id AND m.id = e.move_id
            JOIN logi.site o ON o.tenant_id = m.tenant_id AND o.id = m.origin_id
            WHERE e.tenant_id = :tenant AND o.org_id = :org
            ORDER BY e.occurred_at DESC, e.id DESC LIMIT 500
            """
        ),
        {"tenant": str(context.tenant_id), "org": str(context.org_id)},
    ).mappings().all()
    events = [
        {
            "id": str(row["id"]),
            "move_id": str(row["move_id"]),
            "kind": row["kind"],
            "qty": _dec_text(row["qty"]),
            "external_key": row["external_key"],
            "occurred_at": _as_utc(row["occurred_at"]).isoformat(),
        }
        for row in event_rows
    ]
    stock_rows = context.session.execute(
        text(
            """
            SELECT s.id, s.site_id, st.code AS site_code, s.material_id, m.code AS material_code,
                   s.lot, s.bin_code, s.good, s.blocked, s.reserved
            FROM logi.stock s
            JOIN logi.site st ON st.tenant_id = s.tenant_id AND st.id = s.site_id
            JOIN plan.material m ON m.tenant_id = s.tenant_id AND m.id = s.material_id
            WHERE s.tenant_id = :tenant AND st.org_id = :org
            ORDER BY st.code, s.material_id, s.lot
            LIMIT 500
            """
        ),
        {"tenant": str(context.tenant_id), "org": str(context.org_id)},
    ).mappings().all()
    stocks = [
        {
            "id": str(row["id"]),
            "site_id": str(row["site_id"]),
            "site_code": row["site_code"],
            "material_id": str(row["material_id"]),
            "material_code": row["material_code"],
            "lot": row["lot"],
            "bin_code": row["bin_code"],
            "good": _dec_text(row["good"]),
            "blocked": _dec_text(row["blocked"]),
            "reserved": _dec_text(row["reserved"]),
            "free": _dec_text(
                _dec(row["good"]) - _dec(row["blocked"]) - _dec(row["reserved"])
            ),
        }
        for row in stock_rows
    ]
    snapshot_rows = context.session.execute(
        text(
            """
            SELECT id, cutoff FROM gov.snapshot
            WHERE tenant_id = :tenant AND org_id = :org AND state = 'sealed'
            ORDER BY cutoff DESC, id DESC LIMIT 100
            """
        ),
        {"tenant": str(context.tenant_id), "org": str(context.org_id)},
    ).mappings().all()
    snapshots = [
        {"id": str(row["id"]), "cutoff": _as_utc(row["cutoff"]).isoformat()}
        for row in snapshot_rows
    ]
    file_rows = context.session.execute(
        text(
            """
            SELECT id, classification, digest FROM gov.file_ref
            WHERE tenant_id = :tenant AND org_id = :org
            ORDER BY created_at DESC, id DESC LIMIT 200
            """
        ),
        {"tenant": str(context.tenant_id), "org": str(context.org_id)},
    ).mappings().all()
    files = [
        {"id": str(row["id"]), "classification": row["classification"], "digest": row["digest"]}
        for row in file_rows
    ]
    offset = _decode_offset(cursor) if cursor else 0
    response: dict[str, Any] = {
        "items": items[offset : offset + limit],
        "summary": summary,
        "events": events,
        "stocks": stocks,
        "snapshots": snapshots,
        "files": files,
        "trace": context.trace,
        "as_of": now.isoformat(),
        "stale": False,
        "redacted": [],
    }
    if offset + limit < len(items):
        response["next_cursor"] = _encode_offset(offset + limit)
    return response
