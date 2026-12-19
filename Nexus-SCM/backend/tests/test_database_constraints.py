"""数据库约束与触发器反例。

这些防线必须由数据库自己守住，不能只依赖应用层校验。
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError


def _set_tenant(conn, tenant_id: uuid.UUID) -> None:
    conn.execute(
        text("SELECT set_config('app.tenant_id', :t, false)"),
        {"t": str(tenant_id)},
    )


def _seed(conn, tenant_id: uuid.UUID) -> dict[str, uuid]:
    """建立一条最小可用的业务链：组织、人员、物料、仓库、调拨单、审批路由。"""
    org_id = conn.execute(
        text(
            """
            INSERT INTO gov.org (tenant_id, legal_no, code, zone, valid_from)
            VALUES (:t, 'L1', 'C1', 'Asia/Shanghai', now()) RETURNING id
            """
        ),
        {"t": str(tenant_id)},
    ).scalar_one()
    person_a = conn.execute(
        text(
            """
            INSERT INTO gov.person (tenant_id, identity_key, state, valid_from)
            VALUES (:t, 'person-a', 'active', now()) RETURNING id
            """
        ),
        {"t": str(tenant_id)},
    ).scalar_one()
    person_b = conn.execute(
        text(
            """
            INSERT INTO gov.person (tenant_id, identity_key, state, valid_from)
            VALUES (:t, 'person-b', 'active', now()) RETURNING id
            """
        ),
        {"t": str(tenant_id)},
    ).scalar_one()
    material_id = conn.execute(
        text(
            """
            INSERT INTO plan.material (tenant_id, code, uom, family, valid_from)
            VALUES (:t, 'MCU-3201', 'EA', 'chip', now()) RETURNING id
            """
        ),
        {"t": str(tenant_id)},
    ).scalar_one()
    site_a = conn.execute(
        text(
            """
            INSERT INTO logi.site (tenant_id, org_id, code, kind, zone, calendar)
            VALUES (:t, :org, 'WH-A', 'WH', 'Asia/Shanghai', 'D') RETURNING id
            """
        ),
        {"t": str(tenant_id), "org": str(org_id)},
    ).scalar_one()
    site_b = conn.execute(
        text(
            """
            INSERT INTO logi.site (tenant_id, org_id, code, kind, zone, calendar)
            VALUES (:t, :org, 'WH-B', 'WH', 'Asia/Shanghai', 'D') RETURNING id
            """
        ),
        {"t": str(tenant_id), "org": str(org_id)},
    ).scalar_one()
    move_id = conn.execute(
        text(
            """
            INSERT INTO logi.move
              (tenant_id, origin_id, target_id, material_id, ref_no, qty, shipped, received)
            VALUES (:t, :origin, :target, :mat, 'M-700', 700, 700, 0) RETURNING id
            """
        ),
        {
            "t": str(tenant_id),
            "origin": str(site_a),
            "target": str(site_b),
            "mat": str(material_id),
        },
    ).scalar_one()
    route_id = conn.execute(
        text(
            """
            INSERT INTO gov.route (tenant_id, org_id, level, min_amt, currency, steps, valid_from)
            VALUES (:t, :org, 1, 0, 'CNY', '[1]', now()) RETURNING id
            """
        ),
        {"t": str(tenant_id), "org": str(org_id)},
    ).scalar_one()
    supplier_id = conn.execute(
        text(
            """
            INSERT INTO buy.supplier (tenant_id, org_id, legal_no, name, state, valid_from)
            VALUES (:t, :org, '91310000TEST0001', '示例供应商', 'active', now()) RETURNING id
            """
        ),
        {"t": str(tenant_id), "org": str(org_id)},
    ).scalar_one()
    return {
        "org": org_id,
        "person_a": person_a,
        "person_b": person_b,
        "material": material_id,
        "site_a": site_a,
        "site_b": site_b,
        "move": move_id,
        "route": route_id,
        "supplier": supplier_id,
    }


def _pending_approval(conn, tenant_id: uuid.UUID, seed: dict[str, uuid], applicant: str) -> uuid.UUID:
    approval_id = conn.execute(
        text(
            """
            INSERT INTO decide.approval
              (tenant_id, move_id, route_id, applicant_id, digest, chain, state, expires_at)
            VALUES (:t, :move, :route, :person, 'hash', '[1]', 'pending', now() + interval '1 day')
            RETURNING id
            """
        ),
        {
            "t": str(tenant_id),
            "move": str(seed["move"]),
            "route": str(seed["route"]),
            "person": str(seed[applicant]),
        },
    ).scalar_one()
    return approval_id


def test_stock_quantity_check_constraint_rejects_negative_usable(app_database: Engine) -> None:
    """good + blocked + reserved 不得超过该批次总量，违反即拒。"""
    tenant_id = uuid.uuid4()
    with app_database.connect() as conn:
        _set_tenant(conn, tenant_id)
        seed = _seed(conn, tenant_id)
        conn.commit()

        with pytest.raises(DBAPIError) as excinfo:
            conn.execute(
                text(
                    """
                    INSERT INTO logi.stock
                      (tenant_id, site_id, material_id, bin_code, lot, good, blocked, reserved, rev)
                    VALUES (:t, :site, :mat, '01', 'L', 900, 50, 851, 1)
                    """
                ),
                {"t": str(tenant_id), "site": str(seed["site_a"]), "mat": str(seed["material"])},
            )
        assert "stock" in str(excinfo.value).lower()


def test_applicant_cannot_vote_on_own_approval(app_database: Engine) -> None:
    """自批必须被数据库拒绝。"""
    tenant_id = uuid.uuid4()
    with app_database.connect() as conn:
        _set_tenant(conn, tenant_id)
        seed = _seed(conn, tenant_id)
        approval_id = _pending_approval(conn, tenant_id, seed, "person_a")
        conn.commit()

        with pytest.raises(DBAPIError) as excinfo:
            conn.execute(
                text(
                    """
                    INSERT INTO decide.vote (tenant_id, approval_id, reviewer_id, step, verdict, reason)
                    VALUES (:t, :appr, :rev, 1, 'approve', 'self')
                    """
                ),
                {
                    "t": str(tenant_id),
                    "appr": str(approval_id),
                    "rev": str(seed["person_a"]),
                },
            )
        assert "invalid reviewer or state" in str(excinfo.value)


def test_action_cannot_be_created_without_approved_approval(app_database: Engine) -> None:
    """没有生效审批不得产生对外动作。"""
    tenant_id = uuid.uuid4()
    with app_database.connect() as conn:
        _set_tenant(conn, tenant_id)
        seed = _seed(conn, tenant_id)
        approval_id = _pending_approval(conn, tenant_id, seed, "person_a")
        conn.commit()

        with pytest.raises(DBAPIError) as excinfo:
            conn.execute(
                text(
                    """
                    INSERT INTO decide.action
                      (tenant_id, approval_id, request_key, target, seq, payload, state)
                    VALUES (:t, :appr, 'K', 'WMS', 1, '{"kind":"loss","qty":"10"}', 'ready')
                    """
                ),
                {"t": str(tenant_id), "appr": str(approval_id)},
            )
        assert "no active approval" in str(excinfo.value)


def test_approval_cannot_skip_voting(app_database: Engine) -> None:
    """未投票直接改状态必须被拒绝。"""
    tenant_id = uuid.uuid4()
    with app_database.connect() as conn:
        _set_tenant(conn, tenant_id)
        seed = _seed(conn, tenant_id)
        approval_id = _pending_approval(conn, tenant_id, seed, "person_a")
        conn.commit()

        with pytest.raises(DBAPIError) as excinfo:
            conn.execute(
                text("UPDATE decide.approval SET state = 'approved' WHERE id = :id"),
                {"id": str(approval_id)},
            )
        message = str(excinfo.value)
        assert "vote required" in message or "invalid transition" in message


def test_duplicate_request_record_is_rejected(app_database: Engine) -> None:
    """幂等登记：同租户、组织、主体、操作、键唯一。"""
    tenant_id = uuid.uuid4()
    with app_database.connect() as conn:
        _set_tenant(conn, tenant_id)
        seed = _seed(conn, tenant_id)
        conn.execute(
            text(
                """
                INSERT INTO gov.request_record
                  (tenant_id, org_id, principal, operation, request_key, digest, expires_at)
                VALUES (:t, :org, 'tester', 'loss', 'key-0001', 'd', now() + interval '1 day')
                """
            ),
            {"t": str(tenant_id), "org": str(seed["org"])},
        )
        conn.commit()

        with pytest.raises(DBAPIError) as excinfo:
            conn.execute(
                text(
                    """
                    INSERT INTO gov.request_record
                      (tenant_id, org_id, principal, operation, request_key, digest, expires_at)
                    VALUES (:t, :org, 'tester', 'loss', 'key-0001', 'other', now() + interval '1 day')
                    """
                ),
                {"t": str(tenant_id), "org": str(seed["org"])},
            )
        assert "unique" in str(excinfo.value).lower()


def test_append_only_table_rejects_update(app_database: Engine) -> None:
    """只增不改的表必须拒绝更新。"""
    tenant_id = uuid.uuid4()
    with app_database.connect() as conn:
        _set_tenant(conn, tenant_id)
        seed = _seed(conn, tenant_id)
        conn.execute(
            text(
                """
                INSERT INTO gov.audit
                  (tenant_id, actor_id, object_key, operation, decision, reason, trace, digest)
                VALUES (:t, :actor, 'org:' || :obj, 'read', 'allow', 'ok', 'tr-1', 'sha256:x')
                """
            ),
            {
                "t": str(tenant_id),
                "actor": str(seed["person_a"]),
                "obj": str(seed["org"]),
            },
        )
        conn.commit()

        with pytest.raises(DBAPIError) as excinfo:
            conn.execute(
                text("UPDATE gov.audit SET decision = 'deny' WHERE tenant_id = :t"),
                {"t": str(tenant_id)},
            )
        message = str(excinfo.value).lower()
        # 应用账号无 UPDATE 权限；即便有权限，只增触发器也会拒绝。
        assert "permission denied" in message or "append only" in message


def test_audit_rejects_deny_without_reason(app_database: Engine) -> None:
    """拒绝决定必须带理由，否则无法追溯。"""
    tenant_id = uuid.uuid4()
    with app_database.connect() as conn:
        _set_tenant(conn, tenant_id)
        seed = _seed(conn, tenant_id)
        conn.commit()

        with pytest.raises(DBAPIError) as excinfo:
            conn.execute(
                text(
                    """
                    INSERT INTO gov.audit
                      (tenant_id, actor_id, object_key, operation, decision, reason, trace, digest)
                    VALUES (:t, :actor, 'org:1', 'read', 'deny', NULL, 'tr-1', 'sha256:x')
                    """
                ),
                {"t": str(tenant_id), "actor": str(seed["person_a"])},
            )
        assert "audit" in str(excinfo.value).lower()


def test_identity_columns_cannot_be_changed(app_database: Engine) -> None:
    """主键与租户不可改写。"""
    tenant_id = uuid.uuid4()
    with app_database.connect() as conn:
        _set_tenant(conn, tenant_id)
        _seed(conn, tenant_id)
        conn.commit()

        with pytest.raises(DBAPIError) as excinfo:
            conn.execute(
                text("UPDATE buy.supplier SET id = gen_random_uuid() WHERE tenant_id = :t"),
                {"t": str(tenant_id)},
            )
        assert "immutable identity" in str(excinfo.value)


def test_row_version_increments_on_update(app_database: Engine) -> None:
    """乐观锁版本号必须自增。"""
    tenant_id = uuid.uuid4()
    with app_database.connect() as conn:
        _set_tenant(conn, tenant_id)
        _seed(conn, tenant_id)
        conn.commit()

        before = conn.execute(
            text("SELECT row_ver FROM buy.supplier WHERE tenant_id = :t"),
            {"t": str(tenant_id)},
        ).scalar_one()
        conn.execute(
            text("UPDATE buy.supplier SET state = 'review' WHERE tenant_id = :t"),
            {"t": str(tenant_id)},
        )
        after = conn.execute(
            text("SELECT row_ver FROM buy.supplier WHERE tenant_id = :t"),
            {"t": str(tenant_id)},
        ).scalar_one()
        assert after == before + 1


def test_snapshot_must_have_members_before_sealing(app_database: Engine) -> None:
    """空快照不得封存。"""
    tenant_id = uuid.uuid4()
    with app_database.connect() as conn:
        _set_tenant(conn, tenant_id)
        seed = _seed(conn, tenant_id)
        snapshot_id = conn.execute(
            text(
                """
                INSERT INTO gov.snapshot (tenant_id, org_id, cutoff, definition, manifest, archive, state)
                VALUES (:t, :org, now(), 'v1', 'manifest', 'file', 'building') RETURNING id
                """
            ),
            {"t": str(tenant_id), "org": str(seed["org"])},
        ).scalar_one()
        conn.commit()

        with pytest.raises(DBAPIError) as excinfo:
            conn.execute(
                text("UPDATE gov.snapshot SET state = 'sealed' WHERE id = :id"),
                {"id": str(snapshot_id)},
            )
        assert "empty snapshot" in str(excinfo.value)


def test_publication_requires_sealed_snapshot(app_database: Engine) -> None:
    """未封存的快照不得发布。"""
    tenant_id = uuid.uuid4()
    with app_database.connect() as conn:
        _set_tenant(conn, tenant_id)
        seed = _seed(conn, tenant_id)
        snapshot_id = conn.execute(
            text(
                """
                INSERT INTO gov.snapshot (tenant_id, org_id, cutoff, definition, manifest, archive, state)
                VALUES (:t, :org, now(), 'v1', 'manifest', 'file', 'building') RETURNING id
                """
            ),
            {"t": str(tenant_id), "org": str(seed["org"])},
        ).scalar_one()
        conn.commit()

        with pytest.raises(DBAPIError) as excinfo:
            conn.execute(
                text(
                    """
                    INSERT INTO gov.publication (tenant_id, org_id, area, snapshot_id)
                    VALUES (:t, :org, 'AREA', :snap)
                    """
                ),
                {
                    "t": str(tenant_id),
                    "org": str(seed["org"]),
                    "snap": str(snapshot_id),
                },
            )
        assert "unsealed snapshot" in str(excinfo.value)


def test_receipt_cannot_exceed_shipped_quantity(app_database: Engine) -> None:
    """实收不得超过发出数量。"""
    tenant_id = uuid.uuid4()
    with app_database.connect() as conn:
        _set_tenant(conn, tenant_id)
        seed = _seed(conn, tenant_id)
        conn.commit()

        with pytest.raises(DBAPIError) as excinfo:
            conn.execute(
                text(
                    """
                    INSERT INTO logi.receipt (tenant_id, move_id, external, qty, released, rejected, received_at)
                    VALUES (:t, :move, 'RCV-1', 701, 0, 0, now())
                    """
                ),
                {"t": str(tenant_id), "move": str(seed["move"])},
            )
        assert "receipt exceeds shipment" in str(excinfo.value)


def test_receipt_quantity_is_immutable_after_insert(app_database: Engine) -> None:
    """回执数量写入后不得改写。"""
    tenant_id = uuid.uuid4()
    with app_database.connect() as conn:
        _set_tenant(conn, tenant_id)
        seed = _seed(conn, tenant_id)
        conn.execute(
            text(
                """
                INSERT INTO logi.receipt (tenant_id, move_id, external, qty, released, rejected, received_at)
                VALUES (:t, :move, 'RCV-1', 400, 0, 0, now())
                """
            ),
            {"t": str(tenant_id), "move": str(seed["move"])},
        )
        conn.commit()

        with pytest.raises(DBAPIError) as excinfo:
            conn.execute(
                text("UPDATE logi.receipt SET qty = 500 WHERE tenant_id = :t"),
                {"t": str(tenant_id)},
            )
        assert "immutable receipt quantity" in str(excinfo.value)
