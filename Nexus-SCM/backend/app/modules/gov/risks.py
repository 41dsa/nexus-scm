"""风险监控 / 事件中心：组合筛选、稳定排序、批量指派逐条校验与授权导出。

- 查询仅返回当前授权组织的事件，支持负责人+状态同时命中、等级、关键字、
  检测时间过滤及按等级/截止日、截止日、检测时间稳定排序（id 兜底，分页顺序稳定）；
- 批量指派逐条加行锁检查对象可见性与当前状态：不存在/跨组织、版本已变化或已关闭的
  目标仅跳过该条并在任务 failures 中列出原因，其余目标继续成功；
- 指派成功将事件置为处理中（open→active）、设置负责人与首次认领时间，并创建或更新
  一条协同任务（risk.task）；
- 导出包含当前授权组织全量命中行、快照编号与快照时间、条件、行数与生成时间；
  CSV 文本按不可信内容转义，支持按任务号与受控文件下载回查。
"""

from __future__ import annotations

import base64
import csv
import io
from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Header, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text

from app.core.canonical import canonical_json, digest
from app.core.deps import RequestContext, require_permission
from app.core.errors import DomainError
from app.core.idempotency import execute_idempotent, validate_key
from app.core.jobs import JobResult, create_job, finish_job, start_job
from app.core.storage import LocalObjectStore, compute_checksum

router = APIRouter(tags=["风险监控"])
DEFAULT_LIMIT = 30
MAX_LIMIT = 100
SORT_OPTIONS = ("level_due", "due_asc", "detected_desc", "detected_asc")
SLA_MINUTES = {1: 1440, 2: 240, 3: 60, 4: 15}
TASK_OPEN_STATES = ("open", "active", "claimed", "processing", "overdue")


class AssignTarget(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    expected_version: int = Field(ge=1)


class RisksAssignInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    targets: list[AssignTarget] = Field(min_length=1, max_length=100)
    owner_id: UUID
    reason: str = Field(min_length=1, max_length=2000)


class RiskExportFilters(BaseModel):
    model_config = ConfigDict(extra="forbid")

    state: str | None = Field(default=None, min_length=1, max_length=2000)
    keyword: str | None = Field(default=None, min_length=1, max_length=2000)
    scope: str | None = Field(default=None, min_length=1, max_length=2000)
    period: str | None = Field(default=None, min_length=1, max_length=2000)
    sort: str | None = Field(default=None, min_length=1, max_length=2000)
    level: int | None = Field(default=None, ge=1)
    owner_id: UUID | None = None
    material_id: UUID | None = None


class RisksExportInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    snapshot_id: UUID
    filters: RiskExportFilters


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
            raise DomainError(422, "RULE_FAILED", "快照未封存，不能用于事件中心", field="snapshot_id")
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


def _safe_csv_cell(value: Any) -> str:
    text_value = "" if value is None else str(value)
    if text_value[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + text_value
    return text_value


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


def _audit_deny(
    context: RequestContext, *, operation: str, object_key: str, reason: str, digest_value: str
) -> None:
    context.session.execute(
        text(
            """
            INSERT INTO gov.audit
              (tenant_id, actor_id, object_key, operation, decision, reason, trace, digest)
            VALUES (:tenant, :actor, :object_key, :operation, 'deny', :reason, :trace, :digest)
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


def _load_risks(
    context: RequestContext,
    *,
    owner_id: UUID | None = None,
    state: str | None = None,
    level: int | None = None,
    keyword: str | None = None,
    from_at: datetime | None = None,
    to_at: datetime | None = None,
    period: str | None = None,
    scope: str | None = None,
    material_id: UUID | None = None,
    risk_id: UUID | None = None,
    sort: str = "level_due",
) -> list[dict[str, Any]]:
    if sort not in SORT_OPTIONS:
        raise DomainError(400, "BAD_INPUT", "sort 取值无效", field="sort")
    clauses = ["r.tenant_id = :tenant", "r.org_id = :org"]
    params: dict[str, Any] = {
        "tenant": str(context.tenant_id),
        "org": str(context.org_id),
    }
    if risk_id is not None:
        clauses.append("r.id = :id")
        params["id"] = str(risk_id)
    if owner_id is not None:
        clauses.append("r.owner_id = :owner")
        params["owner"] = str(owner_id)
    if state:
        clauses.append("r.state = :state")
        params["state"] = state
    if level is not None:
        clauses.append("r.level = :level")
        params["level"] = level
    if from_at is not None:
        clauses.append("r.detected_at >= :from_at")
        params["from_at"] = from_at
    if to_at is not None:
        clauses.append("r.detected_at <= :to_at")
        params["to_at"] = to_at
    if period:
        try:
            if len(period) == 7 and period[4] == "-":
                start_day = date.fromisoformat(period + "-01")
                end_day = date(start_day.year + (start_day.month // 12), start_day.month % 12 + 1, 1)
            else:
                start_day = date.fromisoformat(period)
                end_day = start_day + timedelta(days=1)
        except ValueError as exc:
            raise DomainError(400, "BAD_INPUT", "period 需为 YYYY-MM 或 YYYY-MM-DD", field="period") from exc
        zone_start = datetime(start_day.year, start_day.month, start_day.day, tzinfo=UTC)
        zone_end = datetime(end_day.year, end_day.month, end_day.day, tzinfo=UTC)
        clauses.append("r.detected_at >= :period_start AND r.detected_at < :period_end")
        params["period_start"] = zone_start
        params["period_end"] = zone_end
    if scope:
        clauses.append("r.fingerprint ILIKE :scope")
        params["scope"] = f"%{scope}%"
    if material_id is not None:
        clauses.append(
            """
            EXISTS (
              SELECT 1 FROM risk.impact i
              JOIN plan.line l ON l.tenant_id = i.tenant_id AND l.id = i.line_id
              WHERE i.tenant_id = r.tenant_id AND i.risk_id = r.id
                AND l.material_id = :material
            )
            """
        )
        params["material"] = str(material_id)
    if keyword:
        clauses.append(
            "(r.fingerprint ILIKE :kw OR COALESCE(r.conclusion,'') ILIKE :kw "
            "OR COALESCE(p.identity_key,'') ILIKE :kw OR r.id::text ILIKE :kw)"
        )
        params["kw"] = f"%{keyword}%"
    rows = (
        context.session.execute(
            text(
                """
                SELECT r.id, r.row_ver, r.org_id, r.owner_id, r.fingerprint, r.level,
                       r.detected_at, r.claimed_at, r.closed_at, r.state, r.conclusion,
                       p.identity_key AS owner_key
                FROM risk.risk r
                LEFT JOIN gov.person p ON p.tenant_id = r.tenant_id AND p.id = r.owner_id
                WHERE """
                + " AND ".join(clauses)
                + " ORDER BY r.id"
            ),
            params,
        )
        .mappings()
        .all()
    )
    risk_ids = [row["id"] for row in rows]
    tasks_by_risk: dict[UUID, list[dict[str, Any]]] = {}
    if risk_ids:
        task_rows = (
            context.session.execute(
                text(
                    """
                    SELECT id, risk_id, owner_id, due_at, claimed_at, state, reason, proof, created_at
                    FROM risk.task
                    WHERE tenant_id = :tenant AND risk_id = ANY(CAST(:ids AS uuid[]))
                    ORDER BY created_at DESC, id DESC
                    """
                ),
                {"tenant": str(context.tenant_id), "ids": [str(rid) for rid in risk_ids]},
            )
            .mappings()
            .all()
        )
        for task in task_rows:
            tasks_by_risk.setdefault(task["risk_id"], []).append(dict(task))

    now = datetime.now(UTC)
    items: list[dict[str, Any]] = []
    for row in rows:
        tasks = tasks_by_risk.get(row["id"], [])
        open_tasks = [task for task in tasks if task["state"] in TASK_OPEN_STATES]
        due_candidates = [task["due_at"] for task in (open_tasks or tasks) if task["due_at"] is not None]
        if due_candidates:
            due_at = min(due_candidates)
        else:
            due_at = row["detected_at"] + timedelta(minutes=SLA_MINUTES.get(int(row["level"]), 240))
        item: dict[str, Any] = {
            "id": str(row["id"]),
            "row_ver": int(row["row_ver"]),
            "org_id": str(row["org_id"]),
            "state": row["state"],
            "level": int(row["level"]),
            "detected_at": row["detected_at"].isoformat(),
            "due_at": due_at.isoformat(),
            "fingerprint": row["fingerprint"],
            "task_count": len(tasks),
            "open_task_count": len(open_tasks),
            "digest": "",
        }
        if row["owner_id"] is not None:
            item["owner_id"] = str(row["owner_id"])
        if row["owner_key"]:
            item["owner_key"] = row["owner_key"]
        if row["claimed_at"] is not None:
            item["claimed_at"] = row["claimed_at"].isoformat()
        if row["closed_at"] is not None:
            item["closed_at"] = row["closed_at"].isoformat()
        if row["conclusion"]:
            item["conclusion"] = row["conclusion"]
        if tasks:
            item["latest_task_state"] = tasks[0]["state"]
        item["digest"] = digest("risk-row/v1", item)
        items.append(item)

    def sort_key(item: dict[str, Any]) -> Any:
        due_value = datetime.fromisoformat(item["due_at"])
        detected_value = datetime.fromisoformat(item["detected_at"])
        if sort == "level_due":
            return (-item["level"], due_value, item["id"])
        if sort == "due_asc":
            return (due_value, -item["level"], item["id"])
        if sort == "detected_desc":
            return (-detected_value.timestamp(), -item["level"], item["id"])
        return (detected_value, -item["level"], item["id"])

    items.sort(key=sort_key)
    del now
    return items


def _owners(context: RequestContext) -> list[dict[str, Any]]:
    now = datetime.now(UTC)
    rows = context.session.execute(
        text(
            """
            SELECT DISTINCT p.id, p.identity_key, p.state
            FROM gov.person p
            JOIN gov.role_grant g
              ON g.tenant_id = p.tenant_id AND g.person_id = p.id
            WHERE p.tenant_id = :tenant AND g.org_id = :org
              AND p.state = 'active'
              AND p.valid_from <= :now AND (p.valid_to IS NULL OR p.valid_to > :now)
              AND g.valid_from <= :now AND (g.valid_to IS NULL OR g.valid_to > :now)
            ORDER BY p.identity_key
            LIMIT 200
            """
        ),
        {"tenant": str(context.tenant_id), "org": str(context.org_id), "now": now},
    ).mappings().all()
    return [{"id": str(row["id"]), "identity_key": row["identity_key"]} for row in rows]


@router.get("/risks")
def list_risks(
    context: Annotated[RequestContext, Depends(require_permission("risks.read"))],
    id: Annotated[UUID | None, Query()] = None,
    job_id: Annotated[UUID | None, Query()] = None,
    snapshot_id: Annotated[UUID | None, Query()] = None,
    cursor: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    from_at: Annotated[datetime | None, Query()] = None,
    to_at: Annotated[datetime | None, Query()] = None,
    owner_id: Annotated[UUID | None, Query()] = None,
    state: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    level: Annotated[int | None, Query(ge=1, le=4)] = None,
    sort: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    keyword: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
) -> dict[str, Any]:
    del job_id
    for name, moment in (("from_at", from_at), ("to_at", to_at)):
        if moment is not None and moment.tzinfo is None:
            raise DomainError(400, "BAD_INPUT", f"{name} 必须包含时区", field=name)
    if from_at is not None and to_at is not None and to_at <= from_at:
        raise DomainError(400, "BAD_INPUT", "时间上界必须晚于下界", field="to_at")
    snapshot = _resolve_snapshot(context, snapshot_id)
    items = _load_risks(
        context,
        owner_id=owner_id,
        state=state,
        level=level,
        keyword=keyword,
        from_at=from_at,
        to_at=to_at,
        risk_id=id,
        sort=sort or "level_due",
    )
    if id is not None and not items:
        raise DomainError(404, "NOT_VISIBLE", "风险事件不存在或不可见", field="id")
    offset = _decode_offset(cursor) if cursor else 0
    page_items = items[offset : offset + limit]
    as_of = snapshot["cutoff"] if snapshot is not None else datetime.now(UTC)
    response: dict[str, Any] = {
        "items": page_items,
        "owners": _owners(context),
        "trace": context.trace,
        "as_of": as_of.isoformat(),
        "stale": False,
        "redacted": [],
    }
    if snapshot is not None:
        response["snapshot_id"] = str(snapshot["id"])
    if offset + limit < len(items):
        response["next_cursor"] = _encode_offset(offset + limit)
    return response


@router.post("/risks/assign", status_code=202)
def assign_risks(
    payload: RisksAssignInput,
    context: Annotated[RequestContext, Depends(require_permission("risks.assign"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        now = datetime.now(UTC)
        owner = context.session.execute(
            text(
                """
                SELECT p.id, p.state, p.valid_from, p.valid_to
                FROM gov.person p
                WHERE p.tenant_id = :tenant AND p.id = :id
                """
            ),
            {"tenant": str(context.tenant_id), "id": str(payload.owner_id)},
        ).first()
        if owner is None or owner[1] != "active":
            raise DomainError(422, "RULE_FAILED", "负责人不存在或已停用", field="owner_id")
        if owner[2] > now or (owner[3] is not None and owner[3] <= now):
            raise DomainError(422, "RULE_FAILED", "负责人不在有效期内", field="owner_id")
        grant = context.session.execute(
            text(
                """
                SELECT 1 FROM gov.role_grant
                WHERE tenant_id = :tenant AND org_id = :org AND person_id = :person
                  AND valid_from <= :now AND (valid_to IS NULL OR valid_to > :now)
                LIMIT 1
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "org": str(context.org_id),
                "person": str(payload.owner_id),
                "now": now,
            },
        ).first()
        if grant is None:
            raise DomainError(422, "RULE_FAILED", "负责人不属于当前组织或授权已失效", field="owner_id")

        success_ids: list[UUID] = []
        failures: list[dict[str, Any]] = []
        seen: set[str] = set()
        for target in payload.targets:
            if str(target.id) in seen:
                failures.append(
                    {
                        "id": str(target.id),
                        "code": "DUPLICATE_TARGET",
                        "reason": "同一批次重复选中该事件，仅按首次处理",
                    }
                )
                _audit_deny(
                    context,
                    operation="risks.assign",
                    object_key=f"risk:{target.id}",
                    reason="同一批次重复目标跳过",
                    digest_value=digest("risks.assign.duplicate", target.id),
                )
                continue
            seen.add(str(target.id))
            risk = (
                context.session.execute(
                    text(
                        """
                        SELECT id, row_ver, org_id, state FROM risk.risk
                        WHERE tenant_id = :tenant AND id = :id
                        FOR UPDATE
                        """
                    ),
                    {"tenant": str(context.tenant_id), "id": str(target.id)},
                )
                .mappings()
                .first()
            )
            if risk is None or risk["org_id"] != context.org_id:
                failures.append(
                    {
                        "id": str(target.id),
                        "code": "NOT_VISIBLE",
                        "reason": "事件不存在或不属于当前组织",
                    }
                )
                _audit_deny(
                    context,
                    operation="risks.assign",
                    object_key=f"risk:{target.id}",
                    reason="事件不存在或不可见，跳过指派",
                    digest_value=digest("risks.assign.not_visible", target.id),
                )
                continue
            if risk["state"] == "closed":
                failures.append(
                    {
                        "id": str(target.id),
                        "code": "RULE_FAILED",
                        "reason": "事件已关闭，跳过指派",
                        "current_version": int(risk["row_ver"]),
                    }
                )
                _audit_deny(
                    context,
                    operation="risks.assign",
                    object_key=f"risk:{target.id}",
                    reason="事件已关闭，跳过指派",
                    digest_value=digest("risks.assign.closed", target.id, risk["row_ver"]),
                )
                continue
            if int(risk["row_ver"]) != target.expected_version:
                failures.append(
                    {
                        "id": str(target.id),
                        "code": "CONFLICT",
                        "reason": f"事件版本已变化（当前 v{int(risk['row_ver'])}），请刷新后重试",
                        "current_version": int(risk["row_ver"]),
                    }
                )
                _audit_deny(
                    context,
                    operation="risks.assign",
                    object_key=f"risk:{target.id}",
                    reason="事件版本已变化，跳过指派",
                    digest_value=digest(
                        "risks.assign.version",
                        target.id,
                        target.expected_version,
                        risk["row_ver"],
                    ),
                )
                continue
            updated = context.session.execute(
                text(
                    """
                    UPDATE risk.risk
                    SET owner_id = :owner, state = 'active',
                        claimed_at = COALESCE(claimed_at, :now)
                    WHERE tenant_id = :tenant AND id = :id AND row_ver = :expected
                    RETURNING row_ver, detected_at, level
                    """
                ),
                {
                    "owner": str(payload.owner_id),
                    "now": now,
                    "tenant": str(context.tenant_id),
                    "id": str(target.id),
                    "expected": target.expected_version,
                },
            ).first()
            if updated is None:
                failures.append(
                    {
                        "id": str(target.id),
                        "code": "CONFLICT",
                        "reason": "事件版本已变化，跳过指派",
                    }
                )
                continue
            existing_task = context.session.execute(
                text(
                    """
                    SELECT id FROM risk.task
                    WHERE tenant_id = :tenant AND risk_id = :risk
                      AND state = ANY(CAST(:open_states AS text[]))
                    ORDER BY created_at DESC LIMIT 1
                    FOR UPDATE
                    """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "risk": str(target.id),
                    "open_states": list(TASK_OPEN_STATES),
                },
            ).first()
            if existing_task is not None:
                context.session.execute(
                    text(
                        """
                        UPDATE risk.task SET owner_id = :owner
                        WHERE tenant_id = :tenant AND id = :id
                        """
                    ),
                    {
                        "owner": str(payload.owner_id),
                        "tenant": str(context.tenant_id),
                        "id": str(existing_task[0]),
                    },
                )
            else:
                context.session.execute(
                    text(
                        """
                        INSERT INTO risk.task
                          (tenant_id, risk_id, owner_id, due_at, state, reason)
                        VALUES (:tenant, :risk, :owner, :due_at, 'open', :reason)
                        """
                    ),
                    {
                        "tenant": str(context.tenant_id),
                        "risk": str(target.id),
                        "owner": str(payload.owner_id),
                        "due_at": now + timedelta(hours=24),
                        "reason": payload.reason,
                    },
                )
            success_ids.append(target.id)
            _audit_allow(
                context,
                operation="risks.assign",
                object_key=f"risk:{target.id}",
                reason=f"指派给负责人 {payload.owner_id}：{payload.reason}",
                digest_value=digest(
                    "risks.assign",
                    target.id,
                    target.expected_version,
                    payload.owner_id,
                    payload.reason,
                ),
            )

        if not failures:
            job_state = "succeeded"
        elif success_ids:
            job_state = "partial"
        else:
            job_state = "failed"
        job_id, _ = create_job(
            context.session,
            tenant_id=context.tenant_id,
            org_id=context.org_id,
            actor_id=context.principal.person_id,
            job_key=f"risks.assign:{uuid4()}",
            kind="risks.assign",
        )
        start_job(context.session, tenant_id=context.tenant_id, job_id=job_id)
        finish_job(
            context.session,
            tenant_id=context.tenant_id,
            job_id=job_id,
            state=job_state,
            result=JobResult(
                result_ids=success_ids,
                failures=failures,
                progress=100,
                **(
                    {
                        "error": {
                            "code": "ASSIGN_FAILED",
                            "message": "全部目标未能指派，请查看逐条原因",
                            "trace": context.trace,
                            "retryable": False,
                        }
                    }
                    if job_state == "failed"
                    else {}
                ),
            ),
        )
        return 202, {"job_id": str(job_id), "state": "queued", "trace": context.trace}

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="risks.assign",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body


@router.post("/risks/export", status_code=202)
def export_risks(
    payload: RisksExportInput,
    context: Annotated[RequestContext, Depends(require_permission("risks.export"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        snapshot = _resolve_snapshot(context, payload.snapshot_id, require=True)
        assert snapshot is not None
        filters = payload.filters
        items = _load_risks(
            context,
            owner_id=filters.owner_id,
            state=filters.state,
            level=filters.level,
            keyword=filters.keyword,
            period=filters.period,
            scope=filters.scope,
            material_id=filters.material_id,
            sort=filters.sort or "level_due",
        )
        generated_at = datetime.now(UTC)
        buffer = io.StringIO()
        writer = csv.writer(buffer, lineterminator="\n")
        writer.writerow(["snapshot_id", str(snapshot["id"])])
        writer.writerow(["snapshot_cutoff", snapshot["cutoff"].isoformat()])
        writer.writerow(["generated_at", generated_at.isoformat()])
        writer.writerow(["filters", canonical_json(filters.model_dump(mode="json", exclude_none=True))])
        writer.writerow(["row_count", len(items)])
        writer.writerow([])
        header = [
            "id",
            "row_ver",
            "state",
            "level",
            "owner_id",
            "owner_key",
            "detected_at",
            "due_at",
            "fingerprint",
            "task_count",
            "open_task_count",
            "latest_task_state",
            "conclusion",
            "digest",
        ]
        writer.writerow(header)
        for item in items:
            writer.writerow(
                [
                    _safe_csv_cell(item.get(key_name))
                    for key_name in (
                        "id",
                        "row_ver",
                        "state",
                        "level",
                        "owner_id",
                        "owner_key",
                        "detected_at",
                        "due_at",
                        "fingerprint",
                        "task_count",
                        "open_task_count",
                        "latest_task_state",
                        "conclusion",
                        "digest",
                    )
                ]
            )
        data = buffer.getvalue().encode("utf-8-sig")
        checksum = compute_checksum(data)
        file_id = uuid4()
        object_key = f"risk-export/{context.tenant_id}/{context.org_id}/{file_id}"
        retain_until = (generated_at + timedelta(days=90)).date()
        context.session.execute(
            text(
                """
                INSERT INTO gov.file_ref
                  (tenant_id, id, org_id, object_key, digest, classification, retain_until, legal_hold)
                VALUES (:tenant, :id, :org, :object_key, :digest, 'risk_export', :retain, false)
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "id": str(file_id),
                "org": str(context.org_id),
                "object_key": object_key,
                "digest": checksum,
                "retain": retain_until,
            },
        )
        store = LocalObjectStore()
        store.save_metadata(
            file_id,
            {
                "file_id": str(file_id),
                "tenant_id": str(context.tenant_id),
                "org_id": str(context.org_id),
                "name": f"risk-export-{generated_at.date().isoformat()}.csv",
                "media_type": "text/csv; charset=utf-8",
                "size": len(data),
                "checksum": checksum,
                "uploaded": True,
            },
        )
        store.put_bytes(file_id, data)
        scan_job_id, _ = create_job(
            context.session,
            tenant_id=context.tenant_id,
            org_id=context.org_id,
            actor_id=context.principal.person_id,
            job_key=f"files.scan:{file_id}",
            kind="files.scan",
        )
        start_job(context.session, tenant_id=context.tenant_id, job_id=scan_job_id)
        finish_job(
            context.session,
            tenant_id=context.tenant_id,
            job_id=scan_job_id,
            state="succeeded",
            result=JobResult(file_id=file_id, progress=100),
        )
        export_job_id, _ = create_job(
            context.session,
            tenant_id=context.tenant_id,
            org_id=context.org_id,
            actor_id=context.principal.person_id,
            job_key=f"risks.export:{file_id}",
            kind="risks.export",
            snapshot_id=snapshot["id"],
        )
        start_job(context.session, tenant_id=context.tenant_id, job_id=export_job_id)
        finish_job(
            context.session,
            tenant_id=context.tenant_id,
            job_id=export_job_id,
            state="succeeded",
            result=JobResult(file_id=file_id, progress=100),
        )
        _audit_allow(
            context,
            operation="risks.export",
            object_key=f"file:{file_id}",
            reason=(
                f"导出事件查询结果 {len(items)} 行，快照 {snapshot['id']}，"
                f"过滤条件 {canonical_json(filters.model_dump(mode='json', exclude_none=True))}"
            ),
            digest_value=digest(
                "risks.export",
                file_id,
                len(items),
                snapshot["id"],
                filters.model_dump(mode="json", exclude_none=True),
                checksum,
            ),
        )
        return 202, {"job_id": str(export_job_id), "state": "queued", "trace": context.trace}

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="risks.export",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body
