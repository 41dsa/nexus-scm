"""采购订单：未交量、催交任务复用、供应商回复与承诺修订核验。"""
from __future__ import annotations

import base64
import contextlib
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Annotated, Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Header, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.core.canonical import digest
from app.core.deps import RequestContext, require_permission
from app.core.errors import DomainError
from app.core.idempotency import execute_idempotent, validate_key
from app.core.jobs import JobResult, create_job, finish_job, start_job
from app.modules.gov.files import is_file_scanned

router = APIRouter(tags=["采购与订单"])
DEFAULT_LIMIT = 30
MAX_LIMIT = 100
QUANT = Decimal("0.000001")

class ExpediteInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: UUID
    expected_version: int = Field(ge=1)
    channel: str = Field(min_length=1, max_length=2000)
    message: str = Field(min_length=1, max_length=2000)

class ReplyInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    lotplan_id: UUID
    rev: int = Field(ge=1)
    qty: str = Field(pattern=r"^(0|[1-9][0-9]{0,15})(\.[0-9]{1,6})?$")
    due_at: datetime
    evidence_id: UUID

def _enc(offset: int) -> str:
    return base64.urlsafe_b64encode(f"offset:{offset}".encode()).decode().rstrip("=")

def _dec_offset(cursor: str) -> int:
    try:
        raw = base64.urlsafe_b64decode((cursor + "=" * (-len(cursor) % 4)).encode()).decode()
        prefix, _, value = raw.partition(":")
        if prefix != "offset":
            raise ValueError
        return max(0, int(value))
    except (ValueError, UnicodeDecodeError) as exc:
        raise DomainError(400, "BAD_INPUT", "游标格式无效", field="cursor") from exc

def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)

def _dec(value: Any) -> Decimal:
    if value is None:
        return Decimal(0)
    return value if isinstance(value, Decimal) else Decimal(str(value))

def _txt(value: Any) -> str:
    number = _dec(value).quantize(QUANT, rounding=ROUND_HALF_UP)
    if number == 0:
        return "0"
    return format(number.normalize(), "f")

def _evidence(context: RequestContext, evidence_id: UUID) -> str:
    row = context.session.execute(
        text("SELECT id, org_id FROM gov.file_ref WHERE tenant_id = :tenant AND id = :id"),
        {"tenant": str(context.tenant_id), "id": str(evidence_id)},
    ).first()
    if row is None or row[1] != context.org_id:
        raise DomainError(422, "RULE_FAILED", "证据文件不存在或无权限", field="evidence_id")
    if not is_file_scanned(context.session, tenant_id=context.tenant_id, file_id=evidence_id):
        raise DomainError(422, "RULE_FAILED", "证据文件尚未通过扫描", field="evidence_id")
    return f"/api/files/{evidence_id}/download"

def _audit(context: RequestContext, *, operation: str, object_key: str, reason: str, digest_value: str) -> None:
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

def _received(context: RequestContext, po_id: UUID) -> Decimal:
    value = context.session.execute(
        text(
            """
            SELECT COALESCE(sum(r.qty), 0) FROM logi.receipt r
            JOIN buy.lotplan lp ON lp.tenant_id = r.tenant_id AND lp.id = r.lotplan_id
            WHERE r.tenant_id = :tenant AND lp.po_id = :po
            """
        ),
        {"tenant": str(context.tenant_id), "po": str(po_id)},
    ).scalar_one()
    return _dec(value)

@router.post("/purchase-lines/expedite", status_code=202)
def expedite(
    payload: ExpediteInput,
    context: Annotated[RequestContext, Depends(require_permission("purchase-lines.expedite"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        channel = payload.channel.strip()
        message = payload.message.strip()
        if not channel or not message:
            raise DomainError(400, "BAD_INPUT", "渠道与催交消息不能为空")
        po = context.session.execute(
            text(
                """
                SELECT po.id, po.row_ver, po.doc_no, po.seq, po.qty, po.cancelled,
                       po.org_id FROM buy.po po
                JOIN buy.source src ON src.tenant_id = po.tenant_id AND src.id = po.source_id
                WHERE po.tenant_id = :tenant AND po.id = :id AND po.org_id = :org
                FOR UPDATE OF po
                """
            ),
            {"tenant": str(context.tenant_id), "id": str(payload.id), "org": str(context.org_id)},
        ).mappings().first()
        if po is None:
            raise DomainError(404, "NOT_VISIBLE", "采购行不存在或不可见", field="id")
        if int(po["row_ver"]) != payload.expected_version:
            raise DomainError(409, "CONFLICT", "采购行版本已变化，请刷新后重试", current_version=int(po["row_ver"]))
        effective = _dec(po["qty"]) - _dec(po["cancelled"])
        if effective <= 0:
            raise DomainError(409, "CONFLICT", "采购行已撤销，不再发催交；历史回复继续保留", field="id")
        if max(Decimal(0), effective - _received(context, payload.id)) <= 0:
            raise DomainError(409, "CONFLICT", "采购行已收齐，无需催交", field="id")
        now = datetime.now(UTC)
        prefix = f"purchase-expedite:{po['id']}:"
        existing = context.session.execute(
            text(
                """
                SELECT id, owner_id, due_at, state, reason FROM risk.task
                WHERE tenant_id = :tenant AND reason LIKE :pattern
                  AND state NOT IN ('done', 'completed', 'closed', 'cancelled')
                ORDER BY created_at DESC LIMIT 1
                """
            ),
            {"tenant": str(context.tenant_id), "pattern": f"{prefix}%"},
        ).mappings().first()
        reused = existing is not None
        if reused:
            task_id = existing["id"]
            task_owner = existing["owner_id"]
            task_due = existing["due_at"]
        else:
            task_id = uuid4()
            task_owner = context.principal.person_id
            task_due = now + timedelta(days=1)
            context.session.execute(
                text(
                    """
                    INSERT INTO risk.task (tenant_id, id, owner_id, due_at, state, reason)
                    VALUES (:tenant, :id, :owner, :due, 'open', :reason)
                    """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "id": str(task_id),
                    "owner": str(task_owner),
                    "due": task_due,
                    "reason": f"{prefix}{message}（渠道 {channel}）",
                },
            )
            with contextlib.suppress(IntegrityError):
                context.session.execute(
                    text(
                        """
                        INSERT INTO risk.notice
                          (tenant_id, id, task_id, recipient_id, channel, stage, dedup, receipt)
                        VALUES (:tenant, :id, :task, :recipient, :channel, 'purchase_expedite', :dedup, 'queued')
                        """
                    ),
                    {
                        "tenant": str(context.tenant_id),
                        "id": str(uuid4()),
                        "task": str(task_id),
                        "recipient": str(task_owner),
                        "channel": channel,
                        "dedup": f"po:{po['id']}:task:{task_id}",
                    },
                )
        job_id, _ = create_job(
            context.session,
            tenant_id=context.tenant_id,
            org_id=context.org_id,
            actor_id=context.principal.person_id,
            job_key=f"purchase-lines.expedite:{po['id']}:{task_id}:{uuid4()}",
            kind="purchase-lines.expedite",
        )
        start_job(context.session, tenant_id=context.tenant_id, job_id=job_id)
        finish_job(
            context.session,
            tenant_id=context.tenant_id,
            job_id=job_id,
            state="succeeded",
            result=JobResult(result_ids=[task_id], progress=100),
        )
        _audit(
            context,
            operation="purchase-lines.expedite",
            object_key=f"po:{po['id']}",
            reason=(
                f"{'复用未结束催交任务' if reused else '创建催交任务'} {task_id}：采购单 {po['doc_no']} "
                f"#{po['seq']}，渠道 {channel}，消息 {message}，责任人 {task_owner}，回复时限 {_utc(task_due).isoformat()}"
                + ("；重复点击未新建任务" if reused else "；已登记站内通知")
            ),
            digest_value=digest("purchase-lines.expedite/v1", payload.id, payload.expected_version, task_id, channel, now.isoformat()),
        )
        return 202, {"job_id": str(job_id), "state": "queued", "trace": context.trace}

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="purchase-lines.expedite",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body

@router.post("/purchase-lines/reply", status_code=201)
def reply(
    payload: ReplyInput,
    context: Annotated[RequestContext, Depends(require_permission("purchase-lines.reply"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        if payload.due_at.tzinfo is None:
            raise DomainError(422, "RULE_FAILED", "承诺交期必须包含时区", field="due_at")
        due_at = payload.due_at.astimezone(UTC)
        qty = Decimal(payload.qty)
        if qty <= 0:
            raise DomainError(422, "RULE_FAILED", "承诺数量必须大于 0", field="qty")
        evidence_url = _evidence(context, payload.evidence_id)
        lotplan = context.session.execute(
            text(
                """
                SELECT lp.id, lp.po_id, lp.seq, po.doc_no, po.seq AS po_seq, po.qty AS po_qty,
                       po.cancelled, po.org_id FROM buy.lotplan lp
                JOIN buy.po po ON po.tenant_id = lp.tenant_id AND po.id = lp.po_id
                WHERE lp.tenant_id = :tenant AND lp.id = :id AND po.org_id = :org
                FOR UPDATE OF po
                """
            ),
            {"tenant": str(context.tenant_id), "id": str(payload.lotplan_id), "org": str(context.org_id)},
        ).mappings().first()
        if lotplan is None:
            raise DomainError(404, "NOT_VISIBLE", "交付分段不存在或不可见", field="lotplan_id")
        if _dec(lotplan["po_qty"]) - _dec(lotplan["cancelled"]) <= 0:
            raise DomainError(409, "CONFLICT", "采购行已撤销，不能登记新回复；历史回复继续保留", field="lotplan_id")
        existing = context.session.execute(
            text(
                """
                SELECT id, row_ver, qty, due_at, evidence FROM buy.promise
                WHERE tenant_id = :tenant AND lotplan_id = :lp AND rev = :rev
                """
            ),
            {"tenant": str(context.tenant_id), "lp": str(payload.lotplan_id), "rev": payload.rev},
        ).mappings().first()
        if existing is not None:
            if _dec(existing["qty"]) == qty and _utc(existing["due_at"]) == due_at and str(existing["evidence"]) == str(payload.evidence_id):
                return 201, {"id": str(existing["id"]), "row_ver": int(existing["row_ver"]), "state": "duplicate", "trace": context.trace}
            raise DomainError(409, "CONFLICT", "同一修订号已存在且内容不一致", field="rev")
        max_rev = int(
            context.session.execute(
                text("SELECT COALESCE(max(rev), 0) FROM buy.promise WHERE tenant_id = :tenant AND lotplan_id = :lp"),
                {"tenant": str(context.tenant_id), "lp": str(payload.lotplan_id)},
            ).scalar_one()
        )
        historic = payload.rev < max_rev
        promise_id = uuid4()
        now = datetime.now(UTC)
        context.session.execute(
            text(
                """
                INSERT INTO buy.promise
                  (tenant_id, id, lotplan_id, rev, qty, due_at, evidence, received_at, verified)
                VALUES (:tenant, :id, :lp, :rev, CAST(:qty AS numeric), :due_at, :evidence, :received, false)
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "id": str(promise_id),
                "lp": str(payload.lotplan_id),
                "rev": payload.rev,
                "qty": str(qty),
                "due_at": due_at,
                "evidence": str(payload.evidence_id),
                "received": now,
            },
        )
        state = "historic" if historic else "pending_verification"
        task_id: UUID | None = None
        if not historic:
            task_id = uuid4()
            context.session.execute(
                text(
                    """
                    INSERT INTO risk.task (tenant_id, id, owner_id, due_at, state, reason)
                    VALUES (:tenant, :id, :owner, :due, 'open', :reason)
                    """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "id": str(task_id),
                    "owner": str(context.principal.person_id),
                    "due": now + timedelta(days=1),
                    "reason": (
                        f"purchase-reply-verify:{lotplan['po_id']}:{payload.lotplan_id}:rev{payload.rev} "
                        f"采购单 {lotplan['doc_no']} 分段 #{lotplan['seq']} 回复数量 {_txt(qty)} "
                        f"交期 {due_at.isoformat()} 待交期核验，证据 {evidence_url}"
                    ),
                },
            )
            with contextlib.suppress(IntegrityError):
                context.session.execute(
                    text(
                        """
                        INSERT INTO risk.notice
                          (tenant_id, id, task_id, recipient_id, channel, stage, dedup, receipt)
                        VALUES (:tenant, :id, :task, :recipient, 'in_app', 'purchase_reply_verify', :dedup, 'queued')
                        """
                    ),
                    {
                        "tenant": str(context.tenant_id),
                        "id": str(uuid4()),
                        "task": str(task_id),
                        "recipient": str(context.principal.person_id),
                        "dedup": f"promise:{promise_id}",
                    },
                )
        _audit(
            context,
            operation="purchase-lines.reply",
            object_key=f"promise:{promise_id}",
            reason=(
                f"登记供应商回复：采购单 {lotplan['doc_no']} 分段 #{lotplan['seq']} 修订 {payload.rev}，"
                f"数量 {_txt(qty)}，承诺交期 {due_at.isoformat()}，证据 {evidence_url}；状态 {state}"
                + (f"，核验任务 {task_id}" if task_id else "（旧修订只补历史，不覆盖最新）")
            ),
            digest_value=digest("purchase-lines.reply/v1", payload.lotplan_id, payload.rev, _txt(qty), due_at.isoformat(), payload.evidence_id, now.isoformat()),
        )
        return 201, {"id": str(promise_id), "row_ver": 1, "state": state, "trace": context.trace}

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="purchase-lines.reply",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body

@router.get("/purchase-lines")
def list_lines(
    context: Annotated[RequestContext, Depends(require_permission("purchase-lines.read"))],
    id: Annotated[UUID | None, Query()] = None,
    job_id: Annotated[UUID | None, Query()] = None,
    snapshot_id: Annotated[UUID | None, Query()] = None,
    cursor: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    from_at: Annotated[datetime | None, Query()] = None,
    to_at: Annotated[datetime | None, Query()] = None,
    doc_no: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    supplier_id: Annotated[UUID | None, Query()] = None,
    material_id: Annotated[UUID | None, Query()] = None,
) -> dict[str, Any]:
    del job_id
    for name, moment in (("from_at", from_at), ("to_at", to_at)):
        if moment is not None and moment.tzinfo is None:
            raise DomainError(400, "BAD_INPUT", f"{name} 必须包含时区", field=name)
    if from_at is not None and to_at is not None and to_at <= from_at:
        raise DomainError(400, "BAD_INPUT", "时间上界必须晚于下界", field="to_at")
    as_of = datetime.now(UTC)
    snap_id: UUID | None = None
    if snapshot_id is not None:
        snap = context.session.execute(
            text("SELECT id, org_id, cutoff, state FROM gov.snapshot WHERE tenant_id = :tenant AND id = :id"),
            {"tenant": str(context.tenant_id), "id": str(snapshot_id)},
        ).mappings().first()
        if snap is None or snap["org_id"] != context.org_id:
            raise DomainError(404, "NOT_VISIBLE", "快照不存在或不可见", field="snapshot_id")
        if snap["state"] != "sealed":
            raise DomainError(422, "RULE_FAILED", "快照未封存，不能用于采购订单", field="snapshot_id")
        as_of = _utc(snap["cutoff"])
        snap_id = snap["id"]
    rows = context.session.execute(
        text(
            """
            SELECT po.id, po.row_ver, po.doc_no, po.seq, po.qty, po.cancelled, po.uom,
                   po.due_at, po.org_id, src.supplier_id, sp.name AS supplier_name,
                   src.material_id, m.code AS material_code,
                   COALESCE((SELECT sum(r.qty) FROM logi.receipt r
                     JOIN buy.lotplan lp ON lp.tenant_id = r.tenant_id AND lp.id = r.lotplan_id
                     WHERE r.tenant_id = po.tenant_id AND lp.po_id = po.id), 0) AS received_qty
            FROM buy.po po
            JOIN buy.source src ON src.tenant_id = po.tenant_id AND src.id = po.source_id
            JOIN buy.supplier sp ON sp.tenant_id = src.tenant_id AND sp.id = src.supplier_id
            JOIN plan.material m ON m.tenant_id = src.tenant_id AND m.id = src.material_id
            WHERE po.tenant_id = :tenant AND po.org_id = :org
              AND (CAST(:id AS uuid) IS NULL OR po.id = CAST(:id AS uuid))
              AND (CAST(:doc_no AS text) IS NULL OR po.doc_no ILIKE CAST(:doc_no AS text))
              AND (CAST(:supplier AS uuid) IS NULL OR src.supplier_id = CAST(:supplier AS uuid))
              AND (CAST(:material AS uuid) IS NULL OR src.material_id = CAST(:material AS uuid))
              AND (CAST(:from_at AS timestamptz) IS NULL OR po.due_at >= CAST(:from_at AS timestamptz))
              AND (CAST(:to_at AS timestamptz) IS NULL OR po.due_at <= CAST(:to_at AS timestamptz))
            ORDER BY po.due_at, po.doc_no, po.seq, po.id
            """
        ),
        {
            "tenant": str(context.tenant_id),
            "org": str(context.org_id),
            "id": str(id) if id else None,
            "doc_no": f"%{doc_no.strip()}%" if doc_no else None,
            "supplier": str(supplier_id) if supplier_id else None,
            "material": str(material_id) if material_id else None,
            "from_at": _utc(from_at) if from_at else None,
            "to_at": _utc(to_at) if to_at else None,
        },
    ).mappings().all()
    po_ids = [str(row["id"]) for row in rows]
    lp_rows = context.session.execute(
        text(
            """
            SELECT lp.id, lp.po_id, lp.seq, lp.qty, lp.from_at, lp.end_at, po.doc_no, po.seq AS po_seq
            FROM buy.lotplan lp JOIN buy.po po ON po.tenant_id = lp.tenant_id AND po.id = lp.po_id
            WHERE lp.tenant_id = :tenant AND lp.po_id = ANY(CAST(:ids AS uuid[]))
            ORDER BY po.doc_no, po.seq, lp.seq, lp.id
            """
        ),
        {"tenant": str(context.tenant_id), "ids": po_ids},
    ).mappings().all()
    promise_rows = context.session.execute(
        text(
            """
            SELECT p.id, p.lotplan_id, p.rev, p.qty, p.due_at, p.evidence, p.received_at,
                   p.verified, lp.po_id, po.doc_no
            FROM buy.promise p
            JOIN buy.lotplan lp ON lp.tenant_id = p.tenant_id AND lp.id = p.lotplan_id
            JOIN buy.po po ON po.tenant_id = lp.tenant_id AND po.id = lp.po_id
            WHERE p.tenant_id = :tenant AND lp.po_id = ANY(CAST(:ids AS uuid[]))
            ORDER BY p.received_at DESC, p.rev DESC, p.id
            """
        ),
        {"tenant": str(context.tenant_id), "ids": po_ids},
    ).mappings().all()
    by_lp: dict[str, list[dict[str, Any]]] = {}
    for promise in promise_rows:
        by_lp.setdefault(str(promise["lotplan_id"]), []).append(dict(promise))
    lotplans: list[dict[str, Any]] = []
    latest_by_po: dict[str, list[dict[str, Any]]] = {}
    for row in lp_rows:
        history = by_lp.get(str(row["id"]), [])
        latest = max(history, key=lambda item: int(item["rev"])) if history else None
        item: dict[str, Any] = {
            "id": str(row["id"]),
            "po_id": str(row["po_id"]),
            "doc_no": row["doc_no"],
            "po_seq": int(row["po_seq"]),
            "seq": int(row["seq"]),
            "qty": _txt(row["qty"]),
            "from_at": _utc(row["from_at"]).isoformat(),
            "end_at": _utc(row["end_at"]).isoformat(),
            "revision_count": len(history),
        }
        if latest is not None:
            item["latest_rev"] = int(latest["rev"])
            item["latest_qty"] = _txt(latest["qty"])
            item["latest_due_at"] = _utc(latest["due_at"]).isoformat()
            item["latest_verified"] = bool(latest["verified"])
            try:
                UUID(str(latest["evidence"]))
                item["latest_evidence_id"] = str(latest["evidence"])
            except ValueError:
                pass
            latest_by_po.setdefault(str(row["po_id"]), []).append(latest)
        lotplans.append(item)
    task_rows = context.session.execute(
        text(
            """
            SELECT id, owner_id, due_at, state, reason FROM risk.task
            WHERE tenant_id = :tenant AND (reason LIKE 'purchase-expedite:%' OR reason LIKE 'purchase-reply-verify:%')
            ORDER BY created_at DESC, id DESC LIMIT 1000
            """
        ),
        {"tenant": str(context.tenant_id)},
    ).mappings().all()
    doc_by_po = {str(row["id"]): row["doc_no"] for row in rows}
    tasks: list[dict[str, Any]] = []
    for row in task_rows:
        parts = str(row["reason"] or "").split(":", 3)
        po_id = parts[1] if len(parts) > 1 else ""
        if po_id not in doc_by_po:
            continue
        tasks.append(
            {
                "id": str(row["id"]),
                "po_id": po_id,
                "doc_no": doc_by_po[po_id],
                "owner_id": str(row["owner_id"]) if row["owner_id"] is not None else "",
                "due_at": _utc(row["due_at"]).isoformat(),
                "state": row["state"],
                "reason": row["reason"],
                "kind": "expedite" if parts[0] == "purchase-expedite" else "reply_verify",
            }
        )
    active_expedite: dict[str, str] = {}
    for task in tasks:
        if task["kind"] == "expedite" and task["state"] not in {"done", "completed", "closed", "cancelled"}:
            active_expedite.setdefault(task["po_id"], task["id"])
    notice_rows = context.session.execute(
        text(
            """
            SELECT id, task_id, recipient_id, channel, stage, dedup, receipt, read_at
            FROM risk.notice WHERE tenant_id = :tenant AND task_id = ANY(CAST(:ids AS uuid[]))
            ORDER BY created_at DESC, id DESC
            """
        ),
        {"tenant": str(context.tenant_id), "ids": [task["id"] for task in tasks]},
    ).mappings().all()
    notices: list[dict[str, Any]] = []
    for row in notice_rows:
        item = {
            "id": str(row["id"]),
            "recipient_id": str(row["recipient_id"]),
            "channel": row["channel"],
            "stage": row["stage"],
            "dedup": row["dedup"],
        }
        if row["task_id"] is not None:
            item["task_id"] = str(row["task_id"])
        if row["receipt"]:
            item["receipt"] = row["receipt"]
        if row["read_at"] is not None:
            item["read_at"] = _utc(row["read_at"]).isoformat()
        notices.append(item)
    items: list[dict[str, Any]] = []
    for row in rows:
        qty, cancelled, received = _dec(row["qty"]), _dec(row["cancelled"]), _dec(row["received_qty"])
        effective = qty - cancelled
        open_qty = max(Decimal(0), effective - received)
        state = (
            "cancelled" if effective <= 0 else "closed" if open_qty <= 0 else "partial" if received > 0 else "open"
        )
        po_id_str = str(row["id"])
        latest_promises = latest_by_po.get(po_id_str, [])
        pending = any(not bool(latest["verified"]) for latest in latest_promises)
        item: dict[str, Any] = {
            "id": po_id_str,
            "row_ver": int(row["row_ver"]),
            "doc_no": row["doc_no"],
            "seq": int(row["seq"]),
            "qty": _txt(qty),
            "open_qty": _txt(open_qty),
            "uom": row["uom"],
            "due_at": _utc(row["due_at"]).isoformat(),
            "state": state,
            "org_id": str(row["org_id"]),
            "supplier_id": str(row["supplier_id"]),
            "supplier_name": row["supplier_name"],
            "material_id": str(row["material_id"]),
            "material_code": row["material_code"],
            "received_qty": _txt(received),
            "cancelled_qty": _txt(cancelled),
            "latest_rev": max((int(latest["rev"]) for latest in latest_promises), default=0),
            "pending_verification": pending,
        }
        if latest_promises:
            item["latest_promise_qty"] = _txt(sum((_dec(latest["qty"]) for latest in latest_promises), Decimal(0)))
            item["latest_promised_at"] = max(_utc(latest["due_at"]).isoformat() for latest in latest_promises)
        if po_id_str in active_expedite:
            item["expedite_task_id"] = active_expedite[po_id_str]
        item["digest"] = digest("purchase-line-row/v1", item)
        items.append(item)
    replies: list[dict[str, Any]] = []
    for promise in promise_rows:
        history = by_lp[str(promise["lotplan_id"])]
        max_rev = max(int(item["rev"]) for item in history)
        state = (
            "verified" if promise["verified"] else "pending_verification" if int(promise["rev"]) == max_rev else "historic"
        )
        reply_item: dict[str, Any] = {
            "id": str(promise["id"]),
            "po_id": str(promise["po_id"]),
            "doc_no": promise["doc_no"],
            "lotplan_id": str(promise["lotplan_id"]),
            "rev": int(promise["rev"]),
            "qty": _txt(promise["qty"]),
            "due_at": _utc(promise["due_at"]).isoformat(),
            "received_at": _utc(promise["received_at"]).isoformat(),
            "verified": bool(promise["verified"]),
            "state": state,
        }
        try:
            UUID(str(promise["evidence"]))
            reply_item["evidence_id"] = str(promise["evidence"])
        except ValueError:
            pass
        replies.append(reply_item)
    summary = {
        "total_lines": len(items),
        "open_lines": sum(1 for item in items if item["state"] != "cancelled"),
        "cancelled_lines": sum(1 for item in items if item["state"] == "cancelled"),
        "total_open_qty": _txt(sum((_dec(item["open_qty"]) for item in items), Decimal(0))),
        "pending_verification": sum(1 for item in items if item["pending_verification"]),
        "open_expedite_tasks": len(active_expedite),
        "note": (
            "未交量=采购量-有效取消量-已收量；已撤销行不再发催交并保留历史回复；"
            "重复催交复用未结束任务；供应商回复保存证据，最新修订发起交期核验，旧修订只补历史"
        ),
    }
    file_rows = context.session.execute(
        text(
            """
            SELECT id, classification, digest FROM gov.file_ref
            WHERE tenant_id = :tenant AND org_id = :org ORDER BY created_at DESC, id DESC LIMIT 200
            """
        ),
        {"tenant": str(context.tenant_id), "org": str(context.org_id)},
    ).mappings().all()
    offset = _dec_offset(cursor) if cursor else 0
    response: dict[str, Any] = {
        "items": items[offset : offset + limit],
        "summary": summary,
        "lotplans": lotplans,
        "replies": replies,
        "tasks": tasks,
        "notices": notices,
        "files": [{"id": str(row["id"]), "classification": row["classification"], "digest": row["digest"]} for row in file_rows],
        "trace": context.trace,
        "as_of": as_of.isoformat(),
        "stale": False,
        "redacted": [],
    }
    if snap_id is not None:
        response["snapshot_id"] = str(snap_id)
    if offset + limit < len(items):
        response["next_cursor"] = _enc(offset + limit)
    return response
