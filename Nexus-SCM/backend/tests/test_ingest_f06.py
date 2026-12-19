"""F06 文件、批次、事件接入与快照重放测试。"""

from __future__ import annotations

import asyncio
import hashlib
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx
import pytest
from app.core.snapshots import (
    add_snapshot_member,
    create_snapshot,
    publish_snapshot,
    replay_snapshot,
    resolve_publication,
    seal_snapshot,
)
from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError

from tests.test_identity_audit import Seeded, call, expected_problem

# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------


@pytest.fixture
def ingest_org(app_database: Engine, api_runtime: None) -> Seeded:
    seeded = Seeded(engine=app_database, tenant_id=uuid.uuid4())
    seeded.create_org("HQ")
    seeded.create_org("TARGET")
    seeded.create_person("admin")
    seeded.grant("admin", "HQ", "system_admin", ["*.*"], ["*"])
    seeded.grant("admin", "TARGET", "system_admin_target", ["*.*"], ["*"])
    return seeded


@contextmanager
def _tx(seeded: Seeded) -> Iterator[Any]:
    with seeded.engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :tenant, true)"),
            {"tenant": str(seeded.tenant_id)},
        )
        yield conn


def _raw_request(
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    content: bytes | None = None,
) -> httpx.Response:
    from app.main import create_app

    async def run() -> httpx.Response:
        transport = httpx.ASGITransport(app=create_app())
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.request(method, path, headers=headers, content=content)

    return asyncio.run(run())


def _admin_headers(seeded: Seeded, key: str | None = None) -> dict[str, str]:
    headers = {
        "Authorization": f"Bearer {seeded.token('admin', org_codes=['HQ'])}",
        "X-Org-Id": str(seeded.orgs["HQ"]),
    }
    if key is not None:
        headers["Idempotency-Key"] = key
    return headers


def _post(
    seeded: Seeded,
    path: str,
    body: dict[str, Any],
    key: str | None = None,
    *,
    trace: str | None = None,
    account: str = "admin",
    org_code: str = "HQ",
    token: str | None = None,
) -> httpx.Response:
    headers = {}
    if key is not None:
        headers["Idempotency-Key"] = key
    if trace:
        headers["X-Trace-Id"] = trace
    return call(
        "POST",
        path,
        token=token or seeded.token(account, org_codes=[org_code]),
        org_id=seeded.orgs[org_code],
        headers=headers,
        json_body=body,
    )


def _create_connector(seeded: Seeded, org_code: str = "HQ", scope: str | None = None) -> uuid.UUID:
    connector_id = uuid.uuid4()
    with _tx(seeded) as conn:
        conn.execute(
            text(
                """
                INSERT INTO gov.connector
                  (tenant_id, id, org_id, source_key, scope_key, secret_ref, schedule, cursor_seq)
                VALUES (:tenant, :id, :org, 'ERP', :scope, 'vault://demo/erp', 'daily', 0)
                """
            ),
            {
                "tenant": str(seeded.tenant_id),
                "id": str(connector_id),
                "org": str(seeded.orgs[org_code]),
                "scope": scope or f"scope-{connector_id.hex[:6]}",
            },
        )
    return connector_id


def _open_batch(
    seeded: Seeded,
    connector_id: uuid.UUID,
    *,
    from_seq: int = 1,
    to_seq: int = 2,
    expected: int = 2,
    checksum: str = "batch-checksum-1",
    key: str | None = None,
    org_code: str = "HQ",
) -> httpx.Response:
    body = {
        "connector_id": str(connector_id),
        "checksum": checksum,
        "from_seq": from_seq,
        "to_seq": to_seq,
        "expected": expected,
    }
    return _post(
        seeded,
        "/api/batches/open",
        body,
        key or f"open-{uuid.uuid4()}",
        org_code=org_code,
    )


def _base_event(
    connector_id: uuid.UUID,
    batch_id: uuid.UUID,
    *,
    event_key: str | None = None,
    external_key: str | None = None,
    rev: int = 1,
    occurred_at: datetime | None = None,
) -> dict[str, Any]:
    return {
        "connector_id": str(connector_id),
        "batch_id": str(batch_id),
        "event_key": event_key or f"evt-{uuid.uuid4()}",
        "external_key": external_key or f"ext-{uuid.uuid4()}",
        "rev": rev,
        "occurred_at": (occurred_at or datetime.now(UTC)).isoformat(),
    }


def _send_event(
    seeded: Seeded,
    path: str,
    payload: dict[str, Any],
    *,
    key: str | None = None,
    trace: str | None = None,
    token: str | None = None,
) -> httpx.Response:
    return _post(
        seeded,
        path,
        payload,
        key or f"evt-key-{uuid.uuid4()}",
        trace=trace,
        token=token,
    )


def _create_demo_material(seeded: Seeded, code: str = "MAT-001") -> uuid.UUID:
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
                "vf": datetime.now(UTC) - timedelta(days=1),
            },
        )
    return material_id


def _create_site(seeded: Seeded, code: str, org_code: str = "HQ") -> uuid.UUID:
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
                "code": code,
            },
        )
    return site_id


def _create_lotplan(seeded: Seeded, org_code: str = "HQ") -> uuid.UUID:
    material_id = _create_demo_material(seeded)
    site_id = _create_site(seeded, f"S-{uuid.uuid4().hex[:6]}", org_code)
    with _tx(seeded) as conn:
        supplier_id = conn.execute(
            text(
                """
                INSERT INTO buy.supplier
                  (tenant_id, org_id, legal_no, name, state, valid_from)
                VALUES (:tenant, :org, :legal, '模拟供应商', 'active', :vf) RETURNING id
                """
            ),
            {
                "tenant": str(seeded.tenant_id),
                "org": str(seeded.orgs[org_code]),
                "legal": f"L-{uuid.uuid4().hex[:10]}",
                "vf": datetime.now(UTC) - timedelta(days=1),
            },
        ).scalar_one()
        source_id = conn.execute(
            text(
                """
                INSERT INTO buy.source
                  (tenant_id, supplier_id, material_id, site_id, valid_from)
                VALUES (:tenant, :supplier, :material, :site, :vf) RETURNING id
                """
            ),
            {
                "tenant": str(seeded.tenant_id),
                "supplier": str(supplier_id),
                "material": str(material_id),
                "site": str(site_id),
                "vf": datetime.now(UTC) - timedelta(days=1),
            },
        ).scalar_one()
        po_id = conn.execute(
            text(
                """
                INSERT INTO buy.po
                  (tenant_id, source_id, org_id, doc_no, seq, uom, due_at, qty, cancelled)
                VALUES (:tenant, :source, :org, :doc, 1, 'EA', :due, 100, 0) RETURNING id
                """
            ),
            {
                "tenant": str(seeded.tenant_id),
                "source": str(source_id),
                "org": str(seeded.orgs[org_code]),
                "doc": f"PO-{uuid.uuid4().hex[:8]}",
                "due": datetime.now(UTC) + timedelta(days=5),
            },
        ).scalar_one()
        lotplan_id = conn.execute(
            text(
                """
                INSERT INTO buy.lotplan
                  (tenant_id, po_id, seq, from_at, end_at, qty)
                VALUES (:tenant, :po, 1, :from_at, :end_at, 100) RETURNING id
                """
            ),
            {
                "tenant": str(seeded.tenant_id),
                "po": str(po_id),
                "from_at": datetime.now(UTC),
                "end_at": datetime.now(UTC) + timedelta(days=3),
            },
        ).scalar_one()
    return lotplan_id


def _create_scanned_file(seeded: Seeded, data: bytes = b"evidence-content", name: str = "evidence.txt") -> str:
    checksum = hashlib.sha256(data).hexdigest()
    created = _post(
        seeded,
        "/api/files",
        {"name": name, "media_type": "text/plain", "size": len(data), "checksum": checksum},
        f"file-create-{uuid.uuid4()}",
    )
    assert created.status_code == 201, created.text
    body = created.json()
    uploaded = _raw_request(
        "PUT",
        body["upload_url"],
        headers={"Content-Type": "text/plain"},
        content=data,
    )
    assert uploaded.status_code == 200, uploaded.text
    completed = _post(
        seeded,
        "/api/files/complete",
        {"file_id": body["file_id"], "checksum": checksum},
        f"file-complete-{uuid.uuid4()}",
    )
    assert completed.status_code == 202, completed.text
    return str(body["file_id"])


# ---------------------------------------------------------------------------
# 文件
# ---------------------------------------------------------------------------


def test_file_upload_scan_download_and_idempotency(ingest_org: Seeded) -> None:
    seeded = ingest_org
    data = "中文、空格、引号\"与换行\n导出内容".encode()
    checksum = hashlib.sha256(data).hexdigest()
    headers = _admin_headers(seeded, "file-create-key-0001")

    created = call(
        "POST",
        "/api/files",
        token=seeded.token("admin", org_codes=["HQ"]),
        org_id=seeded.orgs["HQ"],
        headers={"Idempotency-Key": "file-create-key-0001"},
        json_body={
            "name": "证据 文件.txt",
            "media_type": "text/plain",
            "size": len(data),
            "checksum": checksum,
        },
    )
    assert created.status_code == 201, created.text
    body = created.json()
    assert set(body) == {"file_id", "upload_url", "expires_at", "trace"}
    assert body["upload_url"].startswith(f"/api/files/{body['file_id']}/content?token=")

    # 同键同文回放同一文件
    replay = call(
        "POST",
        "/api/files",
        token=seeded.token("admin", org_codes=["HQ"]),
        org_id=seeded.orgs["HQ"],
        headers={"Idempotency-Key": "file-create-key-0001"},
        json_body={
            "name": "证据 文件.txt",
            "media_type": "text/plain",
            "size": len(data),
            "checksum": checksum,
        },
    )
    assert replay.status_code == 201
    assert replay.json() == body
    del headers

    # 伪造签名上传链接被拒
    tampered = _raw_request(
        "PUT", body["upload_url"].replace("token=", "token=x"), content=data
    )
    assert tampered.status_code == 403

    uploaded = _raw_request("PUT", body["upload_url"], content=data)
    assert uploaded.status_code == 200
    assert uploaded.json()["size"] == len(data)

    completed = _post(
        seeded,
        "/api/files/complete",
        {"file_id": body["file_id"], "checksum": checksum},
        "file-complete-key-0001",
    )
    assert completed.status_code == 202, completed.text
    accepted = completed.json()
    assert set(accepted) == {"job_id", "state", "trace"}
    assert accepted["state"] == "queued"

    job = call(
        "GET",
        f"/api/jobs/{accepted['job_id']}",
        token=seeded.token("admin", org_codes=["HQ"]),
        org_id=seeded.orgs["HQ"],
    )
    assert job.status_code == 200
    assert job.json()["state"] == "succeeded"
    assert job.json()["file_id"] == body["file_id"]

    download = call(
        "GET",
        f"/api/files/{body['file_id']}/download",
        token=seeded.token("admin", org_codes=["HQ"]),
        org_id=seeded.orgs["HQ"],
    )
    assert download.status_code == 200, download.text
    dl = download.json()
    assert set(dl) == {"file_id", "download_url", "expires_at", "trace"}
    content = _raw_request("GET", dl["download_url"])
    assert content.status_code == 200
    assert content.content == data
    assert "attachment" in content.headers["content-disposition"]

    # 下载链接跨组织不可见
    cross = call(
        "GET",
        f"/api/files/{body['file_id']}/download",
        token=seeded.token("admin", org_codes=["TARGET"]),
        org_id=seeded.orgs["TARGET"],
    )
    expected_problem(cross, 404, "NOT_VISIBLE")


def test_file_complete_rejects_checksum_and_scan_failure(ingest_org: Seeded) -> None:
    seeded = ingest_org
    data = b"hello"
    checksum = hashlib.sha256(data).hexdigest()
    created = _post(
        seeded,
        "/api/files",
        {"name": "a.txt", "media_type": "text/plain", "size": len(data), "checksum": checksum},
        "file-create-key-0002",
    ).json()
    _raw_request("PUT", created["upload_url"], content=data)
    wrong = _post(
        seeded,
        "/api/files/complete",
        {"file_id": created["file_id"], "checksum": "0" * 64},
        "file-complete-wrong-01",
    )
    expected_problem(wrong, 422, "RULE_FAILED")
    # 未上传内容
    created2 = _post(
        seeded,
        "/api/files",
        {"name": "b.txt", "media_type": "text/plain", "size": len(data), "checksum": checksum},
        "file-create-key-0003",
    ).json()
    not_uploaded = _post(
        seeded,
        "/api/files/complete",
        {"file_id": created2["file_id"], "checksum": checksum},
        "file-complete-notup-1",
    )
    expected_problem(not_uploaded, 422, "RULE_FAILED")

    # 恶意内容：扫描失败后不可下载
    evil = b"EICAR-STANDARD-ANTIVIRUS-TEST-FILE"
    evil_checksum = hashlib.sha256(evil).hexdigest()
    created3 = _post(
        seeded,
        "/api/files",
        {"name": "evil.bin", "media_type": "application/octet-stream", "size": len(evil),
         "checksum": evil_checksum},
        "file-create-key-0004",
    ).json()
    _raw_request("PUT", created3["upload_url"], content=evil)
    completed = _post(
        seeded,
        "/api/files/complete",
        {"file_id": created3["file_id"], "checksum": evil_checksum},
        "file-complete-evil-01",
    )
    assert completed.status_code == 202
    job = call(
        "GET",
        f"/api/jobs/{completed.json()['job_id']}",
        token=seeded.token("admin", org_codes=["HQ"]),
        org_id=seeded.orgs["HQ"],
    )
    assert job.json()["state"] == "failed"
    download = call(
        "GET",
        f"/api/files/{created3['file_id']}/download",
        token=seeded.token("admin", org_codes=["HQ"]),
        org_id=seeded.orgs["HQ"],
    )
    expected_problem(download, 422, "RULE_FAILED")


def test_disabled_or_revoked_user_cannot_use_old_download_link(ingest_org: Seeded) -> None:
    """P59 跨页回归：停用后旧文件链接下一次下载被拒绝。"""
    seeded = ingest_org
    clerk_id = seeded.create_person("clerk")
    seeded.grant(
        "clerk",
        "HQ",
        "file_clerk",
        ["files.create", "files.complete", "files.download", "session.read"],
        ["*"],
    )
    clerk_token = seeded.token("clerk", org_codes=["HQ"])
    data = b"old-link-content"
    checksum = hashlib.sha256(data).hexdigest()
    created = _post(
        seeded,
        "/api/files",
        {"name": "old.txt", "media_type": "text/plain", "size": len(data), "checksum": checksum},
        "clerk-file-create-01",
        token=clerk_token,
    )
    assert created.status_code == 201, created.text
    _raw_request("PUT", created.json()["upload_url"], content=data)
    completed = _post(
        seeded,
        "/api/files/complete",
        {"file_id": created.json()["file_id"], "checksum": checksum},
        "clerk-file-complete-1",
        token=clerk_token,
    )
    assert completed.status_code == 202
    download = call(
        "GET",
        f"/api/files/{created.json()['file_id']}/download",
        token=clerk_token,
        org_id=seeded.orgs["HQ"],
    )
    assert download.status_code == 200, download.text
    old_link = download.json()["download_url"]
    assert _raw_request("GET", old_link).status_code == 200

    # 停用成员
    disabled = _post(
        seeded,
        "/api/users/disable",
        {"id": str(clerk_id), "expected_version": 1, "reason": "离岗"},
        "disable-clerk-key-01",
    )
    assert disabled.status_code == 200, disabled.text
    refused = _raw_request("GET", old_link)
    expected_problem(refused, 403, "DENIED")
    assert "停用" in refused.json()["message"]
    # 旧令牌申请下载同样被拒
    fresh = call(
        "GET",
        f"/api/files/{created.json()['file_id']}/download",
        token=clerk_token,
        org_id=seeded.orgs["HQ"],
    )
    expected_problem(fresh, 403, "DENIED")


def test_file_operations_require_permission_and_audit_denial(ingest_org: Seeded) -> None:
    seeded = ingest_org
    seeded.create_person("viewer")
    seeded.grant("viewer", "HQ", "viewer", ["session.read"], ["*"])
    token = seeded.token("viewer", org_codes=["HQ"])
    denied = call(
        "GET",
        f"/api/files/{uuid.uuid4()}/download",
        token=token,
        org_id=seeded.orgs["HQ"],
        headers={"X-Trace-Id": "tr-file-denied"},
    )
    expected_problem(denied, 403, "DENIED")
    assert any(
        row["decision"] == "deny" and row["operation"] == "files.download"
        for row in seeded.audit_rows(trace="tr-file-denied")
    )
    create_denied = _post(
        seeded,
        "/api/files",
        {"name": "x", "media_type": "text/plain", "size": 1, "checksum": "x"},
        "denied-file-create-1",
        token=token,
    )
    expected_problem(create_denied, 403, "DENIED")


# ---------------------------------------------------------------------------
# 批次与事件
# ---------------------------------------------------------------------------


def test_batches_open_close_blocked_and_ready(ingest_org: Seeded) -> None:
    seeded = ingest_org
    connector_id = _create_connector(seeded)
    opened = _open_batch(seeded, connector_id, from_seq=1, to_seq=2, expected=2, checksum="c1")
    assert opened.status_code == 201, opened.text
    batch = opened.json()
    assert batch["state"] == "loading"
    batch_id = batch["id"]

    # 同区间同摘要返回原批次；同区间不同摘要 409
    replay_same = _open_batch(seeded, connector_id, from_seq=1, to_seq=2, expected=2, checksum="c1")
    assert replay_same.status_code == 201
    assert replay_same.json()["id"] == batch_id
    different = _open_batch(seeded, connector_id, from_seq=1, to_seq=2, expected=2, checksum="c2")
    expected_problem(different, 409, "CONFLICT")
    bad_range = _open_batch(seeded, connector_id, from_seq=5, to_seq=3, expected=1, checksum="c3")
    expected_problem(bad_range, 422, "RULE_FAILED")

    # 先写入 2 条库存事件，但 close 声明 actual=1 → blocked，游标不推进
    material_id = _create_demo_material(seeded)
    site_id = _create_site(seeded, "WH-B1")
    for i in range(2):
        event = _base_event(connector_id, uuid.UUID(batch_id), event_key=f"b1-evt-{i}", rev=1)
        event.update(
            {
                "site_id": str(site_id),
                "material_id": str(material_id),
                "lot": "L1",
                "bin_code": f"0{i}",
                "good": "10",
                "blocked": "0",
                "reserved": "0",
            }
        )
        assert _send_event(seeded, "/api/events/stock", event).status_code == 200
    blocked = _post(
        seeded,
        "/api/batches/close",
        {"batch_id": batch_id, "checksum": "c1", "actual": 1},
        "close-blocked-1",
    )
    assert blocked.status_code == 200, blocked.text
    assert blocked.json()["state"] == "blocked"
    with _tx(seeded) as conn:
        cursor = conn.execute(
            text("SELECT cursor_seq FROM gov.connector WHERE id = :id"), {"id": str(connector_id)}
        ).scalar_one()
        batch_state = conn.execute(
            text("SELECT state FROM gov.batch WHERE id = :id"), {"id": batch_id}
        ).scalar_one()
    assert cursor == 0
    assert batch_state == "blocked"

    # 新批次：2 条事件，实际数与预期一致 → ready 并推进游标
    opened2 = _open_batch(seeded, connector_id, from_seq=3, to_seq=4, expected=2, checksum="c4")
    batch2 = opened2.json()
    assert opened2.status_code == 201
    for i in range(2):
        event = _base_event(connector_id, uuid.UUID(batch2["id"]), event_key=f"b2-evt-{i}", rev=1)
        event.update(
            {
                "site_id": str(site_id),
                "material_id": str(material_id),
                "lot": "L2",
                "bin_code": f"1{i}",
                "good": "12",
                "blocked": "0",
                "reserved": "0",
            }
        )
        assert _send_event(seeded, "/api/events/stock", event).status_code == 200
    closed = _post(
        seeded,
        "/api/batches/close",
        {"batch_id": batch2["id"], "checksum": "c4", "actual": 2},
        "close-ready-1",
    )
    assert closed.status_code == 200, closed.text
    assert closed.json()["state"] == "ready"
    with _tx(seeded) as conn:
        cursor = conn.execute(
            text("SELECT cursor_seq FROM gov.connector WHERE id = :id"), {"id": str(connector_id)}
        ).scalar_one()
    assert cursor == 4
    # 封存后新事件被拒绝
    late = _base_event(connector_id, uuid.UUID(batch2["id"]))
    late.update(
        {
            "site_id": str(site_id),
            "material_id": str(material_id),
            "lot": "L3",
            "bin_code": "20",
            "good": "5",
            "blocked": "0",
            "reserved": "0",
        }
    )
    expected_problem(_send_event(seeded, "/api/events/stock", late), 409, "CONFLICT")


def test_stock_event_rules_duplicates_historic_and_validation(ingest_org: Seeded) -> None:
    seeded = ingest_org
    connector_id = _create_connector(seeded)
    batch_id = uuid.UUID(_open_batch(seeded, connector_id).json()["id"])
    material_id = _create_demo_material(seeded)
    site_id = _create_site(seeded, "WH-S1")

    payload = _base_event(connector_id, batch_id, event_key="stock-evt-1", external_key="stock-ext-1", rev=1)
    payload.update(
        {
            "site_id": str(site_id),
            "material_id": str(material_id),
            "lot": "L1",
            "bin_code": "01",
            "good": "100",
            "blocked": "10",
            "reserved": "20",
        }
    )
    applied = _send_event(seeded, "/api/events/stock", payload, trace="tr-stock-1")
    assert applied.status_code == 200, applied.text
    receipt = applied.json()
    assert receipt == {"event_key": "stock-evt-1", "disposition": "applied", "trace": "tr-stock-1"}

    # 同事件键同内容 → duplicate
    duplicate = _send_event(seeded, "/api/events/stock", payload)
    assert duplicate.status_code == 200
    assert duplicate.json()["disposition"] == "duplicate"
    # 同事件键不同内容 → 409
    changed = {**payload, "good": "200"}
    expected_problem(_send_event(seeded, "/api/events/stock", changed), 409, "CONFLICT")

    # 冻结+预留超过良品 → 422，且原始事件回滚不落库
    invalid = _base_event(connector_id, batch_id, event_key="stock-evt-bad", rev=1)
    invalid.update(
        {
            "site_id": str(site_id),
            "material_id": str(material_id),
            "lot": "L1",
            "bin_code": "02",
            "good": "10",
            "blocked": "8",
            "reserved": "5",
        }
    )
    expected_problem(_send_event(seeded, "/api/events/stock", invalid), 422, "RULE_FAILED")
    with _tx(seeded) as conn:
        raw_count = conn.execute(
            text("SELECT count(*) FROM gov.raw_event WHERE event_key = 'stock-evt-bad'")
        ).scalar_one()
    assert raw_count == 0

    # 新修订生效，迟到旧修订只补历史
    rev5 = _base_event(connector_id, batch_id, event_key="stock-evt-5", external_key="stock-ext-1", rev=5)
    rev5.update(
        {
            "site_id": str(site_id),
            "material_id": str(material_id),
            "lot": "L1",
            "bin_code": "01",
            "good": "150",
            "blocked": "20",
            "reserved": "30",
        }
    )
    assert _send_event(seeded, "/api/events/stock", rev5).json()["disposition"] == "applied"
    rev4 = {**rev5, "event_key": "stock-evt-4", "rev": 4, "good": "120"}
    # 同外部键同修订只能用新外部键携带旧修订
    rev4["external_key"] = "stock-ext-legacy"
    late = _send_event(seeded, "/api/events/stock", rev4)
    assert late.status_code == 200
    assert late.json()["disposition"] == "historic"
    with _tx(seeded) as conn:
        row = conn.execute(
            text(
                """
                SELECT good, blocked, reserved, rev FROM logi.stock
                WHERE site_id = :site AND material_id = :material AND bin_code = '01' AND lot = 'L1'
                """
            ),
            {"site": str(site_id), "material": str(material_id)},
        ).mappings().one()
        raw_count = conn.execute(
            text("SELECT count(*) FROM gov.raw_event WHERE batch_id = :b"), {"b": str(batch_id)}
        ).scalar_one()
    assert int(row["rev"]) == 5
    assert float(row["good"]) == 150.0
    assert float(row["blocked"]) == 20.0
    assert float(row["reserved"]) == 30.0
    assert raw_count == 3  # stock-evt-1, stock-evt-5, stock-evt-4

    # 跨组织站点不可见
    target_connector = _create_connector(seeded, "TARGET")
    target_batch_id = uuid.UUID(
        _open_batch(seeded, target_connector, org_code="TARGET").json()["id"]
    )
    foreign = _base_event(target_connector, target_batch_id, rev=1)
    foreign.update(
        {
            "site_id": str(site_id),
            "material_id": str(material_id),
            "lot": "L1",
            "bin_code": "01",
            "good": "1",
            "blocked": "0",
            "reserved": "0",
        }
    )
    forbidden = _post(
        seeded,
        "/api/events/stock",
        foreign,
        "evt-foreign-key-1",
        token=seeded.token("admin", org_codes=["TARGET"]),
        org_code="TARGET",
    )
    expected_problem(forbidden, 404, "NOT_VISIBLE")


def test_promises_require_scanned_evidence_and_keep_history(ingest_org: Seeded) -> None:
    seeded = ingest_org
    connector_id = _create_connector(seeded)
    batch_id = uuid.UUID(_open_batch(seeded, connector_id).json()["id"])
    lotplan_id = _create_lotplan(seeded, "HQ")
    evidence_id = _create_scanned_file(seeded)

    due = datetime.now(UTC) + timedelta(days=2)
    payload = _base_event(connector_id, batch_id, event_key="promise-5", external_key="promise-ext", rev=5)
    payload.update(
        {
            "lotplan_id": str(lotplan_id),
            "qty": "100",
            "due_at": due.isoformat(),
            "evidence_id": evidence_id,
        }
    )
    first = _send_event(seeded, "/api/events/promises", payload)
    assert first.status_code == 200, first.text
    assert first.json()["disposition"] == "applied"
    assert _send_event(seeded, "/api/events/promises", payload).json()["disposition"] == "duplicate"

    rev4 = {**payload, "event_key": "promise-4", "rev": 4, "qty": "80"}
    rev4["external_key"] = "promise-ext-4"
    late = _send_event(seeded, "/api/events/promises", rev4)
    assert late.status_code == 200
    assert late.json()["disposition"] == "historic"
    with _tx(seeded) as conn:
        rows = conn.execute(
            text(
                "SELECT rev, qty FROM buy.promise WHERE lotplan_id = :lot ORDER BY rev"
            ),
            {"lot": str(lotplan_id)},
        ).all()
    assert [(int(r[0]), float(r[1])) for r in rows] == [(4, 80.0), (5, 100.0)]

    # 未扫描文件不能作证据
    raw_file = _post(
        seeded,
        "/api/files",
        {"name": "unscanned.txt", "media_type": "text/plain", "size": 4, "checksum": "abc"},
        "unscanned-file-1",
    ).json()
    bad_evidence = {
        **payload,
        "event_key": "promise-bad-evidence",
        "rev": 6,
        "evidence_id": raw_file["file_id"],
        "external_key": "promise-ext-6",
    }
    expected_problem(_send_event(seeded, "/api/events/promises", bad_evidence), 422, "RULE_FAILED")

    # 跨组织 lotplan 不可见
    foreign_lot = _create_lotplan(seeded, "TARGET")
    target_connector = _create_connector(seeded, "TARGET")
    target_batch = uuid.UUID(
        _open_batch(seeded, target_connector, org_code="TARGET").json()["id"]
    )
    foreign = _base_event(target_connector, target_batch, rev=1)
    foreign.update(
        {
            "lotplan_id": str(foreign_lot),
            "qty": "10",
            "due_at": due.isoformat(),
            "evidence_id": evidence_id,
        }
    )
    # 当前令牌属 HQ，连接器属 TARGET，连接器即不可见
    expected_problem(_send_event(seeded, "/api/events/promises", foreign), 404, "NOT_VISIBLE")


def test_milestone_after_signed_only_adds_evidence(ingest_org: Seeded) -> None:
    seeded = ingest_org
    connector_id = _create_connector(seeded)
    batch_id = uuid.UUID(_open_batch(seeded, connector_id).json()["id"])
    origin = _create_site(seeded, "WH-ORIGIN")
    target = _create_site(seeded, "WH-TARGET")
    with _tx(seeded) as conn:
        shipment_id = conn.execute(
            text(
                """
                INSERT INTO logi.shipment (tenant_id, ref_no, mode, carrier)
                VALUES (:tenant, :ref, 'ROAD', '模拟承运商') RETURNING id
                """
            ),
            {"tenant": str(seeded.tenant_id), "ref": f"SH-{uuid.uuid4().hex[:8]}"},
        ).scalar_one()
        leg_id = conn.execute(
            text(
                """
                INSERT INTO logi.leg
                  (tenant_id, shipment_id, origin_id, target_id, seq, planned_at, eta)
                VALUES (:tenant, :shipment, :origin, :target, 1, :planned, :eta) RETURNING id
                """
            ),
            {
                "tenant": str(seeded.tenant_id),
                "shipment": str(shipment_id),
                "origin": str(origin),
                "target": str(target),
                "planned": datetime.now(UTC),
                "eta": datetime.now(UTC) + timedelta(hours=5),
            },
        ).scalar_one()

    t1 = datetime.now(UTC)
    t2 = t1 + timedelta(hours=3)
    first = _base_event(connector_id, batch_id, event_key="ms-1", rev=1, occurred_at=t1)
    first.update(
        {
            "leg_id": str(leg_id),
            "location": "上海仓",
            "zone": "Asia/Shanghai",
            "eta": (t1 + timedelta(hours=2)).isoformat(),
            "actual_at": t2.isoformat(),
        }
    )
    assert _send_event(seeded, "/api/events/milestones", first).status_code == 200
    with _tx(seeded) as conn:
        leg = conn.execute(
            text("SELECT eta, actual_at FROM logi.leg WHERE id = :id"), {"id": str(leg_id)}
        ).mappings().one()
    assert leg["actual_at"] == t2

    # 已签收后的迟到定位：只追加定位证据，不回退 actual_at
    later_arrival = _base_event(
        connector_id, batch_id, event_key="ms-2", rev=2, occurred_at=t2 + timedelta(minutes=10)
    )
    later_arrival.update(
        {
            "leg_id": str(leg_id),
            "location": "客户收货区",
            "zone": "Asia/Shanghai",
            "eta": (t2 - timedelta(hours=1)).isoformat(),
        }
    )
    assert _send_event(seeded, "/api/events/milestones", later_arrival).status_code == 200
    with _tx(seeded) as conn:
        leg_after = conn.execute(
            text("SELECT actual_at FROM logi.leg WHERE id = :id"), {"id": str(leg_id)}
        ).scalar_one()
        milestones = conn.execute(
            text(
                "SELECT seq, location FROM logi.milestone WHERE leg_id = :id ORDER BY seq"
            ),
            {"id": str(leg_id)},
        ).all()
    assert leg_after == t2
    assert [(int(r[0]), r[1]) for r in milestones] == [(0, "上海仓"), (1, "客户收货区")]


def test_production_revisions_and_frozen_schedule(ingest_org: Seeded) -> None:
    seeded = ingest_org
    connector_id = _create_connector(seeded)
    batch_id = uuid.UUID(_open_batch(seeded, connector_id).json()["id"])
    material_id = _create_demo_material(seeded)
    site_id = _create_site(seeded, "FAC-1")
    d1 = datetime.now(UTC) + timedelta(days=1)
    d2 = d1 + timedelta(days=1)
    d3 = d2 + timedelta(days=1)
    with _tx(seeded) as conn:
        work_id = conn.execute(
            text(
                """
                INSERT INTO plan.work_order
                  (tenant_id, material_id, site_id, work_no, qty, shift, priority, frozen, due_at)
                VALUES (:tenant, :material, :site, :no, 100, 'A', 1, false, :due) RETURNING id
                """
            ),
            {
                "tenant": str(seeded.tenant_id),
                "material": str(material_id),
                "site": str(site_id),
                "no": f"WO-{uuid.uuid4().hex[:8]}",
                "due": d1,
            },
        ).scalar_one()

    def production(rev: int, completed: str, shift: str, due: datetime, frozen: bool) -> dict[str, Any]:
        event = _base_event(
            connector_id,
            batch_id,
            event_key=f"prod-{rev}",
            external_key=f"prod-ext-{rev}",
            rev=rev,
        )
        event.update(
            {
                "work_id": str(work_id),
                "shift": shift,
                "completed": completed,
                "frozen": frozen,
                "due_at": due.isoformat(),
            }
        )
        return event

    assert _send_event(seeded, "/api/events/production", production(1, "10", "A", d1, False)).json()[
        "disposition"
    ] == "applied"
    # 跳过 rev2 先到 rev3
    assert _send_event(seeded, "/api/events/production", production(3, "30", "B", d2, False)).json()[
        "disposition"
    ] == "applied"
    # 迟到 rev2 只补历史，不覆盖当前排程
    late = _send_event(seeded, "/api/events/production", production(2, "20", "C", d3, False))
    assert late.status_code == 200
    assert late.json()["disposition"] == "historic"
    with _tx(seeded) as conn:
        work = conn.execute(
            text("SELECT shift, due_at, frozen, qty FROM plan.work_order WHERE id = :id"),
            {"id": str(work_id)},
        ).mappings().one()
        progress = conn.execute(
            text("SELECT rev FROM plan.progress WHERE work_id = :id ORDER BY rev"),
            {"id": str(work_id)},
        ).all()
    assert work["shift"] == "B"
    assert work["due_at"] == d2
    assert [int(r[0]) for r in progress] == [1, 2, 3]

    # 冻结工序
    assert _send_event(seeded, "/api/events/production", production(4, "40", "B", d2, True)).json()[
        "disposition"
    ] == "applied"
    frozen_change = _send_event(seeded, "/api/events/production", production(5, "45", "D", d3, True))
    expected_problem(frozen_change, 422, "RULE_FAILED")
    # 完成量超过工单数量
    over = _send_event(seeded, "/api/events/production", production(6, "200", "B", d2, True))
    expected_problem(over, 422, "RULE_FAILED")


def test_orders_signatures_and_vouchers(ingest_org: Seeded) -> None:
    seeded = ingest_org
    connector_id = _create_connector(seeded)
    batch_id = uuid.UUID(_open_batch(seeded, connector_id).json()["id"])
    material_id = _create_demo_material(seeded)
    with _tx(seeded) as conn:
        sales_id = conn.execute(
            text(
                """
                INSERT INTO plan.sales (tenant_id, org_id, customer, period, order_no)
                VALUES (:tenant, :org, '模拟客户', :period, :no) RETURNING id
                """
            ),
            {
                "tenant": str(seeded.tenant_id),
                "org": str(seeded.orgs["HQ"]),
                "period": date.today(),
                "no": f"SO-{uuid.uuid4().hex[:8]}",
            },
        ).scalar_one()

    due = datetime.now(UTC) + timedelta(days=3)

    def order_event(rev: int, *, price: str | None, currency: str | None, open_qty: str = "100") -> dict:
        event = _base_event(
            connector_id, batch_id, event_key=f"order-{rev}", external_key="order-ext", rev=rev
        )
        event.update(
            {
                "sales_id": str(sales_id),
                "material_id": str(material_id),
                "seq": 1,
                "qty": "100",
                "open_qty": open_qty,
                "due_at": due.isoformat(),
                "price": price,
                "currency": currency,
            }
        )
        return event

    bad_price = order_event(1, price="12.50", currency=None)
    expected_problem(_send_event(seeded, "/api/events/orders", bad_price), 422, "RULE_FAILED")
    bad_open = order_event(1, price="12.50", currency="CNY", open_qty="120")
    expected_problem(_send_event(seeded, "/api/events/orders", bad_open), 422, "RULE_FAILED")
    applied = _send_event(seeded, "/api/events/orders", order_event(1, price="12.50", currency="CNY"))
    assert applied.status_code == 200, applied.text
    assert applied.json()["disposition"] == "applied"
    line = None
    with _tx(seeded) as conn:
        line = conn.execute(
            text(
                """
                SELECT id, qty, open_qty, price, currency FROM plan.line
                WHERE sales_id = :sales AND seq = 1
                """
            ),
            {"sales": str(sales_id)},
        ).mappings().one()
    assert float(line["price"]) == 12.5
    assert line["currency"] == "CNY"
    assert float(line["open_qty"]) == 100.0

    rev2 = order_event(2, price="13.00", currency="CNY", open_qty="80")
    assert _send_event(seeded, "/api/events/orders", rev2).json()["disposition"] == "applied"
    # 迟到的 rev1（不同外部键）只补历史，不覆盖 rev2
    late_rev1 = order_event(1, price="10.00", currency="CNY", open_qty="90")
    late_rev1["event_key"] = "order-1-late"
    late_rev1["external_key"] = "order-ext-legacy"
    late = _send_event(seeded, "/api/events/orders", late_rev1)
    assert late.status_code == 200
    assert late.json()["disposition"] == "historic"
    with _tx(seeded) as conn:
        line_after = conn.execute(
            text("SELECT open_qty, price FROM plan.line WHERE id = :id"), {"id": str(line["id"])}
        ).mappings().one()
    assert float(line_after["open_qty"]) == 80.0
    assert float(line_after["price"]) == 13.0

    # 签收：减少未交量并与未交量对账
    def sign_event(rev: int, qty: str, key: str, external: str) -> dict:
        event = _base_event(
            connector_id, batch_id, event_key=key, external_key=external, rev=rev
        )
        event.update(
            {"line_id": str(line["id"]), "qty": qty, "signed_at": datetime.now(UTC).isoformat()}
        )
        return event

    over_sign = sign_event(1, "90", "sign-over", "pod-ext-1")
    expected_problem(_send_event(seeded, "/api/events/signatures", over_sign), 422, "RULE_FAILED")
    signed_payload = sign_event(1, "30", "sign-1", "pod-ext-1")
    signed = _send_event(seeded, "/api/events/signatures", signed_payload)
    assert signed.status_code == 200, signed.text
    assert signed.json()["disposition"] == "applied"
    assert _send_event(seeded, "/api/events/signatures", signed_payload).json()[
        "disposition"
    ] == "duplicate"
    with _tx(seeded) as conn:
        open_after = conn.execute(
            text("SELECT open_qty FROM plan.line WHERE id = :id"), {"id": str(line["id"])}
        ).scalar_one()
        pods = conn.execute(
            text("SELECT count(*) FROM plan.pod WHERE line_id = :id"), {"id": str(line["id"])}
        ).scalar_one()
    assert float(open_after) == 50.0
    assert pods == 1

    # 凭证去重
    def voucher_event(rev: int, key: str, amount: str) -> dict:
        event = _base_event(
            connector_id, batch_id, event_key=key, external_key=f"voucher-ext-{rev}", rev=rev
        )
        event.update(
            {
                "period": "2026-12-01",
                "ref_no": "V-001",
                "seq": 1,
                "item": "cost",
                "amount": amount,
                "currency": "CNY",
            }
        )
        return event

    v1 = _send_event(seeded, "/api/events/vouchers", voucher_event(1, "voucher-1", "100"))
    assert v1.status_code == 200, v1.text
    assert v1.json()["disposition"] == "applied"
    dup = _send_event(seeded, "/api/events/vouchers", voucher_event(2, "voucher-2", "100"))
    assert dup.status_code == 200
    assert dup.json()["disposition"] == "duplicate"
    conflict = _send_event(seeded, "/api/events/vouchers", voucher_event(3, "voucher-3", "120"))
    expected_problem(conflict, 409, "CONFLICT")
    with _tx(seeded) as conn:
        count = conn.execute(text("SELECT count(*) FROM fin.voucher")).scalar_one()
        used = conn.execute(text("SELECT used FROM fin.voucher")).scalar_one()
    assert count == 1
    assert float(used) == 0.0


def test_event_permission_denied_is_audited(ingest_org: Seeded) -> None:
    seeded = ingest_org
    connector_id = _create_connector(seeded)
    batch_id = uuid.UUID(_open_batch(seeded, connector_id).json()["id"])
    seeded.create_person("limited")
    seeded.grant("limited", "HQ", "limited", ["events.promises"], ["*"])
    token = seeded.token("limited", org_codes=["HQ"])
    event = _base_event(connector_id, batch_id, rev=1)
    event.update(
        {
            "site_id": str(uuid.uuid4()),
            "material_id": str(uuid.uuid4()),
            "lot": "L1",
            "bin_code": "01",
            "good": "1",
            "blocked": "0",
            "reserved": "0",
        }
    )
    denied = _send_event(seeded, "/api/events/stock", event, trace="tr-stock-denied", token=token)
    expected_problem(denied, 403, "DENIED")
    assert any(
        row["decision"] == "deny" and row["operation"] == "events.stock"
        for row in seeded.audit_rows(trace="tr-stock-denied")
    )


# ---------------------------------------------------------------------------
# 快照重放
# ---------------------------------------------------------------------------


def test_snapshot_seal_publish_and_replay(ingest_org: Seeded) -> None:
    seeded = ingest_org
    connector_id = _create_connector(seeded)
    opened = _open_batch(seeded, connector_id, from_seq=1, to_seq=1, expected=1, checksum="snap-c")
    batch_id = uuid.UUID(opened.json()["id"])
    material_id = _create_demo_material(seeded)
    site_id = _create_site(seeded, "WH-SNAP")
    event = _base_event(connector_id, batch_id, event_key="snap-evt-1", rev=1)
    event.update(
        {
            "site_id": str(site_id),
            "material_id": str(material_id),
            "lot": "L1",
            "bin_code": "01",
            "good": "20",
            "blocked": "0",
            "reserved": "0",
        }
    )
    assert _send_event(seeded, "/api/events/stock", event).status_code == 200
    closed = _post(
        seeded,
        "/api/batches/close",
        {"batch_id": str(batch_id), "checksum": "snap-c", "actual": 1},
        "close-snap-1",
    )
    assert closed.json()["state"] == "ready"

    now = datetime.now(UTC)
    with _tx(seeded) as conn:
        snapshot_id = create_snapshot(
            conn,
            tenant_id=seeded.tenant_id,
            org_id=seeded.orgs["HQ"],
            cutoff=now,
            definition="v1",
            manifest="manifest-1",
            archive="archive-1",
        )
        # 成员区间必须落在批次范围内
        with pytest.raises(DBAPIError), conn.begin_nested():
            add_snapshot_member(
                conn,
                tenant_id=seeded.tenant_id,
                snapshot_id=snapshot_id,
                batch_id=batch_id,
                from_seq=0,
                to_seq=2,
                rev="1",
            )
        add_snapshot_member(
            conn,
            tenant_id=seeded.tenant_id,
            snapshot_id=snapshot_id,
            batch_id=batch_id,
            from_seq=1,
            to_seq=1,
            rev="1",
        )
        # 未封存不能发布
        with pytest.raises(DBAPIError), conn.begin_nested():
            publish_snapshot(
                conn,
                tenant_id=seeded.tenant_id,
                org_id=seeded.orgs["HQ"],
                area="CTL",
                snapshot_id=snapshot_id,
            )
        seal_snapshot(conn, tenant_id=seeded.tenant_id, snapshot_id=snapshot_id)
        publish_snapshot(
            conn,
            tenant_id=seeded.tenant_id,
            org_id=seeded.orgs["HQ"],
            area="CTL",
            snapshot_id=snapshot_id,
        )

    with _tx(seeded) as conn:
        published = resolve_publication(
            conn, tenant_id=seeded.tenant_id, org_id=seeded.orgs["HQ"], area="CTL"
        )
        assert published == snapshot_id
        replay_one = replay_snapshot(conn, tenant_id=seeded.tenant_id, snapshot_id=snapshot_id)
        replay_two = replay_snapshot(conn, tenant_id=seeded.tenant_id, snapshot_id=snapshot_id)
    assert replay_one == replay_two
    assert replay_one["snapshot"]["state"] == "sealed"
    assert len(replay_one["members"]) == 1
    assert replay_one["batches"][0]["id"] == str(batch_id)
    assert len(replay_one["raw_events"]) == 1
    assert replay_one["raw_events"][0]["event_key"] == "snap-evt-1"

    # 封存后不可再加成员
    with pytest.raises(DBAPIError), _tx(seeded) as conn:
        add_snapshot_member(
            conn,
            tenant_id=seeded.tenant_id,
            snapshot_id=snapshot_id,
            batch_id=batch_id,
            from_seq=1,
            to_seq=1,
            rev="2",
        )
