"""P05 全球地图测试。

覆盖：授权范围节点与线路、风险等级/地域同一筛选条件、线路起讫点与运单集合、聚合点
展开节点身份与独立计数、定位数据过期显示末次位置及采集时间、坐标缺失未定位列表且
仍计入授权范围汇总、节点清单导入（含无坐标仓库）与校验、权限组织过滤与分页参数。
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from app.core.storage import LocalObjectStore, compute_checksum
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
            "manifest": f"manifest-mp-{snapshot_id.hex[:6]}",
            "archive": f"archive-mp-{snapshot_id.hex[:6]}",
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
def map_env(app_database: Engine, api_runtime: None) -> dict[str, Any]:
    seeded = Seeded(engine=app_database, tenant_id=uuid.uuid4())
    seeded.create_org("HQ")
    seeded.create_org("OTHER")
    for person in ("viewer", "operator", "noperm", "other_operator", "other_viewer"):
        seeded.create_person(person)
    seeded.grant("viewer", "HQ", "map_viewer", ["map.read"], ["*"])
    seeded.grant("operator", "HQ", "map_operator", ["map.read", "map.import-nodes", "jobs.read"], ["*"])
    seeded.grant("noperm", "HQ", "guest", ["session.read"], ["*"])
    seeded.grant(
        "other_operator", "OTHER", "other_map_operator", ["map.read", "map.import-nodes", "jobs.read"], ["*"]
    )
    seeded.grant("other_viewer", "OTHER", "other_map_viewer", ["map.read"], ["*"])
    t = str(seeded.tenant_id)
    hq = str(seeded.orgs["HQ"])
    other = str(seeded.orgs["OTHER"])
    connector_id = uuid.uuid4()
    batch_id = uuid.uuid4()
    _run(
        seeded,
        """
        INSERT INTO gov.connector
          (tenant_id, id, org_id, source_key, scope_key, secret_ref, schedule, cursor_seq)
        VALUES (:t, :id, :org, 'ERP', 'mp-batch', 'vault://demo/erp', 'daily', 0)
        """,
        {"t": t, "id": str(connector_id), "org": hq},
    )
    _run(
        seeded,
        """
        INSERT INTO gov.batch
          (tenant_id, id, connector_id, checksum, from_seq, to_seq, expected, actual, state)
        VALUES (:t, :id, :conn, 'chk-mp', 1, 10, 10, 10, 'ready')
        """,
        {"t": t, "id": str(batch_id), "conn": str(connector_id)},
    )
    sealed_snapshot = _make_snapshot(
        seeded, "HQ", datetime(2026, 12, 20, 12, 0, tzinfo=UTC), batch_id, sealed=True
    )
    unsealed_snapshot = _make_snapshot(
        seeded, "HQ", datetime(2026, 12, 20, 12, 0, tzinfo=UTC), batch_id, sealed=False
    )
    other_snapshot = _make_snapshot(
        seeded, "OTHER", datetime(2026, 12, 20, 12, 0, tzinfo=UTC), batch_id, sealed=True
    )

    def insert_site(
        org_code: str,
        code: str,
        *,
        kind: str = "WH",
        lat: str | None = None,
        lon: str | None = None,
        zone: str = "Asia/Shanghai",
    ) -> uuid.UUID:
        site_id = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO logi.site (tenant_id, id, org_id, code, kind, zone, calendar, lat, lon)
            VALUES (:t, :id, :org, :code, :kind, :zone, 'D', :lat, :lon)
            """,
            {
                "t": t,
                "id": str(site_id),
                "org": str(seeded.orgs[org_code]),
                "code": code,
                "kind": kind,
                "zone": zone,
                "lat": lat,
                "lon": lon,
            },
        )
        return site_id

    s1 = insert_site("HQ", "WH-A", lat="31.30", lon="120.62")
    s2 = insert_site("HQ", "WH-B", lat="31.60", lon="121.00")
    s3 = insert_site("HQ", "WH-C", kind="DC", lat="23.10", lon="113.20")
    s4 = insert_site("HQ", "WH-NOCOORD", lat=None, lon=None)
    so1 = insert_site("OTHER", "WO-1", lat="30.00", lon="110.00")

    def insert_risk(org_code: str, fingerprint: str, level: int, state: str = "open") -> None:
        _run(
            seeded,
            """
            INSERT INTO risk.risk
              (tenant_id, id, org_id, owner_id, fingerprint, level, detected_at,
               closed_at, state, conclusion)
            VALUES (:t, :id, :org, :owner, :fp, :level, :detected,
                    :closed_at, :state, :conclusion)
            """,
            {
                "t": t,
                "id": str(uuid.uuid4()),
                "org": str(seeded.orgs[org_code]),
                "owner": str(seeded.people["operator"]),
                "fp": fingerprint,
                "level": level,
                "detected": datetime(2026, 12, 19, tzinfo=UTC),
                "closed_at": datetime(2026, 12, 19, 1, tzinfo=UTC) if state == "closed" else None,
                "state": state,
                "conclusion": "已关闭误报" if state == "closed" else None,
            },
        )

    insert_risk("HQ", "fp-WH-A-delay", 3)
    insert_risk("HQ", "fp-WH-B-stock", 2)
    insert_risk("HQ", "fp-WH-C-port", 4)
    insert_risk("HQ", "fp-WH-A-closed", 4, state="closed")
    insert_risk("OTHER", "fp-WO-1-other", 4)

    def insert_leg(
        ref_no: str,
        carrier: str,
        mode: str,
        origin_id: uuid.UUID,
        target_id: uuid.UUID,
        *,
        planned_at: datetime,
        eta: datetime | None = None,
        actual_at: datetime | None = None,
        milestones: list[tuple[str, datetime]] | None = None,
    ) -> uuid.UUID:
        shipment_id = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO logi.shipment (tenant_id, id, ref_no, mode, carrier)
            VALUES (:t, :id, :ref, :mode, :carrier)
            """,
            {"t": t, "id": str(shipment_id), "ref": ref_no, "mode": mode, "carrier": carrier},
        )
        leg_id = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO logi.leg
              (tenant_id, id, shipment_id, origin_id, target_id, seq, planned_at, eta, actual_at)
            VALUES (:t, :id, :ship, :origin, :target, 1, :planned, :eta, :actual)
            """,
            {
                "t": t,
                "id": str(leg_id),
                "ship": str(shipment_id),
                "origin": str(origin_id),
                "target": str(target_id),
                "planned": planned_at,
                "eta": eta,
                "actual": actual_at,
            },
        )
        for seq, (location, at) in enumerate(milestones or [], start=1):
            _run(
                seeded,
                """
                INSERT INTO logi.milestone
                  (tenant_id, id, leg_id, seq, location, occurred_at, received_at, zone)
                VALUES (:t, :id, :leg, :seq, :loc, :at, :at, 'Asia/Shanghai')
                """,
                {
                    "t": t,
                    "id": str(uuid.uuid4()),
                    "leg": str(leg_id),
                    "seq": seq,
                    "loc": location,
                    "at": at,
                },
            )
        return leg_id

    def utc(hour: int, minute: int = 0) -> datetime:
        return datetime(2026, 12, 20, hour, minute, tzinfo=UTC)

    leg1 = insert_leg(
        "SHP-MP-01", "C1", "ROAD", s1, s2,
        planned_at=utc(10), eta=utc(18), milestones=[("WH-A", utc(11, 40))],
    )
    leg2 = insert_leg(
        "SHP-MP-02", "C2", "SEA", s2, s3,
        planned_at=utc(6), eta=utc(12), actual_at=utc(11),
        milestones=[("WH-C", utc(11))],
    )
    leg3 = insert_leg(
        "SHP-MP-03", "C3", "ROAD", s1, s3,
        planned_at=utc(2), eta=utc(8), milestones=[("WH-A", utc(6))],
    )
    leg4 = insert_leg(
        "SHP-MP-04", "C4", "ROAD", s3, s1, planned_at=utc(10), eta=utc(18),
    )

    def make_file(csv_text: str, *, org_id: str = hq, tamper: bool = False) -> uuid.UUID:
        file_id = uuid.uuid4()
        data = csv_text.encode("utf-8-sig")
        checksum = compute_checksum(data)
        LocalObjectStore().put_bytes(file_id, data)
        _run(
            seeded,
            """
            INSERT INTO gov.file_ref
              (tenant_id, id, org_id, object_key, digest, classification, retain_until, legal_hold)
            VALUES (:t, :id, :org, :key, :digest, 'node_import', '2027-12-31', false)
            """,
            {
                "t": t,
                "id": str(file_id),
                "org": org_id,
                "key": f"{t}/{org_id}/{file_id}.csv",
                "digest": "0" * 64 if tamper else checksum,
            },
        )
        return file_id

    header = "节点编码,节点类型,时区,日历,纬度,经度\n"
    file_ok = make_file(
        header
        + "NODE-NEW-1,DC,Asia/Shanghai,D,30.50,114.30\n"
        + "NODE-NEW-NOCOORD,WH,Asia/Shanghai,D,,\n"
        + "WH-A,FACTORY,Asia/Shanghai,D,31.30,120.62\n"
    )
    file_bad = make_file(
        header
        + "NODE-BAD-1,WH,Asia/Shanghai,D,91,120\n"
        + "NODE-BAD-2,WH,Asia/Shanghai,D,30,\n"
        + "NODE-BAD-3,WH,Asia/Shanghai,D,30,120\n"
        + "NODE-BAD-3,WH,Asia/Shanghai,D,31,121\n"
    )
    file_other = make_file(header + "NODE-OT-1,WH,Europe/London,D,51.5,-0.12\n", org_id=other)
    file_tamper = make_file(header + "NODE-TAMPER,WH,Asia/Shanghai,D,30,120\n", tamper=True)
    return {
        "seeded": seeded,
        "sealed_snapshot": sealed_snapshot,
        "unsealed_snapshot": unsealed_snapshot,
        "other_snapshot": other_snapshot,
        "sites": {"s1": s1, "s2": s2, "s3": s3, "s4": s4, "so1": so1},
        "legs": {"l1": leg1, "l2": leg2, "l3": leg3, "l4": leg4},
        "files": {"ok": file_ok, "bad": file_bad, "other": file_other, "tamper": file_tamper},
        "tx": t,
        "hq": hq,
        "other": other,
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
        "/api/map" + query,
        token=seeded.token(account, org_codes=[org_code]),
        org_id=seeded.orgs[org_code],
    )


def _import_nodes(
    env: dict[str, Any],
    file_id: uuid.UUID,
    *,
    account: str = "operator",
    org_code: str = "HQ",
    key: str | None = None,
) -> httpx.Response:
    seeded: Seeded = env["seeded"]
    return call(
        "POST",
        "/api/map/import-nodes",
        token=seeded.token(account, org_codes=[org_code]),
        org_id=seeded.orgs[org_code],
        headers={"Idempotency-Key": key or f"k-{uuid.uuid4().hex}"},
        json_body={"file_id": str(file_id)},
    )


def test_map_nodes_routes_clusters_risk_filter_and_unlocated(map_env: dict[str, Any]) -> None:
    seeded: Seeded = map_env["seeded"]
    sites = map_env["sites"]
    legs = map_env["legs"]

    resp = _get(map_env)
    assert resp.status_code == 200, resp.text
    page = resp.json()
    assert page["snapshot_id"] == str(map_env["sealed_snapshot"])
    assert page["as_of"] == "2026-12-20T12:00:00+00:00"
    items = {item["code"]: item for item in page["items"]}
    assert set(items) == {"WH-A", "WH-B", "WH-C", "WH-NOCOORD"}
    a = items["WH-A"]
    assert a["site_id"] == str(sites["s1"])
    assert a["located"] is True
    assert a["lat"] == "31.3" and a["lon"] == "120.62"
    assert a["region"] == "华东"
    assert a["level"] == 3
    assert a["risk_count"] == 1
    assert a["risk_fingerprints"] == ["fp-WH-A-delay"]
    assert a["leg_count"] == 3 and a["waybill_count"] == 3 and a["active_leg_count"] == 3
    assert a["route_count"] == 3
    assert a["digest"].startswith("sha256:")
    b = items["WH-B"]
    assert b["region"] == "华东"
    assert b["level"] == 2
    assert b["leg_count"] == 2 and b["waybill_count"] == 2
    c = items["WH-C"]
    assert c["region"] == "华南"
    assert c["level"] == 4
    assert c["leg_count"] == 3
    nc = items["WH-NOCOORD"]
    assert nc["located"] is False
    assert "lat" not in nc and "lon" not in nc
    assert nc["level"] == 1
    assert nc["region"] is None

    assert [entry["code"] for entry in page["unlocated"]] == ["WH-NOCOORD"]
    assert "坐标缺失" in page["unlocated"][0]["reason"]
    assert "仍计入授权范围汇总" in page["unlocated"][0]["reason"]

    routes = {route["route_key"]: route for route in page["routes"]}
    assert len(routes) == 4
    r12 = routes[f"{sites['s1']}:{sites['s2']}"]
    assert r12["origin_code"] == "WH-A" and r12["target_code"] == "WH-B"
    assert r12["origin_region"] == "华东" and r12["target_region"] == "华东"
    assert r12["level"] == 3
    assert r12["waybill_count"] == 1 and r12["in_transit_count"] == 1
    assert r12["stale_count"] == 0
    wb = r12["waybills"][0]
    assert wb["ref_no"] == "SHP-MP-01" and wb["carrier"] == "C1"
    assert wb["leg_id"] == str(legs["l1"])
    assert wb["status"] == "in_transit"
    assert wb["position_source"] == "milestone"
    assert wb["last_location"] == "WH-A"
    assert wb["last_collected_at"] == "2026-12-20T11:40:00+00:00"
    assert wb["stale"] is False
    r23 = routes[f"{sites['s2']}:{sites['s3']}"]
    assert r23["level"] == 4
    assert r23["waybills"][0]["status"] == "arrived"
    assert r23["waybills"][0]["last_location"] == "WH-C"
    assert r23["waybills"][0]["last_collected_at"] == "2026-12-20T11:00:00+00:00"
    r13 = routes[f"{sites['s1']}:{sites['s3']}"]
    assert r13["level"] == 4
    assert r13["stale_count"] == 1
    stale_wb = r13["waybills"][0]
    assert stale_wb["stale"] is True
    assert stale_wb["last_location"] == "WH-A"
    assert stale_wb["last_collected_at"] == "2026-12-20T06:00:00+00:00"
    assert stale_wb["position_source"] == "milestone"
    r31 = routes[f"{sites['s3']}:{sites['s1']}"]
    assert r31["waybills"][0]["position_source"] == "plan"
    assert r31["waybills"][0]["last_location"] == "WH-C"
    assert r31["waybills"][0]["last_collected_at"] == "2026-12-20T10:00:00+00:00"
    assert r31["waybills"][0]["stale"] is False

    summary = page["summary"]
    assert summary["node_count"] == 4
    assert summary["located_count"] == 3
    assert summary["unlocated_count"] == 1
    assert summary["route_count"] == 4
    assert summary["waybill_count"] == 4
    assert summary["in_transit_count"] == 3
    assert summary["stale_count"] == 1
    assert {"region": "未定位", "node_count": 1} in summary["region_counts"]
    assert "仍计入授权范围汇总" in summary["note"]
    assert set(page["regions"]) == {"华东", "华南"}

    # 风险等级过滤：点位、线路与列表使用同一条件
    level4 = _get(map_env, params={"level": 4}).json()
    assert [item["code"] for item in level4["items"]] == ["WH-C"]
    assert level4["unlocated"] == []
    assert len(level4["routes"]) == 3
    assert all(route["level"] == 4 for route in level4["routes"])
    assert level4["summary"]["node_count"] == 1
    assert level4["summary"]["unlocated_count"] == 0
    level1 = _get(map_env, params={"level": 1}).json()
    assert [item["code"] for item in level1["items"]] == ["WH-NOCOORD"]
    assert len(level1["unlocated"]) == 1
    assert level1["summary"]["unlocated_count"] == 1
    assert level1["routes"] == []

    # 地域过滤：已定位节点/线路按地域；未定位节点仍保留并计入汇总
    east = _get(map_env, params={"region": "华东"}).json()
    assert {item["code"] for item in east["items"]} == {"WH-A", "WH-B", "WH-NOCOORD"}
    assert [entry["code"] for entry in east["unlocated"]] == ["WH-NOCOORD"]
    assert east["summary"]["node_count"] == 3
    assert east["summary"]["located_count"] == 2
    assert east["summary"]["unlocated_count"] == 1
    assert len(east["routes"]) == 4
    assert all(
        route["origin_region"] == "华东" or route["target_region"] == "华东"
        for route in east["routes"]
    )

    # 缩放聚合：低缩放节点重叠聚合，展开列出各节点身份与独立计数；放大后分开
    zoom0 = _get(map_env, params={"zoom": 0}).json()
    clusters0 = {tuple(m["code"] for m in cluster["members"]): cluster for cluster in zoom0["clusters"]}
    pair = clusters0[("WH-A", "WH-B")]
    assert pair["node_count"] == 2
    member_a = next(m for m in pair["members"] if m["code"] == "WH-A")
    member_b = next(m for m in pair["members"] if m["code"] == "WH-B")
    assert member_a["leg_count"] == 3 and member_a["waybill_count"] == 3 and member_a["risk_count"] == 1
    assert member_b["leg_count"] == 2 and member_b["waybill_count"] == 2 and member_b["risk_count"] == 1
    assert ("WH-C",) in clusters0
    zoom4 = _get(map_env, params={"zoom": 4}).json()
    assert all(cluster["node_count"] == 1 for cluster in zoom4["clusters"])
    assert len(zoom4["clusters"]) == 3

    other = _get(map_env, account="other_viewer", org_code="OTHER").json()
    assert [item["code"] for item in other["items"]] == ["WO-1"]
    assert other["items"][0]["level"] == 4
    assert other["routes"] == []
    assert other["snapshot_id"] == str(map_env["other_snapshot"])
    del seeded


def test_map_time_filter_pagination_permissions_and_validation(map_env: dict[str, Any]) -> None:
    seeded: Seeded = map_env["seeded"]
    sites = map_env["sites"]

    # 时间窗口按线路末次采集时间过滤
    window = _get(
        map_env,
        params={
            "from_at": "2026-12-20T05:00:00+00:00",
            "to_at": "2026-12-20T11:15:00+00:00",
        },
    ).json()
    route_refs = {
        (route["origin_code"], route["target_code"]): route for route in window["routes"]
    }
    assert ("WH-A", "WH-B") not in route_refs  # 11:40 超出窗口
    assert ("WH-B", "WH-C") in route_refs  # 11:00 arrived
    assert ("WH-A", "WH-C") in route_refs  # 06:00 stale
    assert ("WH-C", "WH-A") in route_refs  # 10:00 plan
    assert window["summary"]["route_count"] == 3

    # 节点分页与稳定顺序，汇总不随分页变化
    full = _get(map_env).json()
    collected: list[str] = []
    cursor: str | None = None
    for _ in range(5):
        params: dict[str, Any] = {"limit": 1}
        if cursor:
            params["cursor"] = cursor
        page = _get(map_env, params=params).json()
        collected.extend(item["code"] for item in page["items"])
        assert page["summary"]["node_count"] == 4
        cursor = page.get("next_cursor")
        if not cursor:
            break
    assert cursor is None
    assert collected == [item["code"] for item in full["items"]]

    by_id = _get(map_env, params={"id": str(sites["s1"])}).json()
    assert [item["code"] for item in by_id["items"]] == ["WH-A"]
    expected_problem(_get(map_env, params={"id": str(uuid.uuid4())}), 404, "NOT_VISIBLE")
    expected_problem(_get(map_env, account="noperm"), 403, "DENIED")
    expected_problem(
        _get(map_env, params={"snapshot_id": str(map_env["unsealed_snapshot"])}),
        422,
        "RULE_FAILED",
    )
    expected_problem(
        _get(map_env, params={"snapshot_id": str(map_env["other_snapshot"])}),
        404,
        "NOT_VISIBLE",
    )
    expected_problem(_get(map_env, params={"from_at": "2026-12-01T00:00:00"}), 400, "BAD_INPUT")
    expected_problem(
        _get(
            map_env,
            params={
                "from_at": "2026-12-02T00:00:00+00:00",
                "to_at": "2026-12-01T00:00:00+00:00",
            },
        ),
        400,
        "BAD_INPUT",
    )
    expected_problem(_get(map_env, params={"cursor": "bad"}), 400, "BAD_INPUT")
    del seeded


def test_map_import_nodes_with_unlocated_boundary_and_validation(
    map_env: dict[str, Any],
) -> None:
    seeded: Seeded = map_env["seeded"]
    files = map_env["files"]

    expected_problem(_get(map_env, account="noperm"), 403, "DENIED")
    # 未授权/摘要错误/校验失败：零写入
    expected_problem(
        _import_nodes(map_env, files["ok"], account="viewer"), 403, "DENIED"
    )
    expected_problem(
        _import_nodes(map_env, files["other"], account="operator"), 404, "NOT_VISIBLE"
    )
    expected_problem(
        _import_nodes(map_env, uuid.uuid4(), account="operator"), 404, "NOT_VISIBLE"
    )
    expected_problem(
        _import_nodes(map_env, files["tamper"], account="operator"), 422, "RULE_FAILED"
    )
    bad_resp = _import_nodes(map_env, files["bad"], account="operator")
    bad_body = expected_problem(bad_resp, 422, "RULE_FAILED")
    assert "坐标必须成对" in bad_body["message"] or "超出范围" in bad_body["message"]
    node_count_before = _run(
        seeded,
        "SELECT count(*) FROM logi.site WHERE tenant_id = :t AND org_id = :o",
        {"t": str(seeded.tenant_id), "o": str(map_env["hq"])},
    )
    assert node_count_before == 4

    # 正常导入：包含一个无坐标仓库，转入未定位列表且仍计入授权范围汇总
    key = f"import-{uuid.uuid4().hex}"
    imported = _import_nodes(map_env, files["ok"], key=key)
    assert imported.status_code == 202, imported.text
    job_id = imported.json()["job_id"]
    job = call(
        "GET",
        f"/api/jobs/{job_id}",
        token=seeded.token("operator", org_codes=["HQ"]),
        org_id=seeded.orgs["HQ"],
    )
    assert job.status_code == 200, job.text
    result = job.json()
    assert result["state"] == "succeeded"
    assert len(result["result_ids"]) == 3

    page = _get(map_env).json()
    items = {item["code"]: item for item in page["items"]}
    assert set(items) == {"WH-A", "WH-B", "WH-C", "WH-NOCOORD", "NODE-NEW-1", "NODE-NEW-NOCOORD"}
    assert items["WH-A"]["kind"] == "FACTORY"
    new_node = items["NODE-NEW-1"]
    assert new_node["located"] is True
    assert new_node["lat"] == "30.5" and new_node["lon"] == "114.3"
    assert new_node["region"] == "华中"
    assert new_node["level"] == 1
    new_unlocated = items["NODE-NEW-NOCOORD"]
    assert new_unlocated["located"] is False
    assert "lat" not in new_unlocated
    unlocated_codes = {entry["code"] for entry in page["unlocated"]}
    assert unlocated_codes == {"WH-NOCOORD", "NODE-NEW-NOCOORD"}
    summary = page["summary"]
    assert summary["node_count"] == 6
    assert summary["located_count"] == 4
    assert summary["unlocated_count"] == 2
    assert {"region": "未定位", "node_count": 2} in summary["region_counts"]
    assert page["summary"]["note"] and "仍计入授权范围汇总" in page["summary"]["note"]

    # 幂等回放同一键返回同一任务；不同载荷同键 409；重复导入同文件不新增重复节点
    replay = _import_nodes(map_env, files["ok"], key=key)
    assert replay.status_code == 202
    assert replay.json()["job_id"] == job_id
    expected_problem(
        _import_nodes(map_env, files["tamper"], key=key), 409, "CONFLICT"
    )
    again = _import_nodes(map_env, files["ok"])
    assert again.status_code == 202, again.text
    assert (
        _run(
            seeded,
            "SELECT count(*) FROM logi.site WHERE tenant_id = :t AND org_id = :o",
            {"t": str(seeded.tenant_id), "o": str(map_env["hq"])},
        )
        == 6
    )
    audit_rows = [
        row for row in seeded.audit_rows() if row["operation"] == "map.import-nodes"
    ]
    allowed = [row for row in audit_rows if row["decision"] == "allow"]
    assert allowed and "未定位节点 1 个仍计入授权范围汇总" in allowed[0]["reason"]
    # 未定位节点在等级筛选下仍正常计数
    level1 = _get(map_env, params={"level": 1}).json()
    assert {entry["code"] for entry in level1["unlocated"]} == {
        "WH-NOCOORD",
        "NODE-NEW-NOCOORD",
    }
    assert level1["summary"]["unlocated_count"] == 2
    del files
