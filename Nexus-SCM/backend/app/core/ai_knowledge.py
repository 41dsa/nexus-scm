"""授权知识检索与引用复核。

检索前按租户、组织、审核状态与有效期筛选；检索后与引用重开时再次核对来源授权，
过期或撤回的文档从新上下文移除，历史引用标记失效。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.ai_errors import AiInputError

FRAGMENT_LIMIT = 800


@dataclass(frozen=True)
class AuthorizedSource:
    locator: str
    doc_id: UUID
    chunk_id: UUID
    fragment: str
    source_at: datetime
    source_key: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "locator": self.locator,
            "doc_id": str(self.doc_id),
            "chunk_id": str(self.chunk_id),
            "fragment": self.fragment,
            "source_at": self.source_at.isoformat(),
            "source_key": self.source_key,
        }


def _now(moment: datetime | None) -> datetime:
    return moment or datetime.now(UTC)


def _fragment(content: str) -> str:
    compact = re.sub(r"\s+", " ", content).strip()
    if len(compact) <= FRAGMENT_LIMIT:
        return compact
    return compact[: FRAGMENT_LIMIT - 1] + "…"


def retrieve_authorized_sources(
    session: Session,
    *,
    tenant_id: UUID,
    org_id: UUID,
    query: str,
    now: datetime | None = None,
    limit: int = 5,
) -> list[AuthorizedSource]:
    """按当前组织与有效期检索已审核且未过期的知识分段。"""
    if not isinstance(query, str):
        raise AiInputError("检索词必须是字符串", field="query")
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        raise AiInputError("检索条数必须为正整数", field="limit")
    at = _now(now)
    raw_tokens = [token for token in re.split(r"\s+", query.strip().lower()) if token]
    tokens = set(raw_tokens)
    if len(raw_tokens) == 1 and len(raw_tokens[0]) > 2 and re.search(r"[\u4e00-\u9fff]", raw_tokens[0]):
        # 中文问句常无空格：补充二元切片提高命中，不改变授权过滤条件。
        compact = raw_tokens[0]
        tokens.update(compact[index : index + 2] for index in range(len(compact) - 1))
    rows = session.execute(
        text(
            """
            SELECT d.id, d.source_key, d.valid_from, c.id, c.seq, c.content
            FROM ai.doc d
            JOIN ai.chunk c ON c.tenant_id = d.tenant_id AND c.doc_id = d.id
            WHERE d.tenant_id = :tenant AND d.org_id = :org
              AND d.reviewer_id IS NOT NULL AND d.state = 'active'
              AND d.valid_from <= :now
              AND (d.valid_to IS NULL OR d.valid_to > :now)
            ORDER BY d.id, c.seq
            """
        ),
        {"tenant": str(tenant_id), "org": str(org_id), "now": at},
    ).all()
    scored: list[tuple[int, str, int, AuthorizedSource]] = []
    for doc_id, source_key, valid_from, chunk_id, seq, content in rows:
        haystack = f"{source_key} {content}".lower()
        score = sum(1 for token in tokens if token in haystack) if tokens else 0
        if tokens and score == 0:
            continue
        locator = f"doc:{doc_id}:chunk:{seq}"
        source = AuthorizedSource(
            locator=locator,
            doc_id=doc_id,
            chunk_id=chunk_id,
            fragment=_fragment(content),
            source_at=valid_from,
            source_key=source_key,
        )
        scored.append((-score, str(doc_id), int(seq), source))
    scored.sort(key=lambda item: (item[0], item[1], item[2]))
    return [item[3] for item in scored[:limit]]


def _authorized_doc_ids(
    session: Session,
    *,
    tenant_id: UUID,
    org_id: UUID,
    doc_ids: set[UUID],
    now: datetime,
) -> set[UUID]:
    if not doc_ids:
        return set()
    rows = session.execute(
        text(
            """
            SELECT id FROM ai.doc
            WHERE tenant_id = :tenant AND org_id = :org
              AND reviewer_id IS NOT NULL AND state = 'active'
              AND valid_from <= :now
              AND (valid_to IS NULL OR valid_to > :now)
              AND id = ANY(CAST(:ids AS uuid[]))
            """
        ),
        {
            "tenant": str(tenant_id),
            "org": str(org_id),
            "now": now,
            "ids": [str(doc_id) for doc_id in doc_ids],
        },
    ).all()
    return {row[0] for row in rows}


def recheck_authorized_sources(
    session: Session,
    *,
    tenant_id: UUID,
    org_id: UUID,
    sources: list[AuthorizedSource],
    now: datetime | None = None,
) -> list[AuthorizedSource]:
    """生成答案前再次核对来源授权，过期/撤回/跨组织的来源被移除。"""
    at = _now(now)
    doc_ids = {source.doc_id for source in sources}
    allowed = _authorized_doc_ids(
        session, tenant_id=tenant_id, org_id=org_id, doc_ids=doc_ids, now=at
    )
    return [source for source in sources if source.doc_id in allowed]


def recheck_run_citations(
    session: Session,
    *,
    tenant_id: UUID,
    org_id: UUID,
    run_id: UUID | None = None,
    now: datetime | None = None,
) -> int:
    """把引用已过期、撤回或跨组织文档的记录标记为失效；返回失效条数。"""
    at = _now(now)
    clause = ""
    params: dict[str, Any] = {
        "tenant": str(tenant_id),
        "org": str(org_id),
        "now": at,
    }
    if run_id is not None:
        clause = " AND c.run_id = :run"
        params["run"] = str(run_id)
    rows = session.execute(
        text(
            """
            UPDATE ai.cite c
            SET invalid = true
            WHERE c.tenant_id = :tenant
              AND c.invalid = false
              AND c.doc_id IS NOT NULL
              AND NOT EXISTS (
                    SELECT 1 FROM ai.doc d
                    WHERE d.tenant_id = c.tenant_id
                      AND d.id = c.doc_id
                      AND d.org_id = :org
                      AND d.reviewer_id IS NOT NULL AND d.state = 'active'
                      AND d.valid_from <= :now
                      AND (d.valid_to IS NULL OR d.valid_to > :now)
              )
            """ + clause + " RETURNING c.id"
        ),
        params,
    ).all()
    return len(rows)


def invalidate_doc_citations(
    session: Session,
    *,
    tenant_id: UUID,
    doc_id: UUID,
) -> int:
    """知识条目撤回时立即失效其历史引用。"""
    rows = session.execute(
        text(
            """
            UPDATE ai.cite SET invalid = true
            WHERE tenant_id = :tenant AND doc_id = :doc AND invalid = false
            RETURNING id
            """
        ),
        {"tenant": str(tenant_id), "doc": str(doc_id)},
    ).all()
    return len(rows)
