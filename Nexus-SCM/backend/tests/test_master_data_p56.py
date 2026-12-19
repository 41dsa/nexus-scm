"""P56 数据中心 / 主数据测试。"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError

from tests.test_identity_audit import Seeded, call, expected_problem


@pytest.fixture
def md_org(app_database: Engine, api_runtime: None) -> Seeded:
    seeded = Seeded(engine=app_database, tenant_id=uuid.uuid4())
    seeded.create_org("HQ")
    seeded.create_person("author")
    seeded.grant(
        "author",
        "HQ",
        "author",
        ["master-data.read", "master-data.propose", "session.read"],
        ["*"],
    )
    seeded.create_person("reviewer")
    seeded.grant(
        "reviewer",
        "HQ",
        "reviewer",
        ["master-data.read", "master-data.review", "master-data.disable", "session.read"],
        ["*"],
    )
    return seeded


@contextmanager
def _tx(seeded: Seeded) -> Iterator[Any]:
    with seeded.engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :tenant, true)"),
            {"tenant": str(seeded.tenant_id)},
        )
        yield conn


def _create_material(seeded: Seeded, code: str = "MAT-001", uom: str = "EA") -> uuid.UUID:
    material_id = uuid.uuid4()
    with _tx(seeded) as conn:
        conn.execute(
            text(
                """
                INSERT INTO plan.material (tenant_id, id, code, uom, family, valid_from)
                VALUES (:tenant, :id, :code, :uom, 'chip', :vf)
                """
            ),
            {
                "tenant": str(seeded.tenant_id),
                "id": str(material_id),
                "code": code,
                "uom": uom,
                "vf": datetime.now(UTC) - timedelta(days=1),
            },
        )
    return material_id


def _post(
    seeded: Seeded,
    path: str,
    body: dict[str, Any],
    key: str | None = None,
    *,
    account: str = "author",
    trace: str | None = None,
):
    headers = {}
    if key is not None:
        headers["Idempotency-Key"] = key
    if trace:
        headers["X-Trace-Id"] = trace
    return call(
        "POST",
        path,
        token=seeded.token(account, org_codes=["HQ"]),
        org_id=seeded.orgs["HQ"],
        headers=headers,
        json_body=body,
    )


def test_propose_review_updates_material_and_conversion_with_history(md_org: Seeded) -> None:
    seeded = md_org
    material_id = _create_material(seeded)
    effective = datetime.now(UTC) + timedelta(minutes=1)
    proposal = {
        "material_id": str(material_id),
        "external": "EXT-MAT-001",
        "uom": "BOX",
        "factor": "12.500000",
        "valid_from": effective.isoformat(),
    }
    created = _post(seeded, "/api/master-data/propose", proposal, "md-propose-key-0001", trace="tr-propose")
    assert created.status_code == 201, created.text
    change = created.json()
    assert set(change) == {"id", "row_ver", "state", "trace"}
    assert change["state"] == "pending"
    assert change["row_ver"] == 1
    replay = _post(seeded, "/api/master-data/propose", proposal, "md-propose-key-0001")
    assert replay.status_code == 201
    assert replay.json()["id"] == change["id"]

    # GET 显示待审核变更编号与版本
    listed = call(
        "GET",
        "/api/master-data?code=MAT-001",
        token=seeded.token("reviewer", org_codes=["HQ"]),
        org_id=seeded.orgs["HQ"],
    )
    assert listed.status_code == 200, listed.text
    item = listed.json()["items"][0]
    assert item["change_id"] == change["id"]
    assert item["change_version"] == 1
    assert item["external"] == "EXT-MAT-001"
    assert item["state"] == "active"

    # 作者不能审核本人提交的变更
    self_review = _post(
        seeded,
        "/api/master-data/review",
        {"id": change["id"], "expected_version": 1, "verdict": "approve", "reason": "自审"},
        "md-review-key-0000",
        account="author",
        trace="tr-self-review",
    )
    expected_problem(self_review, 403, "DENIED")
    assert any(
        r["decision"] == "deny" and r["operation"] == "master-data.review"
        for r in seeded.audit_rows(trace="tr-self-review")
    )

    # 版本冲突
    stale = _post(
        seeded,
        "/api/master-data/review",
        {"id": change["id"], "expected_version": 9, "verdict": "approve", "reason": "旧版本"},
        "md-review-key-0001",
        account="reviewer",
    )
    conflict = expected_problem(stale, 409, "CONFLICT")
    assert conflict.get("current_version") == 1

    # 审核通过：事务内切换物料单位/生效日并记录换算率
    approved = _post(
        seeded,
        "/api/master-data/review",
        {"id": change["id"], "expected_version": 1, "verdict": "approve", "reason": "核对无误"},
        "md-review-key-0002",
        account="reviewer",
        trace="tr-review-approve",
    )
    assert approved.status_code == 200, approved.text
    result = approved.json()
    assert result["state"] == "approve"
    assert result["row_ver"] == 2

    with _tx(seeded) as conn:
        material = conn.execute(
            text("SELECT uom, valid_from, valid_to FROM plan.material WHERE id = :id"),
            {"id": str(material_id)},
        ).mappings().one()
        conversion = conn.execute(
            text(
                """
                SELECT uom, factor, valid_from, valid_to FROM plan.conversion
                WHERE material_id = :id ORDER BY valid_from
                """
            ),
            {"id": str(material_id)},
        ).mappings().all()
        change_row = conn.execute(
            text(
                "SELECT state, reviewer_id, reason, row_ver FROM plan.material_change WHERE id = :id"
            ),
            {"id": change["id"]},
        ).mappings().one()
    assert material["uom"] == "BOX"
    assert material["valid_from"] == effective
    assert material["valid_to"] is None
    assert len(conversion) == 1
    assert conversion[0]["uom"] == "BOX"
    assert float(conversion[0]["factor"]) == 12.5
    assert conversion[0]["valid_from"] == effective
    assert change_row["state"] == "approve"
    assert change_row["reviewer_id"] == seeded.people["reviewer"]
    assert change_row["reason"] == "核对无误"

    audit_rows = seeded.audit_rows(trace="tr-review-approve")
    assert len(audit_rows) == 1
    assert "uom EA→BOX" in audit_rows[0]["reason"]
    assert "factor 1→12.5" in audit_rows[0]["reason"]
    assert "生效" in audit_rows[0]["reason"]

    # 审核后物料与新换算率可在主数据查询中看到
    after = call(
        "GET",
        "/api/master-data?code=MAT-001",
        token=seeded.token("reviewer", org_codes=["HQ"]),
        org_id=seeded.orgs["HQ"],
    )
    item_after = after.json()["items"][0]
    assert item_after["uom"] == "BOX"
    assert item_after["factor"] == "12.5"
    assert item_after["external"] == "EXT-MAT-001"
    assert "change_id" not in item_after

    # 已审核的变更不能再次审核
    again = _post(
        seeded,
        "/api/master-data/review",
        {"id": change["id"], "expected_version": 2, "verdict": "reject", "reason": "重复审核"},
        "md-review-key-0003",
        account="reviewer",
    )
    expected_problem(again, 409, "CONFLICT")


def test_propose_validation_external_alignment_and_reject(md_org: Seeded) -> None:
    seeded = md_org
    material_a = _create_material(seeded, "MAT-A")
    material_b = _create_material(seeded, "MAT-B")
    effective = datetime.now(UTC) + timedelta(minutes=5)

    # factor 为 0 或非法格式
    zero = {
        "material_id": str(material_a),
        "external": "EXT-A",
        "uom": "BOX",
        "factor": "0",
        "valid_from": effective.isoformat(),
    }
    expected_problem(_post(seeded, "/api/master-data/propose", zero, "md-key-0101"), 422, "RULE_FAILED")
    bad_pattern = {**zero, "factor": "-1"}
    expected_problem(_post(seeded, "/api/master-data/propose", bad_pattern, "md-key-0102"), 400, "BAD_INPUT")
    naive_time = {**zero, "factor": "2", "valid_from": "2026-12-20T10:00:00"}
    expected_problem(_post(seeded, "/api/master-data/propose", naive_time, "md-key-0103"), 400, "BAD_INPUT")
    missing_material = {**zero, "material_id": str(uuid.uuid4()), "factor": "2"}
    expected_problem(
        _post(seeded, "/api/master-data/propose", missing_material, "md-key-0104"), 404, "NOT_VISIBLE"
    )

    # 待审核期间同物料不能再次提交
    first = _post(seeded, "/api/master-data/propose", {**zero, "factor": "2"}, "md-key-0105")
    assert first.status_code == 201
    duplicate_pending = _post(
        seeded, "/api/master-data/propose", {**zero, "factor": "3"}, "md-key-0106"
    )
    expected_problem(duplicate_pending, 409, "CONFLICT")

    # 来源编码 EXT-A 审核通过后，其他物料不能复用该来源映射
    _post(
        seeded,
        "/api/master-data/review",
        {"id": first.json()["id"], "expected_version": 1, "verdict": "approve", "reason": "同意"},
        "md-key-0107",
        account="reviewer",
    )
    conflict_mapping = _post(
        seeded,
        "/api/master-data/propose",
        {
            "material_id": str(material_b),
            "external": "EXT-A",
            "uom": "BOX",
            "factor": "2",
            "valid_from": effective.isoformat(),
        },
        "md-key-0108",
    )
    expected_problem(conflict_mapping, 422, "RULE_FAILED")

    # 驳回流程：驳回不改变物料
    propose_b = {
        "material_id": str(material_b),
        "external": "EXT-B",
        "uom": "CASE",
        "factor": "4",
        "valid_from": effective.isoformat(),
    }
    pending_b = _post(seeded, "/api/master-data/propose", propose_b, "md-key-0109").json()
    rejected = _post(
        seeded,
        "/api/master-data/review",
        {"id": pending_b["id"], "expected_version": 1, "verdict": "reject", "reason": "依据不足"},
        "md-key-0110",
        account="reviewer",
        trace="tr-review-reject",
    )
    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["state"] == "reject"
    with _tx(seeded) as conn:
        mat_b = conn.execute(
            text("SELECT uom FROM plan.material WHERE id = :id"), {"id": str(material_b)}
        ).scalar_one()
        conversions = conn.execute(
            text("SELECT count(*) FROM plan.conversion WHERE material_id = :id"),
            {"id": str(material_b)},
        ).scalar_one()
    assert mat_b == "EA"
    assert conversions == 0
    assert any(
        r["reason"] == "依据不足" and r["operation"] == "master-data.review"
        for r in seeded.audit_rows(trace="tr-review-reject")
    )

    # 驳回后可重新提交
    resubmit = _post(
        seeded,
        "/api/master-data/propose",
        {**propose_b, "factor": "5"},
        "md-key-0111",
    )
    assert resubmit.status_code == 201


def test_disable_preserves_history_and_blocks_new_use(md_org: Seeded) -> None:
    seeded = md_org
    material_id = _create_material(seeded, "MAT-USED")
    # 建立历史交易引用（未交货订单行）
    with _tx(seeded) as conn:
        sales_id = conn.execute(
            text(
                """
                INSERT INTO plan.sales (tenant_id, org_id, customer, period, order_no)
                VALUES (:tenant, :org, '模拟客户', current_date, :no) RETURNING id
                """
            ),
            {"tenant": str(seeded.tenant_id), "org": str(seeded.orgs["HQ"]), "no": "SO-MD-1"},
        ).scalar_one()
        conn.execute(
            text(
                """
                INSERT INTO plan.line
                  (tenant_id, sales_id, material_id, seq, due_at, qty, open_qty)
                VALUES (:tenant, :sales, :material, 1, :due, 10, 10)
                """
            ),
            {
                "tenant": str(seeded.tenant_id),
                "sales": str(sales_id),
                "material": str(material_id),
                "due": datetime.now(UTC) + timedelta(days=1),
            },
        )

    # 物理删除被外键与接口双重阻止
    with pytest.raises(DBAPIError), _tx(seeded) as conn:
        conn.execute(
            text("DELETE FROM plan.material WHERE id = :id"), {"id": str(material_id)}
        )
    token = seeded.token("reviewer", org_codes=["HQ"])
    org = seeded.orgs["HQ"]
    delete_attempt = call(
        "DELETE",
        f"/api/master-data/{material_id}",
        token=token,
        org_id=org,
        headers={"X-Trace-Id": "tr-md-delete"},
    )
    expected_problem(delete_attempt, 403, "DENIED")
    assert any(
        r["decision"] == "deny" and r["operation"] == "master-data.delete"
        for r in seeded.audit_rows(trace="tr-md-delete")
    )

    # 停用：版本冲突后正确停用
    stale = _post(
        seeded,
        "/api/master-data/disable",
        {"id": str(material_id), "expected_version": 9, "reason": "旧版本"},
        "md-disable-key-0001",
        account="reviewer",
    )
    conflict = expected_problem(stale, 409, "CONFLICT")
    assert conflict.get("current_version") == 1
    disabled = _post(
        seeded,
        "/api/master-data/disable",
        {"id": str(material_id), "expected_version": 1, "reason": "物料淘汰"},
        "md-disable-key-0002",
        account="reviewer",
        trace="tr-md-disable",
    )
    assert disabled.status_code == 200, disabled.text
    assert disabled.json()["state"] == "disabled"
    assert disabled.json()["row_ver"] == 2

    listed = call("GET", "/api/master-data?code=MAT-USED", token=token, org_id=org)
    item = listed.json()["items"][0]
    assert item["state"] == "disabled"
    assert item["valid_to"] is not None
    # 历史查询（停用物料仍可查询）；active 筛选不包含
    active = call("GET", "/api/master-data?code=MAT-USED&state=active", token=token, org_id=org)
    assert active.json()["items"] == []
    disabled_list = call(
        "GET", "/api/master-data?code=MAT-USED&state=disabled", token=token, org_id=org
    )
    assert len(disabled_list.json()["items"]) == 1

    # 停用后禁止新提议与新交易使用
    propose_after = _post(
        seeded,
        "/api/master-data/propose",
        {
            "material_id": str(material_id),
            "external": "EXT-USED",
            "uom": "BOX",
            "factor": "2",
            "valid_from": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
        },
        "md-key-0120",
    )
    expected_problem(propose_after, 422, "RULE_FAILED")

    # 新订单事件引用已停用物料应被拒绝
    connector_id = uuid.uuid4()
    batch_id = uuid.uuid4()
    with _tx(seeded) as conn:
        conn.execute(
            text(
                """
                INSERT INTO gov.connector
                  (tenant_id, id, org_id, source_key, scope_key, secret_ref, schedule, cursor_seq)
                VALUES (:tenant, :id, :org, 'ERP', 'md-scope', 'vault://md', 'daily', 0)
                """
            ),
            {"tenant": str(seeded.tenant_id), "id": str(connector_id), "org": str(org)},
        )
        conn.execute(
            text(
                """
                INSERT INTO gov.batch
                  (tenant_id, id, connector_id, checksum, from_seq, to_seq, expected, actual, state)
                VALUES (:tenant, :id, :connector, 'c', 1, 1, 1, 0, 'loading')
                """
            ),
            {
                "tenant": str(seeded.tenant_id),
                "id": str(batch_id),
                "connector": str(connector_id),
            },
        )
    from tests.test_identity_audit import MockIdentityProvider

    reviewer_token = MockIdentityProvider().issue(
        tenant_id=seeded.tenant_id,
        person_id=seeded.people["reviewer"],
        identity_key="reviewer",
        org_ids=[org],
    )
    event = {
        "connector_id": str(connector_id),
        "batch_id": str(batch_id),
        "event_key": "md-disabled-order-1",
        "external_key": "ext-md-disabled-1",
        "rev": 1,
        "occurred_at": datetime.now(UTC).isoformat(),
        "sales_id": str(sales_id),
        "material_id": str(material_id),
        "seq": 2,
        "qty": "5",
        "open_qty": "5",
        "due_at": (datetime.now(UTC) + timedelta(days=2)).isoformat(),
    }
    # 需要 events.orders 权限；审阅人无该权限会 403，这里直接验证禁用物料需有权限者调用
    seeded.grant("reviewer", "HQ", "event_writer", ["events.orders"], ["*"])
    denied_event = _post(seeded, "/api/events/orders", event, "md-evt-key-0001", account="reviewer")
    expected_problem(denied_event, 422, "RULE_FAILED")
    assert "停用" in denied_event.json()["message"]
    del reviewer_token

    # 重复停用保持幂等
    repeat = _post(
        seeded,
        "/api/master-data/disable",
        {"id": str(material_id), "expected_version": 2, "reason": "重复停用"},
        "md-disable-key-0003",
        account="reviewer",
    )
    assert repeat.status_code == 200
    assert repeat.json()["state"] == "disabled"
    assert repeat.json()["row_ver"] == 2


def test_list_master_data_filters_pagination_state_and_permission(md_org: Seeded) -> None:
    seeded = md_org
    for i in range(3):
        _create_material(seeded, f"LIST-{i}")
    material_pending = _create_material(seeded, "PENDING-1")
    pending = _post(
        seeded,
        "/api/master-data/propose",
        {
            "material_id": str(material_pending),
            "external": "EXT-PENDING",
            "uom": "BOX",
            "factor": "3",
            "valid_from": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
        },
        "md-key-0200",
    )
    assert pending.status_code == 201
    token = seeded.token("reviewer", org_codes=["HQ"])
    org = seeded.orgs["HQ"]

    listed = call("GET", "/api/master-data?limit=2", token=token, org_id=org)
    assert listed.status_code == 200, listed.text
    body = listed.json()
    assert len(body["items"]) == 2
    assert {"items", "trace", "as_of", "stale", "redacted"} <= set(body)
    assert body.get("next_cursor")
    seen = {i["id"] for i in body["items"]}
    cursor = body["next_cursor"]
    while cursor:
        page = call("GET", f"/api/master-data?limit=2&cursor={cursor}", token=token, org_id=org)
        for item in page.json()["items"]:
            assert item["id"] not in seen
            seen.add(item["id"])
        cursor = page.json().get("next_cursor")
    assert len(seen) == 4

    pending_list = call("GET", "/api/master-data?state=pending_review", token=token, org_id=org)
    assert [i["id"] for i in pending_list.json()["items"]] == [str(material_pending)]
    by_code = call("GET", "/api/master-data?code=LIST-1", token=token, org_id=org)
    assert [i["code"] for i in by_code.json()["items"]] == ["LIST-1"]
    bad_state = call("GET", "/api/master-data?state=unknown", token=token, org_id=org)
    expected_problem(bad_state, 400, "BAD_INPUT")
    bad_cursor = call("GET", "/api/master-data?cursor=bad", token=token, org_id=org)
    expected_problem(bad_cursor, 400, "BAD_INPUT")

    seeded.create_person("limited")
    seeded.grant("limited", "HQ", "limited", ["session.read"], ["*"])
    denied = call(
        "GET",
        "/api/master-data",
        token=seeded.token("limited", org_codes=["HQ"]),
        org_id=org,
        headers={"X-Trace-Id": "tr-md-denied"},
    )
    expected_problem(denied, 403, "DENIED")
    assert any(
        r["decision"] == "deny" and r["operation"] == "master-data.read"
        for r in seeded.audit_rows(trace="tr-md-denied")
    )
