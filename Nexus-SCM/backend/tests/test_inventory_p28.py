"""P28 库存管理 / 库存总览测试。"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Engine

from tests.test_identity_audit import Seeded, call, expected_problem


@pytest.fixture
def inv_org(app_database: Engine, api_runtime: None) -> Seeded:
    seeded = Seeded(engine=app_database, tenant_id=uuid.uuid4())
    seeded.create_org("HQ")
    seeded.create_org("OTHER")
    seeded.create_person("clerk")
    seeded.grant(
        "clerk",
        "HQ",
        "inventory_clerk",
        [
            "inventory.read",
            "inventory.correct",
            "files.create",
            "files.complete",
            "files.download",
            "jobs.read",
            "session.read",
        ],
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


def _post(seeded: Seeded, path: str, body: dict[str, Any], key: str | None = None, *, trace: str | None = None):
    headers = {}
    if key is not None:
        headers["Idempotency-Key"] = key
    if trace:
        headers["X-Trace-Id"] = trace
    return call(
        "POST",
        path,
        token=seeded.token("clerk", org_codes=["HQ"]),
        org_id=seeded.orgs["HQ"],
        headers=headers,
        json_body=body,
    )


def _create_site(seeded: Seeded, org_code: str = "HQ") -> uuid.UUID:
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
                "code": f"WH-{site_id.hex[:6]}",
            },
        )
    return site_id


def _create_material(seeded: Seeded) -> uuid.UUID:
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
                "code": f"MAT-{material_id.hex[:6]}",
                "vf": datetime.now(UTC) - timedelta(days=1),
            },
        )
    return material_id


def _create_stock(
    seeded: Seeded,
    site_id: uuid.UUID,
    material_id: uuid.UUID,
    *,
    lot: str = "B120",
    bin_code: str = "01",
    good: str = "900",
    blocked: str = "50",
    reserved: str = "100",
    rev: int = 1,
) -> uuid.UUID:
    stock_id = uuid.uuid4()
    with _tx(seeded) as conn:
        conn.execute(
            text(
                """
                INSERT INTO logi.stock
                  (tenant_id, id, site_id, material_id, bin_code, lot, good, blocked, reserved, rev)
                VALUES (:tenant, :id, :site, :material, :bin, :lot, :good, :blocked, :reserved, :rev)
                """
            ),
            {
                "tenant": str(seeded.tenant_id),
                "id": str(stock_id),
                "site": str(site_id),
                "material": str(material_id),
                "bin": bin_code,
                "lot": lot,
                "good": good,
                "blocked": blocked,
                "reserved": reserved,
                "rev": rev,
            },
        )
    return stock_id


def _create_move(
    seeded: Seeded,
    origin: uuid.UUID,
    target: uuid.UUID,
    material: uuid.UUID,
    *,
    shipped: str = "700",
    received: str = "400",
    lost: str = "30",
) -> uuid.UUID:
    move_id = uuid.uuid4()
    with _tx(seeded) as conn:
        conn.execute(
            text(
                """
                INSERT INTO logi.move
                  (tenant_id, id, origin_id, target_id, material_id, ref_no, qty, shipped,
                   lost, returned, cancelled, received)
                VALUES (:tenant, :id, :origin, :target, :material, :ref, 700, :shipped,
                        :lost, 0, 0, :received)
                """
            ),
            {
                "tenant": str(seeded.tenant_id),
                "id": str(move_id),
                "origin": str(origin),
                "target": str(target),
                "material": str(material),
                "ref": f"M-{move_id.hex[:6]}",
                "shipped": shipped,
                "received": received,
                "lost": lost,
            },
        )
    return move_id


def _create_scanned_evidence(seeded: Seeded) -> str:
    data = b"stock-correction-evidence"
    checksum = hashlib.sha256(data).hexdigest()
    token = seeded.token("clerk", org_codes=["HQ"])
    org = seeded.orgs["HQ"]
    created = call(
        "POST",
        "/api/files",
        token=token,
        org_id=org,
        headers={"Idempotency-Key": f"inv-file-{uuid.uuid4()}"},
        json_body={"name": "evidence.txt", "media_type": "text/plain", "size": len(data), "checksum": checksum},
    )
    assert created.status_code == 201, created.text
    body = created.json()
    from tests.test_ingest_f06 import _raw_request

    assert _raw_request("PUT", body["upload_url"], content=data).status_code == 200
    completed = call(
        "POST",
        "/api/files/complete",
        token=token,
        org_id=org,
        headers={"Idempotency-Key": f"inv-file-complete-{uuid.uuid4()}"},
        json_body={"file_id": body["file_id"], "checksum": checksum},
    )
    assert completed.status_code == 202, completed.text
    return str(body["file_id"])


def test_inventory_lists_free_transit_once_and_journals(inv_org: Seeded) -> None:
    seeded = inv_org
    origin = _create_site(seeded)
    target = _create_site(seeded)
    other_site = _create_site(seeded, "OTHER")
    material = _create_material(seeded)
    stock_a = _create_stock(seeded, origin, material, lot="B120", bin_code="01")
    # 同仓同物料第二个批次，在途不应重复分配
    stock_b = _create_stock(
        seeded, origin, material, lot="B121", bin_code="02", good="200", blocked="0", reserved="20"
    )
    stock_target = _create_stock(
        seeded, target, material, lot="B120", bin_code="01", good="400", blocked="0", reserved="50"
    )
    _create_stock(seeded, other_site, material, lot="B999")
    _create_move(seeded, origin, target, material, shipped="700", received="400", lost="30")
    with _tx(seeded) as conn:
        conn.execute(
            text(
                """
                INSERT INTO logi.journal
                  (tenant_id, stock_id, external, delta, before_state, after_state, occurred_at)
                VALUES (:tenant, :stock, 'j-1', 900, :b1, :a1, :t),
                       (:tenant, :stock, 'j-2', 50, :b2, :a2, :t)
                """
            ),
            {
                "tenant": str(seeded.tenant_id),
                "stock": str(stock_a),
                "t": datetime.now(UTC),
                "b1": '{"good":0}',
                "a1": '{"good":900}',
                "b2": '{"good":900}',
                "a2": '{"good":950}',
            },
        )
    token = seeded.token("clerk", org_codes=["HQ"])
    org = seeded.orgs["HQ"]

    listed = call("GET", "/api/inventory?limit=10", token=token, org_id=org)
    assert listed.status_code == 200, listed.text
    items = {i["id"]: i for i in listed.json()["items"]}
    assert set(items) == {str(stock_a), str(stock_b), str(stock_target)}
    row_a = items[str(stock_a)]
    assert row_a["good"] == "900"
    assert row_a["blocked"] == "50"
    assert row_a["reserved"] == "100"
    assert row_a["free"] == "750"
    assert row_a["transit"] == "270"
    row_b = items[str(stock_b)]
    assert row_b["free"] == "180"
    assert row_b["transit"] == "0"  # 在途只列一次
    row_target = items[str(stock_target)]
    assert row_target["transit"] == "0"  # 目标仓可用不含在途
    assert row_target["free"] == "350"
    # 流水差额可与前后状态核对
    journals = {j["external"]: j for j in row_a["journals"]}
    assert set(journals) == {"j-1", "j-2"}
    assert journals["j-2"]["delta"] == "50"
    assert journals["j-2"]["before_state"] == '{"good":900}'
    assert journals["j-2"]["after_state"] == '{"good":950}'
    assert journals["j-1"]["before_state"] == '{"good":0}'
    assert journals["j-1"]["after_state"] == '{"good":900}'
    assert row_a["digest"].startswith("sha256:")

    # 按仓/物料/批次筛选
    by_site = call("GET", f"/api/inventory?site_id={target}", token=token, org_id=org)
    assert [i["id"] for i in by_site.json()["items"]] == [str(stock_target)]
    by_lot = call("GET", "/api/inventory?lot=B121", token=token, org_id=org)
    assert [i["id"] for i in by_lot.json()["items"]] == [str(stock_b)]
    # 其他组织仓不可见
    other_site_rows = call(
        "GET", f"/api/inventory?site_id={other_site}", token=token, org_id=org
    )
    assert other_site_rows.json()["items"] == []

    # 游标翻页
    p1 = call("GET", "/api/inventory?limit=1", token=token, org_id=org)
    assert len(p1.json()["items"]) == 1
    cursor = p1.json()["next_cursor"]
    seen = {p1.json()["items"][0]["id"]}
    while cursor:
        page = call("GET", f"/api/inventory?limit=1&cursor={cursor}", token=token, org_id=org)
        for item in page.json()["items"]:
            assert item["id"] not in seen
            seen.add(item["id"])
        cursor = page.json().get("next_cursor")
    assert len(seen) == 3
    bad_cursor = call("GET", "/api/inventory?cursor=bad", token=token, org_id=org)
    expected_problem(bad_cursor, 400, "BAD_INPUT")

    seeded.create_person("limited")
    seeded.grant("limited", "HQ", "limited", ["session.read"], ["*"])
    denied = call(
        "GET",
        "/api/inventory",
        token=seeded.token("limited", org_codes=["HQ"]),
        org_id=org,
        headers={"X-Trace-Id": "tr-inv-denied"},
    )
    expected_problem(denied, 403, "DENIED")
    assert any(
        r["decision"] == "deny" and r["operation"] == "inventory.read"
        for r in seeded.audit_rows(trace="tr-inv-denied")
    )


def test_inventory_correction_creates_pending_adjustment_only(inv_org: Seeded) -> None:
    seeded = inv_org
    site = _create_site(seeded)
    material = _create_material(seeded)
    stock_id = _create_stock(seeded, site, material)
    evidence_id = _create_scanned_evidence(seeded)
    token = seeded.token("clerk", org_codes=["HQ"])
    org = seeded.orgs["HQ"]
    body = {
        "id": str(stock_id),
        "expected_version": 1,
        "delta": "-50",
        "reason": "盘点差异核实",
        "evidence_id": evidence_id,
    }

    missing_key = call(
        "POST", "/api/inventory/correct", token=token, org_id=org, json_body=body
    )
    expected_problem(missing_key, 400, "BAD_INPUT")

    corrected = _post(
        seeded, "/api/inventory/correct", body, "inv-correct-key-0001", trace="tr-inv-correct"
    )
    assert corrected.status_code == 202, corrected.text
    accepted = corrected.json()
    assert set(accepted) == {"job_id", "state", "trace"}
    assert accepted["state"] == "queued"

    replay = _post(seeded, "/api/inventory/correct", body, "inv-correct-key-0001")
    assert replay.status_code == 202
    assert replay.json()["job_id"] == accepted["job_id"]

    job = call(
        "GET", f"/api/jobs/{accepted['job_id']}", token=token, org_id=org
    )
    assert job.json()["state"] == "succeeded"
    assert len(job.json()["result_ids"]) == 1
    journal_id = job.json()["result_ids"][0]

    # 库存未直接变更，仅生成待核实调整流水
    with _tx(seeded) as conn:
        stock = conn.execute(
            text("SELECT good, blocked, reserved, row_ver FROM logi.stock WHERE id = :id"),
            {"id": str(stock_id)},
        ).mappings().one()
        journal = conn.execute(
            text(
                """
                SELECT delta, before_state, after_state FROM logi.journal WHERE id = :id
                """
            ),
            {"id": journal_id},
        ).mappings().one()
        journals = conn.execute(
            text("SELECT count(*) FROM logi.journal WHERE stock_id = :id"), {"id": str(stock_id)}
        ).scalar_one()
    assert float(stock["good"]) == 900.0
    assert stock["row_ver"] == 1
    assert float(journal["delta"]) == -50.0
    assert '"status": "pending_verification"' in journal["after_state"]
    assert '"good": "850"' in journal["after_state"]
    assert journals == 1

    listed = call("GET", f"/api/inventory?id={stock_id}", token=token, org_id=org)
    item = listed.json()["items"][0]
    assert item["good"] == "900"
    assert len(item["journals"]) == 1
    assert item["journals"][0]["id"] == journal_id
    assert any(
        r["operation"] == "inventory.correct" and r["reason"] == "盘点差异核实"
        for r in seeded.audit_rows(trace="tr-inv-correct")
    )

    # 零更正、超出可用、未扫描证据、版本冲突、跨组织/不存在
    zero = _post(seeded, "/api/inventory/correct", {**body, "delta": "0"}, "inv-correct-key-0002")
    expected_problem(zero, 422, "RULE_FAILED")
    over = _post(
        seeded, "/api/inventory/correct", {**body, "delta": "-1000"}, "inv-correct-key-0003"
    )
    expected_problem(over, 422, "RULE_FAILED")
    raw_file = call(
        "POST",
        "/api/files",
        token=token,
        org_id=org,
        headers={"Idempotency-Key": "inv-raw-file-1"},
        json_body={"name": "x", "media_type": "text/plain", "size": 1, "checksum": "x"},
    ).json()
    bad_evidence = _post(
        seeded,
        "/api/inventory/correct",
        {**body, "evidence_id": raw_file["file_id"], "delta": "-10"},
        "inv-correct-key-0004",
    )
    expected_problem(bad_evidence, 422, "RULE_FAILED")
    stale = _post(
        seeded,
        "/api/inventory/correct",
        {**body, "expected_version": 9, "delta": "-10"},
        "inv-correct-key-0005",
    )
    conflict = expected_problem(stale, 409, "CONFLICT")
    assert conflict.get("current_version") == 1
    missing = _post(
        seeded, "/api/inventory/correct", {**body, "id": str(uuid.uuid4())}, "inv-correct-key-0006"
    )
    expected_problem(missing, 404, "NOT_VISIBLE")
    other_site = _create_site(seeded, "OTHER")
    other_stock = _create_stock(seeded, other_site, material)
    foreign = _post(
        seeded, "/api/inventory/correct", {**body, "id": str(other_stock)}, "inv-correct-key-0007"
    )
    expected_problem(foreign, 404, "NOT_VISIBLE")
