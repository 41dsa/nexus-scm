"""P21 供应商管理 / 多级供应链测试。"""

from __future__ import annotations

import hashlib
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
def tier_org(app_database: Engine, api_runtime: None) -> Seeded:
    seeded = Seeded(engine=app_database, tenant_id=uuid.uuid4())
    seeded.create_org("HQ")
    seeded.create_org("OTHER")
    seeded.create_person("buyer")
    seeded.grant(
        "buyer",
        "HQ",
        "buyer",
        [
            "tiers.read",
            "tiers.document",
            "files.create",
            "files.complete",
            "files.download",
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
        token=seeded.token("buyer", org_codes=["HQ"]),
        org_id=seeded.orgs["HQ"],
        headers=headers,
        json_body=body,
    )


def _supplier(seeded: Seeded, name: str, org_code: str = "HQ") -> uuid.UUID:
    supplier_id = uuid.uuid4()
    with _tx(seeded) as conn:
        conn.execute(
            text(
                """
                INSERT INTO buy.supplier
                  (tenant_id, id, org_id, legal_no, name, state, valid_from)
                VALUES (:tenant, :id, :org, :legal, :name, 'active', :vf)
                """
            ),
            {
                "tenant": str(seeded.tenant_id),
                "id": str(supplier_id),
                "org": str(seeded.orgs[org_code]),
                "legal": f"L-{supplier_id.hex[:10]}",
                "name": name,
                "vf": datetime.now(UTC) - timedelta(days=10),
            },
        )
    return supplier_id


def _material(seeded: Seeded, code: str = "M-1") -> uuid.UUID:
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
                "code": f"{code}-{material_id.hex[:4]}",
                "vf": datetime.now(UTC) - timedelta(days=10),
            },
        )
    return material_id


def _site(seeded: Seeded) -> uuid.UUID:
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
                "org": str(seeded.orgs["HQ"]),
                "code": f"S-{site_id.hex[:6]}",
            },
        )
    return site_id


def _source_with_cert(
    seeded: Seeded, supplier_id: uuid.UUID, material_id: uuid.UUID, expires: date
) -> uuid.UUID:
    site_id = _site(seeded)
    source_id = uuid.uuid4()
    with _tx(seeded) as conn:
        conn.execute(
            text(
                """
                INSERT INTO buy.source
                  (tenant_id, id, supplier_id, material_id, site_id, ratio, valid_from)
                VALUES (:tenant, :id, :supplier, :material, :site, 1, :vf)
                """
            ),
            {
                "tenant": str(seeded.tenant_id),
                "id": str(source_id),
                "supplier": str(supplier_id),
                "material": str(material_id),
                "site": str(site_id),
                "vf": datetime.now(UTC) - timedelta(days=1),
            },
        )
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
    return source_id


def _edge(
    seeded: Seeded,
    upstream: uuid.UUID,
    downstream: uuid.UUID,
    *,
    evidence: str,
    valid_from: datetime | None = None,
    valid_to: datetime | None = None,
    edge_id: uuid.UUID | None = None,
) -> uuid.UUID:
    eid = edge_id or uuid.uuid4()
    with _tx(seeded) as conn:
        conn.execute(
            text(
                """
                INSERT INTO buy.edge
                  (tenant_id, id, upstream_id, downstream_id, evidence, valid_from, valid_to)
                VALUES (:tenant, :id, :up, :down, :ev, :vf, :vt)
                """
            ),
            {
                "tenant": str(seeded.tenant_id),
                "id": str(eid),
                "up": str(upstream),
                "down": str(downstream),
                "ev": evidence,
                "vf": valid_from or datetime.now(UTC) - timedelta(days=5),
                "vt": valid_to,
            },
        )
    return eid


def _scanned_evidence(seeded: Seeded) -> str:
    data = b"tier-evidence"
    checksum = hashlib.sha256(data).hexdigest()
    token = seeded.token("buyer", org_codes=["HQ"])
    org = seeded.orgs["HQ"]
    created = call(
        "POST",
        "/api/files",
        token=token,
        org_id=org,
        headers={"Idempotency-Key": f"tier-file-{uuid.uuid4()}"},
        json_body={"name": "tier.txt", "media_type": "text/plain", "size": len(data), "checksum": checksum},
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
        headers={"Idempotency-Key": f"tier-file-complete-{uuid.uuid4()}"},
        json_body={"file_id": body["file_id"], "checksum": checksum},
    )
    assert completed.status_code == 202, completed.text
    return str(body["file_id"])


def test_tiers_expand_shared_upstream_expired_cert_and_unknown(tier_org: Seeded) -> None:
    seeded = tier_org
    t1 = _supplier(seeded, "一级供应商甲")
    t1b = _supplier(seeded, "一级供应商乙")
    t2 = _supplier(seeded, "二级芯片供应商")
    t3 = _supplier(seeded, "三级材料供应商")
    t4 = _supplier(seeded, "过期关系供应商")
    other = _supplier(seeded, "他组织供应商", "OTHER")
    material_1 = _material(seeded, "M1")
    material_2 = _material(seeded, "M2")
    utc_today = datetime.now(UTC).date()
    _source_with_cert(seeded, t2, material_1, utc_today - timedelta(days=2))  # 过期认证
    _source_with_cert(seeded, t3, material_2, utc_today + timedelta(days=30))  # 有效认证
    edge_t2_t1 = _edge(seeded, t2, t1, evidence="survey-1")
    edge_t2_t1b = _edge(seeded, t2, t1b, evidence="survey-2")
    edge_t3_t2 = _edge(seeded, t3, t2, evidence="survey-3")
    # 已失效关系与其他组织关系不可见
    _edge(
        seeded,
        t4,
        t1,
        evidence="expired",
        valid_from=datetime.now(UTC) - timedelta(days=10),
        valid_to=datetime.now(UTC) - timedelta(days=1),
    )
    _edge(seeded, other, t1, evidence="cross-org")
    token = seeded.token("buyer", org_codes=["HQ"])
    org = seeded.orgs["HQ"]

    listed = call("GET", "/api/tiers?limit=10", token=token, org_id=org)
    assert listed.status_code == 200, listed.text
    body = listed.json()
    assert {"items", "trace", "as_of", "stale", "redacted"} <= set(body)
    items = {i["id"]: i for i in body["items"]}
    assert set(items) == {str(edge_t2_t1), str(edge_t2_t1b), str(edge_t3_t2)}
    shared = items[str(edge_t2_t1)]
    assert shared["shared_upstream"] is True
    assert shared["cert_status"] == "expired"
    assert shared["expires"] == (utc_today - timedelta(days=2)).isoformat()
    assert shared["verification_state"] == "recorded"
    assert shared["level"] == 1
    assert shared["digest"].startswith("sha256:")
    assert items[str(edge_t2_t1b)]["shared_upstream"] is True
    assert items[str(edge_t3_t2)]["shared_upstream"] is False
    assert items[str(edge_t3_t2)]["cert_status"] == "valid"

    # 按物料筛选：只保留上游有效供应该物料的关系
    by_material = call("GET", f"/api/tiers?material_id={material_2}", token=token, org_id=org)
    assert [i["id"] for i in by_material.json()["items"]] == [str(edge_t3_t2)]

    # 按供应商展开：depth=1 只到一级；depth=2 展开到二级并标出缺失上游
    depth1 = call("GET", f"/api/tiers?supplier_id={t1}&depth=1", token=token, org_id=org)
    assert [i["id"] for i in depth1.json()["items"]] == [str(edge_t2_t1)]
    depth2 = call("GET", f"/api/tiers?supplier_id={t1}&depth=2", token=token, org_id=org)
    depth2_items = depth2.json()["items"]
    assert [i["id"] for i in depth2_items if not i["unknown"]] == [str(edge_t2_t1), str(edge_t3_t2)]
    unknown_rows = [i for i in depth2_items if i["unknown"]]
    assert len(unknown_rows) == 1
    assert unknown_rows[0]["downstream_id"] == str(t3)
    assert unknown_rows[0]["upstream_id"] == "00000000-0000-0000-0000-000000000000"
    assert unknown_rows[0]["level"] == 3

    # 叶子供应商自身查询也显示资料不足，不推断为无依赖
    leaf = call("GET", f"/api/tiers?supplier_id={t3}&depth=1", token=token, org_id=org)
    leaf_items = leaf.json()["items"]
    assert len(leaf_items) == 1
    assert leaf_items[0]["unknown"] is True
    assert leaf_items[0]["downstream_id"] == str(t3)

    # 分页、id 筛选、非法参数、跨组织供应商、无权限
    p1 = call("GET", "/api/tiers?limit=1", token=token, org_id=org)
    assert len(p1.json()["items"]) == 1
    cursor = p1.json()["next_cursor"]
    seen = {p1.json()["items"][0]["id"]}
    while cursor:
        page = call("GET", f"/api/tiers?limit=1&cursor={cursor}", token=token, org_id=org)
        for item in page.json()["items"]:
            assert item["id"] not in seen
            seen.add(item["id"])
        cursor = page.json().get("next_cursor")
    assert len(seen) == 3
    by_id = call("GET", f"/api/tiers?id={edge_t2_t1}", token=token, org_id=org)
    assert [i["id"] for i in by_id.json()["items"]] == [str(edge_t2_t1)]
    expected_problem(call("GET", "/api/tiers?depth=0", token=token, org_id=org), 400, "BAD_INPUT")
    expected_problem(call("GET", "/api/tiers?depth=6", token=token, org_id=org), 400, "BAD_INPUT")
    expected_problem(call("GET", "/api/tiers?cursor=bad", token=token, org_id=org), 400, "BAD_INPUT")
    expected_problem(
        call("GET", f"/api/tiers?supplier_id={other}", token=token, org_id=org), 404, "NOT_VISIBLE"
    )
    seeded.create_person("limited")
    seeded.grant("limited", "HQ", "limited", ["session.read"], ["*"])
    denied = call(
        "GET",
        "/api/tiers",
        token=seeded.token("limited", org_codes=["HQ"]),
        org_id=org,
        headers={"X-Trace-Id": "tr-tiers-denied"},
    )
    expected_problem(denied, 403, "DENIED")
    assert any(
        r["decision"] == "deny" and r["operation"] == "tiers.read"
        for r in seeded.audit_rows(trace="tr-tiers-denied")
    )


def test_document_tier_evidence_marks_pending_verification(tier_org: Seeded) -> None:
    seeded = tier_org
    t1 = _supplier(seeded, "一级供应商甲")
    t2 = _supplier(seeded, "二级芯片供应商")
    edge_id = _edge(seeded, t2, t1, evidence="legacy-survey")
    other_edge = _edge(seeded, t2, t1, evidence="legacy-2", valid_from=datetime.now(UTC) - timedelta(days=1))
    evidence_id = _scanned_evidence(seeded)
    token = seeded.token("buyer", org_codes=["HQ"])
    org = seeded.orgs["HQ"]

    body = {"id": str(edge_id), "expected_version": 1, "evidence_id": evidence_id}
    missing_key = call(
        "POST", "/api/tiers/document", token=token, org_id=org, json_body=body
    )
    expected_problem(missing_key, 400, "BAD_INPUT")
    documented = _post(
        seeded, "/api/tiers/document", body, "tier-doc-key-0001", trace="tr-tier-doc"
    )
    assert documented.status_code == 200, documented.text
    result = documented.json()
    assert set(result) == {"id", "row_ver", "state", "trace"}
    assert result["state"] == "pending_verification"
    assert result["row_ver"] == 2
    replay = _post(seeded, "/api/tiers/document", body, "tier-doc-key-0001")
    assert replay.status_code == 200
    assert replay.json()["row_ver"] == 2
    assert len([r for r in seeded.audit_rows() if r["operation"] == "tiers.document"]) == 1

    listed = call("GET", "/api/tiers?limit=10", token=token, org_id=org)
    items = {i["id"]: i for i in listed.json()["items"]}
    assert items[str(edge_id)]["verification_state"] == "pending_verification"
    assert items[str(edge_id)]["evidence_id"] == evidence_id
    assert items[str(other_edge)]["verification_state"] == "recorded"

    # 版本冲突、未扫描证据、未知占位、不存在
    stale = _post(
        seeded,
        "/api/tiers/document",
        {**body, "expected_version": 1},
        "tier-doc-key-0002",
    )
    conflict = expected_problem(stale, 409, "CONFLICT")
    assert conflict.get("current_version") == 2
    raw_file = call(
        "POST",
        "/api/files",
        token=token,
        org_id=org,
        headers={"Idempotency-Key": "tier-raw-file-1"},
        json_body={"name": "x", "media_type": "text/plain", "size": 1, "checksum": "x"},
    ).json()
    unscanned = _post(
        seeded,
        "/api/tiers/document",
        {"id": str(edge_id), "expected_version": 2, "evidence_id": raw_file["file_id"]},
        "tier-doc-key-0003",
    )
    expected_problem(unscanned, 422, "RULE_FAILED")
    expected_problem(
        _post(
            seeded,
            "/api/tiers/document",
            {"id": str(uuid.uuid4()), "expected_version": 1, "evidence_id": evidence_id},
            "tier-doc-key-0004",
        ),
        404,
        "NOT_VISIBLE",
    )
    # 无权限 403 留痕
    seeded.create_person("viewer")
    seeded.grant("viewer", "HQ", "viewer", ["tiers.read", "session.read"], ["*"])
    denied = call(
        "POST",
        "/api/tiers/document",
        token=seeded.token("viewer", org_codes=["HQ"]),
        org_id=org,
        headers={"Idempotency-Key": "tier-doc-key-0005", "X-Trace-Id": "tr-tier-doc-denied"},
        json_body=body,
    )
    expected_problem(denied, 403, "DENIED")
    assert any(
        r["decision"] == "deny" and r["operation"] == "tiers.document"
        for r in seeded.audit_rows(trace="tr-tier-doc-denied")
    )
