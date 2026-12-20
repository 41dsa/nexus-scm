"""P33 运输地图测试。

覆盖：计划线路与实际轨迹分别返回、仅使用快照截点前有效定位、定位过期只显示最后
定位及时间且不虚构当前位置、无定位状态仅显示计划线路、序号/时间断点形成无信号区间、
未匹配节点坐标的定位不编造坐标、迟到旧消息不回退当前位置与到达状态、到达状态不回退、
在途时间窗过滤、route/shipment/carrier 过滤、游标分页、组织隔离与权限参数校验。
"""

from __future__ import annotations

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
            "manifest": f"manifest-tr-{snapshot_id.hex[:6]}",
            "archive": f"archive-tr-{snapshot_id.hex[:6]}",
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
def tracking_env(app_database: Engine, api_runtime: None) -> dict[str, Any]:
    seeded = Seeded(engine=app_database, tenant_id=uuid.uuid4())
    seeded.create_org("HQ")
    seeded.create_org("OTHER")
    for person in ("viewer", "noperm", "other_viewer"):
        seeded.create_person(person)
    seeded.grant("viewer", "HQ", "logistics_viewer", ["tracking.read"], ["*"])
    seeded.grant("noperm", "HQ", "guest", ["session.read"], ["*"])
    seeded.grant("other_viewer", "OTHER", "other_viewer", ["tracking.read"], ["*"])
    t = str(seeded.tenant_id)
    hq = str(seeded.orgs["HQ"])
    connector_id = uuid.uuid4()
    batch_id = uuid.uuid4()
    _run(
        seeded,
        """
        INSERT INTO gov.connector
          (tenant_id, id, org_id, source_key, scope_key, secret_ref, schedule, cursor_seq)
        VALUES (:t, :id, :org, 'TMS', 'tr-batch', 'vault://demo/tms', 'daily', 0)
        """,
        {"t": t, "id": str(connector_id), "org": hq},
    )
    _run(
        seeded,
        """
        INSERT INTO gov.batch
          (tenant_id, id, connector_id, checksum, from_seq, to_seq, expected, actual, state)
        VALUES (:t, :id, :conn, 'chk-tr', 1, 10, 10, 10, 'ready')
        """,
        {"t": t, "id": str(batch_id), "conn": str(connector_id)},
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

    def insert_site(org_code: str, code: str, lat: str | None, lon: str | None) -> uuid.UUID:
        site_id = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO logi.site (tenant_id, id, org_id, code, kind, zone, calendar, lat, lon)
            VALUES (:t, :id, :org, :code, 'WH', 'Asia/Shanghai', 'D', :lat, :lon)
            """,
            {
                "t": t,
                "id": str(site_id),
                "org": str(seeded.orgs[org_code]),
                "code": code,
                "lat": lat,
                "lon": lon,
            },
        )
        return site_id

    s1 = insert_site("HQ", "SITE-HQ-1", "31.0", "120.0")
    s2 = insert_site("HQ", "SITE-HQ-2", "32.0", "121.0")
    s3 = insert_site("HQ", "SITE-HQ-3", "31.5", "120.5")
    so1 = insert_site("OTHER", "SITE-OT-1", "30.0", "110.0")
    so2 = insert_site("OTHER", "SITE-OT-2", "30.5", "110.5")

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
    ) -> uuid.UUID:
        leg_id = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO logi.leg
              (tenant_id, id, shipment_id, origin_id, target_id, seq, planned_at, eta, actual_at)
            VALUES (:t, :id, :ship, :origin, :target, :seq, :planned, :eta, :actual)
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

    # L1 定位正常（含未来里程碑 13:00 应被截点过滤）
    sh1 = insert_shipment("SHP-01", "顺丰模拟")
    l1 = insert_leg(sh1, s1, s2, planned_at=utc(10), eta=utc(18))
    insert_milestone(l1, 1, "SITE-HQ-1", utc(10), utc(10, 1))
    insert_milestone(l1, 2, "SITE-HQ-3", utc(11, 30), utc(11, 31))
    m1_future = insert_milestone(l1, 3, "SITE-HQ-2", utc(13), utc(13, 1))

    # L2 定位过期：最后定位 09:00（距截点 180 分钟 > 120），但相邻间隔 180 < 240 无断点
    sh2 = insert_shipment("SHP-02", "中远模拟", "SEA")
    l2 = insert_leg(sh2, s1, s2, planned_at=utc(5, 30), eta=utc(12))
    insert_milestone(l2, 1, "SITE-HQ-1", utc(6), utc(6, 1))
    insert_milestone(l2, 2, "SITE-HQ-3", utc(9), utc(9, 2))

    # L3 序号跳号 + 时间断点（06:00→11:50，seq 1→3），最新 11:50 仍有效
    sh3 = insert_shipment("SHP-03", "中通模拟")
    l3 = insert_leg(sh3, s1, s2, planned_at=utc(6), eta=utc(16))
    insert_milestone(l3, 1, "SITE-HQ-1", utc(6), utc(6, 1))
    insert_milestone(l3, 3, "SITE-HQ-2", utc(11, 50), utc(11, 51))

    # L4 已到达：actual_at 05:40
    sh4 = insert_shipment("SHP-04", "跨越模拟")
    l4 = insert_leg(sh4, s1, s2, planned_at=utc(2), eta=utc(6), actual_at=utc(5, 40))
    insert_milestone(l4, 1, "SITE-HQ-1", utc(2), utc(2, 1))
    insert_milestone(l4, 2, "SITE-HQ-2", utc(5, 40), utc(5, 41))

    # L5 无定位：无任何里程碑
    sh5 = insert_shipment("SHP-05", "德邦模拟")
    l5 = insert_leg(sh5, s1, s3, planned_at=utc(8), eta=utc(18))

    # 其他组织运段
    sh_other = insert_shipment("SHP-OTHER", "其他承运商")
    l_other = insert_leg(sh_other, so1, so2, planned_at=utc(9), eta=utc(15))
    insert_milestone(l_other, 1, "SITE-OT-1", utc(9, 10), utc(9, 11))

    return {
        "seeded": seeded,
        "latest_snapshot_id": latest_snapshot,
        "early_snapshot_id": early_snapshot,
        "unsealed_snapshot_id": unsealed_id,
        "other_snapshot_id": other_snapshot,
        "sites": {"s1": s1, "s2": s2, "s3": s3, "so1": so1, "so2": so2},
        "shipments": {
            "sh1": sh1,
            "sh2": sh2,
            "sh3": sh3,
            "sh4": sh4,
            "sh5": sh5,
            "other": sh_other,
        },
        "legs": {"l1": l1, "l2": l2, "l3": l3, "l4": l4, "l5": l5, "other": l_other},
        "m1_future": m1_future,
        "insert_shipment": insert_shipment,
        "insert_leg": insert_leg,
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
        "/api/tracking" + query,
        token=seeded.token(account, org_codes=[org_code]),
        org_id=seeded.orgs[org_code],
    )


def test_tracking_map_actual_planned_trajectory_stale_gap_and_no_position(
    tracking_env: dict[str, Any],
) -> None:
    legs = tracking_env["legs"]
    sites = tracking_env["sites"]
    resp = _get(tracking_env, params={"snapshot_id": str(tracking_env["latest_snapshot_id"])})
    assert resp.status_code == 200, resp.text
    page = resp.json()
    assert page["snapshot_id"] == str(tracking_env["latest_snapshot_id"])
    assert page["as_of"] == "2026-12-20T12:00:00+00:00"
    assert len(page["items"]) == 5
    items = {item["id"]: item for item in page["items"]}
    assert set(items) == {str(legs[key]) for key in ("l1", "l2", "l3", "l4", "l5")}
    assert str(legs["other"]) not in items

    # L1：定位正常，计划线路与实际轨迹分离，未来 13:00 里程碑不纳入
    l1 = items[str(legs["l1"])]
    assert l1["leg_id"] == str(legs["l1"])
    assert l1["shipment_id"] == str(tracking_env["shipments"]["sh1"])
    assert l1["shipment_ref_no"] == "SHP-01"
    assert l1["carrier"] == "顺丰模拟"
    assert l1["mode"] == "ROAD"
    assert l1["leg_seq"] == 1
    assert l1["shipment_leg_count"] == 1
    assert l1["origin_id"] == str(sites["s1"])
    assert l1["origin_code"] == "SITE-HQ-1"
    assert l1["origin_lat"] == 31.0 and l1["origin_lon"] == 120.0
    assert l1["target_id"] == str(sites["s2"])
    assert l1["target_code"] == "SITE-HQ-2"
    assert l1["target_lat"] == 32.0 and l1["target_lon"] == 121.0
    assert l1["planned_at"] == "2026-12-20T10:00:00+00:00"
    assert l1["eta"] == "2026-12-20T18:00:00+00:00"
    assert "actual_at" not in l1
    assert l1["position_state"] == "live"
    assert l1["stale"] is False
    assert l1["gap"] is False
    assert l1["location"] == "SITE-HQ-3"
    assert l1["observed_at"] == "2026-12-20T11:30:00+00:00"
    assert l1["current_lat"] == 31.5 and l1["current_lon"] == 120.5
    assert [m["seq"] for m in l1["milestones"]] == [1, 2]
    assert [p["label"] for p in l1["planned_trajectory"]] == ["SITE-HQ-1", "SITE-HQ-2"]
    assert l1["planned_trajectory"][0]["lat"] == 31.0
    assert l1["planned_trajectory"][1]["lon"] == 121.0
    assert [p["label"] for p in l1["actual_trajectory"]] == ["SITE-HQ-1", "SITE-HQ-3"]
    assert l1["actual_trajectory"][1]["lat"] == 31.5
    assert l1["actual_trajectory"][1]["site_code"] == "SITE-HQ-3"
    assert l1["digest"].startswith("sha256:")
    assert "定位有效" in l1["freshness_note"]
    assert all(m["id"] != str(tracking_env["m1_future"]) for m in l1["milestones"])

    # L2：定位过期只显示最后定位及时间，不虚构当前位置
    l2 = items[str(legs["l2"])]
    assert l2["position_state"] == "stale"
    assert l2["stale"] is True
    assert l2["gap"] is False
    assert l2["location"] == "SITE-HQ-3"
    assert l2["observed_at"] == "2026-12-20T09:00:00+00:00"
    assert l2["current_lat"] == 31.5 and l2["current_lon"] == 120.5
    assert "仅显示最后定位" in l2["freshness_note"]
    assert "不虚构当前位置" in l2["freshness_note"]
    assert "180 分钟" in l2["freshness_note"]

    # L3：定位断点明确给出无信号区间与坐标，最新定位仍有效
    l3 = items[str(legs["l3"])]
    assert l3["position_state"] == "live"
    assert l3["stale"] is False
    assert l3["gap"] is True
    assert len(l3["gaps"]) == 1
    gap = l3["gaps"][0]
    assert gap["from_at"] == "2026-12-20T06:00:00+00:00"
    assert gap["to_at"] == "2026-12-20T11:50:00+00:00"
    assert "序号断点" in gap["reason"]
    assert "缺失 1 条" in gap["reason"]
    assert "无信号间断 350 分钟" in gap["reason"]
    assert gap["from_lat"] == 31.0 and gap["to_lat"] == 32.0
    assert l3["location"] == "SITE-HQ-2"
    assert l3["observed_at"] == "2026-12-20T11:50:00+00:00"

    # L4：已到达，状态不回退，返回实际到达时间
    l4 = items[str(legs["l4"])]
    assert l4["position_state"] == "arrived"
    assert l4["stale"] is False
    assert l4["gap"] is False
    assert l4["actual_at"] == "2026-12-20T05:40:00+00:00"
    assert l4["location"] == "SITE-HQ-2"
    assert l4["observed_at"] == "2026-12-20T05:40:00+00:00"
    assert "已实际到达" in l4["freshness_note"]

    # L5：无定位，仅返回计划线路，不虚构位置也不编造坐标轨迹
    l5 = items[str(legs["l5"])]
    assert l5["position_state"] == "no_position"
    assert l5["stale"] is False
    assert l5["gap"] is False
    assert "location" not in l5
    assert "observed_at" not in l5
    assert "current_lat" not in l5 and "current_lon" not in l5
    assert l5["actual_trajectory"] == []
    assert l5["milestones"] == []
    assert l5["planned_trajectory"][0]["label"] == "SITE-HQ-1"
    assert l5["planned_trajectory"][1]["label"] == "SITE-HQ-3"
    assert "不虚构当前位置" in l5["freshness_note"]

    # 页面汇总、可选运单与地图节点均限定当前组织
    summary = page["summary"]
    assert summary == {
        "leg_count": 5,
        "in_transit_count": 4,
        "arrived_count": 1,
        "live_count": 2,
        "stale_count": 1,
        "no_position_count": 1,
        "gap_count": 1,
    }
    assert [shipment["ref_no"] for shipment in page["shipments"]] == [
        "SHP-01",
        "SHP-02",
        "SHP-03",
        "SHP-04",
        "SHP-05",
    ]
    assert {site["code"] for site in page["sites"]} == {
        "SITE-HQ-1",
        "SITE-HQ-2",
        "SITE-HQ-3",
    }
    site1 = next(site for site in page["sites"] if site["code"] == "SITE-HQ-1")
    assert site1["lat"] == 31.0 and site1["lon"] == 120.0
    assert page["stale"] is False
    assert page["redacted"] == []


def test_tracking_filters_window_pagination_org_and_snapshot_cutoff(
    tracking_env: dict[str, Any],
) -> None:
    legs = tracking_env["legs"]
    shipments = tracking_env["shipments"]
    seeded: Seeded = tracking_env["seeded"]

    # 路线 / 运单 / 承运商 / id 过滤
    by_shipment = _get(tracking_env, params={"shipment_id": str(shipments["sh3"])}).json()
    assert [item["id"] for item in by_shipment["items"]] == [str(legs["l3"])]
    by_route_ship = _get(tracking_env, params={"route_id": str(shipments["sh2"])}).json()
    assert [item["id"] for item in by_route_ship["items"]] == [str(legs["l2"])]
    by_route_leg = _get(tracking_env, params={"route_id": str(legs["l1"])}).json()
    assert [item["id"] for item in by_route_leg["items"]] == [str(legs["l1"])]
    by_id_ship = _get(tracking_env, params={"id": str(shipments["sh4"])}).json()
    assert [item["id"] for item in by_id_ship["items"]] == [str(legs["l4"])]
    by_carrier = _get(tracking_env, params={"carrier": "顺丰"}).json()
    assert [item["id"] for item in by_carrier["items"]] == [str(legs["l1"])]
    expected_problem(_get(tracking_env, params={"id": str(uuid.uuid4())}), 404, "NOT_VISIBLE")

    # 在途时间窗：只保留窗口内活动运段
    window_noon = _get(
        tracking_env,
        params={
            "from_at": "2026-12-20T11:00:00+00:00",
            "to_at": "2026-12-20T12:00:00+00:00",
        },
    ).json()
    assert {item["id"] for item in window_noon["items"]} == {
        str(legs[key]) for key in ("l1", "l2", "l3", "l5")
    }
    window_early = _get(
        tracking_env,
        params={
            "from_at": "2026-12-20T00:00:00+00:00",
            "to_at": "2026-12-20T03:00:00+00:00",
        },
    ).json()
    assert [item["id"] for item in window_early["items"]] == [str(legs["l4"])]

    # 游标分页顺序稳定不重不漏
    full = _get(tracking_env).json()
    assert len(full["items"]) == 5
    collected: list[str] = []
    cursor: str | None = None
    for _ in range(4):
        params: dict[str, Any] = {"limit": 2}
        if cursor:
            params["cursor"] = cursor
        page = _get(tracking_env, params=params).json()
        collected.extend(item["id"] for item in page["items"])
        assert page["summary"]["leg_count"] == 5
        cursor = page.get("next_cursor")
        if not cursor:
            break
    assert cursor is None
    assert collected == [item["id"] for item in full["items"]]

    # 更早封存截点：未来里程碑不读取；L1 无定位、L2 当时仍有效、L3 当时已过期
    early = _get(
        tracking_env,
        params={"snapshot_id": str(tracking_env["early_snapshot_id"])},
    )
    assert early.status_code == 200, early.text
    early_page = early.json()
    assert early_page["as_of"] == "2026-12-20T09:00:00+00:00"
    early_items = {item["id"]: item for item in early_page["items"]}
    assert early_items[str(legs["l1"])]["position_state"] == "no_position"
    assert "location" not in early_items[str(legs["l1"])]
    assert early_items[str(legs["l1"])]["actual_trajectory"] == []
    assert early_items[str(legs["l2"])]["position_state"] == "live"
    assert early_items[str(legs["l2"])]["stale"] is False
    assert early_items[str(legs["l2"])]["observed_at"] == "2026-12-20T09:00:00+00:00"
    assert early_items[str(legs["l3"])]["position_state"] == "stale"
    assert early_items[str(legs["l3"])]["stale"] is True
    assert early_items[str(legs["l3"])]["observed_at"] == "2026-12-20T06:00:00+00:00"
    assert early_items[str(legs["l4"])]["position_state"] == "arrived"
    assert early_page["summary"]["no_position_count"] == 2

    # 组织隔离
    other = _get(tracking_env, account="other_viewer", org_code="OTHER").json()
    assert [item["id"] for item in other["items"]] == [str(legs["other"])]
    assert [site["code"] for site in other["sites"]] == ["SITE-OT-1", "SITE-OT-2"]
    assert [shipment["ref_no"] for shipment in other["shipments"]] == ["SHP-OTHER"]
    assert other["items"][0]["origin_code"] == "SITE-OT-1"

    # 权限与参数校验
    expected_problem(_get(tracking_env, account="noperm"), 403, "DENIED")
    expected_problem(
        _get(tracking_env, params={"snapshot_id": str(tracking_env["unsealed_snapshot_id"])}),
        422,
        "RULE_FAILED",
    )
    expected_problem(
        _get(tracking_env, params={"snapshot_id": str(tracking_env["other_snapshot_id"])}),
        404,
        "NOT_VISIBLE",
    )
    expected_problem(
        _get(tracking_env, params={"from_at": "2026-12-20T00:00:00"}), 400, "BAD_INPUT"
    )
    expected_problem(
        _get(
            tracking_env,
            params={
                "from_at": "2026-12-20T02:00:00+00:00",
                "to_at": "2026-12-20T01:00:00+00:00",
            },
        ),
        400,
        "BAD_INPUT",
    )
    expected_problem(_get(tracking_env, params={"cursor": "bad"}), 400, "BAD_INPUT")
    del seeded


def test_tracking_restricts_coordinates_and_late_messages_do_not_regress(
    tracking_env: dict[str, Any],
) -> None:
    sites = tracking_env["sites"]
    insert_shipment = tracking_env["insert_shipment"]
    insert_leg = tracking_env["insert_leg"]
    insert_milestone = tracking_env["insert_milestone"]
    utc = tracking_env["utc"]

    # 未匹配节点坐标的定位：保留文本位置，不编造坐标
    unknown_shipment = insert_shipment("SHP-UNK", "测试承运商")
    unknown_leg = insert_leg(
        unknown_shipment, sites["s1"], sites["s2"], planned_at=utc(10), eta=utc(18)
    )
    insert_milestone(unknown_leg, 1, "外协中转仓（无坐标）", utc(11, 50), utc(11, 51))
    # 迟到旧消息先签收再收到旧位置：seq 1/2 较新，seq 0 发生时间更早但接收更晚
    late_shipment = insert_shipment("SHP-LATE", "乱序承运商")
    late_leg = insert_leg(
        late_shipment,
        sites["s1"],
        sites["s2"],
        planned_at=utc(10),
        eta=utc(18),
        actual_at=utc(11, 45),
    )
    insert_milestone(late_leg, 1, "SITE-HQ-1", utc(10, 30), utc(10, 31))
    insert_milestone(late_leg, 2, "SITE-HQ-3", utc(11, 40), utc(11, 41))
    insert_milestone(late_leg, 0, "SITE-HQ-1", utc(10, 0), utc(11, 55))

    # 有效期边界：恰好 120 分钟仍有效，121 分钟过期
    boundary_shipment = insert_shipment("SHP-BND", "边界承运商")
    boundary_leg = insert_leg(
        boundary_shipment, sites["s1"], sites["s2"], planned_at=utc(8), eta=utc(18)
    )
    insert_milestone(boundary_leg, 1, "SITE-HQ-1", utc(10), utc(10, 1))
    over_shipment = insert_shipment("SHP-OVER", "边界承运商")
    over_leg = insert_leg(
        over_shipment, sites["s1"], sites["s2"], planned_at=utc(8), eta=utc(18)
    )
    insert_milestone(over_leg, 1, "SITE-HQ-1", utc(9, 59), utc(10))

    resp = _get(tracking_env)
    assert resp.status_code == 200, resp.text
    items = {item["id"]: item for item in resp.json()["items"]}

    unknown = items[str(unknown_leg)]
    assert unknown["position_state"] == "live"
    assert unknown["location"] == "外协中转仓（无坐标）"
    assert unknown["observed_at"] == "2026-12-20T11:50:00+00:00"
    assert "current_lat" not in unknown and "current_lon" not in unknown
    assert unknown["actual_trajectory"][0]["label"] == "外协中转仓（无坐标）"
    assert "lat" not in unknown["actual_trajectory"][0]
    assert "lon" not in unknown["actual_trajectory"][0]
    assert "site_code" not in unknown["actual_trajectory"][0]
    assert unknown["planned_trajectory"][0]["lat"] == 31.0  # 计划线路来自节点坐标

    late = items[str(late_leg)]
    assert late["position_state"] == "arrived"
    assert late["actual_at"] == "2026-12-20T11:45:00+00:00"
    assert late["location"] == "SITE-HQ-3"  # 迟到 seq0 旧位置不回退当前位置
    assert late["observed_at"] == "2026-12-20T11:40:00+00:00"
    assert [m["seq"] for m in late["milestones"]] == [0, 1, 2]  # 时间线按事件时间排序
    assert late["milestones"][0]["received_at"] == "2026-12-20T11:55:00+00:00"
    assert late["stale"] is False

    assert items[str(boundary_leg)]["position_state"] == "live"
    assert items[str(boundary_leg)]["stale"] is False
    assert items[str(over_leg)]["position_state"] == "stale"
    assert items[str(over_leg)]["stale"] is True
    assert "121 分钟" in items[str(over_leg)]["freshness_note"]
