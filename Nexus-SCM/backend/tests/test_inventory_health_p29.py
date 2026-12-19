"""P29 库存管理 / 库存健康测试。"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import NAMESPACE_URL, uuid5

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Engine

from tests.test_identity_audit import Seeded, call, expected_problem


@pytest.fixture
def health_org(app_database: Engine, api_runtime: None) -> Seeded:
    seeded = Seeded(engine=app_database, tenant_id=uuid.uuid4())
    seeded.create_org("HQ")
    seeded.create_org("OTHER")
    seeded.create_person("planner")
    seeded.grant(
        "planner",
        "HQ",
        "planner",
        ["inventory-health.read", "session.read"],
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


def _material(seeded: Seeded, code: str) -> uuid.UUID:
    material_id = uuid.uuid4()
    with _tx(seeded) as conn:
        conn.execute(
            text(
                """
                INSERT INTO plan.material (tenant_id, id, code, uom, family, valid_from)
                VALUES (:tenant, :id, :code, 'EA', 'chip', :vf)
                """
            ),
            {
                "tenant": str(seeded.tenant_id),
                "id": str(material_id),
                "code": code,
                "vf": datetime.now(UTC) - timedelta(days=30),
            },
        )
    return material_id


def _stock(
    seeded: Seeded, site: uuid.UUID, material: uuid.UUID, *, good: str, blocked: str = "0", reserved: str = "0"
) -> uuid.UUID:
    stock_id = uuid.uuid4()
    with _tx(seeded) as conn:
        conn.execute(
            text(
                """
                INSERT INTO logi.stock
                  (tenant_id, id, site_id, material_id, bin_code, lot, good, blocked, reserved, rev)
                VALUES (:tenant, :id, :site, :material, '01', 'L1', :good, :blocked, :reserved, 1)
                """
            ),
            {
                "tenant": str(seeded.tenant_id),
                "id": str(stock_id),
                "site": str(site),
                "material": str(material),
                "good": good,
                "blocked": blocked,
                "reserved": reserved,
            },
        )
    return stock_id


def _consume(seeded: Seeded, stock_id: uuid.UUID, qty: str, at: datetime) -> None:
    with _tx(seeded) as conn:
        conn.execute(
            text(
                """
                INSERT INTO logi.journal
                  (tenant_id, stock_id, external, delta, before_state, after_state, occurred_at)
                VALUES (:tenant, :stock, :external, :delta, '{}', '{}', :at)
                """
            ),
            {
                "tenant": str(seeded.tenant_id),
                "stock": str(stock_id),
                "external": f"out-{uuid.uuid4()}",
                "delta": f"-{qty}",
                "at": at,
            },
        )


def _cert(seeded: Seeded, material: uuid.UUID, site: uuid.UUID, expires: date) -> None:
    with _tx(seeded) as conn:
        supplier_id = conn.execute(
            text(
                """
                INSERT INTO buy.supplier (tenant_id, org_id, legal_no, name, state, valid_from)
                VALUES (:tenant, :org, :legal, '认证供应商', 'active', :vf) RETURNING id
                """
            ),
            {
                "tenant": str(seeded.tenant_id),
                "org": str(seeded.orgs["HQ"]),
                "legal": f"L-{uuid.uuid4().hex[:10]}",
                "vf": datetime.now(UTC) - timedelta(days=10),
            },
        ).scalar_one()
        source_id = conn.execute(
            text(
                """
                INSERT INTO buy.source
                  (tenant_id, supplier_id, material_id, site_id, ratio, valid_from)
                VALUES (:tenant, :supplier, :material, :site, 1, :vf) RETURNING id
                """
            ),
            {
                "tenant": str(seeded.tenant_id),
                "supplier": str(supplier_id),
                "material": str(material),
                "site": str(site),
                "vf": datetime.now(UTC) - timedelta(days=10),
            },
        ).scalar_one()
        conn.execute(
            text(
                """
                INSERT INTO buy.cert
                  (tenant_id, source_id, customer, lots, cap, expires, evidence)
                VALUES (:tenant, :source, '模拟客户', 'L1', 1, :expires, :ev)
                """
            ),
            {
                "tenant": str(seeded.tenant_id),
                "source": str(source_id),
                "expires": expires,
                "ev": f"ev-{uuid.uuid4()}",
            },
        )


def test_inventory_health_classifications_and_zero_daily_safety(health_org: Seeded) -> None:
    seeded = health_org
    site = _site(seeded)
    other_site = _site(seeded, "OTHER")
    now = datetime.now(UTC)
    today = now.date()

    m1 = _material(seeded, "M1")
    s1 = _stock(seeded, site, m1, good="900", blocked="50", reserved="150")  # free 700
    _consume(seeded, s1, "6000", now - timedelta(days=2))
    _cert(seeded, m1, site, today + timedelta(days=20))

    m2 = _material(seeded, "M2")
    s2 = _stock(seeded, site, m2, good="100")
    _consume(seeded, s2, "50", now - timedelta(days=120))  # 超 30 天窗口也超呆滞 90 天
    _cert(seeded, m2, site, today - timedelta(days=5))

    m3 = _material(seeded, "M3")
    s3 = _stock(seeded, site, m3, good="500")
    _consume(seeded, s3, "30", now - timedelta(days=10))  # daily=1 coverage=500

    m4 = _material(seeded, "M4")
    s4 = _stock(seeded, site, m4, good="100", reserved="50")  # free 50
    _consume(seeded, s4, "3000", now - timedelta(days=5))  # daily=100 coverage=0.5

    m5 = _material(seeded, "M5")
    s5 = _stock(seeded, site, m5, good="1000")
    _consume(seeded, s5, "3000", now - timedelta(days=5))  # daily=100 coverage=10

    m_other = _material(seeded, "M-OTHER")
    _stock(seeded, other_site, m_other, good="999")

    token = seeded.token("planner", org_codes=["HQ"])
    org = seeded.orgs["HQ"]
    listed = call("GET", "/api/inventory-health?limit=10", token=token, org_id=org)
    assert listed.status_code == 200, listed.text
    body = listed.json()
    assert {"items", "trace", "as_of", "stale", "redacted"} <= set(body)
    items = {item["material_id"]: item for item in body["items"]}
    assert set(items) == {str(m1), str(m2), str(m3), str(m4), str(m5)}
    assert str(m_other) not in items

    # 700 件、日耗 200 件 → 覆盖 3.5 天；安全量 1400；两种缺口分开
    row1 = items[str(m1)]
    assert row1["daily"] == "200"
    assert row1["safety_qty"] == "1400"
    assert row1["coverage"] == "3.5"
    assert row1["turnover_days"] == "4.5"
    assert row1["safety_gap"] == "700"
    assert row1["physical_gap"] == "500"
    assert row1["health"] == "shortage"
    assert row1["expires"] == (today + timedelta(days=20)).isoformat()
    assert row1["days_to_expiry"] == 20
    assert row1["last_consumed_at"] is not None
    assert row1["digest"].startswith("sha256:")
    assert row1["id"] == str(uuid5(NAMESPACE_URL, f"nexus-inventory-health:{site}:{m1}"))

    # 日耗为零不能除零：无覆盖/周转天数，进入呆滞核查；效期剩余为负
    row2 = items[str(m2)]
    assert row2["daily"] == "0"
    assert "coverage" not in row2
    assert "turnover_days" not in row2
    assert row2["health"] == "stagnant"
    assert row2["days_to_expiry"] == -5
    assert "呆滞" in row2["basis"]
    assert row2["last_consumed_at"] is not None

    # 日耗 1 件、覆盖 500 天 → 积压
    row3 = items[str(m3)]
    assert row3["daily"] == "1"
    assert row3["coverage"] == "500"
    assert row3["health"] == "overstock"
    assert row3["safety_qty"] == "7"

    # 覆盖 0.5 天 → 严重紧缺，安全差额与物理缺口不同
    row4 = items[str(m4)]
    assert row4["coverage"] == "0.5"
    assert row4["health"] == "critical"
    assert row4["safety_gap"] == "650"
    assert row4["physical_gap"] == "600"

    row5 = items[str(m5)]
    assert row5["health"] == "healthy"
    assert row5["coverage"] == "10"

    # 按严重程度排序
    order = {"critical": 0, "shortage": 1, "overstock": 2, "stagnant": 3, "healthy": 4}
    health_seq = [item["health"] for item in body["items"]]
    assert health_seq == sorted(health_seq, key=lambda h: order[h])
    assert body["items"][0]["material_id"] == str(m4)
    assert body["items"][-1]["material_id"] == str(m5)

    # 筛选：健康分类、物料、仓库、id、游标翻页、非法参数、无权限
    shortage = call("GET", "/api/inventory-health?health=shortage", token=token, org_id=org)
    assert [i["material_id"] for i in shortage.json()["items"]] == [str(m1)]
    by_material = call("GET", f"/api/inventory-health?material_id={m4}", token=token, org_id=org)
    assert [i["material_id"] for i in by_material.json()["items"]] == [str(m4)]
    by_site = call("GET", f"/api/inventory-health?site_id={other_site}", token=token, org_id=org)
    assert by_site.json()["items"] == []
    by_id = call("GET", f"/api/inventory-health?id={row1['id']}", token=token, org_id=org)
    assert [i["id"] for i in by_id.json()["items"]] == [row1["id"]]

    p1 = call("GET", "/api/inventory-health?limit=2", token=token, org_id=org)
    assert len(p1.json()["items"]) == 2
    cursor = p1.json()["next_cursor"]
    seen = {i["id"] for i in p1.json()["items"]}
    while cursor:
        page = call(
            "GET", f"/api/inventory-health?limit=2&cursor={cursor}", token=token, org_id=org
        )
        for item in page.json()["items"]:
            assert item["id"] not in seen
            seen.add(item["id"])
        cursor = page.json().get("next_cursor")
    assert len(seen) == 5
    expected_problem(
        call("GET", "/api/inventory-health?health=unknown", token=token, org_id=org), 400, "BAD_INPUT"
    )
    expected_problem(
        call("GET", "/api/inventory-health?cursor=bad", token=token, org_id=org), 400, "BAD_INPUT"
    )
    seeded.create_person("limited")
    seeded.grant("limited", "HQ", "limited", ["session.read"], ["*"])
    denied = call(
        "GET",
        "/api/inventory-health",
        token=seeded.token("limited", org_codes=["HQ"]),
        org_id=org,
        headers={"X-Trace-Id": "tr-health-denied"},
    )
    expected_problem(denied, 403, "DENIED")
    assert any(
        r["decision"] == "deny" and r["operation"] == "inventory-health.read"
        for r in seeded.audit_rows(trace="tr-health-denied")
    )
