"""P54 数据中心 / 数据源测试。"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Engine

from tests.test_identity_audit import Seeded, call, expected_problem


@pytest.fixture
def data_org(app_database: Engine, api_runtime: None) -> Seeded:
    seeded = Seeded(engine=app_database, tenant_id=uuid.uuid4())
    seeded.create_org("HQ")
    seeded.create_org("OTHER")
    seeded.create_person("admin")
    seeded.grant("admin", "HQ", "root", ["*.*"], ["*"])
    return seeded


@contextmanager
def _tx(seeded: Seeded) -> Iterator[Any]:
    with seeded.engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :tenant, true)"),
            {"tenant": str(seeded.tenant_id)},
        )
        yield conn


def _post(
    seeded: Seeded,
    path: str,
    body: dict[str, Any],
    key: str | None = None,
    *,
    trace: str | None = None,
    account: str = "admin",
):
    headers = {}
    if key is not None:
        headers["Idempotency-Key"] = key
    if trace:
        headers["X-Trace-Id"] = trace
    return call(
        "POST",
        path,
        token=seeded.token(account, org_codes=["HQ"]),
        org_id=seeded.orgs["HQ"],
        headers=headers,
        json_body=body,
    )


def _configure(
    seeded: Seeded,
    *,
    source_key: str = "ERP",
    scope_key: str = "east",
    secret_ref: str = "vault://scm/erp-key",
    schedule: str = "0 6 * * *",
    key: str | None = None,
    trace: str | None = None,
):
    return _post(
        seeded,
        "/api/connectors/configure",
        {
            "source_key": source_key,
            "scope_key": scope_key,
            "secret_ref": secret_ref,
            "schedule": schedule,
        },
        key or f"conf-{uuid.uuid4()}",
        trace=trace,
    )


def test_configure_never_returns_or_logs_secret_and_validates_reference(data_org: Seeded) -> None:
    seeded = data_org
    secret = "vault://scm/erp-super-secret-ref"
    created = _configure(seeded, secret_ref=secret, key="conn-conf-key-0001", trace="tr-conf")
    assert created.status_code == 201, created.text
    result = created.json()
    assert set(result) == {"id", "row_ver", "state", "trace"}
    assert result["state"] == "testing"
    assert result["row_ver"] == 1
    assert secret not in created.text

    # 同键回放
    replay = _configure(seeded, secret_ref=secret, key="conn-conf-key-0001")
    assert replay.status_code == 201
    assert replay.json()["id"] == result["id"]
    # 同键异文 409
    conflict = _configure(seeded, secret_ref=secret, schedule="0 7 * * *", key="conn-conf-key-0001")
    expected_problem(conflict, 409, "CONFLICT")

    # 同来源同范围再次配置更新原记录
    updated = _configure(seeded, secret_ref="vault://scm/erp-key-2", schedule="0 8 * * *")
    assert updated.status_code == 201
    assert updated.json()["id"] == result["id"]
    assert updated.json()["row_ver"] == 2

    # 明文凭据禁止
    plaintext = _configure(seeded, source_key="WMS", scope_key="plain", secret_ref="sk-live-1234567890")
    expected_problem(plaintext, 422, "RULE_FAILED")
    password = _configure(
        seeded, source_key="WMS", scope_key="plain2", secret_ref="password=abcd1234"
    )
    expected_problem(password, 422, "RULE_FAILED")

    listed = call(
        "GET",
        "/api/connectors",
        token=seeded.token("admin", org_codes=["HQ"]),
        org_id=seeded.orgs["HQ"],
    )
    assert listed.status_code == 200, listed.text
    body = listed.json()
    assert body["redacted"] == ["secret_ref"]
    assert "secret_ref" not in body["items"][0]
    assert secret not in listed.text
    assert "erp-key-2" not in listed.text
    assert body["items"][0]["state"] == "testing"

    audit_rows = seeded.audit_rows(trace="tr-conf")
    assert len(audit_rows) == 1
    assert secret not in (audit_rows[0]["reason"] or "")

    seeded.create_person("limited")
    seeded.grant("limited", "HQ", "limited", ["session.read"], ["*"])
    denied = _post(
        seeded,
        "/api/connectors/configure",
        {
            "source_key": "ERP",
            "scope_key": "denied",
            "secret_ref": "vault://x/y",
            "schedule": "daily",
        },
        "conn-conf-key-0009",
        account="limited",
        trace="tr-conf-denied",
    )
    expected_problem(denied, 403, "DENIED")
    assert any(
        r["decision"] == "deny" and r["operation"] == "connectors.configure"
        for r in seeded.audit_rows(trace="tr-conf-denied")
    )


def test_connector_test_success_and_failure_preserves_last_success(data_org: Seeded) -> None:
    seeded = data_org
    created = _configure(seeded, key="conn-conf-key-0010").json()
    connector_id = created["id"]
    token = seeded.token("admin", org_codes=["HQ"])
    org = seeded.orgs["HQ"]

    tested = _post(
        seeded,
        "/api/connectors/test",
        {"id": connector_id, "expected_version": 1, "reason": "上线前连通性验证"},
        "conn-test-key-0001",
        trace="tr-test-ok",
    )
    assert tested.status_code == 202, tested.text
    payload = tested.json()
    assert {"job_id", "state", "trace", "details"} == set(payload)
    assert payload["state"] == "queued"
    assert "purchase_orders" in payload["details"]["accessible_objects"]
    assert payload["details"]["scope"] == "ERP/east"
    assert "error_code" not in payload["details"]
    job = call("GET", f"/api/jobs/{payload['job_id']}", token=token, org_id=org)
    assert job.json()["state"] == "succeeded"

    with _tx(seeded) as conn:
        row = conn.execute(
            text(
                "SELECT state, last_success_at, error_code, row_ver FROM gov.connector WHERE id = :id"
            ),
            {"id": connector_id},
        ).mappings().one()
    assert row["state"] == "enabled"
    first_success = row["last_success_at"]
    assert first_success is not None
    assert row["error_code"] is None
    assert row["row_ver"] == 2

    # 版本冲突
    stale = _post(
        seeded,
        "/api/connectors/test",
        {"id": connector_id, "expected_version": 1, "reason": "旧版本"},
        "conn-test-key-0002",
    )
    conflict = expected_problem(stale, 409, "CONFLICT")
    assert conflict.get("current_version") == 2

    # 重新配置为会失败的引用后测试：失败不覆盖上次成功时间
    reconfigured = _configure(
        seeded, secret_ref="vault://scm/invalid-fail-ref", schedule="0 9 * * *"
    ).json()
    assert reconfigured["row_ver"] == 3
    failed = _post(
        seeded,
        "/api/connectors/test",
        {"id": connector_id, "expected_version": 3, "reason": "模拟连接失败"},
        "conn-test-key-0003",
        trace="tr-test-fail",
    )
    assert failed.status_code == 202, failed.text
    failed_body = failed.json()
    assert failed_body["details"]["error_code"] == "CONNECT_FAILED"
    assert failed_body["details"]["accessible_objects"] == []
    assert "invalid-fail-ref" not in failed.text
    failed_job = call("GET", f"/api/jobs/{failed_body['job_id']}", token=token, org_id=org)
    assert failed_job.json()["state"] == "failed"

    with _tx(seeded) as conn:
        row_after = conn.execute(
            text(
                "SELECT state, last_success_at, error_code, row_ver FROM gov.connector WHERE id = :id"
            ),
            {"id": connector_id},
        ).mappings().one()
    assert row_after["state"] == "error"
    assert row_after["last_success_at"] == first_success  # 不被失败覆盖
    assert row_after["error_code"] == "CONNECT_FAILED"
    assert row_after["row_ver"] == 4

    listed = call("GET", "/api/connectors", token=token, org_id=org)
    item = listed.json()["items"][0]
    assert item["error_code"] == "CONNECT_FAILED"
    assert item["last_success_at"] is not None
    assert "invalid-fail-ref" not in listed.text
    assert any(
        r["operation"] == "connectors.test" and "连接失败" in (r["reason"] or "")
        for r in seeded.audit_rows(trace="tr-test-fail")
    )
    assert any(
        r["operation"] == "connectors.test" and "验证通过" in (r["reason"] or "")
        for r in seeded.audit_rows(trace="tr-test-ok")
    )


def test_switch_disables_sync_preserves_checkpoint_and_reenables(data_org: Seeded) -> None:
    seeded = data_org
    created = _configure(seeded, source_key="WMS", scope_key="south", key="conn-conf-key-0020").json()
    connector_id = created["id"]
    token = seeded.token("admin", org_codes=["HQ"])
    org = seeded.orgs["HQ"]
    # 测试通过后启用
    _post(
        seeded,
        "/api/connectors/test",
        {"id": connector_id, "expected_version": 1, "reason": "验证"},
        "conn-test-key-0020",
    )
    # 模拟已完成到检查点 7
    with _tx(seeded) as conn:
        conn.execute(
            text("UPDATE gov.connector SET cursor_seq = 7 WHERE id = :id"), {"id": connector_id}
        )
        success_time = conn.execute(
            text("SELECT last_success_at FROM gov.connector WHERE id = :id"), {"id": connector_id}
        ).scalar_one()
        rev = conn.execute(
            text("SELECT row_ver FROM gov.connector WHERE id = :id"), {"id": connector_id}
        ).scalar_one()

    # 停用
    disabled = _post(
        seeded,
        "/api/connectors/switch",
        {"id": connector_id, "expected_version": rev, "enabled": False, "reason": "维护停用"},
        "conn-switch-key-0001",
        trace="tr-switch",
    )
    assert disabled.status_code == 200, disabled.text
    assert disabled.json()["state"] == "disabled"
    disabled_ver = disabled.json()["row_ver"]

    # 停用后禁止启动同步：开批次 409，事件写入 409
    open_denied = _post(
        seeded,
        "/api/batches/open",
        {
            "connector_id": connector_id,
            "checksum": "c-1",
            "from_seq": 1,
            "to_seq": 1,
            "expected": 1,
        },
        "batch-open-disabled-1",
    )
    expected_problem(open_denied, 409, "CONFLICT")

    # 历史批次仍可查询（保留快照与历史数据）
    configured = _configure(seeded, source_key="TMS", scope_key="north").json()
    _post(
        seeded,
        "/api/connectors/test",
        {"id": configured["id"], "expected_version": 1, "reason": "验证"},
        "conn-test-key-0021",
    )
    batch = _post(
        seeded,
        "/api/batches/open",
        {
            "connector_id": configured["id"],
            "checksum": "c-2",
            "from_seq": 1,
            "to_seq": 1,
            "expected": 1,
        },
        "batch-open-enabled-1",
    )
    assert batch.status_code == 201, batch.text
    # 停用后即使已有批次也不能写入事件
    _post(
        seeded,
        "/api/connectors/switch",
        {
            "id": configured["id"],
            "expected_version": 2,
            "enabled": False,
            "reason": "维护停用",
        },
        "conn-switch-key-0002",
    )
    event = {
        "connector_id": configured["id"],
        "batch_id": batch.json()["id"],
        "event_key": "disabled-evt-1",
        "external_key": "disabled-ext-1",
        "rev": 1,
        "occurred_at": datetime.now(UTC).isoformat(),
        "period": "2026-12-01",
        "ref_no": "V-DIS",
        "seq": 1,
        "item": "cost",
        "amount": "10",
        "currency": "CNY",
    }
    event_resp = _post(seeded, "/api/events/vouchers", event, "event-disabled-key-1")
    expected_problem(event_resp, 409, "CONFLICT")

    # 重新启用：从原检查点恢复，保留上次成功时间
    enabled = _post(
        seeded,
        "/api/connectors/switch",
        {"id": connector_id, "expected_version": disabled_ver, "enabled": True, "reason": "恢复启用"},
        "conn-switch-key-0003",
    )
    assert enabled.status_code == 200, enabled.text
    assert enabled.json()["state"] == "enabled"
    with _tx(seeded) as conn:
        row = conn.execute(
            text(
                "SELECT state, cursor_seq, last_success_at FROM gov.connector WHERE id = :id"
            ),
            {"id": connector_id},
        ).mappings().one()
    assert row["state"] == "enabled"
    assert int(row["cursor_seq"]) == 7
    assert row["last_success_at"] == success_time

    # 重新启用后可重新开批次
    reopened = _post(
        seeded,
        "/api/batches/open",
        {
            "connector_id": connector_id,
            "checksum": "c-3",
            "from_seq": 8,
            "to_seq": 8,
            "expected": 1,
        },
        "batch-open-reenabled-1",
    )
    assert reopened.status_code == 201, reopened.text
    del token, org


def test_list_connectors_scope_filters_and_pagination(data_org: Seeded) -> None:
    seeded = data_org
    for i in range(3):
        _configure(seeded, source_key=f"SRC{i}", scope_key=f"scope-{i}")
    # 其他组织的连接器不可见
    with _tx(seeded) as conn:
        conn.execute(
            text(
                """
                INSERT INTO gov.connector
                  (tenant_id, org_id, source_key, scope_key, secret_ref, schedule, cursor_seq)
                VALUES (:tenant, :org, 'OTHER', 'x', 'vault://x', 'daily', 0)
                """
            ),
            {"tenant": str(seeded.tenant_id), "org": str(seeded.orgs["OTHER"])},
        )
    token = seeded.token("admin", org_codes=["HQ"])
    org = seeded.orgs["HQ"]
    listed = call("GET", "/api/connectors?limit=2", token=token, org_id=org)
    assert listed.status_code == 200
    body = listed.json()
    assert len(body["items"]) == 2
    assert all(i["source_key"] != "OTHER" for i in body["items"])
    assert body.get("next_cursor")
    seen = {i["id"] for i in body["items"]}
    cursor = body["next_cursor"]
    while cursor:
        page = call("GET", f"/api/connectors?limit=2&cursor={cursor}", token=token, org_id=org)
        for item in page.json()["items"]:
            assert item["id"] not in seen
            seen.add(item["id"])
        cursor = page.json().get("next_cursor")
    assert len(seen) == 3

    by_source = call("GET", "/api/connectors?source_key=SRC1", token=token, org_id=org)
    assert [i["source_key"] for i in by_source.json()["items"]] == ["SRC1"]
    by_state = call("GET", "/api/connectors?state=enabled", token=token, org_id=org)
    assert by_state.json()["items"] == []
    bad_cursor = call("GET", "/api/connectors?cursor=bad", token=token, org_id=org)
    expected_problem(bad_cursor, 400, "BAD_INPUT")
