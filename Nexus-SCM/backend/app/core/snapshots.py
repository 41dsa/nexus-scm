"""快照创建、成员挂载、封存、发布与重放。

快照清单由 plan.member 固定来源批次区间；封存后不可修改。
重放读取同一快照成员及对应原始事件，结果可重复。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.orm import Session


def create_snapshot(
    session: Session,
    *,
    tenant_id: UUID,
    org_id: UUID,
    cutoff: datetime,
    definition: str,
    manifest: str,
    archive: str,
) -> UUID:
    return session.execute(
        text(
            """
            INSERT INTO gov.snapshot
              (tenant_id, org_id, cutoff, definition, manifest, archive, state)
            VALUES (:tenant, :org, :cutoff, :definition, :manifest, :archive, 'building')
            RETURNING id
            """
        ),
        {
            "tenant": str(tenant_id),
            "org": str(org_id),
            "cutoff": cutoff,
            "definition": definition,
            "manifest": manifest,
            "archive": archive,
        },
    ).scalar_one()


def add_snapshot_member(
    session: Session,
    *,
    tenant_id: UUID,
    snapshot_id: UUID,
    batch_id: UUID,
    from_seq: int,
    to_seq: int,
    rev: str,
) -> UUID:
    return session.execute(
        text(
            """
            INSERT INTO plan.member
              (tenant_id, snapshot_id, batch_id, from_seq, to_seq, rev)
            VALUES (:tenant, :snapshot, :batch, :from_seq, :to_seq, :rev)
            RETURNING id
            """
        ),
        {
            "tenant": str(tenant_id),
            "snapshot": str(snapshot_id),
            "batch": str(batch_id),
            "from_seq": from_seq,
            "to_seq": to_seq,
            "rev": rev,
        },
    ).scalar_one()


def seal_snapshot(session: Session, *, tenant_id: UUID, snapshot_id: UUID) -> None:
    session.execute(
        text(
            """
            UPDATE gov.snapshot SET state = 'sealed'
            WHERE tenant_id = :tenant AND id = :id
            """
        ),
        {"tenant": str(tenant_id), "id": str(snapshot_id)},
    )


def publish_snapshot(
    session: Session,
    *,
    tenant_id: UUID,
    org_id: UUID,
    area: str,
    snapshot_id: UUID,
) -> UUID:
    return session.execute(
        text(
            """
            INSERT INTO gov.publication (tenant_id, org_id, area, snapshot_id)
            VALUES (:tenant, :org, :area, :snapshot)
            ON CONFLICT (tenant_id, org_id, area)
            DO UPDATE SET snapshot_id = EXCLUDED.snapshot_id
            RETURNING id
            """
        ),
        {
            "tenant": str(tenant_id),
            "org": str(org_id),
            "area": area,
            "snapshot": str(snapshot_id),
        },
    ).scalar_one()


def resolve_publication(
    session: Session, *, tenant_id: UUID, org_id: UUID, area: str
) -> UUID | None:
    return session.execute(
        text(
            """
            SELECT snapshot_id FROM gov.publication
            WHERE tenant_id = :tenant AND org_id = :org AND area = :area
            """
        ),
        {"tenant": str(tenant_id), "org": str(org_id), "area": area},
    ).scalar_one_or_none()


def replay_snapshot(session: Session, *, tenant_id: UUID, snapshot_id: UUID) -> dict[str, Any]:
    """读取冻结快照的成员、批次与原始事件，供历史重放。"""
    snapshot = session.execute(
        text(
            """
            SELECT id, org_id, cutoff, definition, manifest, archive, state
            FROM gov.snapshot WHERE tenant_id = :tenant AND id = :id
            """
        ),
        {"tenant": str(tenant_id), "id": str(snapshot_id)},
    ).first()
    if snapshot is None:
        return {}
    members = session.execute(
        text(
            """
            SELECT batch_id, from_seq, to_seq, rev
            FROM plan.member
            WHERE tenant_id = :tenant AND snapshot_id = :id
            ORDER BY from_seq, batch_id
            """
        ),
        {"tenant": str(tenant_id), "id": str(snapshot_id)},
    ).all()
    batches = session.execute(
        text(
            """
            SELECT b.id, b.connector_id, b.checksum, b.from_seq, b.to_seq,
                   b.expected, b.actual, b.state
            FROM gov.batch b
            JOIN plan.member m
              ON m.tenant_id = b.tenant_id AND m.batch_id = b.id
            WHERE m.tenant_id = :tenant AND m.snapshot_id = :id
            ORDER BY b.from_seq, b.id
            """
        ),
        {"tenant": str(tenant_id), "id": str(snapshot_id)},
    ).all()
    events = session.execute(
        text(
            """
            SELECT r.id, r.batch_id, r.event_key, r.external, r.rev, r.occurred_at,
                   r.object_key, r.checksum
            FROM gov.raw_event r
            JOIN plan.member m
              ON m.tenant_id = r.tenant_id AND m.batch_id = r.batch_id
            WHERE m.tenant_id = :tenant AND m.snapshot_id = :id
            ORDER BY r.created_at, r.id
            """
        ),
        {"tenant": str(tenant_id), "id": str(snapshot_id)},
    ).all()
    return {
        "snapshot": {
            "id": str(snapshot[0]),
            "org_id": str(snapshot[1]),
            "cutoff": snapshot[2].isoformat(),
            "definition": snapshot[3],
            "manifest": snapshot[4],
            "archive": snapshot[5],
            "state": snapshot[6],
        },
        "members": [
            {
                "batch_id": str(row[0]),
                "from_seq": int(row[1]),
                "to_seq": int(row[2]),
                "rev": row[3],
            }
            for row in members
        ],
        "batches": [
            {
                "id": str(row[0]),
                "connector_id": str(row[1]),
                "checksum": row[2],
                "from_seq": int(row[3]),
                "to_seq": int(row[4]),
                "expected": int(row[5]),
                "actual": int(row[6]),
                "state": row[7],
            }
            for row in batches
        ],
        "raw_events": [
            {
                "id": str(row[0]),
                "batch_id": str(row[1]),
                "event_key": row[2],
                "external": row[3],
                "rev": int(row[4]),
                "occurred_at": row[5].isoformat(),
                "object_key": row[6],
                "checksum": row[7],
            }
            for row in events
        ],
    }
