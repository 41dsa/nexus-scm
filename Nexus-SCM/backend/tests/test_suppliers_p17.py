"""P17 供应商管理 / 供应商列表测试。"""

from __future__ import annotations

import asyncio
import csv
import io
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.engine import Engine

from tests.test_identity_audit import Seeded, call, expected_problem


@pytest.fixture
def sup_org(app_database: Engine, api_runtime: None) -> Seeded:
    seeded = Seeded(engine=app_database, tenant_id=uuid.uuid4())
    seeded.create_org("HQ")
    seeded.create_org("OTHER")
    seeded.create_person("buyer")
    seeded.grant(
        "buyer",
        "HQ",
        "buyer",
        ["suppliers.read", "suppliers.register", "suppliers.export", "files.download",
         "jobs.read", "session.read"],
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
        token=seeded.token("buyer", org_codes=["HQ"]),
        org_id=seeded.orgs["HQ"],
        headers=headers,
        json_body=body,
    )


def _raw_get(path: str) -> httpx.Response:
    from app.main import create_app

    async def run() -> httpx.Response:
        transport = httpx.ASGITransport(app=create_app())
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.get(path)

    return asyncio.run(run())


def _register(seeded: Seeded, legal_no: str, name: str, *, key: str | None = None):
    return _post(
        seeded,
        "/api/suppliers/register",
        {"legal_no": legal_no, "name": name, "valid_from": (datetime.now(UTC) - timedelta(days=1)).isoformat()},
        key or f"sup-key-{uuid.uuid4()}",
    )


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
                "code": f"S-{site_id.hex[:6]}",
            },
        )
    return site_id


def _add_source(
    seeded: Seeded,
    supplier_id: uuid.UUID,
    material_id: uuid.UUID,
    site_id: uuid.UUID,
    *,
    valid_from: datetime | None = None,
    valid_to: datetime | None = None,
) -> uuid.UUID:
    source_id = uuid.uuid4()
    with _tx(seeded) as conn:
        conn.execute(
            text(
                """
                INSERT INTO buy.source
                  (tenant_id, id, supplier_id, material_id, site_id, ratio, valid_from, valid_to)
                VALUES (:tenant, :id, :supplier, :material, :site, 1, :vf, :vt)
                """
            ),
            {
                "tenant": str(seeded.tenant_id),
                "id": str(source_id),
                "supplier": str(supplier_id),
                "material": str(material_id),
                "site": str(site_id),
                "vf": valid_from or datetime.now(UTC) - timedelta(days=1),
                "vt": valid_to,
            },
        )
    return source_id


def _add_cert(seeded: Seeded, source_id: uuid.UUID, expires: date) -> None:
    with _tx(seeded) as conn:
        conn.execute(
            text(
                """
                INSERT INTO buy.cert
                  (tenant_id, source_id, customer, lots, cap, expires, evidence)
                VALUES (:tenant, :source, '模拟客户', 'L1', 1, :expires, :evidence)
                """
            ),
            {
                "tenant": str(seeded.tenant_id),
                "source": str(source_id),
                "expires": expires,
                "evidence": f"ev-{uuid.uuid4()}",
            },
        )


def test_list_suppliers_unique_entity_active_sources_and_cert_filter(sup_org: Seeded) -> None:
    seeded = sup_org
    material_id = _create_material(seeded)
    site_id = _create_site(seeded)
    # 同名不同统一主体号：不得合并
    a = _register(seeded, "L-A", "同名简称").json()["id"]
    b = _register(seeded, "L-B", "同名简称").json()["id"]
    assert a != b
    # 其他主体
    c = _register(seeded, "L-C", "过期资质供应商").json()["id"]
    d = _register(seeded, "L-D", "无认证供应商").json()["id"]
    other = _register(seeded, "L-OTHER", "他组织供应商").json()["id"]
    with _tx(seeded) as conn:
        conn.execute(
            text("UPDATE buy.supplier SET org_id = :org WHERE id = :id"),
            {"org": str(seeded.orgs["OTHER"]), "id": other},
        )
    source_a = _add_source(seeded, uuid.UUID(a), material_id, site_id)
    _add_cert(seeded, source_a, date.today() + timedelta(days=30))
    # 过期供应关系不计入在供品类
    expired_source = _add_source(
        seeded,
        uuid.UUID(b),
        material_id,
        site_id,
        valid_from=datetime.now(UTC) - timedelta(days=10),
        valid_to=datetime.now(UTC) - timedelta(days=1),
    )
    _add_cert(seeded, expired_source, date.today() + timedelta(days=30))
    source_c = _add_source(seeded, uuid.UUID(c), material_id, site_id)
    _add_cert(seeded, source_c, date.today() - timedelta(days=1))
    token = seeded.token("buyer", org_codes=["HQ"])
    org = seeded.orgs["HQ"]

    listed = call("GET", "/api/suppliers?limit=10", token=token, org_id=org)
    assert listed.status_code == 200, listed.text
    items = {item["id"]: item for item in listed.json()["items"]}
    assert other not in items
    assert items[a]["material_ids"] == [str(material_id)]
    assert items[a]["site_ids"] == [str(site_id)]
    assert items[a]["expires"] == (date.today() + timedelta(days=30)).isoformat()
    assert items[b]["material_ids"] == []
    assert items[c]["material_ids"] == [str(material_id)]
    assert items[c]["expires"] == (date.today() - timedelta(days=1)).isoformat()
    assert "expires" not in items[d]
    assert items[a]["digest"].startswith("sha256:")

    # 按主体别名检索返回唯一主体（同名两家各自唯一一行）
    by_alias = call("GET", "/api/suppliers?keyword=同名", token=token, org_id=org)
    aliases = [i["id"] for i in by_alias.json()["items"]]
    assert sorted(aliases) == sorted([a, b])

    # 认证有效期筛选：过期资质不进入合格清单，无有效认证也不进入
    qualified = call(
        "GET", f"/api/suppliers?expires_before={date.today().isoformat()}", token=token, org_id=org
    )
    qualified_ids = [i["id"] for i in qualified.json()["items"]]
    assert a in qualified_ids
    assert c not in qualified_ids
    assert d not in qualified_ids

    # 在供品类只计有效供应关系
    by_material = call("GET", f"/api/suppliers?material_id={material_id}", token=token, org_id=org)
    material_ids = {i["id"] for i in by_material.json()["items"]}
    assert a in material_ids
    assert c in material_ids
    assert b not in material_ids

    # 游标翻页/非法游标/无权限
    p1 = call("GET", "/api/suppliers?limit=2", token=token, org_id=org)
    assert len(p1.json()["items"]) == 2
    cursor = p1.json()["next_cursor"]
    seen = {i["id"] for i in p1.json()["items"]}
    while cursor:
        page = call("GET", f"/api/suppliers?limit=2&cursor={cursor}", token=token, org_id=org)
        for item in page.json()["items"]:
            assert item["id"] not in seen
            seen.add(item["id"])
        cursor = page.json().get("next_cursor")
    assert len(seen) == 4
    bad_cursor = call("GET", "/api/suppliers?cursor=bad", token=token, org_id=org)
    expected_problem(bad_cursor, 400, "BAD_INPUT")
    seeded.create_person("limited")
    seeded.grant("limited", "HQ", "limited", ["session.read"], ["*"])
    denied = call(
        "GET",
        "/api/suppliers",
        token=seeded.token("limited", org_codes=["HQ"]),
        org_id=org,
        headers={"X-Trace-Id": "tr-sup-denied"},
    )
    expected_problem(denied, 403, "DENIED")
    assert any(
        r["decision"] == "deny" and r["operation"] == "suppliers.read"
        for r in seeded.audit_rows(trace="tr-sup-denied")
    )


def test_register_supplier_idempotency_duplicate_legal_and_same_name(sup_org: Seeded) -> None:
    seeded = sup_org
    body = {
        "legal_no": "L-DUP",
        "name": "重复主体",
        "valid_from": (datetime.now(UTC) - timedelta(days=1)).isoformat(),
    }
    first = _post(seeded, "/api/suppliers/register", body, "sup-reg-key-0001", trace="tr-sup-reg")
    assert first.status_code == 201, first.text
    result = first.json()
    assert set(result) == {"id", "row_ver", "state", "trace"}
    assert result["state"] == "active"
    replay = _post(seeded, "/api/suppliers/register", body, "sup-reg-key-0001")
    assert replay.status_code == 201
    assert replay.json()["id"] == result["id"]
    duplicate = _post(seeded, "/api/suppliers/register", body, "sup-reg-key-0002")
    expected_problem(duplicate, 409, "CONFLICT")
    same_name = _post(
        seeded,
        "/api/suppliers/register",
        {**body, "legal_no": "L-DUP-2"},
        "sup-reg-key-0003",
    )
    assert same_name.status_code == 201
    assert same_name.json()["id"] != result["id"]
    naive = {**body, "legal_no": "L-NAIVE", "valid_from": "2026-12-20T10:00:00"}
    expected_problem(_post(seeded, "/api/suppliers/register", naive, "sup-reg-key-0004"), 400, "BAD_INPUT")
    assert any(
        r["operation"] == "suppliers.register" for r in seeded.audit_rows(trace="tr-sup-reg")
    )


def test_export_suppliers_desensitized_csv_and_audit(sup_org: Seeded) -> None:
    seeded = sup_org
    _register(seeded, "L-EXP-1", "=SUM(1,2) 公式名称")
    _register(seeded, "L-EXP-2", "普通供应商")
    token = seeded.token("buyer", org_codes=["HQ"])
    org = seeded.orgs["HQ"]
    body = {
        "snapshot_id": str(uuid.uuid4()),
        "filters": {"keyword": "L-EXP"},
    }
    missing = call(
        "POST", "/api/suppliers/export", token=token, org_id=org, json_body=body
    )
    expected_problem(missing, 400, "BAD_INPUT")
    exported = _post(
        seeded, "/api/suppliers/export", body, "sup-export-key-0001", trace="tr-sup-export"
    )
    assert exported.status_code == 202, exported.text
    accepted = exported.json()
    assert set(accepted) == {"job_id", "state", "trace"}
    replay = _post(seeded, "/api/suppliers/export", body, "sup-export-key-0001")
    assert replay.json()["job_id"] == accepted["job_id"]
    job = call("GET", f"/api/jobs/{accepted['job_id']}", token=token, org_id=org)
    assert job.json()["state"] == "succeeded"
    file_id = job.json()["file_id"]
    download = call("GET", f"/api/files/{file_id}/download", token=token, org_id=org)
    assert download.status_code == 200, download.text
    csv_resp = _raw_get(download.json()["download_url"])
    assert csv_resp.status_code == 200
    rows = list(csv.reader(io.StringIO(csv_resp.content.decode("utf-8-sig"))))
    assert rows[0] == ["legal_no", "name", "state", "expires", "material_ids", "site_ids"]
    assert "contact" not in rows[0] and "price" not in rows[0]
    assert len(rows) == 3
    assert rows[1][0] == "L-EXP-1"
    assert rows[1][1].startswith("'=")  # 公式型内容按文本处理
    assert any(
        r["operation"] == "suppliers.export" and "导出供应商名录" in r["reason"]
        for r in seeded.audit_rows(trace="tr-sup-export")
    )
    seeded.create_person("viewer")
    seeded.grant("viewer", "HQ", "viewer", ["suppliers.read", "session.read"], ["*"])
    denied = call(
        "POST",
        "/api/suppliers/export",
        token=seeded.token("viewer", org_codes=["HQ"]),
        org_id=org,
        headers={"Idempotency-Key": "sup-export-key-0002", "X-Trace-Id": "tr-sup-exp-denied"},
        json_body=body,
    )
    expected_problem(denied, 403, "DENIED")
    assert any(
        r["decision"] == "deny" and r["operation"] == "suppliers.export"
        for r in seeded.audit_rows(trace="tr-sup-exp-denied")
    )
