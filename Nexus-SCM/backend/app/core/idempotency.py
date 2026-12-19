"""POST 写操作的幂等登记。

所有 POST 共享 gov.request_record：
- 唯一键 (tenant_id, org_id, principal, operation, request_key)
- 同一键同载荷返回原结果，不重复执行副作用
- 同一键异载荷返回 409
- 登记与业务副作用在同一事务，事务失败时登记一并回滚
- 结果只保存对业务资源的引用（如行标识、任务编号），不保存大正文
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.audit import digest_of
from app.core.errors import DomainError

DEFAULT_TTL = timedelta(hours=24)
MIN_KEY_LENGTH = 8
MAX_KEY_LENGTH = 128


@dataclass(frozen=True)
class IdempotentOutcome:
    status: int
    body: dict[str, Any]
    replayed: bool


def validate_key(key: str | None) -> str:
    """校验 Idempotency-Key 请求头。"""
    if key is None or key == "":
        raise DomainError(400, "BAD_INPUT", "缺少 Idempotency-Key 请求头", field="Idempotency-Key")
    if not (MIN_KEY_LENGTH <= len(key) <= MAX_KEY_LENGTH):
        raise DomainError(
            400,
            "BAD_INPUT",
            f"Idempotency-Key 长度须在 {MIN_KEY_LENGTH}-{MAX_KEY_LENGTH} 之间",
            field="Idempotency-Key",
        )
    return key


def payload_digest(operation: str, payload: Any) -> str:
    """对操作与请求正文做稳定摘要。"""
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
    return digest_of(operation, canonical)


def execute_idempotent(
    session: Session,
    *,
    tenant_id: UUID,
    org_id: UUID,
    principal: str,
    operation: str,
    request_key: str,
    payload: Any,
    handler: Callable[[], tuple[int, dict[str, Any]]],
    ttl: timedelta = DEFAULT_TTL,
) -> IdempotentOutcome:
    """在调用方事务内执行幂等写操作。

    handler 必须只做数据库内的工作，返回 (HTTP 状态码, 响应体)。
    响应体应保持精简，仅包含对业务资源的引用。
    """
    key = validate_key(request_key)
    digest = payload_digest(operation, payload)
    now = datetime.now(UTC)
    expires_at = now + ttl

    # 插入登记与执行副作用放在同一保存点内：handler 失败时一并回滚，
    # 不留下占用该键的半成品记录；成功时随外层事务提交并生效。
    with session.begin_nested():
        inserted_id = session.execute(
            text(
                """
                INSERT INTO gov.request_record
                  (tenant_id, org_id, principal, operation, request_key, digest, expires_at)
                VALUES (:tenant, :org, :principal, :operation, :key, :digest, :expires)
                ON CONFLICT (tenant_id, org_id, principal, operation, request_key) DO NOTHING
                RETURNING id
                """
            ),
            {
                "tenant": str(tenant_id),
                "org": str(org_id),
                "principal": principal,
                "operation": operation,
                "key": key,
                "digest": digest,
                "expires": expires_at,
            },
        ).scalar_one_or_none()

        if inserted_id is not None:
            status, body = handler()
            session.execute(
                text(
                    """
                    UPDATE gov.request_record
                    SET status = :status, result_ref = CAST(:result_ref AS jsonb)
                    WHERE tenant_id = :tenant AND id = :id
                    """
                ),
                {
                    "status": status,
                    "result_ref": json.dumps(body, ensure_ascii=False),
                    "tenant": str(tenant_id),
                    "id": str(inserted_id),
                },
            )
            return IdempotentOutcome(status=status, body=body, replayed=False)

    existing = (
        session.execute(
            text(
                """
                SELECT id, digest, status, result_ref, expires_at
                FROM gov.request_record
                WHERE tenant_id = :tenant AND org_id = :org AND principal = :principal
                  AND operation = :operation AND request_key = :key
                FOR UPDATE
                """
            ),
            {
                "tenant": str(tenant_id),
                "org": str(org_id),
                "principal": principal,
                "operation": operation,
                "key": key,
            },
        )
        .mappings()
        .one()
    )

    expired = existing["expires_at"] <= now
    if expired:
        # 超过保留期的键允许重新用于新意图：覆盖登记并执行。
        with session.begin_nested():
            session.execute(
                text(
                    """
                    UPDATE gov.request_record
                    SET digest = :digest, status = NULL, result_ref = NULL, expires_at = :expires
                    WHERE tenant_id = :tenant AND id = :id
                    """
                ),
                {
                    "digest": digest,
                    "expires": expires_at,
                    "tenant": str(tenant_id),
                    "id": str(existing["id"]),
                },
            )
            status, body = handler()
            session.execute(
                text(
                    """
                    UPDATE gov.request_record
                    SET status = :status, result_ref = CAST(:result_ref AS jsonb)
                    WHERE tenant_id = :tenant AND id = :id
                    """
                ),
                {
                    "status": status,
                    "result_ref": json.dumps(body, ensure_ascii=False),
                    "tenant": str(tenant_id),
                    "id": str(existing["id"]),
                },
            )
        return IdempotentOutcome(status=status, body=body, replayed=False)

    if existing["digest"] != digest:
        raise DomainError(409, "CONFLICT", "同一幂等键已用于不同请求载荷，请更换 Idempotency-Key")

    if existing["status"] is None:
        raise DomainError(409, "CONFLICT", "相同请求正在处理中，请稍后按原键重试", retryable=True)

    result = existing["result_ref"]
    if not isinstance(result, dict):
        result = {}
    return IdempotentOutcome(status=int(existing["status"]), body=result, replayed=True)


def get_request_record(
    session: Session,
    *,
    tenant_id: UUID,
    operation: str,
    request_key: str,
) -> dict[str, Any] | None:
    """读取一条幂等登记（供核查与测试使用）。"""
    row = (
        session.execute(
            text(
                """
                SELECT id, org_id, principal, operation, request_key, digest, status,
                       result_ref, expires_at, row_ver
                FROM gov.request_record
                WHERE tenant_id = :tenant AND operation = :operation AND request_key = :key
                """
            ),
            {"tenant": str(tenant_id), "operation": operation, "key": request_key},
        )
        .mappings()
        .first()
    )
    return dict(row) if row else None
