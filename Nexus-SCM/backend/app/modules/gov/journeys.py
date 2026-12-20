"""物流运输 / 运输详情：时间线重建、ETA 修订历史、签收冻结与到货对账、承运人核验任务。

口径：
- GET /journeys 每条运段返回按实际发生时间（occurred_at）排序的运输时间线；
  最新定位同样按发生时间选择，晚到的旧位置只补历史，不回退已签收状态；
- 保留原计划 planned_at、前次预测 previous_eta 与全部 ETA 修订历史 eta_history
  （每次修订记录 eta、previous_eta、recorded_at 与来源 source）；
- 实际签收（actual_at <= 快照截点）后 prediction_frozen=true，停止预测刷新并展示
  到货对账状态 reconcile_state 与到货对账任务；
- POST /journeys/contact 校验运段可见性、版本与幂等，创建带运单号的承运人核验任务
  （risk.task）与通知记录（risk.notice）；系统只登记核验任务与站内通知，不自动向
  外部承运人发送真实业务指令。
"""

from __future__ import annotations

import base64
from datetime import UTC, datetime, timedelta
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

router = APIRouter(tags=["物流运输"])
DEFAULT_LIMIT = 30
MAX_LIMIT = 100


class JourneyContactInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    expected_version: int = Field(ge=1)
    channel: str = Field(min_length=1, max_length=2000)
    message: str = Field(min_length=1, max_length=2000)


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
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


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
            raise DomainError(422, "RULE_FAILED", "快照未封存，不能用于运输详情", field="snapshot_id")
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


@router.get("/journeys")
def list_journeys(
    context: Annotated[RequestContext, Depends(require_permission("journeys.read"))],
    id: Annotated[UUID | None, Query()] = None,
    job_id: Annotated[UUID | None, Query()] = None,
    snapshot_id: Annotated[UUID | None, Query()] = None,
    cursor: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    from_at: Annotated[datetime | None, Query()] = None,
    to_at: Annotated[datetime | None, Query()] = None,
    shipment_id: Annotated[UUID | None, Query()] = None,
    leg_id: Annotated[UUID | None, Query()] = None,
) -> dict[str, Any]:
    del job_id
    for name, moment in (("from_at", from_at), ("to_at", to_at)):
        if moment is not None and moment.tzinfo is None:
            raise DomainError(400, "BAD_INPUT", f"{name} 必须包含时区", field=name)
    if from_at is not None and to_at is not None and to_at <= from_at:
        raise DomainError(400, "BAD_INPUT", "时间上界必须晚于下界", field="to_at")
    snapshot = _resolve_snapshot(context, snapshot_id)
    as_of = _as_utc(snapshot["cutoff"]) if snapshot is not None else datetime.now(UTC)

    clauses = ["l.tenant_id = :tenant", "os.org_id = :org", "ts.org_id = :org"]
    params: dict[str, Any] = {"tenant": str(context.tenant_id), "org": str(context.org_id)}
    if id is not None:
        clauses.append("(l.id = :id OR l.shipment_id = :id)")
        params["id"] = str(id)
    if shipment_id is not None:
        clauses.append("l.shipment_id = :shipment_id")
        params["shipment_id"] = str(shipment_id)
    if leg_id is not None:
        clauses.append("l.id = :leg_id")
        params["leg_id"] = str(leg_id)
    if from_at is not None:
        start = _as_utc(from_at)
        if to_at is not None:
            clauses.append("l.planned_at <= :window_end")
            params["window_end"] = _as_utc(to_at)
        clauses.append("(l.actual_at IS NULL OR l.actual_at >= :window_start)")
        clauses.append(
            "(l.actual_at IS NOT NULL OR l.planned_at >= :window_start "
            "OR l.eta IS NULL OR l.eta >= :window_start)"
        )
        params["window_start"] = start
    elif to_at is not None:
        clauses.append("l.planned_at <= :window_end")
        params["window_end"] = _as_utc(to_at)

    rows = (
        context.session.execute(
            text(
                """
                SELECT l.id AS leg_id, l.row_ver, l.shipment_id, l.seq AS leg_seq,
                       l.planned_at, l.eta, l.actual_at, l.eta_history,
                       l.reconcile_state, l.reconcile_requested_at,
                       s.ref_no AS shipment_ref_no, s.mode, s.carrier,
                       os.id AS origin_id, os.code AS origin_code, os.zone AS origin_zone,
                       ts.id AS target_id, ts.code AS target_code, ts.zone AS target_zone
                FROM logi.leg l
                JOIN logi.shipment s ON s.tenant_id = l.tenant_id AND s.id = l.shipment_id
                JOIN logi.site os ON os.tenant_id = l.tenant_id AND os.id = l.origin_id
                JOIN logi.site ts ON ts.tenant_id = l.tenant_id AND ts.id = l.target_id
                WHERE """
                + " AND ".join(clauses)
                + " ORDER BY s.ref_no, l.seq, l.id"
            ),
            params,
        )
        .mappings()
        .all()
    )
    if id is not None and not rows:
        raise DomainError(404, "NOT_VISIBLE", "运输运段不存在或不可见", field="id")

    leg_ids = [row["leg_id"] for row in rows]
    timeline_by_leg: dict[UUID, list[dict[str, Any]]] = {}
    tasks_by_leg: dict[UUID, list[dict[str, Any]]] = {}
    notices_by_task: dict[UUID, list[dict[str, Any]]] = {}
    if leg_ids:
        milestone_rows = (
            context.session.execute(
                text(
                    """
                    SELECT id, leg_id, seq, location, occurred_at, received_at, zone
                    FROM logi.milestone
                    WHERE tenant_id = :tenant AND leg_id = ANY(CAST(:ids AS uuid[]))
                      AND occurred_at <= :as_of
                    ORDER BY leg_id, occurred_at, seq, id
                    """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "ids": [str(leg_id) for leg_id in leg_ids],
                    "as_of": as_of,
                },
            )
            .mappings()
            .all()
        )
        for milestone in milestone_rows:
            timeline_by_leg.setdefault(milestone["leg_id"], []).append(
                {
                    "id": str(milestone["id"]),
                    "seq": int(milestone["seq"]),
                    "location": milestone["location"],
                    "occurred_at": _as_utc(milestone["occurred_at"]).isoformat(),
                    "received_at": _as_utc(milestone["received_at"]).isoformat(),
                    "zone": milestone["zone"],
                }
            )
        leg_prefixes = {str(leg_id): f"journey:{leg_id}:" for leg_id in leg_ids}
        task_rows = (
            context.session.execute(
                text(
                    """
                    SELECT id, owner_id, due_at, state, reason, created_at
                    FROM risk.task
                    WHERE tenant_id = :tenant AND reason LIKE 'journey:%'
                    ORDER BY created_at, id
                    """
                ),
                {"tenant": str(context.tenant_id)},
            )
            .mappings()
            .all()
        )
        for task in task_rows:
            reason = task["reason"] or ""
            for leg_key, prefix in leg_prefixes.items():
                if reason.startswith(prefix):
                    kind = "reconcile" if ":reconcile " in reason else "contact"
                    entry: dict[str, Any] = {
                        "id": str(task["id"]),
                        "kind": kind,
                        "state": task["state"],
                        "due_at": _as_utc(task["due_at"]).isoformat(),
                        "reason": reason,
                        "created_at": _as_utc(task["created_at"]).isoformat(),
                    }
                    if task["owner_id"] is not None:
                        entry["owner_id"] = str(task["owner_id"])
                    tasks_by_leg.setdefault(UUID(leg_key), []).append(entry)
                    break
        task_ids = [task["id"] for tasks in tasks_by_leg.values() for task in tasks]
        if task_ids:
            notice_rows = (
                context.session.execute(
                    text(
                        """
                        SELECT id, task_id, channel, stage, dedup, receipt, read_at, created_at
                        FROM risk.notice
                        WHERE tenant_id = :tenant AND task_id = ANY(CAST(:tasks AS uuid[]))
                        ORDER BY created_at, id
                        """
                    ),
                    {"tenant": str(context.tenant_id), "tasks": [str(t) for t in task_ids]},
                )
                .mappings()
                .all()
            )
            for notice in notice_rows:
                if notice["task_id"] is None:
                    continue
                entry = {
                    "id": str(notice["id"]),
                    "task_id": str(notice["task_id"]),
                    "channel": notice["channel"],
                    "stage": notice["stage"],
                    "dedup": notice["dedup"],
                    "created_at": _as_utc(notice["created_at"]).isoformat(),
                }
                if notice["receipt"]:
                    entry["receipt"] = notice["receipt"]
                if notice["read_at"] is not None:
                    entry["read_at"] = _as_utc(notice["read_at"]).isoformat()
                notices_by_task.setdefault(notice["task_id"], []).append(entry)

    computed: list[dict[str, Any]] = []
    for row in rows:
        leg_id = row["leg_id"]
        timeline = timeline_by_leg.get(leg_id, [])
        latest = timeline[-1] if timeline else None
        planned_at = _as_utc(row["planned_at"])
        actual_raw = _as_utc(row["actual_at"]) if row["actual_at"] is not None else None
        signed = actual_raw is not None and actual_raw <= as_of
        eta: str | None = _as_utc(row["eta"]).isoformat() if row["eta"] is not None else None
        raw_eta_history = row["eta_history"] or []
        parsed_history: list[dict[str, Any]] = []
        if isinstance(raw_eta_history, list):
            for revision in raw_eta_history:
                if not isinstance(revision, dict):
                    continue
                recorded_raw = revision.get("recorded_at")
                recorded_dt: datetime | None = None
                if isinstance(recorded_raw, str):
                    try:
                        recorded_dt = _as_utc(datetime.fromisoformat(recorded_raw))
                    except ValueError:
                        recorded_dt = None
                entry: dict[str, Any] = {
                    "eta": revision.get("eta"),
                    "recorded_at": recorded_raw,
                    "source": revision.get("source") or "unknown",
                    "_recorded_dt": recorded_dt,
                }
                if revision.get("previous_eta") is not None:
                    entry["previous_eta"] = revision["previous_eta"]
                parsed_history.append(entry)
        visible_history = [
            entry
            for entry in parsed_history
            if entry["_recorded_dt"] is None or entry["_recorded_dt"] <= as_of
        ]
        eta_history = [
            {key: value for key, value in entry.items() if key != "_recorded_dt"}
            for entry in visible_history
        ]
        previous_eta: str | None = None
        if visible_history:
            latest_revision = visible_history[-1]
            eta = latest_revision.get("eta") or eta
            previous_eta = latest_revision.get("previous_eta")
            if previous_eta is None and len(visible_history) >= 2:
                previous_eta = visible_history[-2].get("eta")
        elif parsed_history:
            # 快照早于全部 ETA 修订：回到首次修订前的原预计到达时间，不泄露未来更新。
            initial_eta = parsed_history[0].get("previous_eta")
            if initial_eta is not None:
                eta = initial_eta
        eta_updated_at_value = (
            visible_history[-1].get("recorded_at") if visible_history else None
        )
        eta_source_value = (
            visible_history[-1].get("source") if visible_history else None
        )
        location = latest["location"] if latest is not None else row["origin_code"]
        occurred_at = latest["occurred_at"] if latest is not None else planned_at.isoformat()
        leg_tasks = tasks_by_leg.get(leg_id, [])
        leg_notices: list[dict[str, Any]] = []
        for task in leg_tasks:
            leg_notices.extend(notices_by_task.get(UUID(task["id"]), []))

        item: dict[str, Any] = {
            "id": str(leg_id),
            "row_ver": int(row["row_ver"]),
            "leg_id": str(leg_id),
            "shipment_id": str(row["shipment_id"]),
            "shipment_ref_no": row["shipment_ref_no"],
            "mode": row["mode"],
            "carrier": row["carrier"],
            "seq": int(row["leg_seq"]),
            "location": location,
            "occurred_at": occurred_at,
            "planned_at": planned_at.isoformat(),
            "origin_id": str(row["origin_id"]),
            "origin_code": row["origin_code"],
            "origin_zone": row["origin_zone"],
            "target_id": str(row["target_id"]),
            "target_code": row["target_code"],
            "target_zone": row["target_zone"],
            "has_milestones": latest is not None,
            "arrival_state": "signed" if signed else "in_transit",
            "prediction_frozen": signed,
            "reconciliation_state": row["reconcile_state"],
            "eta_history": eta_history,
            "eta_updated_count": len(eta_history),
            "timeline": timeline,
            "contact_tasks": leg_tasks,
            "notices": leg_notices,
            "digest": "",
        }
        if eta is not None:
            item["eta"] = eta
        if previous_eta is not None:
            item["previous_eta"] = previous_eta
        if eta_source_value is not None:
            item["eta_update_source"] = eta_source_value
        if eta_updated_at_value is not None:
            item["eta_updated_at"] = eta_updated_at_value
        if actual_raw is not None and signed:
            item["actual_at"] = actual_raw.isoformat()
        if row["reconcile_requested_at"] is not None:
            item["reconcile_requested_at"] = _as_utc(
                row["reconcile_requested_at"]
            ).isoformat()
        digest_payload = {key: value for key, value in item.items() if key != "digest"}
        item["digest"] = digest("journey-row/v1", digest_payload)
        computed.append(item)

    summary = {
        "journey_count": len(computed),
        "signed_count": sum(1 for item in computed if item["arrival_state"] == "signed"),
        "in_transit_count": sum(
            1 for item in computed if item["arrival_state"] == "in_transit"
        ),
        "eta_updated_count": sum(1 for item in computed if item["eta_updated_count"] > 0),
        "reconcile_pending_count": sum(
            1 for item in computed if item["reconciliation_state"] == "pending"
        ),
        "contact_task_count": sum(
            1
            for item in computed
            for task in item["contact_tasks"]
            if task["kind"] == "contact"
        ),
    }

    visible_shipments: dict[str, dict[str, Any]] = {}
    for item in computed:
        visible_shipments.setdefault(
            item["shipment_id"],
            {
                "id": item["shipment_id"],
                "ref_no": item["shipment_ref_no"],
                "mode": item["mode"],
                "carrier": item["carrier"],
            },
        )
    shipments_brief = sorted(visible_shipments.values(), key=lambda entry: entry["ref_no"])

    offset = _decode_offset(cursor) if cursor else 0
    page_items = computed[offset : offset + limit]
    response: dict[str, Any] = {
        "items": page_items,
        "summary": summary,
        "shipments": shipments_brief,
        "trace": context.trace,
        "as_of": as_of.isoformat(),
        "stale": False,
        "redacted": [],
    }
    if snapshot is not None:
        response["snapshot_id"] = str(snapshot["id"])
    if offset + limit < len(computed):
        response["next_cursor"] = _encode_offset(offset + limit)
    return response


@router.post("/journeys/contact", status_code=202)
def contact_carrier(
    payload: JourneyContactInput,
    context: Annotated[RequestContext, Depends(require_permission("journeys.contact"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        leg = (
            context.session.execute(
                text(
                    """
                    SELECT l.id, l.row_ver, l.seq AS leg_seq, s.id AS shipment_id,
                           s.ref_no AS shipment_ref_no, s.carrier
                    FROM logi.leg l
                    JOIN logi.shipment s ON s.tenant_id = l.tenant_id AND s.id = l.shipment_id
                    JOIN logi.site os ON os.tenant_id = l.tenant_id AND os.id = l.origin_id
                    JOIN logi.site ts ON ts.tenant_id = l.tenant_id AND ts.id = l.target_id
                    WHERE l.tenant_id = :tenant AND l.id = :id
                      AND os.org_id = :org AND ts.org_id = :org
                    FOR UPDATE OF l
                    """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "id": str(payload.id),
                    "org": str(context.org_id),
                },
            )
            .mappings()
            .first()
        )
        if leg is None:
            raise DomainError(404, "NOT_VISIBLE", "运输运段不存在或不可见", field="id")
        if int(leg["row_ver"]) != payload.expected_version:
            raise DomainError(
                409,
                "CONFLICT",
                f"运段版本已变化（当前 v{int(leg['row_ver'])}），不能静默覆盖",
                field="expected_version",
            )
        now = datetime.now(UTC)
        task_id = uuid4()
        reason = (
            f"journey:{leg['id']}:contact 联系承运人核验：运单 {leg['shipment_ref_no']} "
            f"第{leg['leg_seq']}段（{leg['carrier']}），渠道 {payload.channel}：{payload.message}"
        )
        context.session.execute(
            text(
                """
                INSERT INTO risk.task
                  (tenant_id, id, owner_id, due_at, state, reason)
                VALUES (:tenant, :id, :owner, :due_at, 'open', :reason)
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "id": str(task_id),
                "owner": str(context.principal.person_id),
                "due_at": now + timedelta(days=1),
                "reason": reason,
            },
        )
        notice_id = uuid4()
        context.session.execute(
            text(
                """
                INSERT INTO risk.notice
                  (tenant_id, id, task_id, recipient_id, channel, stage, dedup)
                VALUES (:tenant, :id, :task, :recipient, :channel, 'carrier_contact', :dedup)
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "id": str(notice_id),
                "task": str(task_id),
                "recipient": str(context.principal.person_id),
                "channel": payload.channel,
                "dedup": f"carrier-contact:{task_id}",
            },
        )
        job_id, _ = create_job(
            context.session,
            tenant_id=context.tenant_id,
            org_id=context.org_id,
            actor_id=context.principal.person_id,
            job_key=f"journeys.contact:{task_id}",
            kind="journeys.contact",
        )
        start_job(context.session, tenant_id=context.tenant_id, job_id=job_id)
        finish_job(
            context.session,
            tenant_id=context.tenant_id,
            job_id=job_id,
            state="succeeded",
            result=JobResult(result_ids=[task_id], progress=100),
        )
        _audit_allow(
            context,
            operation="journeys.contact",
            object_key=f"leg:{leg['id']}",
            reason=(
                f"创建承运人核验任务 {task_id}：运单 {leg['shipment_ref_no']} 第{leg['leg_seq']}段，"
                f"渠道 {payload.channel}，{payload.message}"
            ),
            digest_value=digest(
                "journeys.contact",
                leg["id"],
                payload.expected_version,
                payload.channel,
                payload.message,
                task_id,
            ),
        )
        return 202, {"job_id": str(job_id), "state": "queued", "trace": context.trace}

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="journeys.contact",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body
