"""P34 物流运输 / 运单管理测试。"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Engine

from tests.test_identity_audit import Seeded, call, expected_problem


@pytest.fixture
def ship_org(app_database: Engine, api_runtime: None) -> Seeded:
    seeded = Seeded(engine=app_database, tenant_id=uuid.uuid4())
    seeded.create_org("HQ")
    seeded.create_org("OTHER")
    seeded.create_person("logistics")
    seeded.grant(
        "logistics",
        "HQ",
        "logistics",
        ["shipments.read", "session.read"],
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


def _site(seeded: Seeded, org_code: str = "HQ") -> uuid.UUID:
    site_id = uuid.uuid4()
    with _tx(seeded) as conn:
        conn.execute(
            text(
                """
                INSERT INTO logi.site (tenant_id, id, org_id, code, kind, zone, calendar)
                VALUES (:tenant, :id, :org, :code, 'WH', 'Asia/Shanghai', 'D')
                """
            ),
            {
                "tenant": str(seeded.tenant_id),
                "id": str(site_id),
                "org": str(seeded.orgs[org_code]),
                "code": f"S-{site_id.hex[:6]}",
            },
        )
    return site_id


def _sales_line(seeded: Seeded, org_code: str = "HQ") -> tuple[uuid.UUID, uuid.UUID]:
    sales_id = uuid.uuid4()
    line_id = uuid.uuid4()
    with _tx(seeded) as conn:
        material_id = conn.execute(
            text(
                """
                INSERT INTO plan.material (tenant_id, code, uom, family, valid_from)
                VALUES (:tenant, :code, 'EA', 'chip', :vf) RETURNING id
                """
            ),
            {
                "tenant": str(seeded.tenant_id),
                "code": f"M-{uuid.uuid4().hex[:6]}",
                "vf": datetime.now(UTC) - timedelta(days=10),
            },
        ).scalar_one()
        conn.execute(
            text(
                """
                INSERT INTO plan.sales (tenant_id, id, org_id, customer, period, order_no)
                VALUES (:tenant, :id, :org, '模拟客户', :period, :no)
                """
            ),
            {
                "tenant": str(seeded.tenant_id),
                "id": str(sales_id),
                "org": str(seeded.orgs[org_code]),
                "period": date.today(),
                "no": f"SO-{sales_id.hex[:8]}",
            },
        )
        conn.execute(
            text(
                """
                INSERT INTO plan.line
                  (tenant_id, id, sales_id, material_id, seq, due_at, qty, open_qty)
                VALUES (:tenant, :id, :sales, :material, 1, :due, 100, 100)
                """
            ),
            {
                "tenant": str(seeded.tenant_id),
                "id": str(line_id),
                "sales": str(sales_id),
                "material": str(material_id),
                "due": datetime.now(UTC) + timedelta(days=3),
            },
        )
    return sales_id, line_id


def _shipment(seeded: Seeded, ref_no: str, carrier: str, mode: str = "ROAD") -> uuid.UUID:
    shipment_id = uuid.uuid4()
    with _tx(seeded) as conn:
        conn.execute(
            text(
                """
                INSERT INTO logi.shipment (tenant_id, id, ref_no, mode, carrier)
                VALUES (:tenant, :id, :ref, :mode, :carrier)
                """
            ),
            {
                "tenant": str(seeded.tenant_id),
                "id": str(shipment_id),
                "ref": ref_no,
                "mode": mode,
                "carrier": carrier,
            },
        )
    return shipment_id


def _cargo(
    seeded: Seeded,
    shipment_id: uuid.UUID,
    *,
    line_id: uuid.UUID,
    box: str,
    seq: int,
    qty: str,
    uom: str = "EA",
) -> uuid.UUID:
    cargo_id = uuid.uuid4()
    with _tx(seeded) as conn:
        conn.execute(
            text(
                """
                INSERT INTO logi.cargo
                  (tenant_id, id, shipment_id, line_id, box, seq, qty, uom)
                VALUES (:tenant, :id, :shipment, :line, :box, :seq, :qty, :uom)
                """
            ),
            {
                "tenant": str(seeded.tenant_id),
                "id": str(cargo_id),
                "shipment": str(shipment_id),
                "line": str(line_id),
                "box": box,
                "seq": seq,
                "qty": qty,
                "uom": uom,
            },
        )
    return cargo_id


def _leg(
    seeded: Seeded,
    shipment_id: uuid.UUID,
    *,
    origin: uuid.UUID,
    target: uuid.UUID,
    seq: int,
    eta: datetime | None = None,
) -> uuid.UUID:
    leg_id = uuid.uuid4()
    with _tx(seeded) as conn:
        conn.execute(
            text(
                """
                INSERT INTO logi.leg
                  (tenant_id, id, shipment_id, origin_id, target_id, seq, planned_at, eta)
                VALUES (:tenant, :id, :shipment, :origin, :target, :seq, :planned, :eta)
                """
            ),
            {
                "tenant": str(seeded.tenant_id),
                "id": str(leg_id),
                "shipment": str(shipment_id),
                "origin": str(origin),
                "target": str(target),
                "seq": seq,
                "planned": datetime.now(UTC),
                "eta": eta,
            },
        )
    return leg_id


def test_shipments_multi_line_same_shipment_and_box_leg_trace(ship_org: Seeded) -> None:
    seeded = ship_org
    origin = _site(seeded)
    target = _site(seeded)
    _, line1 = _sales_line(seeded)
    _, line2 = _sales_line(seeded)
    _, line3 = _sales_line(seeded)
    _, line4 = _sales_line(seeded)
    _, other_line = _sales_line(seeded, "OTHER")
    ship1 = _shipment(seeded, "WB-001", "顺达物流")
    c1 = _cargo(seeded, ship1, line_id=line1, box="BOX-001", seq=1, qty="100")
    c2 = _cargo(seeded, ship1, line_id=line2, box="BOX-001", seq=2, qty="200")
    c3 = _cargo(seeded, ship1, line_id=line3, box="BOX-001", seq=3, qty="300.5")
    leg1 = _leg(seeded, ship1, origin=origin, target=target, seq=1, eta=datetime.now(UTC) + timedelta(days=1))
    leg2 = _leg(seeded, ship1, origin=target, target=origin, seq=2)
    ship2 = _shipment(seeded, "WB-002", "快捷运输", mode="RAIL")
    c4 = _cargo(seeded, ship2, line_id=line4, box="BOX-001", seq=1, qty="50")
    other_ship = _shipment(seeded, "WB-OTHER", "他组织承运商")
    _cargo(seeded, other_ship, line_id=other_line, box="BOX-001", seq=1, qty="999")
    token = seeded.token("logistics", org_codes=["HQ"])
    org = seeded.orgs["HQ"]

    listed = call("GET", "/api/shipments?limit=10", token=token, org_id=org)
    assert listed.status_code == 200, listed.text
    body = listed.json()
    assert {"items", "trace", "as_of", "stale", "redacted"} <= set(body)
    items = {i["id"]: i for i in body["items"]}
    assert set(items) == {str(c1), str(c2), str(c3), str(c4)}
    # 一个运单关联三条采购行：运单计数仍为一
    ship1_rows = [items[str(cid)] for cid in (c1, c2, c3)]
    assert {row["shipment_id"] for row in ship1_rows} == {str(ship1)}
    assert len({row["shipment_id"] for row in body["items"]}) == 2  # ship1 + ship2
    assert len({row["line_id"] for row in ship1_rows}) == 3
    assert ship1_rows[0]["ref_no"] == "WB-001"
    assert ship1_rows[0]["carrier"] == "顺达物流"
    assert ship1_rows[0]["mode"] == "ROAD"
    assert ship1_rows[0]["box"] == "BOX-001"
    assert ship1_rows[2]["qty"] == "300.5"
    assert ship1_rows[0]["digest"].startswith("sha256:")
    # 运输段包含独立承运人与交接点，按 seq 排序
    legs = ship1_rows[0]["legs"]
    assert [leg["id"] for leg in legs] == [str(leg1), str(leg2)]
    assert [leg["seq"] for leg in legs] == [1, 2]
    assert legs[0]["origin_id"] == str(origin)
    assert legs[0]["target_id"] == str(target)
    assert legs[0]["carrier"] == "顺达物流"
    assert legs[1]["origin_id"] == str(target)

    # 按箱号检索：列出关联运段与采购行
    by_box = call("GET", "/api/shipments?box=BOX-001", token=token, org_id=org)
    box_items = by_box.json()["items"]
    assert len(box_items) == 4
    assert {i["line_id"] for i in box_items} == {str(line1), str(line2), str(line3), str(line4)}

    by_ref = call("GET", "/api/shipments?ref_no=WB-002", token=token, org_id=org)
    assert [i["id"] for i in by_ref.json()["items"]] == [str(c4)]
    by_carrier = call(
        "GET", "/api/shipments?carrier=" + "%E9%A1%BA%E8%BE%BE", token=token, org_id=org
    )
    assert {i["id"] for i in by_carrier.json()["items"]} == {str(c1), str(c2), str(c3)}
    by_id = call("GET", f"/api/shipments?id={c3}", token=token, org_id=org)
    assert [i["id"] for i in by_id.json()["items"]] == [str(c3)]

    # 游标翻页、非法游标、无权限
    p1 = call("GET", "/api/shipments?limit=2", token=token, org_id=org)
    assert len(p1.json()["items"]) == 2
    cursor = p1.json()["next_cursor"]
    seen = {i["id"] for i in p1.json()["items"]}
    while cursor:
        page = call("GET", f"/api/shipments?limit=2&cursor={cursor}", token=token, org_id=org)
        for item in page.json()["items"]:
            assert item["id"] not in seen
            seen.add(item["id"])
        cursor = page.json().get("next_cursor")
    assert len(seen) == 4
    expected_problem(
        call("GET", "/api/shipments?cursor=bad", token=token, org_id=org), 400, "BAD_INPUT"
    )
    seeded.create_person("limited")
    seeded.grant("limited", "HQ", "limited", ["session.read"], ["*"])
    denied = call(
        "GET",
        "/api/shipments",
        token=seeded.token("limited", org_codes=["HQ"]),
        org_id=org,
        headers={"X-Trace-Id": "tr-ship-denied"},
    )
    expected_problem(denied, 403, "DENIED")
    assert any(
        r["decision"] == "deny" and r["operation"] == "shipments.read"
        for r in seeded.audit_rows(trace="tr-ship-denied")
    )
