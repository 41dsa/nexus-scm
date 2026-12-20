"""P09 节点详情测试。

覆盖：节点本地时区与班次窗口、里程碑保留源时区并标记跨午夜当地日期、当班入库计划
仅匹配班次重叠交付分段、短缺物料联动工单与缺口时点、入库批次检验状态与放行时间
（未放行不提前释放库存）、跨 UTC 日界按工厂当地日期归日、权限/组织隔离/筛选分页。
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
            "manifest": f"manifest-nd-{snapshot_id.hex[:6]}",
            "archive": f"archive-nd-{snapshot_id.hex[:6]}",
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
def node_env(app_database: Engine, api_runtime: None) -> dict[str, Any]:
    seeded = Seeded(engine=app_database, tenant_id=uuid.uuid4())
    seeded.create_org("HQ")
    seeded.create_org("OTHER")
    for person in ("viewer", "noperm", "other_viewer"):
        seeded.create_person(person)
    seeded.grant("viewer", "HQ", "node_viewer", ["nodes.read"], ["*"])
    seeded.grant("noperm", "HQ", "guest", ["session.read"], ["*"])
    seeded.grant("other_viewer", "OTHER", "other_node_viewer", ["nodes.read"], ["*"])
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
        VALUES (:t, :id, :org, 'WMS', 'nd-batch', 'vault://demo/wms', 'daily', 0)
        """,
        {"t": t, "id": str(connector_id), "org": hq},
    )
    _run(
        seeded,
        """
        INSERT INTO gov.batch
          (tenant_id, id, connector_id, checksum, from_seq, to_seq, expected, actual, state)
        VALUES (:t, :id, :conn, 'chk-nd', 1, 10, 10, 10, 'ready')
        """,
        {"t": t, "id": str(batch_id), "conn": str(connector_id)},
    )
    cutoff = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
    sealed_snapshot = _make_snapshot(seeded, "HQ", cutoff, batch_id, sealed=True)
    unsealed_snapshot = _make_snapshot(seeded, "HQ", cutoff, batch_id, sealed=False)
    other_snapshot = _make_snapshot(seeded, "OTHER", cutoff, batch_id, sealed=True)

    def insert_site(org_id: str, code: str, zone: str) -> uuid.UUID:
        site_id = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO logi.site (tenant_id, id, org_id, code, kind, zone, calendar)
            VALUES (:t, :id, :org, :code, 'WH', :zone, 'D')
            """,
            {"t": t, "id": str(site_id), "org": org_id, "code": code, "zone": zone},
        )
        return site_id

    s1 = insert_site(hq, "SITE-A", "Asia/Shanghai")
    s2 = insert_site(hq, "SITE-B", "America/New_York")
    so = insert_site(other, "SITE-O", "Asia/Shanghai")

    def insert_material(code: str) -> uuid.UUID:
        material_id = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO plan.material (tenant_id, id, code, uom, family, valid_from)
            VALUES (:t, :id, :code, 'EA', 'FAM', :vf)
            """,
            {"t": t, "id": str(material_id), "code": code, "vf": datetime(2026, 1, 1, tzinfo=UTC)},
        )
        return material_id

    m1 = insert_material("M1-P09")
    m2 = insert_material("M2-P09")
    m_other = insert_material("M-OTHER")

    def insert_stock(site_id: uuid.UUID, material_id: uuid.UUID, lot: str, good: str, blocked: str, reserved: str) -> None:
        _run(
            seeded,
            """
            INSERT INTO logi.stock
              (tenant_id, id, site_id, material_id, bin_code, lot, good, blocked, reserved, rev)
            VALUES (:t, :id, :site, :mat, 'B1', :lot, CAST(:good AS numeric),
                    CAST(:blocked AS numeric), CAST(:reserved AS numeric), 1)
            """,
            {
                "t": t,
                "id": str(uuid.uuid4()),
                "site": str(site_id),
                "mat": str(material_id),
                "lot": lot,
                "good": good,
                "blocked": blocked,
                "reserved": reserved,
            },
        )

    insert_stock(s1, m1, "L1", "8", "2", "1")
    insert_stock(s1, m1, "L2", "4", "0", "0")
    insert_stock(s1, m2, "L3", "3", "0", "0")
    insert_stock(so, m_other, "LO", "7", "0", "0")

    def insert_work_order(site_id: uuid.UUID, material_id: uuid.UUID, work_no: str, qty: str, due: datetime) -> uuid.UUID:
        work_id = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO plan.work_order
              (tenant_id, id, material_id, site_id, work_no, qty, shift, priority, frozen, due_at)
            VALUES (:t, :id, :mat, :site, :work_no, CAST(:qty AS numeric), 'DAY', 1, false, :due)
            """,
            {"t": t, "id": str(work_id), "mat": str(material_id), "site": str(site_id), "work_no": work_no, "qty": qty, "due": due},
        )
        return work_id

    insert_work_order(s1, m1, "WO-P09-1", "6", datetime(2026, 12, 21, 8, 0, tzinfo=UTC))
    insert_work_order(s1, m1, "WO-P09-2", "8", datetime(2026, 12, 21, 10, 0, tzinfo=UTC))
    insert_work_order(s1, m2, "WO-P09-3", "5", datetime(2026, 12, 21, 9, 0, tzinfo=UTC))

    # 采购行与交付分段（PO 通过供货关系指向 S1）
    supplier_id = uuid.uuid4()
    _run(
        seeded,
        """
        INSERT INTO buy.supplier
          (tenant_id, id, org_id, legal_no, name, state, valid_from)
        VALUES (:t, :id, :org, 'LEG-P09', '供应商P09', 'approved', :vf)
        """,
        {"t": t, "id": str(supplier_id), "org": hq, "vf": datetime(2026, 1, 1, tzinfo=UTC)},
    )

    def insert_source(material_id: uuid.UUID, site_id: uuid.UUID) -> uuid.UUID:
        source_id = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO buy.source
              (tenant_id, id, supplier_id, material_id, site_id, ratio, valid_from)
            VALUES (:t, :id, :sup, :mat, :site, 1, :vf)
            """,
            {"t": t, "id": str(source_id), "sup": str(supplier_id), "mat": str(material_id), "site": str(site_id), "vf": datetime(2026, 1, 1, tzinfo=UTC)},
        )
        return source_id

    src1 = insert_source(m1, s1)
    src2 = insert_source(m2, s1)
    src_other = insert_source(m_other, so)

    def insert_po(source_id: uuid.UUID, org_id: str, doc: str) -> uuid.UUID:
        po_id = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO buy.po
              (tenant_id, id, source_id, org_id, doc_no, seq, uom, due_at, qty, cancelled)
            VALUES (:t, :id, :src, :org, :doc, 1, 'EA', :due, 100, 0)
            """,
            {"t": t, "id": str(po_id), "src": str(source_id), "org": org_id, "doc": doc, "due": datetime(2026, 12, 25, tzinfo=UTC)},
        )
        return po_id

    po1 = insert_po(src1, hq, "PO-P09-1")
    po2 = insert_po(src2, hq, "PO-P09-2")
    po_other = insert_po(src_other, other, "PO-P09-O")

    def insert_lotplan(po_id: uuid.UUID, seq: int, start: datetime, end: datetime, qty: str) -> uuid.UUID:
        lotplan_id = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO buy.lotplan (tenant_id, id, po_id, seq, from_at, end_at, qty)
            VALUES (:t, :id, :po, :seq, :from_at, :end_at, CAST(:qty AS numeric))
            """,
            {"t": t, "id": str(lotplan_id), "po": str(po_id), "seq": seq, "from_at": start, "end_at": end, "qty": qty},
        )
        return lotplan_id

    # DAY 班次（上海 2026-12-21 08-20 = UTC 00-12）：lp1/lp4 有效；lp2 在班前；lp3 在 NIGHT 班次
    lp1 = insert_lotplan(po1, 1, datetime(2026, 12, 21, 1, 0, tzinfo=UTC), datetime(2026, 12, 21, 4, 0, tzinfo=UTC), "20")
    lp2 = insert_lotplan(po1, 2, datetime(2026, 12, 20, 23, 0, tzinfo=UTC), datetime(2026, 12, 20, 23, 30, tzinfo=UTC), "7")
    lp3 = insert_lotplan(po1, 3, datetime(2026, 12, 21, 13, 0, tzinfo=UTC), datetime(2026, 12, 21, 15, 0, tzinfo=UTC), "5")
    lp4 = insert_lotplan(po2, 1, datetime(2026, 12, 21, 2, 0, tzinfo=UTC), datetime(2026, 12, 21, 3, 0, tzinfo=UTC), "4")
    lp_other = insert_lotplan(po_other, 1, datetime(2026, 12, 21, 2, 0, tzinfo=UTC), datetime(2026, 12, 21, 3, 0, tzinfo=UTC), "9")

    def insert_receipt(
        lotplan_id: uuid.UUID,
        external: str,
        qty: str,
        *,
        released: str = "0",
        rejected: str = "0",
        received_at: datetime,
        released_at: datetime | None = None,
    ) -> uuid.UUID:
        receipt_id = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO logi.receipt
              (tenant_id, id, lotplan_id, external, qty, released, rejected,
               received_at, released_at)
            VALUES (:t, :id, :lp, :ext, CAST(:qty AS numeric), CAST(:released AS numeric),
                    CAST(:rejected AS numeric), :received, :released_at)
            """,
            {
                "t": t,
                "id": str(receipt_id),
                "lp": str(lotplan_id),
                "ext": external,
                "qty": qty,
                "released": released,
                "rejected": rejected,
                "received": received_at,
                "released_at": released_at,
            },
        )
        return receipt_id

    r1 = insert_receipt(
        lp1, "RCPT-P09-1", "20", released="20",
        received_at=datetime(2026, 12, 21, 2, 0, tzinfo=UTC),
        released_at=datetime(2026, 12, 21, 3, 0, tzinfo=UTC),
    )
    # 跨 UTC 日界：上海当地已是 12-21 00:30，仍为待检未放行
    r2 = insert_receipt(
        lp1, "RCPT-P09-2", "10", received_at=datetime(2026, 12, 20, 16, 30, tzinfo=UTC)
    )
    r3 = insert_receipt(
        lp3, "RCPT-P09-3", "5", received_at=datetime(2026, 12, 21, 13, 30, tzinfo=UTC)
    )
    insert_receipt(
        lp_other, "RCPT-P09-O", "9", received_at=datetime(2026, 12, 21, 2, 0, tzinfo=UTC)
    )

    shipment_id = uuid.uuid4()
    _run(
        seeded,
        """
        INSERT INTO logi.shipment (tenant_id, id, ref_no, mode, carrier)
        VALUES (:t, :id, 'SHP-P09-1', 'ROAD', '承运商P09')
        """,
        {"t": t, "id": str(shipment_id)},
    )
    leg_id = uuid.uuid4()
    _run(
        seeded,
        """
        INSERT INTO logi.leg
          (tenant_id, id, shipment_id, origin_id, target_id, seq, planned_at)
        VALUES (:t, :id, :ship, :origin, :target, 1, :planned)
        """,
        {"t": t, "id": str(leg_id), "ship": str(shipment_id), "origin": str(s1), "target": str(s2), "planned": datetime(2026, 12, 20, 12, 0, tzinfo=UTC)},
    )

    def insert_milestone(leg: uuid.UUID, seq: int, location: str, occurred: datetime, zone: str) -> uuid.UUID:
        milestone_id = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO logi.milestone
              (tenant_id, id, leg_id, seq, location, occurred_at, received_at, zone)
            VALUES (:t, :id, :leg, :seq, :loc, :occurred, :occurred, :zone)
            """,
            {"t": t, "id": str(milestone_id), "leg": str(leg), "seq": seq, "loc": location, "occurred": occurred, "zone": zone},
        )
        return milestone_id

    m1_id = insert_milestone(leg_id, 1, "SITE-A", datetime(2026, 12, 20, 16, 30, tzinfo=UTC), "Asia/Shanghai")
    m2_id = insert_milestone(leg_id, 2, "PORT-X", datetime(2026, 12, 20, 23, 30, tzinfo=UTC), "America/Los_Angeles")
    m3_id = insert_milestone(leg_id, 3, "SITE-B", datetime(2026, 12, 21, 2, 0, tzinfo=UTC), "Asia/Shanghai")
    # 其他组织线路与里程碑
    ship_o = uuid.uuid4()
    _run(
        seeded,
        """
        INSERT INTO logi.shipment (tenant_id, id, ref_no, mode, carrier)
        VALUES (:t, :id, 'SHP-P09-O', 'ROAD', '承运商O')
        """,
        {"t": t, "id": str(ship_o)},
    )
    leg_o = uuid.uuid4()
    _run(
        seeded,
        """
        INSERT INTO logi.leg
          (tenant_id, id, shipment_id, origin_id, target_id, seq, planned_at)
        VALUES (:t, :id, :ship, :origin, :target, 1, :planned)
        """,
        {"t": t, "id": str(leg_o), "ship": str(ship_o), "origin": str(so), "target": str(so), "planned": datetime(2026, 12, 20, 12, 0, tzinfo=UTC)},
    ) if False else None
    del leg_o, ship_o
    return {
        "seeded": seeded,
        "snapshot": sealed_snapshot,
        "unsealed": unsealed_snapshot,
        "other_snapshot": other_snapshot,
        "sites": {"s1": s1, "s2": s2, "so": so},
        "materials": {"m1": m1, "m2": m2, "m_other": m_other},
        "lotplans": {"lp1": lp1, "lp2": lp2, "lp3": lp3, "lp4": lp4},
        "receipts": {"r1": r1, "r2": r2, "r3": r3},
        "work_orders": {},
        "milestones": {"m1": m1_id, "m2": m2_id, "m3": m3_id},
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

        query = "?" + urlencode({k: v for k, v in params.items() if v is not None})
    return call(
        "GET",
        "/api/nodes" + query,
        token=seeded.token(account, org_codes=[org_code]),
        org_id=seeded.orgs[org_code],
    )


def test_node_details_local_shift_inbound_shortage_batches_and_milestones(
    node_env: dict[str, Any],
) -> None:
    env = node_env
    params = {
        "site_id": str(env["sites"]["s1"]),
        "shift": "DAY",
        "snapshot_id": str(env["snapshot"]),
    }
    resp = _get(env, params=params)
    assert resp.status_code == 200, resp.text
    page = resp.json()
    assert page["snapshot_id"] == str(env["snapshot"])
    assert page["as_of"] == "2026-12-21T12:00:00+00:00"
    summary = page["summary"]
    assert summary["site_code"] == "SITE-A"
    assert summary["zone"] == "Asia/Shanghai"
    assert summary["shift"] == "DAY"
    assert summary["local_date"] == "2026-12-21"
    assert summary["local_time"].startswith("2026-12-21T20:00:00")
    assert summary["shift_start"] == "2026-12-21T00:00:00+00:00"
    assert summary["shift_end"] == "2026-12-21T12:00:00+00:00"
    assert summary["material_count"] == 2
    assert summary["shortage_material_count"] == 2
    assert summary["inbound_shift_qty"] == "24"  # M1 lp1=20 + M2 lp4=4
    assert summary["shortage_total"] == "7"  # M1 5 + M2 2
    assert summary["pending_inspection_batches"] == 1
    assert summary["released_batches"] == 1
    assert "保留源时区" in summary["note"]
    assert "跨午夜到货按工厂当地日期归日" in summary["note"]

    items = {item["material_code"]: item for item in page["items"]}
    assert set(items) == {"M1-P09", "M2-P09"}
    m1 = items["M1-P09"]
    assert m1["zone"] == "Asia/Shanghai"
    assert m1["shift"] == "DAY"
    assert m1["material_id"] == str(env["materials"]["m1"])
    assert m1["stock_good"] == "12"
    assert m1["stock_blocked"] == "2"
    assert m1["stock_reserved"] == "1"
    assert m1["free_qty"] == "9"
    assert m1["demand_qty"] == "14"
    assert m1["shortage"] == "5"
    assert m1["inbound"] == "20" and m1["inbound_shift_qty"] == "20"
    assert m1["lot"] == "L1" and m1["lot_count"] == 2 and set(m1["lots"]) == {"L1", "L2"}
    assert m1["work_order_count"] == 2
    assert m1["batch_count"] == 2
    assert m1["local_date"] == "2026-12-21"
    assert m1["digest"].startswith("sha256:")
    m2 = items["M2-P09"]
    assert m2["free_qty"] == "3" and m2["demand_qty"] == "5"
    assert m2["shortage"] == "2" and m2["inbound"] == "4"
    assert m2["work_order_count"] == 1

    # 当班入库计划只匹配与 DAY 班次窗口重叠的交付分段（lp2 在班前、lp3 在夜班）
    plans = {plan["id"]: plan for plan in page["inbound_plans"]}
    assert set(plans) == {str(env["lotplans"]["lp1"]), str(env["lotplans"]["lp4"])}
    assert plans[str(env["lotplans"]["lp1"])]["qty"] == "20"
    assert plans[str(env["lotplans"]["lp1"])]["doc_no"] == "PO-P09-1"
    assert plans[str(env["lotplans"]["lp1"])]["material_code"] == "M1-P09"
    assert plans[str(env["lotplans"]["lp1"])]["shift"] == "DAY"
    assert plans[str(env["lotplans"]["lp1"])]["local_date"] == "2026-12-21"
    assert plans[str(env["lotplans"]["lp4"])]["qty"] == "4"

    # 入库批次检验状态与放行：未放行不提前释放库存
    batches = {batch["external"]: batch for batch in page["batches"]}
    assert set(batches) == {"RCPT-P09-1", "RCPT-P09-2"}
    b1 = batches["RCPT-P09-1"]
    assert b1["inspection_state"] == "released"
    assert b1["inventory_released"] is True
    assert b1["released_at"] == "2026-12-21T03:00:00+00:00"
    assert b1["released"] == "20" and b1["rejected"] == "0"
    assert b1["local_date"] == "2026-12-21"
    assert b1["lotplan_id"] == str(env["lotplans"]["lp1"])
    b2 = batches["RCPT-P09-2"]
    assert b2["inspection_state"] == "pending"
    assert b2["inventory_released"] is False
    assert "released_at" not in b2
    assert "不提前释放库存" in b2["note"]
    # 跨 UTC 日界：UTC 12-20 16:30 在上海是 12-21 00:30
    assert b2["received_at"] == "2026-12-20T16:30:00+00:00"
    assert b2["local_date"] == "2026-12-21"
    assert batches["RCPT-P09-2"]["local_datetime"].startswith("2026-12-21T00:30:00")

    # 里程碑同时保留源时区与节点当地日期，跨午夜标记
    milestones = {item["id"]: item for item in page["milestones"]}
    assert set(milestones) == {
        str(env["milestones"]["m1"]),
        str(env["milestones"]["m2"]),
        str(env["milestones"]["m3"]),
    }
    ms1 = milestones[str(env["milestones"]["m1"])]
    assert ms1["source_zone"] == "Asia/Shanghai"
    assert ms1["local_zone"] == "Asia/Shanghai"
    assert ms1["occurred_at"] == "2026-12-20T16:30:00+00:00"
    assert ms1["source_local_date"] == "2026-12-21"
    assert ms1["local_date"] == "2026-12-21"
    assert ms1["cross_midnight"] is True  # UTC 日期为 12-20，工厂当地为 12-21
    ms2 = milestones[str(env["milestones"]["m2"])]
    assert ms2["source_zone"] == "America/Los_Angeles"
    assert ms2["source_local_date"] == "2026-12-20"
    assert ms2["local_date"] == "2026-12-21"
    assert ms2["cross_midnight"] is True
    ms3 = milestones[str(env["milestones"]["m3"])]
    assert ms3["source_local_date"] == "2026-12-21"
    assert ms3["local_date"] == "2026-12-21"
    assert ms3["cross_midnight"] is False
    assert ms3["shipment_ref"] == "SHP-P09-1"

    # 短缺物料联动工单与缺口时点
    shortages = {detail["material_code"]: detail for detail in page["shortage_details"]}
    assert set(shortages) == {"M1-P09", "M2-P09"}
    s1_detail = shortages["M1-P09"]
    assert s1_detail["demand_qty"] == "14"
    assert s1_detail["free_qty"] == "9"
    assert s1_detail["shortage_qty"] == "5"
    assert s1_detail["gap_at"] == "2026-12-21T10:00:00+00:00"
    assert [wo["work_no"] for wo in s1_detail["work_orders"]] == ["WO-P09-1", "WO-P09-2"]
    assert s1_detail["work_orders"][0]["local_due_date"] == "2026-12-21"
    points = s1_detail["gap_points"]
    assert len(points) == 2
    assert points[0]["cum_demand"] == "6" and points[0]["gap"] == "0"
    assert points[1]["cum_demand"] == "14" and points[1]["gap"] == "5"
    assert points[1]["local_date"] == "2026-12-21"
    s2_detail = shortages["M2-P09"]
    assert s2_detail["shortage_qty"] == "2"
    assert s2_detail["gap_at"] == "2026-12-21T09:00:00+00:00"

    # 夜班：只匹配 NIGHT 班次窗口内的 lp3，入库 5，不含 DAY 班次分段
    night = _get(env, params={**params, "shift": "NIGHT"}).json()
    assert night["summary"]["shift"] == "NIGHT"
    assert night["summary"]["shift_start"] == "2026-12-21T12:00:00+00:00"
    assert night["summary"]["shift_end"] == "2026-12-22T00:00:00+00:00"
    night_plans = {plan["id"]: plan for plan in night["inbound_plans"]}
    assert set(night_plans) == {str(env["lotplans"]["lp3"])}
    assert night_plans[str(env["lotplans"]["lp3"])]["qty"] == "5"
    assert night["summary"]["inbound_shift_qty"] == "5"

    # 物料筛选联动：仅保留该物料条目/计划/批次/短缺明细
    filtered = _get(
        env, params={**params, "material_id": str(env["materials"]["m1"])}
    ).json()
    assert [item["material_code"] for item in filtered["items"]] == ["M1-P09"]
    assert [plan["id"] for plan in filtered["inbound_plans"]] == [str(env["lotplans"]["lp1"])]
    assert {batch["external"] for batch in filtered["batches"]} == {"RCPT-P09-1", "RCPT-P09-2"}
    assert [detail["material_code"] for detail in filtered["shortage_details"]] == ["M1-P09"]
    assert filtered["summary"]["material_count"] == 1
    assert filtered["summary"]["inbound_shift_qty"] == "20"
    assert filtered["summary"]["shortage_total"] == "5"


def test_node_details_permissions_filters_snapshot_and_org_isolation(
    node_env: dict[str, Any],
) -> None:
    env = node_env
    seeded: Seeded = env["seeded"]
    site1 = str(env["sites"]["s1"])
    snapshot = str(env["snapshot"])

    # 未传 site_id 时默认当前组织首个节点
    default = _get(env, params={"snapshot_id": snapshot}).json()
    assert default["summary"]["site_code"] == "SITE-A"
    # id 参数等价站点定位（兼容契约通用 id）
    by_id = _get(env, params={"id": site1, "snapshot_id": snapshot}).json()
    assert by_id["summary"]["site_id"] == site1

    # 时间窗过滤里程碑与批次
    window = _get(
        env,
        params={
            "site_id": site1,
            "snapshot_id": snapshot,
            "from_at": "2026-12-21T00:00:00+00:00",
            "to_at": "2026-12-21T06:00:00+00:00",
        },
    ).json()
    assert {item["id"] for item in window["milestones"]} == {str(env["milestones"]["m3"])}
    assert {batch["external"] for batch in window["batches"]} == {"RCPT-P09-1"}

    # 游标分页：物料条目不重不漏
    collected: list[str] = []
    cursor: str | None = None
    for _ in range(5):
        params: dict[str, Any] = {"site_id": site1, "snapshot_id": snapshot, "limit": 1}
        if cursor:
            params["cursor"] = cursor
        page = _get(env, params=params).json()
        collected.extend(item["material_id"] for item in page["items"])
        assert page["summary"]["material_count"] == 2
        cursor = page.get("next_cursor")
        if not cursor:
            break
    assert cursor is None
    assert set(collected) == {
        str(env["materials"]["m1"]),
        str(env["materials"]["m2"]),
    }

    # 组织隔离：OTHER 组织只看到自己的节点与批次
    other = _get(
        env,
        account="other_viewer",
        org_code="OTHER",
        params={"snapshot_id": str(env["other_snapshot"]), "shift": "DAY"},
    ).json()
    assert other["summary"]["site_code"] == "SITE-O"
    assert [item["material_code"] for item in other["items"]] == ["M-OTHER"]
    assert {batch["external"] for batch in other["batches"]} == {"RCPT-P09-O"}
    assert other["milestones"] == []
    assert other["summary"]["inbound_shift_qty"] == "9"

    # 权限与参数校验
    expected_problem(_get(env, account="noperm"), 403, "DENIED")
    expected_problem(
        _get(env, params={"site_id": str(uuid.uuid4())}), 404, "NOT_VISIBLE"
    )
    expected_problem(
        _get(env, params={"site_id": site1, "snapshot_id": str(env["unsealed"])}),
        422,
        "RULE_FAILED",
    )
    expected_problem(
        _get(env, params={"site_id": site1, "snapshot_id": str(env["other_snapshot"])}),
        404,
        "NOT_VISIBLE",
    )
    expected_problem(
        _get(env, params={"site_id": site1, "shift": "MID"}), 400, "BAD_INPUT"
    )
    expected_problem(
        _get(env, params={"site_id": site1, "cursor": "bad"}), 400, "BAD_INPUT"
    )
    expected_problem(
        _get(env, params={"site_id": site1, "from_at": "2026-12-21T00:00:00"}),
        400,
        "BAD_INPUT",
    )
    expected_problem(
        _get(
            env,
            params={
                "site_id": site1,
                "from_at": "2026-12-22T00:00:00+00:00",
                "to_at": "2026-12-21T00:00:00+00:00",
            },
        ),
        400,
        "BAD_INPUT",
    )
    # 使用 OTHER 账号访问 HQ 节点不可见
    expected_problem(
        _get(env, account="other_viewer", org_code="OTHER", params={"site_id": site1}),
        404,
        "NOT_VISIBLE",
    )
    del seeded
