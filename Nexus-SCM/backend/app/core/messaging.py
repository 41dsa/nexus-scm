"""事务性发件箱与消费去重。

- outbox 与业务记录在同一事务写入；提交成功才算登记成功。
- 投递器按租约领取（FOR UPDATE SKIP LOCKED），失败后按退避重试，收到确认后标记已发。
- 消费端 inbox 与业务副作用在同一事务；唯一键 (tenant, consumer, event_key) 去重。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.orm import Session


@dataclass(frozen=True)
class OutboxMessage:
    id: UUID
    topic: str
    event_key: str
    payload: dict[str, Any]
    attempts: int


def enqueue_outbox(
    session: Session,
    *,
    tenant_id: UUID,
    topic: str,
    event_key: str,
    payload: dict[str, Any],
    available_at: datetime | None = None,
) -> UUID | None:
    """登记待发事件。同事件键重复登记返回 None，不重复投递。"""
    when = available_at or datetime.now(UTC)
    message_id = session.execute(
        text(
            """
            INSERT INTO gov.outbox
              (tenant_id, topic, event_key, payload, attempts, available_at)
            VALUES (:tenant, :topic, :key, CAST(:payload AS jsonb), 0, :available)
            ON CONFLICT (tenant_id, event_key) DO NOTHING
            RETURNING id
            """
        ),
        {
            "tenant": str(tenant_id),
            "topic": topic,
            "key": event_key,
            "payload": json.dumps(payload, ensure_ascii=False),
            "available": when,
        },
    ).scalar_one_or_none()
    return message_id


def claim_outbox(
    session: Session,
    *,
    tenant_id: UUID,
    limit: int = 50,
    lease: timedelta = timedelta(seconds=60),
    now: datetime | None = None,
) -> list[OutboxMessage]:
    """领取一批待发事件并设置租约。

    领取后 available_at 推后到租约到期，避免并发投递器重复处理；
    若进程崩溃，租约到期后会被再次领取。
    """
    at = now or datetime.now(UTC)
    rows = session.execute(
        text(
            """
            SELECT id, topic, event_key, payload, attempts
            FROM gov.outbox
            WHERE tenant_id = :tenant
              AND sent_at IS NULL
              AND available_at <= :now
            ORDER BY available_at, created_at
            LIMIT :limit
            FOR UPDATE SKIP LOCKED
            """
        ),
        {"tenant": str(tenant_id), "now": at, "limit": limit},
    ).mappings().all()

    claimed: list[OutboxMessage] = []
    lease_until = at + lease
    for row in rows:
        attempts = int(row["attempts"]) + 1
        session.execute(
            text(
                """
                UPDATE gov.outbox
                SET attempts = :attempts, available_at = :next
                WHERE tenant_id = :tenant AND id = :id
                """
            ),
            {
                "attempts": attempts,
                "next": lease_until,
                "tenant": str(tenant_id),
                "id": str(row["id"]),
            },
        )
        payload = row["payload"]
        if isinstance(payload, str):
            payload = json.loads(payload)
        claimed.append(
            OutboxMessage(
                id=row["id"],
                topic=row["topic"],
                event_key=row["event_key"],
                payload=payload,
                attempts=attempts,
            )
        )
    return claimed


def mark_outbox_sent(
    session: Session,
    *,
    tenant_id: UUID,
    message_ids: list[UUID],
    now: datetime | None = None,
) -> int:
    """收到消息代理确认后标记已发。"""
    if not message_ids:
        return 0
    at = now or datetime.now(UTC)
    result = session.execute(
        text(
            """
            UPDATE gov.outbox
            SET sent_at = :now
            WHERE tenant_id = :tenant AND id = ANY(:ids) AND sent_at IS NULL
            """
        ),
        {"now": at, "tenant": str(tenant_id), "ids": [str(i) for i in message_ids]},
    )
    return int(result.rowcount or 0)


def consume_inbox(
    session: Session,
    *,
    tenant_id: UUID,
    consumer: str,
    event_key: str,
) -> bool:
    """消费去重。

    返回 True 表示首次消费，调用方应在同一事务内执行副作用；
    返回 False 表示该消费者已处理过该事件，应直接跳过。
    """
    inserted = session.execute(
        text(
            """
            INSERT INTO gov.inbox (tenant_id, consumer, event_key)
            VALUES (:tenant, :consumer, :key)
            ON CONFLICT (tenant_id, consumer, event_key) DO NOTHING
            RETURNING id
            """
        ),
        {"tenant": str(tenant_id), "consumer": consumer, "key": event_key},
    ).scalar_one_or_none()
    return inserted is not None
