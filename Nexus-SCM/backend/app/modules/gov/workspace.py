"""智能工作台 / 个人工作台：按紧急度与剩余时长排序的个人任务视图与收藏。"""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import UTC, datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text

from app.core.audit import digest_of
from app.core.deps import RequestContext, require_permission
from app.core.errors import DomainError
from app.core.idempotency import execute_idempotent, validate_key

router = APIRouter(tags=["智能工作台"])

DEFAULT_LIMIT = 30
MAX_LIMIT = 100
TERMINAL_STATES = ("closed", "completed", "done", "cancelled")


class WorkspaceFilters(BaseModel):
    model_config = ConfigDict(extra="forbid")

    state: str | None = Field(default=None, min_length=1, max_length=2000)
    keyword: str | None = Field(default=None, min_length=1, max_length=2000)
    scope: str | None = Field(default=None, min_length=1, max_length=2000)
    period: str | None = Field(default=None, min_length=1, max_length=2000)
    sort: str | None = Field(default=None, min_length=1, max_length=2000)
    level: int | None = Field(default=None, ge=1)
    owner_id: UUID | None = None
    material_id: UUID | None = None


class WorkspaceSaveViewInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=2000)
    filters: WorkspaceFilters


def _encode_cursor(level: int, due_at: datetime, row_id: UUID) -> str:
    raw = json.dumps({"l": level, "d": due_at.isoformat(), "i": str(row_id)})
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def _decode_cursor(cursor: str) -> tuple[int, datetime, UUID]:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded.encode()).decode())
        return int(data["l"]), datetime.fromisoformat(data["d"]), UUID(data["i"])
    except (ValueError, KeyError, TypeError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise DomainError(400, "BAD_INPUT", "游标格式无效", field="cursor") from exc


def _row_digest(row: dict[str, Any]) -> str:
    payload = {
        "id": str(row["id"]),
        "row_ver": int(row["row_ver"]),
        "task_id": str(row["id"]),
        "due_at": row["due_at"].isoformat(),
        "level": int(row["level"]),
        "unread_count": int(row["unread_count"]),
        "risk_id": str(row["risk_id"]) if row["risk_id"] else None,
        "view_name": row.get("view_name"),
    }
    return "sha256:" + hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def _load_saved_view(
    context: RequestContext,
) -> tuple[str, WorkspaceFilters] | None:
    row = (
        context.session.execute(
            text(
                """
                SELECT name, filters FROM risk.preference
                WHERE tenant_id = :tenant AND person_id = :person AND org_id = :org
                ORDER BY created_at DESC LIMIT 1
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "person": str(context.principal.person_id),
                "org": str(context.org_id),
            },
        )
        .mappings()
        .first()
    )
    if row is None:
        return None
    filters_data = row["filters"]
    if isinstance(filters_data, str):
        try:
            filters_data = json.loads(filters_data)
        except json.JSONDecodeError:
            filters_data = {}
    try:
        filters = WorkspaceFilters.model_validate(filters_data or {})
    except Exception:  # noqa: BLE001
        filters = WorkspaceFilters()
    return str(row["name"]), filters


@router.get("/workspace")
def get_workspace(
    context: Annotated[RequestContext, Depends(require_permission("workspace.read"))],
    id: Annotated[UUID | None, Query()] = None,
    level: Annotated[int | None, Query(ge=1)] = None,
    owner_id: Annotated[UUID | None, Query()] = None,
    from_at: Annotated[datetime | None, Query()] = None,
    to_at: Annotated[datetime | None, Query()] = None,
    cursor: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    snapshot_id: Annotated[UUID | None, Query()] = None,
    job_id: Annotated[UUID | None, Query()] = None,
) -> dict[str, Any]:
    """返回当前组织内属于本人或待认领的任务，按风险等级与剩余时限排序。"""
    del job_id
    view_name: str | None = None
    if level is None and owner_id is None and from_at is None and to_at is None:
        saved = _load_saved_view(context)
        if saved is not None:
            view_name, saved_filters = saved
            level = saved_filters.level
            owner_id = saved_filters.owner_id
            if saved_filters.state:
                # 状态筛选通过额外参数传递
                pass

    state_filter = None
    if view_name is not None:
        saved = _load_saved_view(context)
        if saved is not None:
            state_filter = saved[1].state
            if saved[1].level is not None:
                level = saved[1].level
            if saved[1].owner_id is not None:
                owner_id = saved[1].owner_id

    clauses = [
        "t.tenant_id = :tenant",
        "r.org_id = :org",
        "(t.owner_id IS NULL OR t.owner_id = :me)",
    ]
    params: dict[str, Any] = {
        "tenant": str(context.tenant_id),
        "org": str(context.org_id),
        "me": str(context.principal.person_id),
        "limit": limit + 1,
    }
    if id is not None:
        clauses.append("t.id = :id")
        params["id"] = str(id)
    if state_filter:
        clauses.append("t.state = :state")
        params["state"] = state_filter
    if level is not None:
        clauses.append("r.level = :level")
        params["level"] = level
    if owner_id is not None:
        clauses.append("t.owner_id = :owner_id")
        params["owner_id"] = str(owner_id)
    if from_at is not None:
        clauses.append("t.due_at >= :from_at")
        params["from_at"] = from_at
    if to_at is not None:
        clauses.append("t.due_at <= :to_at")
        params["to_at"] = to_at
    if cursor:
        c_level, c_due, c_id = _decode_cursor(cursor)
        clauses.append(
            "(r.level < :c_level OR (r.level = :c_level AND "
            "(t.due_at > :c_due OR (t.due_at = :c_due AND t.id > :c_id))))"
        )
        params["c_level"] = c_level
        params["c_due"] = c_due
        params["c_id"] = str(c_id)

    sql = (
        """
        SELECT t.id, t.row_ver, t.risk_id, t.owner_id, t.due_at, t.state, t.row_ver AS task_ver,
               r.level,
               (SELECT count(*) FROM risk.notice n
                 WHERE n.tenant_id = t.tenant_id AND n.recipient_id = :me
                   AND n.task_id = t.id AND n.read_at IS NULL) AS unread_count
        FROM risk.task t
        JOIN risk.risk r ON r.tenant_id = t.tenant_id AND r.id = t.risk_id
        WHERE """
        + " AND ".join(clauses)
        + " ORDER BY r.level DESC, t.due_at ASC, t.id ASC LIMIT :limit"
    )
    rows = context.session.execute(text(sql), params).mappings().all()
    has_more = len(rows) > limit
    page = rows[:limit]
    items: list[dict[str, Any]] = []
    for row in page:
        item_data = dict(row)
        item_data["view_name"] = view_name
        item: dict[str, Any] = {
            "id": str(row["id"]),
            "row_ver": int(row["row_ver"]),
            "task_id": str(row["id"]),
            "due_at": row["due_at"].isoformat(),
            "level": int(row["level"]),
            "unread_count": int(row["unread_count"]),
            "digest": _row_digest(item_data),
        }
        if row["risk_id"] is not None:
            item["risk_id"] = str(row["risk_id"])
        if view_name is not None:
            item["view_name"] = view_name
        items.append(item)
    response: dict[str, Any] = {
        "items": items,
        "trace": context.trace,
        "as_of": datetime.now(UTC).isoformat(),
        "stale": False,
        "redacted": [],
    }
    if has_more and page:
        response["next_cursor"] = _encode_cursor(
            int(page[-1]["level"]), page[-1]["due_at"], page[-1]["id"]
        )
    if snapshot_id is not None:
        response["snapshot_id"] = str(snapshot_id)
    return response


@router.post("/workspace/save-view", status_code=201)
def save_workspace_view(
    payload: WorkspaceSaveViewInput,
    context: Annotated[RequestContext, Depends(require_permission("workspace.save-view"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> JSONResponse:
    """保存本人收藏视图：再次登录后恢复筛选条件并重新校验当前权限。"""
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        filters_json = json.dumps(payload.filters.model_dump(mode="json", exclude_none=True), ensure_ascii=False)
        row = (
            context.session.execute(
                text(
                    """
                    INSERT INTO risk.preference
                      (tenant_id, person_id, org_id, name, filters)
                    VALUES (:tenant, :person, :org, :name, CAST(:filters AS jsonb))
                    ON CONFLICT (tenant_id, person_id, org_id, name)
                    DO UPDATE SET filters = EXCLUDED.filters
                    RETURNING id, row_ver
                    """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "person": str(context.principal.person_id),
                    "org": str(context.org_id),
                    "name": payload.name,
                    "filters": filters_json,
                },
            )
            .mappings()
            .one()
        )
        context.session.execute(
            text(
                """
                INSERT INTO gov.audit
                  (tenant_id, actor_id, object_key, operation, decision, reason, trace, digest)
                VALUES (:tenant, :actor, :object_key, 'workspace.save-view', 'allow', :reason,
                        :trace, :digest)
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "actor": str(context.principal.person_id),
                "object_key": f"preference:{row['id']}",
                "reason": f"保存个人视图 {payload.name}",
                "trace": context.trace,
                "digest": digest_of("workspace.save-view", row["id"], payload.name, filters_json),
            },
        )
        return 201, {
            "id": str(row["id"]),
            "row_ver": int(row["row_ver"]),
            "state": "saved",
            "trace": context.trace,
        }

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="workspace.save-view",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return JSONResponse(status_code=outcome.status, content=outcome.body)
