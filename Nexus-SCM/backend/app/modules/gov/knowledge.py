"""AI 中心 / 企业知识库：录入、审核、检索索引、撤回与历史引用失效。

知识条目生命周期：
pending（待审核，未进入检索索引）→ active（审核通过；按有效期可派生 scheduled/expired）
或 rejected（审核驳回）；active → superseded（同来源新修订审核通过后旧版退出）
或 revoked（撤回：不再进入新检索，历史引用标记失效）。
"""

from __future__ import annotations

import base64
import re
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.core.ai_knowledge import invalidate_doc_citations
from app.core.audit import audit_denied
from app.core.canonical import digest
from app.core.deps import RequestContext, require_permission
from app.core.errors import DomainError
from app.core.idempotency import execute_idempotent, validate_key
from app.core.storage import LocalObjectStore, compute_checksum
from app.modules.gov.files import is_file_scanned

router = APIRouter(tags=["AI 中心"])
DEFAULT_LIMIT = 30
MAX_LIMIT = 100
MAX_CHUNK_LENGTH = 500
MAX_CHUNKS = 500
DOC_STATES = ("pending", "active", "rejected", "revoked", "superseded")
DERIVED_STATES = ("pending", "active", "scheduled", "expired", "rejected", "revoked", "superseded")


class KnowledgeCreateInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    file_id: UUID
    source_key: str = Field(min_length=1, max_length=2000)
    rev: int = Field(ge=1)
    valid_from: datetime
    valid_to: datetime | None = None


class KnowledgeReviewInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    expected_version: int = Field(ge=1)
    verdict: Literal["approve", "reject"]
    reason: str = Field(min_length=1, max_length=2000)
    valid_from: datetime | None = None
    valid_to: datetime | None = None


class KnowledgeRevokeInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    expected_version: int = Field(ge=1)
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


def _aware(value: datetime | None, field: str) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        raise DomainError(400, "BAD_INPUT", f"字段 {field} 必须包含时区", field=field)
    return value.astimezone(UTC)


def _derive_state(db_state: str, valid_from: datetime, valid_to: datetime | None, now: datetime) -> str:
    if db_state == "active":
        if valid_from > now:
            return "scheduled"
        if valid_to is not None and valid_to <= now:
            return "expired"
        return "active"
    return db_state


def _chunk_text(data: bytes) -> list[str]:
    try:
        text_value = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise DomainError(422, "RULE_FAILED", "文档内容不是有效 UTF-8 文本") from exc
    normalized = text_value.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not normalized:
        raise DomainError(422, "RULE_FAILED", "文档内容为空，不能录入知识库")
    raw_parts = [part.strip() for part in re.split(r"\n\s*\n", normalized) if part.strip()]
    chunks: list[str] = []
    for part in raw_parts:
        if len(part) <= MAX_CHUNK_LENGTH:
            chunks.append(part)
            continue
        start = 0
        while start < len(part):
            chunks.append(part[start : start + MAX_CHUNK_LENGTH])
            start += MAX_CHUNK_LENGTH
    if not chunks:
        raise DomainError(422, "RULE_FAILED", "文档内容为空，不能录入知识库")
    if len(chunks) > MAX_CHUNKS:
        raise DomainError(422, "RULE_FAILED", "文档分片数量超过上限")
    return chunks


def _require_file_content(
    context: RequestContext, file_id: UUID
) -> tuple[dict[str, Any], list[str]]:
    file_row = (
        context.session.execute(
            text(
                """
                SELECT id, org_id, object_key, digest
                FROM gov.file_ref
                WHERE tenant_id = :tenant AND id = :id
                """
            ),
            {"tenant": str(context.tenant_id), "id": str(file_id)},
        )
        .mappings()
        .first()
    )
    if file_row is None or file_row["org_id"] != context.org_id:
        raise DomainError(404, "NOT_VISIBLE", "文件不存在或不可见", field="file_id")
    if not is_file_scanned(context.session, tenant_id=context.tenant_id, file_id=file_id):
        raise DomainError(422, "RULE_FAILED", "文件尚未通过安全扫描", field="file_id")
    store = LocalObjectStore()
    data = store.get_bytes(file_id)
    if data is None:
        raise DomainError(422, "RULE_FAILED", "文件内容不存在，请先完成上传", field="file_id")
    if str(file_row["digest"]) and compute_checksum(data) != str(file_row["digest"]):
        raise DomainError(422, "RULE_FAILED", "文件内容摘要与登记不一致", field="file_id")
    return dict(file_row), _chunk_text(data)


def _audit(
    context: RequestContext,
    *,
    operation: str,
    doc_id: UUID,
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
            "object_key": f"doc:{doc_id}",
            "operation": operation,
            "reason": reason,
            "trace": context.trace,
            "digest": digest_value,
        },
    )


def _select_doc(context: RequestContext, doc_id: UUID, *, lock: bool = False) -> dict[str, Any]:
    suffix = " FOR UPDATE" if lock else ""
    row = (
        context.session.execute(
            text(
                """
                SELECT id, row_ver, org_id, reviewer_id, source_key, rev, object_key,
                       valid_from, valid_to, state, review_reason, created_by, reviewed_at,
                       revoked_at, revoke_reason, created_at
                FROM ai.doc
                WHERE tenant_id = :tenant AND id = :id
                """
                + suffix
            ),
            {"tenant": str(context.tenant_id), "id": str(doc_id)},
        )
        .mappings()
        .first()
    )
    if row is None or row["org_id"] != context.org_id:
        raise DomainError(404, "NOT_VISIBLE", "知识条目不存在或不可见")
    return dict(row)


@router.post("/knowledge/create", status_code=201)
def create_knowledge(
    payload: KnowledgeCreateInput,
    context: Annotated[RequestContext, Depends(require_permission("knowledge.create"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        valid_from = _aware(payload.valid_from, "valid_from")
        valid_to = _aware(payload.valid_to, "valid_to")
        assert valid_from is not None
        if valid_to is not None and valid_to <= valid_from:
            raise DomainError(422, "RULE_FAILED", "失效时间必须晚于生效时间", field="valid_to")
        source_key = payload.source_key.strip()
        if not source_key:
            raise DomainError(422, "RULE_FAILED", "来源标识不能为空", field="source_key")
        duplicate = context.session.execute(
            text(
                """
                SELECT id FROM ai.doc
                WHERE tenant_id = :tenant AND org_id = :org
                  AND source_key = :source AND rev = :rev
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "org": str(context.org_id),
                "source": source_key,
                "rev": payload.rev,
            },
        ).first()
        if duplicate is not None:
            raise DomainError(409, "CONFLICT", "同一来源修订已录入知识库")
        file_row, chunks = _require_file_content(context, payload.file_id)
        try:
            doc = (
                context.session.execute(
                    text(
                        """
                        INSERT INTO ai.doc
                          (tenant_id, org_id, reviewer_id, source_key, rev, object_key,
                           valid_from, valid_to, state, created_by)
                        VALUES (:tenant, :org, NULL, :source, :rev, :object_key,
                                :valid_from, :valid_to, 'pending', :created_by)
                        RETURNING id, row_ver
                        """
                    ),
                    {
                        "tenant": str(context.tenant_id),
                        "org": str(context.org_id),
                        "source": source_key,
                        "rev": payload.rev,
                        "object_key": file_row["object_key"],
                        "valid_from": valid_from,
                        "valid_to": valid_to,
                        "created_by": str(context.principal.person_id),
                    },
                )
                .mappings()
                .one()
            )
        except IntegrityError as exc:
            raise DomainError(409, "CONFLICT", "同一来源修订已录入知识库") from exc
        for index, chunk in enumerate(chunks, start=1):
            context.session.execute(
                text(
                    """
                    INSERT INTO ai.chunk (tenant_id, doc_id, seq, content, vector_key)
                    VALUES (:tenant, :doc, :seq, :content, NULL)
                    """
                ),
                {
                    "tenant": str(context.tenant_id),
                    "doc": str(doc["id"]),
                    "seq": index,
                    "content": chunk,
                },
            )
        _audit(
            context,
            operation="knowledge.create",
            doc_id=doc["id"],
            reason=(
                f"录入知识条目 {source_key} rev{payload.rev}，来源文件 {payload.file_id}，"
                f"分片 {len(chunks)} 段，待审核"
            ),
            digest_value=digest(
                "knowledge.create",
                doc["id"],
                source_key,
                payload.rev,
                payload.file_id,
                len(chunks),
                valid_from.isoformat(),
                valid_to.isoformat() if valid_to else None,
            ),
        )
        return 201, {
            "id": str(doc["id"]),
            "row_ver": int(doc["row_ver"]),
            "state": "pending",
            "trace": context.trace,
        }

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="knowledge.create",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body


@router.post("/knowledge/review")
def review_knowledge(
    payload: KnowledgeReviewInput,
    context: Annotated[RequestContext, Depends(require_permission("knowledge.review"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        doc = _select_doc(context, payload.id, lock=True)
        if int(doc["row_ver"]) != payload.expected_version:
            raise DomainError(
                409,
                "CONFLICT",
                "知识条目版本已变化，请刷新后重试",
                current_version=int(doc["row_ver"]),
            )
        now = datetime.now(UTC)
        db_state = doc["state"]
        derived = _derive_state(db_state, doc["valid_from"], doc["valid_to"], now)
        if payload.verdict == "reject":
            if db_state != "pending":
                raise DomainError(409, "CONFLICT", "仅待审核条目可以驳回")
        elif not (db_state == "pending" or (db_state == "active" and derived == "expired")):
            raise DomainError(409, "CONFLICT", "仅待审核或已到期条目可以审核/续期")
        if doc["created_by"] is not None and doc["created_by"] == context.principal.person_id:
            audit_denied(
                tenant_id=context.tenant_id,
                actor_id=context.principal.person_id,
                operation="knowledge.review",
                object_key=f"doc:{payload.id}",
                reason="创建人不能审核本人录入的知识条目",
                trace=context.trace,
                org=context.org_id,
            )
            raise DomainError(403, "DENIED", "创建人不能审核本人录入的知识条目")

        if payload.verdict == "reject":
            updated = context.session.execute(
                text(
                    """
                    UPDATE ai.doc
                    SET state = 'rejected', reviewer_id = :actor, review_reason = :reason,
                        reviewed_at = :now
                    WHERE tenant_id = :tenant AND id = :id
                    RETURNING row_ver
                    """
                ),
                {
                    "actor": str(context.principal.person_id),
                    "reason": payload.reason,
                    "now": now,
                    "tenant": str(context.tenant_id),
                    "id": str(payload.id),
                },
            ).scalar_one()
            _audit(
                context,
                operation="knowledge.review",
                doc_id=payload.id,
                reason=f"驳回知识条目 {doc['source_key']} rev{doc['rev']}：{payload.reason}",
                digest_value=digest("knowledge.review", payload.id, updated, "reject", payload.reason),
            )
            return 200, {
                "id": str(payload.id),
                "row_ver": int(updated),
                "state": "rejected",
                "trace": context.trace,
            }

        new_valid_from = (
            _aware(payload.valid_from, "valid_from") or doc["valid_from"]
        )
        new_valid_to = _aware(payload.valid_to, "valid_to")
        if new_valid_to is None:
            new_valid_to = doc["valid_to"]
        if new_valid_to is not None and new_valid_to <= new_valid_from:
            raise DomainError(422, "RULE_FAILED", "失效时间必须晚于生效时间", field="valid_to")
        if new_valid_to is not None and new_valid_to <= now:
            raise DomainError(
                422,
                "RULE_FAILED",
                "批准后有效期已结束，请提供新的失效时间进行续期",
                field="valid_to",
            )
        updated = context.session.execute(
            text(
                """
                UPDATE ai.doc
                SET state = 'active', reviewer_id = :actor, review_reason = :reason,
                    reviewed_at = :now, valid_from = :valid_from, valid_to = :valid_to
                WHERE tenant_id = :tenant AND id = :id
                RETURNING row_ver
                """
            ),
            {
                "actor": str(context.principal.person_id),
                "reason": payload.reason,
                "now": now,
                "valid_from": new_valid_from,
                "valid_to": new_valid_to,
                "tenant": str(context.tenant_id),
                "id": str(payload.id),
            },
        ).scalar_one()
        # 同来源旧修订退出检索索引，历史引用标记失效。
        previous_docs = context.session.execute(
            text(
                """
                SELECT id, valid_from FROM ai.doc
                WHERE tenant_id = :tenant AND org_id = :org AND source_key = :source
                  AND id <> :id AND state = 'active'
                FOR UPDATE
                """
            ),
            {
                "tenant": str(context.tenant_id),
                "org": str(context.org_id),
                "source": doc["source_key"],
                "id": str(payload.id),
            },
        ).all()
        superseded_ids: list[str] = []
        for old_id, old_valid_from in previous_docs:
            old_valid_to = now if now > old_valid_from else old_valid_from + timedelta(seconds=1)
            context.session.execute(
                text(
                    """
                    UPDATE ai.doc
                    SET state = 'superseded', valid_to = :valid_to
                    WHERE tenant_id = :tenant AND id = :id
                    """
                ),
                {
                    "valid_to": old_valid_to,
                    "tenant": str(context.tenant_id),
                    "id": str(old_id),
                },
            )
            invalidate_doc_citations(context.session, tenant_id=context.tenant_id, doc_id=old_id)
            superseded_ids.append(str(old_id))
        new_state = _derive_state("active", new_valid_from, new_valid_to, now)
        _audit(
            context,
            operation="knowledge.review",
            doc_id=payload.id,
            reason=(
                f"审核通过知识条目 {doc['source_key']} rev{doc['rev']}：{payload.reason}"
                + (f"；替代旧修订 {','.join(superseded_ids)}" if superseded_ids else "")
            ),
            digest_value=digest(
                "knowledge.review",
                payload.id,
                updated,
                "approve",
                payload.reason,
                new_valid_from.isoformat(),
                new_valid_to.isoformat() if new_valid_to else None,
                superseded_ids,
            ),
        )
        return 200, {
            "id": str(payload.id),
            "row_ver": int(updated),
            "state": new_state,
            "trace": context.trace,
        }

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="knowledge.review",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body


@router.post("/knowledge/revoke")
def revoke_knowledge(
    payload: KnowledgeRevokeInput,
    context: Annotated[RequestContext, Depends(require_permission("knowledge.revoke"))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    key = validate_key(idempotency_key)

    def handler() -> tuple[int, dict[str, Any]]:
        doc = _select_doc(context, payload.id, lock=True)
        if int(doc["row_ver"]) != payload.expected_version:
            raise DomainError(
                409,
                "CONFLICT",
                "知识条目版本已变化，请刷新后重试",
                current_version=int(doc["row_ver"]),
            )
        if doc["state"] != "active":
            raise DomainError(409, "CONFLICT", "仅生效或待生效知识条目可以撤回")
        now = datetime.now(UTC)
        valid_from = doc["valid_from"]
        candidate = now if now > valid_from else valid_from + timedelta(seconds=1)
        existing_to = doc["valid_to"]
        if existing_to is not None and existing_to <= now and existing_to > valid_from:
            candidate = existing_to
        updated = context.session.execute(
            text(
                """
                UPDATE ai.doc
                SET state = 'revoked', revoked_at = :now, revoke_reason = :reason,
                    valid_to = :valid_to
                WHERE tenant_id = :tenant AND id = :id
                RETURNING row_ver
                """
            ),
            {
                "now": now,
                "reason": payload.reason,
                "valid_to": candidate,
                "tenant": str(context.tenant_id),
                "id": str(payload.id),
            },
        ).scalar_one()
        invalidated = invalidate_doc_citations(
            context.session, tenant_id=context.tenant_id, doc_id=payload.id
        )
        _audit(
            context,
            operation="knowledge.revoke",
            doc_id=payload.id,
            reason=(
                f"撤回知识条目 {doc['source_key']} rev{doc['rev']}：{payload.reason}；"
                f"历史引用失效 {invalidated} 条"
            ),
            digest_value=digest(
                "knowledge.revoke",
                payload.id,
                updated,
                payload.reason,
                invalidated,
                now.isoformat(),
            ),
        )
        return 200, {
            "id": str(payload.id),
            "row_ver": int(updated),
            "state": "revoked",
            "trace": context.trace,
        }

    outcome = execute_idempotent(
        context.session,
        tenant_id=context.tenant_id,
        org_id=context.org_id,
        principal=str(context.principal.person_id),
        operation="knowledge.revoke",
        request_key=key,
        payload=payload.model_dump(mode="json"),
        handler=handler,
    )
    return outcome.body


@router.get("/knowledge")
def list_knowledge(
    context: Annotated[RequestContext, Depends(require_permission("knowledge.read"))],
    id: Annotated[UUID | None, Query()] = None,
    job_id: Annotated[UUID | None, Query()] = None,
    snapshot_id: Annotated[UUID | None, Query()] = None,
    cursor: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    from_at: Annotated[datetime | None, Query()] = None,
    to_at: Annotated[datetime | None, Query()] = None,
    keyword: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
    state: Annotated[str | None, Query(min_length=1, max_length=2000)] = None,
) -> dict[str, Any]:
    del job_id
    from_at_aware = _aware(from_at, "from_at")
    to_at_aware = _aware(to_at, "to_at")
    if from_at_aware is not None and to_at_aware is not None and to_at_aware <= from_at_aware:
        raise DomainError(400, "BAD_INPUT", "时间上界必须晚于下界", field="to_at")
    if state is not None and state not in DERIVED_STATES:
        raise DomainError(400, "BAD_INPUT", "state 取值无效", field="state")
    snapshot: dict[str, Any] | None = None
    if snapshot_id is not None:
        snap = context.session.execute(
            text(
                """
                SELECT id, org_id, cutoff, state FROM gov.snapshot
                WHERE tenant_id = :tenant AND id = :id
                """
            ),
            {"tenant": str(context.tenant_id), "id": str(snapshot_id)},
        ).first()
        if snap is None or snap[1] != context.org_id:
            raise DomainError(404, "NOT_VISIBLE", "快照不存在或不可见", field="snapshot_id")
        if snap[3] != "sealed":
            raise DomainError(422, "RULE_FAILED", "快照未封存，不能作为知识查询口径", field="snapshot_id")
        snapshot = {"id": snap[0], "cutoff": snap[2]}

    clauses = ["d.tenant_id = :tenant", "d.org_id = :org"]
    params: dict[str, Any] = {
        "tenant": str(context.tenant_id),
        "org": str(context.org_id),
    }
    if id is not None:
        clauses.append("d.id = :id")
        params["id"] = str(id)
    if from_at_aware is not None:
        clauses.append("d.created_at >= :from_at")
        params["from_at"] = from_at_aware
    if to_at_aware is not None:
        clauses.append("d.created_at <= :to_at")
        params["to_at"] = to_at_aware
    if keyword:
        clauses.append(
            "(d.source_key ILIKE :kw OR EXISTS (SELECT 1 FROM ai.chunk c "
            "WHERE c.tenant_id = d.tenant_id AND c.doc_id = d.id AND c.content ILIKE :kw))"
        )
        params["kw"] = f"%{keyword}%"
    rows = (
        context.session.execute(
            text(
                """
                SELECT d.id, d.row_ver, d.org_id, d.reviewer_id, d.source_key, d.rev,
                       d.object_key, d.valid_from, d.valid_to, d.state, d.review_reason,
                       d.created_by, d.reviewed_at, d.revoked_at, d.revoke_reason,
                       d.created_at, f.id AS file_id
                FROM ai.doc d
                LEFT JOIN gov.file_ref f
                  ON f.tenant_id = d.tenant_id AND f.object_key = d.object_key
                WHERE """
                + " AND ".join(clauses)
                + " ORDER BY d.created_at DESC, d.id DESC"
            ),
            params,
        )
        .mappings()
        .all()
    )
    if id is not None and not rows:
        raise DomainError(404, "NOT_VISIBLE", "知识条目不存在或不可见", field="id")
    now = datetime.now(UTC)
    filtered: list[dict[str, Any]] = []
    for row in rows:
        derived = _derive_state(row["state"], row["valid_from"], row["valid_to"], now)
        if state is not None and derived != state:
            continue
        item = dict(row)
        item["derived_state"] = derived
        filtered.append(item)

    offset = _decode_offset(cursor) if cursor else 0
    page = filtered[offset : offset + limit]
    doc_ids = [row["id"] for row in page]
    chunks_by_doc: dict[UUID, list[dict[str, Any]]] = {}
    cites_by_doc: dict[UUID, list[dict[str, Any]]] = {}
    if doc_ids:
        chunk_rows = context.session.execute(
            text(
                """
                SELECT id, doc_id, seq, content
                FROM ai.chunk
                WHERE tenant_id = :tenant AND doc_id = ANY(CAST(:ids AS uuid[]))
                ORDER BY doc_id, seq
                """
            ),
            {"tenant": str(context.tenant_id), "ids": [str(doc) for doc in doc_ids]},
        ).mappings().all()
        for chunk in chunk_rows:
            chunks_by_doc.setdefault(chunk["doc_id"], []).append(dict(chunk))
        cite_rows = context.session.execute(
            text(
                """
                SELECT id, doc_id, run_id, locator, fragment, source_at, invalid, created_at
                FROM ai.cite
                WHERE tenant_id = :tenant AND doc_id = ANY(CAST(:ids AS uuid[]))
                ORDER BY created_at DESC, id DESC
                """
            ),
            {"tenant": str(context.tenant_id), "ids": [str(doc) for doc in doc_ids]},
        ).mappings().all()
        for cite in cite_rows:
            cites_by_doc.setdefault(cite["doc_id"], []).append(dict(cite))

    items: list[dict[str, Any]] = []
    for row in page:
        doc_id = row["id"]
        chunks = chunks_by_doc.get(doc_id, [])
        cites = cites_by_doc.get(doc_id, [])
        first_content = chunks[0]["content"] if chunks else ""
        item: dict[str, Any] = {
            "id": str(doc_id),
            "row_ver": int(row["row_ver"]),
            "source_key": row["source_key"],
            "rev": int(row["rev"]),
            "fragment": first_content[:300] if first_content else "（无正文分片）",
            "valid_from": row["valid_from"].isoformat(),
            "state": row["derived_state"],
            "org_id": str(row["org_id"]),
            "digest": "",
            "chunk_count": len(chunks),
            "citation_count": len(cites),
            "invalid_citation_count": sum(1 for cite in cites if cite["invalid"]),
            "chunks": [
                {"id": str(chunk["id"]), "seq": int(chunk["seq"]), "content": chunk["content"]}
                for chunk in chunks[:100]
            ],
            "citations": [
                {
                    "id": str(cite["id"]),
                    "run_id": str(cite["run_id"]),
                    "locator": cite["locator"],
                    "fragment": cite["fragment"],
                    "source_at": cite["source_at"].isoformat(),
                    "invalid": bool(cite["invalid"]),
                    "created_at": cite["created_at"].isoformat(),
                }
                for cite in cites[:100]
            ],
            "created_at": row["created_at"].isoformat(),
        }
        if row["valid_to"] is not None:
            item["valid_to"] = row["valid_to"].isoformat()
        if row["reviewer_id"] is not None:
            item["reviewer_id"] = str(row["reviewer_id"])
        if row["reviewed_at"] is not None:
            item["reviewed_at"] = row["reviewed_at"].isoformat()
        if row["review_reason"]:
            item["review_reason"] = row["review_reason"]
        if row["created_by"] is not None:
            item["created_by"] = str(row["created_by"])
        if row["revoked_at"] is not None:
            item["revoked_at"] = row["revoked_at"].isoformat()
        if row["revoke_reason"]:
            item["revoke_reason"] = row["revoke_reason"]
        if row["file_id"] is not None:
            item["file_id"] = str(row["file_id"])
        item["digest"] = digest("knowledge-row/v1", item)
        items.append(item)

    response: dict[str, Any] = {
        "items": items,
        "trace": context.trace,
        "as_of": (snapshot["cutoff"] if snapshot is not None else now).isoformat(),
        "stale": False,
        "redacted": [],
    }
    if snapshot is not None:
        response["snapshot_id"] = str(snapshot["id"])
    if offset + limit < len(filtered):
        response["next_cursor"] = _encode_offset(offset + limit)
    return response
