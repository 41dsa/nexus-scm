"""P35 运输详情测试。

覆盖：按实际发生时间重建运输时间线；保留原计划、前次预测与 ETA 修订历史及来源；
快照截点过滤未来时间线与 ETA 修订；实际签收后停止预测刷新并触发到货对账任务/通知；
联系承运人创建带运单号的核验任务与通知记录，版本冲突、组织隔离与幂等；
晚到位置消息只补历史，不回退已签收状态；过滤分页与参数校验。
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.engine import Engine

from tests.test_identity_audit import Seeded, call, expected_problem


def _run(seeded: Seeded, sql: str, params: dict[str, Any] | None = None) -> Any:
    with seeded.engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :tenant, true)"),
            {"tenant": str(seeded.tenant_id)},
        )
        result = conn.execute(text(sql), params or {})
        try:
            return result.scalar_one_or_none()
        except Exception:
            return None


def _make_snapshot(
    seeded: Seeded, org_code: str, cutoff: datetime, ready_batch: uuid.UUID, *, sealed: bool
) -> uuid.UUID:
    snapshot_id = uuid.uuid4()
    _run(
        seeded,
        """
        INSERT INTO gov.snapshot
          (tenant_id, id, org_id, cutoff, definition, manifest, archive, state)
        VALUES (:t, :id, :org, :cutoff, 'v1', :manifest, :archive, 'building')
        """,
        {
            "t": str(seeded.tenant_id),
            "id": str(snapshot_id),
            "org": str(seeded.orgs[org_code]),
            "cutoff": cutoff,
            "manifest": f"manifest-jn-{snapshot_id.hex[:6]}",
            "archive": f"archive-jn-{snapshot_id.hex[:6]}",
        },
    )
    if sealed:
        _run(
            seeded,
            """
            INSERT INTO plan.member
              (tenant_id, snapshot_id, batch_id, from_seq, to_seq, rev)
            VALUES (:t, :snap, :batch, 1, 10, 'v1')
            """,
            {"t": str(seeded.tenant_id), "snap": str(snapshot_id), "batch": str(ready_batch)},
        )
        _run(
            seeded,
            "UPDATE gov.snapshot SET state = 'sealed' WHERE tenant_id = :t AND id = :id",
            {"t": str(seeded.tenant_id), "id": str(snapshot_id)},
        )
    return snapshot_id


@pytest.fixture
def journey_env(app_database: Engine, api_runtime: None) -> dict[str, Any]:
    seeded = Seeded(engine=app_database, tenant_id=uuid.uuid4())
    seeded.create_org("HQ")
    seeded.create_org("OTHER")
    for person in ("viewer", "operator", "noperm", "other_viewer"):
        seeded.create_person(person)
    seeded.grant("viewer", "HQ", "journey_viewer", ["journeys.read"], ["*"])
    seeded.grant(
        "operator",
        "HQ",
        "journey_operator",
        [
            "journeys.read",
            "journeys.contact",
            "jobs.read",
            "events.milestones",
        ],
        ["*"],
    )
    seeded.grant("noperm", "HQ", "guest", ["session.read"], ["*"])
    seeded.grant(
        "other_viewer",
        "OTHER",
        "other_journey_viewer",
        ["journeys.read", "journeys.contact", "jobs.read"],
        ["*"],
    )
    t = str(seeded.tenant_id)
    hq = str(seeded.orgs["HQ"])
    connector_id = uuid.uuid4()
    batch_id = uuid.uuid4()
    _run(
        seeded,
        """
        INSERT INTO gov.connector
          (tenant_id, id, org_id, source_key, scope_key, secret_ref, schedule, cursor_seq)
        VALUES (:t, :id, :org, 'TMS', 'jn-batch', 'vault://demo/tms', 'daily', 0)
        """,
        {"t": t, "id": str(connector_id), "org": hq},
    )
    _run(
        seeded,
        """
        INSERT INTO gov.batch
          (tenant_id, id, connector_id, checksum, from_seq, to_seq, expected, actual, state)
        VALUES (:t, :id, :conn, 'chk-jn', 1, 10, 10, 10, 'ready')
        """,
        {"t": t, "id": str(batch_id), "conn": str(connector_id)},
    )
    event_batch_id = uuid.uuid4()
    _run(
        seeded,
        """
        INSERT INTO gov.batch
          (tenant_id, id, connector_id, checksum, from_seq, to_seq, expected, actual, state)
        VALUES (:t, :id, :conn, 'chk-jn-events', 1, 10, 10, 0, 'loading')
        """,
        {"t": t, "id": str(event_batch_id), "conn": str(connector_id)},
    )
    latest_snapshot = _make_snapshot(
        seeded, "HQ", datetime(2026, 12, 20, 12, 0, tzinfo=UTC), batch_id, sealed=True
    )
    early_snapshot = _make_snapshot(
        seeded, "HQ", datetime(2026, 12, 20, 9, 0, tzinfo=UTC), batch_id, sealed=True
    )
    unsealed_id = _make_snapshot(
        seeded, "HQ", datetime(2026, 12, 20, 12, 0, tzinfo=UTC), batch_id, sealed=False
    )
    other_snapshot = _make_snapshot(
        seeded, "OTHER", datetime(2026, 12, 20, 12, 0, tzinfo=UTC), batch_id, sealed=True
    )

    def insert_site(org_code: str, code: str) -> uuid.UUID:
        site_id = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO logi.site (tenant_id, id, org_id, code, kind, zone, calendar)
            VALUES (:t, :id, :org, :code, 'WH', 'Asia/Shanghai', 'D')
            """,
            {"t": t, "id": str(site_id), "org": str(seeded.orgs[org_code]), "code": code},
        )
        return site_id

    s1 = insert_site("HQ", "SITE-J-1")
    s2 = insert_site("HQ", "SITE-J-2")
    s3 = insert_site("HQ", "SITE-J-3")
    so1 = insert_site("OTHER", "SITE-JO-1")
    so2 = insert_site("OTHER", "SITE-JO-2")

    def insert_shipment(ref_no: str, carrier: str, mode: str = "ROAD") -> uuid.UUID:
        shipment_id = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO logi.shipment (tenant_id, id, ref_no, mode, carrier)
            VALUES (:t, :id, :ref, :mode, :carrier)
            """,
            {"t": t, "id": str(shipment_id), "ref": ref_no, "mode": mode, "carrier": carrier},
        )
        return shipment_id

    def insert_leg(
        shipment_id: uuid.UUID,
        origin_id: uuid.UUID,
        target_id: uuid.UUID,
        *,
        seq: int = 1,
        planned_at: datetime,
        eta: datetime | None = None,
        actual_at: datetime | None = None,
        eta_history: list[dict[str, Any]] | None = None,
        reconcile_state: str = "not_due",
        reconcile_requested_at: datetime | None = None,
    ) -> uuid.UUID:
        leg_id = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO logi.leg
              (tenant_id, id, shipment_id, origin_id, target_id, seq, planned_at, eta,
               actual_at, eta_history, reconcile_state, reconcile_requested_at)
            VALUES (:t, :id, :ship, :origin, :target, :seq, :planned, :eta, :actual,
                    CAST(:history AS jsonb), :reconcile_state, :reconcile_at)
            """,
            {
                "t": t,
                "id": str(leg_id),
                "ship": str(shipment_id),
                "origin": str(origin_id),
                "target": str(target_id),
                "seq": seq,
                "planned": planned_at,
                "eta": eta,
                "actual": actual_at,
                "history": json.dumps(eta_history or [], ensure_ascii=False),
                "reconcile_state": reconcile_state,
                "reconcile_at": reconcile_requested_at,
            },
        )
        return leg_id

    def insert_milestone(
        leg_id: uuid.UUID,
        seq: int,
        location: str,
        occurred_at: datetime,
        received_at: datetime | None = None,
    ) -> uuid.UUID:
        milestone_id = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO logi.milestone
              (tenant_id, id, leg_id, seq, location, occurred_at, received_at, zone)
            VALUES (:t, :id, :leg, :seq, :loc, :occ, :rec, 'Asia/Shanghai')
            """,
            {
                "t": t,
                "id": str(milestone_id),
                "leg": str(leg_id),
                "seq": seq,
                "loc": location,
                "occ": occurred_at,
                "rec": received_at or occurred_at,
            },
        )
        return milestone_id

    def utc(hour: int, minute: int = 0, day: int = 20) -> datetime:
        return datetime(2026, 12, day, hour, minute, tzinfo=UTC)

    # L1：ETA 两次修订 + 插入顺序/接收时间与发生时间不一致的里程碑
    sh1 = insert_shipment("SHP-J-01", "顺丰模拟")
    l1 = insert_leg(
        sh1,
        s1,
        s2,
        planned_at=utc(10),
        eta=utc(18, 45),
        eta_history=[
            {
                "eta": "2026-12-20T17:30:00+00:00",
                "previous_eta": "2026-12-20T18:00:00+00:00",
                "recorded_at": "2026-12-20T10:30:00+00:00",
                "source": "TMS-EST-001",
            },
            {
                "eta": "2026-12-20T18:45:00+00:00",
                "previous_eta": "2026-12-20T17:30:00+00:00",
                "recorded_at": "2026-12-20T11:15:00+00:00",
                "source": "TMS-EST-002",
            },
        ],
    )
    insert_milestone(l1, 3, "SITE-J-2", utc(11, 20), utc(11, 21))
    insert_milestone(l1, 1, "SITE-J-1", utc(9, 50), utc(11, 30))
    insert_milestone(l1, 2, "SITE-J-3", utc(10, 30), utc(10, 31))

    # L2：已签收并触发到货对账；签收后补传前一日定位只补历史
    sh2 = insert_shipment("SHP-J-02", "中远模拟", "SEA")
    l2 = insert_leg(
        sh2,
        s1,
        s2,
        planned_at=utc(2),
        eta=utc(6, 30),
        actual_at=utc(5, 40),
        eta_history=[
            {
                "eta": "2026-12-20T06:30:00+00:00",
                "previous_eta": "2026-12-20T06:00:00+00:00",
                "recorded_at": "2026-12-20T03:00:00+00:00",
                "source": "TMS-EST-005",
            }
        ],
        reconcile_state="pending",
        reconcile_requested_at=utc(5, 41),
    )
    insert_milestone(l2, 1, "SITE-J-1", utc(2), utc(2, 1))
    insert_milestone(l2, 2, "SITE-J-2", utc(5, 40), utc(5, 41))
    late_milestone_id = insert_milestone(l2, 3, "SITE-J-1", utc(18, day=19), utc(5, 50))

    # L3：无里程碑，只按原计划与起点展示时间线
    sh3 = insert_shipment("SHP-J-03", "德邦模拟")
    l3 = insert_leg(sh3, s1, s3, planned_at=utc(8), eta=utc(18))

    # L4：用于事件接入 ETA 修订与签收冻结
    sh4 = insert_shipment("SHP-J-04", "安能模拟")
    l4 = insert_leg(sh4, s1, s2, planned_at=utc(10), eta=utc(18))

    # 其他组织运段
    sh_other = insert_shipment("SHP-J-OTHER", "其他承运商")
    l_other = insert_leg(sh_other, so1, so2, planned_at=utc(9), eta=utc(15))
    insert_milestone(l_other, 1, "SITE-JO-1", utc(9, 10), utc(9, 11))

    # L2 预先存在的到货对账任务与通知（模拟实际签收触发结果）
    reconcile_task_id = uuid.uuid4()
    _run(
        seeded,
        """
        INSERT INTO risk.task (tenant_id, id, owner_id, due_at, state, reason)
        VALUES (:t, :id, :owner, :due, 'open', :reason)
        """,
        {
            "t": t,
            "id": str(reconcile_task_id),
            "owner": str(seeded.people["operator"]),
            "due": utc(12),
            "reason": f"journey:{l2}:reconcile 到货对账：运单 SHP-J-02 第1段已签收（中远模拟）",
        },
    )
    reconcile_notice_id = uuid.uuid4()
    _run(
        seeded,
        """
        INSERT INTO risk.notice
          (tenant_id, id, task_id, recipient_id, channel, stage, dedup)
        VALUES (:t, :id, :task, :recipient, 'in_app', 'arrival_reconciliation', :dedup)
        """,
        {
            "t": t,
            "id": str(reconcile_notice_id),
            "task": str(reconcile_task_id),
            "recipient": str(seeded.people["operator"]),
            "dedup": f"arrival-reconciliation:{reconcile_task_id}",
        },
    )
    return {
        "seeded": seeded,
        "latest_snapshot_id": latest_snapshot,
        "early_snapshot_id": early_snapshot,
        "unsealed_snapshot_id": unsealed_id,
        "other_snapshot_id": other_snapshot,
        "connector_id": connector_id,
        "batch_id": batch_id,
        "event_batch_id": event_batch_id,
        "sites": {"s1": s1, "s2": s2, "s3": s3},
        "shipments": {
            "sh1": sh1,
            "sh2": sh2,
            "sh3": sh3,
            "sh4": sh4,
            "other": sh_other,
        },
        "legs": {"l1": l1, "l2": l2, "l3": l3, "l4": l4, "other": l_other},
        "late_milestone_id": late_milestone_id,
        "reconcile_task_id": reconcile_task_id,
        "insert_milestone": insert_milestone,
        "utc": utc,
    }


def _get(
    env: dict[str, Any],
    *,
    account: str = "viewer",
    org_code: str = "HQ",
    params: dict[str, Any] | None = None,
) -> httpx.Response:
    seeded: Seeded = env["seeded"]
    query = ""
    if params:
        from urllib.parse import urlencode

        query = "?" + urlencode({key: value for key, value in params.items() if value is not None})
    return call(
        "GET",
        "/api/journeys" + query,
        token=seeded.token(account, org_codes=[org_code]),
        org_id=seeded.orgs[org_code],
    )


def _contact(
    env: dict[str, Any],
    body: dict[str, Any],
    *,
    account: str = "operator",
    org_code: str = "HQ",
    key: str | None = None,
) -> httpx.Response:
    seeded: Seeded = env["seeded"]
    return call(
        "POST",
        "/api/journeys/contact",
        token=seeded.token(account, org_codes=[org_code]),
        org_id=seeded.orgs[org_code],
        headers={"Idempotency-Key": key or f"k-{uuid.uuid4().hex}"},
        json_body=body,
    )


def _event(
    env: dict[str, Any],
    leg_id: uuid.UUID,
    *,
    event_key: str,
    rev: int,
    occurred_at: datetime,
    location: str,
    eta: datetime | None = None,
    actual_at: datetime | None = None,
) -> httpx.Response:
    seeded: Seeded = env["seeded"]
    payload: dict[str, Any] = {
        "connector_id": str(env["connector_id"]),
        "batch_id": str(env["event_batch_id"]),
        "event_key": event_key,
        "external_key": f"ext-{event_key}",
        "rev": rev,
        "occurred_at": occurred_at.isoformat(),
        "leg_id": str(leg_id),
        "location": location,
        "zone": "Asia/Shanghai",
    }
    if eta is not None:
        payload["eta"] = eta.isoformat()
    if actual_at is not None:
        payload["actual_at"] = actual_at.isoformat()
    return call(
        "POST",
        "/api/events/milestones",
        token=seeded.token("operator", org_codes=["HQ"]),
        org_id=seeded.orgs["HQ"],
        headers={"Idempotency-Key": f"evt-{uuid.uuid4().hex}"},
        json_body=payload,
    )


def test_journeys_timeline_eta_history_signed_freeze_snapshot_and_filters(
    journey_env: dict[str, Any],
) -> None:
    seeded: Seeded = journey_env["seeded"]
    legs = journey_env["legs"]
    shipments = journey_env["shipments"]

    resp = _get(
        journey_env,
        params={"snapshot_id": str(journey_env["latest_snapshot_id"])},
    )
    assert resp.status_code == 200, resp.text
    page = resp.json()
    assert page["snapshot_id"] == str(journey_env["latest_snapshot_id"])
    assert page["as_of"] == "2026-12-20T12:00:00+00:00"
    assert len(page["items"]) == 4
    items = {item["id"]: item for item in page["items"]}
    assert set(items) == {str(legs[key]) for key in ("l1", "l2", "l3", "l4")}
    assert str(legs["other"]) not in items

    # L1：时间线按发生时间排序；原计划/前次预测/当前预测/来源分别保留
    l1 = items[str(legs["l1"])]
    assert l1["leg_id"] == str(legs["l1"])
    assert l1["shipment_id"] == str(shipments["sh1"])
    assert l1["shipment_ref_no"] == "SHP-J-01"
    assert l1["carrier"] == "顺丰模拟"
    assert l1["seq"] == 1
    assert l1["planned_at"] == "2026-12-20T10:00:00+00:00"
    assert l1["eta"] == "2026-12-20T18:45:00+00:00"
    assert l1["previous_eta"] == "2026-12-20T17:30:00+00:00"
    assert l1["eta_update_source"] == "TMS-EST-002"
    assert l1["eta_updated_at"] == "2026-12-20T11:15:00+00:00"
    assert l1["eta_updated_count"] == 2
    assert [rev["eta"] for rev in l1["eta_history"]] == [
        "2026-12-20T17:30:00+00:00",
        "2026-12-20T18:45:00+00:00",
    ]
    assert [rev["source"] for rev in l1["eta_history"]] == ["TMS-EST-001", "TMS-EST-002"]
    assert [event["seq"] for event in l1["timeline"]] == [1, 2, 3]
    assert [event["occurred_at"] for event in l1["timeline"]] == [
        "2026-12-20T09:50:00+00:00",
        "2026-12-20T10:30:00+00:00",
        "2026-12-20T11:20:00+00:00",
    ]
    assert l1["location"] == "SITE-J-2"
    assert l1["occurred_at"] == "2026-12-20T11:20:00+00:00"
    assert l1["arrival_state"] == "in_transit"
    assert l1["prediction_frozen"] is False
    assert l1["reconciliation_state"] == "not_due"
    assert l1["digest"].startswith("sha256:")

    # L2：签收后补传前一日定位只补历史，不回退签收状态；预测冻结且已触发到货对账
    l2 = items[str(legs["l2"])]
    assert l2["arrival_state"] == "signed"
    assert l2["prediction_frozen"] is True
    assert l2["actual_at"] == "2026-12-20T05:40:00+00:00"
    assert l2["location"] == "SITE-J-2"
    assert l2["occurred_at"] == "2026-12-20T05:40:00+00:00"
    assert l2["reconciliation_state"] == "pending"
    assert l2["reconcile_requested_at"] == "2026-12-20T05:41:00+00:00"
    assert l2["eta"] == "2026-12-20T06:30:00+00:00"
    assert l2["previous_eta"] == "2026-12-20T06:00:00+00:00"
    assert l2["eta_update_source"] == "TMS-EST-005"
    assert [event["seq"] for event in l2["timeline"]] == [3, 1, 2]
    assert l2["timeline"][0]["id"] == str(journey_env["late_milestone_id"])
    assert l2["timeline"][0]["occurred_at"] == "2026-12-19T18:00:00+00:00"
    assert l2["timeline"][0]["received_at"] == "2026-12-20T05:50:00+00:00"
    assert len(l2["contact_tasks"]) == 1
    reconcile_task = l2["contact_tasks"][0]
    assert reconcile_task["id"] == str(journey_env["reconcile_task_id"])
    assert reconcile_task["kind"] == "reconcile"
    assert "到货对账" in reconcile_task["reason"]
    assert "SHP-J-02" in reconcile_task["reason"]
    assert len(l2["notices"]) == 1
    assert l2["notices"][0]["stage"] == "arrival_reconciliation"
    assert l2["notices"][0]["task_id"] == str(journey_env["reconcile_task_id"])

    # L3：无里程碑时按起点与原计划展示，不伪造定位
    l3 = items[str(legs["l3"])]
    assert l3["has_milestones"] is False
    assert l3["timeline"] == []
    assert l3["location"] == "SITE-J-1"
    assert l3["occurred_at"] == "2026-12-20T08:00:00+00:00"
    assert l3["arrival_state"] == "in_transit"
    assert l3["prediction_frozen"] is False
    assert l3["eta"] == "2026-12-20T18:00:00+00:00"
    assert "previous_eta" not in l3
    assert "eta_update_source" not in l3

    summary = page["summary"]
    assert summary == {
        "journey_count": 4,
        "signed_count": 1,
        "in_transit_count": 3,
        "eta_updated_count": 2,
        "reconcile_pending_count": 1,
        "contact_task_count": 0,
    }
    assert [shipment["ref_no"] for shipment in page["shipments"]] == [
        "SHP-J-01",
        "SHP-J-02",
        "SHP-J-03",
        "SHP-J-04",
    ]

    # 更早封存截点：未来时间线/ETA 修订不可见，回到首次修订前 ETA
    early = _get(
        journey_env,
        params={"snapshot_id": str(journey_env["early_snapshot_id"])},
    ).json()
    early_items = {item["id"]: item for item in early["items"]}
    early_l1 = early_items[str(legs["l1"])]
    assert early_l1["timeline"] == []
    assert early_l1["has_milestones"] is False
    assert early_l1["eta"] == "2026-12-20T18:00:00+00:00"
    assert "previous_eta" not in early_l1
    assert "eta_update_source" not in early_l1
    assert early_l1["eta_updated_count"] == 0
    assert early_l1["eta_history"] == []
    early_l2 = early_items[str(legs["l2"])]
    assert early_l2["arrival_state"] == "signed"
    assert early_l2["eta_history"][0]["source"] == "TMS-EST-005"
    assert early["as_of"] == "2026-12-20T09:00:00+00:00"
    assert early["summary"]["eta_updated_count"] == 1

    # 过滤、分页、组织隔离与参数校验
    by_shipment = _get(journey_env, params={"shipment_id": str(shipments["sh2"])}).json()
    assert [item["id"] for item in by_shipment["items"]] == [str(legs["l2"])]
    by_leg = _get(journey_env, params={"leg_id": str(legs["l3"])}).json()
    assert [item["id"] for item in by_leg["items"]] == [str(legs["l3"])]
    by_id_ship = _get(journey_env, params={"id": str(shipments["sh4"])}).json()
    assert [item["id"] for item in by_id_ship["items"]] == [str(legs["l4"])]
    expected_problem(_get(journey_env, params={"id": str(uuid.uuid4())}), 404, "NOT_VISIBLE")
    window = _get(
        journey_env,
        params={
            "from_at": "2026-12-20T11:00:00+00:00",
            "to_at": "2026-12-20T12:00:00+00:00",
        },
    ).json()
    assert str(legs["l2"]) not in {item["id"] for item in window["items"]}
    collected: list[str] = []
    cursor: str | None = None
    for _ in range(4):
        params: dict[str, Any] = {"limit": 2}
        if cursor:
            params["cursor"] = cursor
        page_slice = _get(journey_env, params=params).json()
        collected.extend(item["id"] for item in page_slice["items"])
        assert page_slice["summary"]["journey_count"] == 4
        cursor = page_slice.get("next_cursor")
        if not cursor:
            break
    assert cursor is None
    assert collected == [item["id"] for item in page["items"]]
    other = _get(journey_env, account="other_viewer", org_code="OTHER").json()
    assert [item["id"] for item in other["items"]] == [str(legs["other"])]
    assert [shipment["ref_no"] for shipment in other["shipments"]] == ["SHP-J-OTHER"]
    expected_problem(_get(journey_env, account="noperm"), 403, "DENIED")
    expected_problem(
        _get(journey_env, params={"snapshot_id": str(journey_env["unsealed_snapshot_id"])}),
        422,
        "RULE_FAILED",
    )
    expected_problem(
        _get(journey_env, params={"snapshot_id": str(journey_env["other_snapshot_id"])}),
        404,
        "NOT_VISIBLE",
    )
    expected_problem(
        _get(journey_env, params={"from_at": "2026-12-20T00:00:00"}), 400, "BAD_INPUT"
    )
    expected_problem(
        _get(
            journey_env,
            params={
                "from_at": "2026-12-20T02:00:00+00:00",
                "to_at": "2026-12-20T01:00:00+00:00",
            },
        ),
        400,
        "BAD_INPUT",
    )
    expected_problem(_get(journey_env, params={"cursor": "bad"}), 400, "BAD_INPUT")
    del seeded


def test_journeys_contact_creates_waybill_task_notice_with_idempotency_and_conflict(
    journey_env: dict[str, Any],
) -> None:
    seeded: Seeded = journey_env["seeded"]
    legs = journey_env["legs"]
    l1_row = next(
        item for item in _get(journey_env).json()["items"] if item["id"] == str(legs["l1"])
    )
    payload = {
        "id": str(legs["l1"]),
        "expected_version": l1_row["row_ver"],
        "channel": "phone",
        "message": "请核实最新预计到达时间与当前位置",
    }
    expected_problem(
        _contact(journey_env, payload, account="viewer"), 403, "DENIED"
    )
    expected_problem(
        _contact(
            journey_env,
            payload,
            account="other_viewer",
            org_code="OTHER",
        ),
        404,
        "NOT_VISIBLE",
    )
    expected_problem(
        _contact(journey_env, {**payload, "id": str(uuid.uuid4())}), 404, "NOT_VISIBLE"
    )
    expected_problem(
        _contact(journey_env, {**payload, "expected_version": l1_row["row_ver"] + 3}),
        409,
        "CONFLICT",
    )
    no_key = call(
        "POST",
        "/api/journeys/contact",
        token=seeded.token("operator", org_codes=["HQ"]),
        org_id=seeded.orgs["HQ"],
        json_body=payload,
    )
    expected_problem(no_key, 400, "BAD_INPUT")

    key = f"contact-{uuid.uuid4().hex}"
    contacted = _contact(journey_env, payload, key=key)
    assert contacted.status_code == 202, contacted.text
    job_id = contacted.json()["job_id"]
    job = call(
        "GET",
        f"/api/jobs/{job_id}",
        token=seeded.token("operator", org_codes=["HQ"]),
        org_id=seeded.orgs["HQ"],
    )
    assert job.status_code == 200, job.text
    job_body = job.json()
    assert job_body["state"] == "succeeded"
    assert len(job_body["result_ids"]) == 1
    task_id = job_body["result_ids"][0]

    with seeded.engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :tenant, true)"),
            {"tenant": str(seeded.tenant_id)},
        )
        task = conn.execute(
            text(
                "SELECT owner_id, state, reason, due_at FROM risk.task "
                "WHERE tenant_id = :t AND id = :id"
            ),
            {"t": str(seeded.tenant_id), "id": task_id},
        ).one()
        assert task[0] == seeded.people["operator"]
        assert task[1] == "open"
        assert task[2].startswith(f"journey:{legs['l1']}:contact ")
        assert "运单 SHP-J-01 第1段" in task[2]
        assert "顺丰模拟" in task[2]
        assert "phone" in task[2]
        assert "请核实最新预计到达时间与当前位置" in task[2]
        assert task[3] is not None
        notice = conn.execute(
            text(
                "SELECT task_id, recipient_id, channel, stage, dedup, receipt FROM risk.notice "
                "WHERE tenant_id = :t AND task_id = :task"
            ),
            {"t": str(seeded.tenant_id), "task": task_id},
        ).one()
        assert notice[0] == uuid.UUID(task_id)
        assert notice[1] == seeded.people["operator"]
        assert notice[2] == "phone"
        assert notice[3] == "carrier_contact"
        assert notice[4] == f"carrier-contact:{task_id}"
        assert notice[5] is None

    audit_rows = [
        row
        for row in seeded.audit_rows()
        if row["operation"] == "journeys.contact" and row["decision"] == "allow"
    ]
    assert any(
        "请核实最新预计到达时间与当前位置" in row["reason"] and "SHP-J-01" in row["reason"]
        for row in audit_rows
    )

    after = _get(journey_env).json()
    l1_after = next(item for item in after["items"] if item["id"] == str(legs["l1"]))
    assert len(l1_after["contact_tasks"]) == 1
    assert l1_after["contact_tasks"][0]["id"] == task_id
    assert l1_after["contact_tasks"][0]["kind"] == "contact"
    assert l1_after["contact_tasks"][0]["state"] == "open"
    assert len(l1_after["notices"]) == 1
    assert l1_after["notices"][0]["channel"] == "phone"
    assert l1_after["notices"][0]["stage"] == "carrier_contact"
    assert after["summary"]["contact_task_count"] == 1

    # 幂等同键回放：同任务不重复创建；异载荷 409
    replay = _contact(journey_env, payload, key=key)
    assert replay.status_code == 202
    assert replay.json()["job_id"] == job_id
    expected_problem(
        _contact(journey_env, {**payload, "message": "修改后的消息"}, key=key),
        409,
        "CONFLICT",
    )
    after_replay = _get(journey_env).json()
    l1_replay = next(item for item in after_replay["items"] if item["id"] == str(legs["l1"]))
    assert len(l1_replay["contact_tasks"]) == 1
    assert after_replay["summary"]["contact_task_count"] == 1


def test_journeys_event_eta_history_freeze_reconcile_and_late_message_no_regress(
    journey_env: dict[str, Any],
) -> None:
    seeded: Seeded = journey_env["seeded"]
    legs = journey_env["legs"]
    utc = journey_env["utc"]
    l4 = legs["l4"]

    # 新 ETA 修订：保留原计划、前次预测与来源
    first = _event(
        journey_env,
        l4,
        event_key="eta-1",
        rev=1,
        occurred_at=utc(10, 5),
        location="SITE-J-1",
        eta=utc(20),
    )
    assert first.status_code == 200, first.text
    row = next(item for item in _get(journey_env).json()["items"] if item["id"] == str(l4))
    assert row["planned_at"] == "2026-12-20T10:00:00+00:00"
    assert row["eta"] == "2026-12-20T20:00:00+00:00"
    assert row["previous_eta"] == "2026-12-20T18:00:00+00:00"
    assert row["eta_updated_count"] == 1
    assert row["eta_update_source"] == "event:eta-1#rev1"
    assert row["arrival_state"] == "in_transit"
    assert row["prediction_frozen"] is False
    assert row["eta_history"][0]["previous_eta"] == "2026-12-20T18:00:00+00:00"

    second = _event(
        journey_env,
        l4,
        event_key="eta-2",
        rev=2,
        occurred_at=utc(10, 20),
        location="SITE-J-2",
        eta=utc(21),
    )
    assert second.status_code == 200, second.text
    row = next(item for item in _get(journey_env).json()["items"] if item["id"] == str(l4))
    assert row["eta"] == "2026-12-20T21:00:00+00:00"
    assert row["previous_eta"] == "2026-12-20T20:00:00+00:00"
    assert row["eta_updated_count"] == 2
    assert row["eta_update_source"] == "event:eta-2#rev2"
    assert [event["location"] for event in row["timeline"]] == ["SITE-J-1", "SITE-J-2"]

    # 实际签收：停止预测刷新，忽略同事件的 ETA，触发到货对账任务与通知
    third = _event(
        journey_env,
        l4,
        event_key="signed-1",
        rev=3,
        occurred_at=utc(11, 30),
        location="SITE-J-2",
        eta=utc(22),
        actual_at=utc(11, 30),
    )
    assert third.status_code == 200, third.text
    signed_row = next(item for item in _get(journey_env).json()["items"] if item["id"] == str(l4))
    assert signed_row["arrival_state"] == "signed"
    assert signed_row["prediction_frozen"] is True
    assert signed_row["actual_at"] == "2026-12-20T11:30:00+00:00"
    assert signed_row["eta"] == "2026-12-20T21:00:00+00:00"  # 签收后不再刷新预测
    assert signed_row["eta_updated_count"] == 2
    assert signed_row["reconciliation_state"] == "pending"
    assert signed_row["reconcile_requested_at"] is not None
    reconcile_tasks = [
        task for task in signed_row["contact_tasks"] if task["kind"] == "reconcile"
    ]
    assert len(reconcile_tasks) == 1
    assert "到货对账" in reconcile_tasks[0]["reason"]
    assert "SHP-J-04" in reconcile_tasks[0]["reason"]
    assert any(
        notice["stage"] == "arrival_reconciliation" for notice in signed_row["notices"]
    )
    with seeded.engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :tenant, true)"),
            {"tenant": str(seeded.tenant_id)},
        )
        leg_row = conn.execute(
            text(
                "SELECT actual_at, eta, eta_history, reconcile_state FROM logi.leg "
                "WHERE tenant_id = :t AND id = :id"
            ),
            {"t": str(seeded.tenant_id), "id": str(l4)},
        ).one()
        assert leg_row[0] == utc(11, 30)
        assert leg_row[1] == utc(21)
        assert leg_row[3] == "pending"
        assert len(leg_row[2]) == 2

    # 签收完成后补传前一日定位：只补历史，不得把已签收改回运输中
    late = _event(
        journey_env,
        l4,
        event_key="late-1",
        rev=4,
        occurred_at=utc(18, day=19),
        location="SITE-J-1",
        eta=utc(23),
    )
    assert late.status_code == 200, late.text
    late_row = next(item for item in _get(journey_env).json()["items"] if item["id"] == str(l4))
    assert late_row["arrival_state"] == "signed"
    assert late_row["prediction_frozen"] is True
    assert late_row["actual_at"] == "2026-12-20T11:30:00+00:00"
    assert late_row["eta"] == "2026-12-20T21:00:00+00:00"
    assert late_row["eta_updated_count"] == 2
    assert late_row["location"] == "SITE-J-2"
    assert late_row["occurred_at"] == "2026-12-20T11:30:00+00:00"
    assert late_row["timeline"][0]["location"] == "SITE-J-1"
    assert late_row["timeline"][0]["occurred_at"] == "2026-12-19T18:00:00+00:00"
    assert [event["occurred_at"] for event in late_row["timeline"]] == [
        "2026-12-19T18:00:00+00:00",
        "2026-12-20T10:05:00+00:00",
        "2026-12-20T10:20:00+00:00",
        "2026-12-20T11:30:00+00:00",
    ]
    assert len([task for task in late_row["contact_tasks"] if task["kind"] == "reconcile"]) == 1

    # 重复事件返回 duplicate，不重复写里程碑或任务
    duplicate = _event(
        journey_env,
        l4,
        event_key="signed-1",
        rev=3,
        occurred_at=utc(11, 30),
        location="SITE-J-2",
        eta=utc(22),
        actual_at=utc(11, 30),
    )
    assert duplicate.status_code == 200
    assert duplicate.json().get("disposition") == "duplicate" or "duplicate" in duplicate.text
    after_dup = next(item for item in _get(journey_env).json()["items"] if item["id"] == str(l4))
    assert len(after_dup["timeline"]) == 4
    assert len([task for task in after_dup["contact_tasks"] if task["kind"] == "reconcile"]) == 1
